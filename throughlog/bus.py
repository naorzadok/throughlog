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

Given a ``store``, each event also goes into the database (``store.py``), after the gate
and after its day-file line. A failing database costs the day file nothing: it is noted in
``stats()``, which the supervisor puts in its status file.
"""

from __future__ import annotations

import os
import threading
import time
from collections import Counter
from pathlib import Path
from typing import Callable, TextIO

from throughlog.schema import NormalizedEvent
from throughlog.store import Database, day_of
from throughlog.privacy.allowlist import Allowlist
from throughlog.privacy.gate import gate as default_gate, Dropped
from throughlog.privacy.app_policy import AppPolicy, DEFAULT_APP_POLICY
from throughlog.privacy.diff_policy import DiffPolicy, DEFAULT_POLICY
from throughlog.privacy.titles import Inside

GateFn = Callable[[NormalizedEvent, Allowlist, DiffPolicy, AppPolicy, "Inside | None"],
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


class EventBus:
    def __init__(self, out_dir: str | Path, allowlist: Allowlist,
                 gate_fn: GateFn = default_gate, *,
                 diff_policy: DiffPolicy = DEFAULT_POLICY,
                 app_policy: AppPolicy = DEFAULT_APP_POLICY,
                 sync_interval_sec: float = SYNC_INTERVAL_SEC,
                 clock: Callable[[], float] = time.monotonic,
                 fsync: Callable[[int], None] = os.fsync,
                 store: Database | None = None):
        self.out_dir = Path(out_dir)
        self.out_dir.mkdir(parents=True, exist_ok=True)
        self.allowlist = allowlist
        self.gate_fn = gate_fn
        self.diff_policy = diff_policy
        self.app_policy = app_policy
        # Privacy mode: asked for every event, so switching it works at once. Answers None
        # when it is off, else which windows belong to a tracked project.
        self.title_rule: Callable[[], Inside | None] = lambda: None
        # Written beside the day files. They come first and do not depend on it.
        self.store = store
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
        result = self.gate_fn(event, self.allowlist, self.diff_policy, self.app_policy,
                              self.title_rule())
        if isinstance(result, Dropped):
            self.dropped[result.reason] += 1
            return False

        if result.privacy is not None:
            for r in result.privacy.redactions:
                self.redactions[r] += 1

        if self._was_forgotten(result):
            self.dropped["forgotten"] += 1
            return False

        self._write(day_of(result.ts_wall), result.to_json())
        self.written += 1
        if self.store is not None:
            try:
                self.store.add_event(result.to_dict())
            except Exception as exc:    # the event is already safe in the day file
                self.store.report(f"unexpected {type(exc).__name__}", lost=1)
        return True

    def _was_forgotten(self, event: NormalizedEvent) -> bool:
        """A copy of something the user asked to forget must not land again."""
        try:
            return self.store is not None and self.store.is_forgotten(event.to_dict())
        except Exception as exc:        # when in doubt, record it
            self.store.report(f"unexpected {type(exc).__name__}")
            return False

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
        if self.store is not None:
            self.store.close()

    def __enter__(self) -> "EventBus":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def stats(self) -> dict[str, object]:
        out: dict[str, object] = {
            "written": self.written,
            "dropped_total": sum(self.dropped.values()),
            "dropped": dict(self.dropped),
            "redactions": dict(self.redactions),
        }
        if self.store is not None:
            out["database"] = self.store.health()
        return out
