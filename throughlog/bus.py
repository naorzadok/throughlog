"""Event bus — the ONLY path to persistence.

Every source adapter calls `bus.emit(event)`. The bus runs the privacy gate
(and, later, the timeline reconciler / thin-log filters) before writing a thin
JSONL line to data/events/YYYYMMDD.jsonl. Nothing reaches disk without passing
the gate.

Durability is part of the contract too. ``emit`` returning True means the line has
left this process, so killing it loses nothing already confirmed. The slower step,
forcing the line out of the operating system's cache, happens at most every
``SYNC_INTERVAL_SEC``: that bounds what a power cut can cost to a few seconds
without paying for a disk sync on every file save.
"""

from __future__ import annotations

import hashlib
import os
import threading
import time
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Callable, TextIO

from throughlog.schema import NormalizedEvent
from throughlog.privacy.allowlist import Allowlist
from throughlog.privacy.gate import gate as default_gate, Dropped
from throughlog.privacy.app_policy import AppPolicy, DEFAULT_APP_POLICY
from throughlog.privacy.diff_policy import DiffPolicy, DEFAULT_POLICY

GateFn = Callable[[NormalizedEvent, Allowlist, DiffPolicy, AppPolicy],
                  "NormalizedEvent | Dropped"]


# How long a confirmed line may sit in the OS cache before it is forced to disk.
SYNC_INTERVAL_SEC = 5.0


def _ends_mid_line(path: Path) -> bool:
    """True if ``path`` has content whose last byte is not a newline."""
    try:
        with open(path, "rb") as f:
            if f.seek(0, os.SEEK_END) == 0:
                return False
            f.seek(-1, os.SEEK_END)
            return f.read(1) != b"\n"
    except FileNotFoundError:
        return False


def _date_key(ts_wall: str) -> str:
    try:
        return datetime.fromisoformat(ts_wall).strftime("%Y%m%d")
    except (ValueError, TypeError):
        # Fallback: first 10 chars "YYYY-MM-DD" -> "YYYYMMDD".
        head = (ts_wall or "")[:10].replace("-", "")
        return head or "00000000"


class EventBus:
    def __init__(self, out_dir: str | Path, allowlist: Allowlist,
                 gate_fn: GateFn = default_gate, *,
                 diff_policy: DiffPolicy = DEFAULT_POLICY,
                 app_policy: AppPolicy = DEFAULT_APP_POLICY,
                 diffs_dir: str | Path | None = None,
                 sync_interval_sec: float = SYNC_INTERVAL_SEC,
                 clock: Callable[[], float] = time.monotonic,
                 fsync: Callable[[int], None] = os.fsync):
        self.out_dir = Path(out_dir)
        self.out_dir.mkdir(parents=True, exist_ok=True)
        self.allowlist = allowlist
        self.gate_fn = gate_fn
        self.diff_policy = diff_policy
        self.app_policy = app_policy
        # Sidecar location is explicit (never derived inside callers' temp dirs) so
        # the simulator can sandbox it; defaults to a `diffs/` sibling of events/.
        self._diffs_dir = Path(diffs_dir) if diffs_dir is not None else self.out_dir.parent / "diffs"

        self.written = 0
        self.dropped: Counter[str] = Counter()
        self.redactions: Counter[str] = Counter()
        self._handles: dict[str, TextIO] = {}
        # Guards the handles: events arrive from source threads while the
        # supervisor's heartbeat calls sync().
        self._lock = threading.Lock()
        self._sync_interval_sec = sync_interval_sec
        self._clock = clock
        self._fsync = fsync
        self._last_sync = clock()
        self._unsynced: set[str] = set()

    def emit(self, event: NormalizedEvent) -> bool:
        """Gate, then persist. Returns True if persisted, False if dropped."""
        result = self.gate_fn(event, self.allowlist, self.diff_policy, self.app_policy)
        if isinstance(result, Dropped):
            self.dropped[result.reason] += 1
            return False

        self._persist_diff(result)        # sidecar + diff_ref (no-op without a diff)

        if result.privacy is not None:
            for r in result.privacy.redactions:
                self.redactions[r] += 1

        self._write(_date_key(result.ts_wall), result.to_json())
        self.written += 1
        return True

    def _persist_diff(self, event: NormalizedEvent) -> None:
        """Move the gate's transient ``_diff_clean`` into a content-addressed sidecar
        ``<diffs_dir>/<sha256>.patch`` and replace it with a ``diff_ref``. Keyed by
        content hash (not event_id) so an attacker-supplied/reused id can't mis-point
        a ref. Any write failure degrades to "no diff" — the event is never dropped,
        and the transient is popped regardless (to_dict also strips ``_`` keys)."""
        clean = event.payload.pop("_diff_clean", None)
        if not clean:
            return
        try:
            sha = hashlib.sha256(clean.encode("utf-8", "replace")).hexdigest()
            self._diffs_dir.mkdir(parents=True, exist_ok=True)
            path = self._diffs_dir / f"{sha}.patch"
            if not path.exists():
                path.write_text(clean, encoding="utf-8")
            event.payload["diff_ref"] = sha
        except OSError:
            event.payload.pop("diff_ref", None)

    def _write(self, date_key: str, line: str) -> None:
        with self._lock:
            try:
                self._append(date_key, line)
            except OSError:
                # One retry on a fresh handle, which also repairs a half-written
                # tail. A line that landed twice is harmless: reconcile() de-dups
                # by event id. A second failure is real and propagates.
                self._append(date_key, line)
            self._unsynced.add(date_key)
            if self._clock() - self._last_sync >= self._sync_interval_sec:
                self._sync_locked()

    def _append(self, date_key: str, line: str) -> None:
        h = self._handles.get(date_key)
        try:
            if h is None:
                path = self.out_dir / f"{date_key}.jsonl"
                torn = _ends_mid_line(path)
                h = self._handles[date_key] = open(path, "a", encoding="utf-8")
                if torn:
                    # A crash cut the last line short. End it, so the damage stays
                    # one line instead of swallowing the next event as well.
                    h.write("\n")
            h.write(line + "\n")
            h.flush()
        except OSError:
            self._discard(date_key)
            raise

    def _discard(self, date_key: str) -> None:
        h = self._handles.pop(date_key, None)
        if h is not None:
            try:
                h.close()
            except OSError:
                pass

    def sync(self) -> None:
        """Force every confirmed line to disk. Called on a timer by the supervisor,
        so the last events before a quiet spell are not left in the OS cache."""
        with self._lock:
            self._sync_locked()

    def _sync_locked(self) -> None:
        self._last_sync = self._clock()
        for key in list(self._unsynced):
            h = self._handles.get(key)
            if h is not None:
                try:
                    self._fsync(h.fileno())
                except OSError:
                    continue        # still flushed; retried on the next sync
            self._unsynced.discard(key)

    def close(self) -> None:
        with self._lock:
            self._sync_locked()
            for key in list(self._handles):
                self._discard(key)
            self._unsynced.clear()

    def __enter__(self) -> "EventBus":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def stats(self) -> dict[str, object]:
        return {
            "written": self.written,
            "dropped_total": sum(self.dropped.values()),
            "dropped": dict(self.dropped),
            "redactions": dict(self.redactions),
        }
