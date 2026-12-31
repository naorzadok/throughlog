"""Agent ingestion — a remote emitter speaking the same v2 schema.

Autonomous agents (cloud or local) are first-class sources. They submit reports
that flow through the *same* gate and bus as everything else, so privacy and the
thin-log discipline apply uniformly. This adapter is the deterministic intake:

  * schema-validate every report; malformed/garbage is REJECTED (recorded as an
    audit stub with trust=rejected, content never trusted) — case A5;
  * anomaly checks (unknown identity, far-future timestamp, wrong source kind)
    demote a well-formed but suspicious report to LOW_TRUST — case A5;
  * per-agent ``source.identity`` + ``session_id`` are preserved so concurrent
    agents stay distinct streams — case A3;
  * ``recv_ts`` is stamped at intake so the timeline can place a late report by
    its real ``ts_wall``, not its arrival — cases A2/A4.

**Trust is split by transport, and only here.** A report read from the local drop
folder is first-party — the folder is a filesystem path only local processes can
write, so your own Claude Code hook clears the same bar the commit watcher does,
and the gate lets it keep a body and a derived digest. A report from anywhere else
is an anonymous sender and stays fully stripped; ThroughLog itself opens no network
address for reports. The distinction is made by the *caller* passing ``first_party``;
nothing in the report influences it, because the sender is exactly who must not
get a vote. Before this split, a local hook was treated identically to a stranger
on the network, which quietly defeated the product's own agent-oversight goal.

Nothing here calls an LLM. The live driver (the drop folder)
uses only the standard library.
"""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from throughlog.privacy.gate import (FIRST_PARTY_KEY, REPORT_FOLDER_KEYS,
                                     REPORTED_KEY, clean_report, usable_id)
from throughlog.schema import (
    NormalizedEvent, Source, validate, now_iso,
    AGENT_REPORT, SCHEMA_VERSION,
)


@dataclass
class AgentIngestConfig:
    trusted_identities: tuple[str, ...] = ()      # empty => identity is not checked
    future_tolerance_sec: float = 120.0           # ts_wall beyond now+this => suspicious


def _anomalies(ev: NormalizedEvent, now: str, cfg: AgentIngestConfig) -> list[str]:
    reasons: list[str] = []
    if ev.source.kind != "agent":
        reasons.append("source_kind_not_agent")
    if cfg.trusted_identities and ev.source.identity not in cfg.trusted_identities:
        reasons.append("unknown_identity")
    try:
        ts = datetime.fromisoformat(ev.ts_wall)
        ref = datetime.fromisoformat(now)
        # The store mixes tz-naive ts_wall (demo/replay corpora) with tz-aware
        # now_iso(); align them so a valid naive timestamp isn't mislabeled
        # unparseable and the far-future check still runs.
        if ts.tzinfo is None and ref.tzinfo is not None:
            ts = ts.replace(tzinfo=ref.tzinfo)
        elif ref.tzinfo is None and ts.tzinfo is not None:
            ref = ref.replace(tzinfo=ts.tzinfo)
        if ts > ref + timedelta(seconds=cfg.future_tolerance_sec):
            reasons.append("future_timestamp")
    except (ValueError, TypeError):
        reasons.append("unparseable_ts_wall")
    return reasons


def _rejected_stub(raw: dict, errors: list[str], now: str) -> NormalizedEvent:
    """An audit record that a report was rejected — without trusting its content."""
    ident = ""
    said = raw.get("payload")
    said = said if isinstance(said, dict) else {}
    src = raw.get("source")
    if isinstance(src, dict):
        ident = str(src.get("identity", ""))[:80]
    ev = NormalizedEvent(
        type=AGENT_REPORT,
        source=Source(kind="agent", adapter="agent_ingest", identity=ident),
        ts_wall=now,
        payload={"rejected": True, "reasons": errors,
                 "claimed_type": str(raw.get("type", ""))[:40],
                 # For the gate only: a stub from an untracked folder is not kept.
                 REPORTED_KEY: {k: said[k] for k in (*REPORT_FOLDER_KEYS, "files")
                                if said.get(k)}},
        recv_ts=now,
        trust="rejected",
    )
    return ev


def ingest_report(raw: dict, *, now: str | None = None,
                  cfg: AgentIngestConfig | None = None,
                  first_party: bool = False) -> NormalizedEvent:
    """Validate + trust-classify one agent report. Always returns an event: rejected
    reports become audit stubs. The gate then refuses the ones from untracked folders.

    ``first_party`` says the report came in over a **local** transport — today that
    means the drop folder, a filesystem path only local processes can write. It
    defaults to False so every other caller (a shared folder, a
    future one nobody has written yet) is untrusted without having to remember to
    say so. It is a *transport* fact, decided by the caller: nothing in ``raw``
    influences it, which is the point — the sender is precisely who must not get a
    vote. The gate turns it into the retention decision (see
    ``privacy.gate.FIRST_PARTY_KEY``).
    """
    now = now or now_iso()
    cfg = cfg or AgentIngestConfig()

    rec = dict(raw)
    rec.setdefault("schema_version", SCHEMA_VERSION)
    rec.pop("privacy", None)          # the gate stamps this; an agent cannot self-certify
    rec.pop("attribution", None)      # worked out from the project list, never claimed
    rec["trust"] = "validated"        # provisional; we decide trust here, not the sender

    errors = validate(rec)
    if errors:
        return _rejected_stub(raw, errors, now)

    # from_dict drops any `_`-prefixed payload key, so a report that shipped its own
    # `_first_party` (or `_diff_clean`) loses it here, before we set ours.
    ev = NormalizedEvent.from_dict(rec)
    ev.recv_ts = now
    ev.payload[REPORTED_KEY] = True
    reasons = _anomalies(ev, now, cfg)
    if reasons:
        ev.trust = "low_trust"
        ev.payload = {**ev.payload, "trust_reasons": reasons}
    else:
        ev.trust = "validated"
        if first_party:
            # Both halves are required: a local transport AND a report we found no
            # reason to doubt. A demoted report keeps its content stripped even from
            # the drop folder — the cost of being wrong here is retained content,
            # and the cost of being cautious is a missing diff digest.
            ev.payload[FIRST_PARTY_KEY] = True
    return ev


# --------------------------------------------------------------------------- #
# Live driver — the drop folder (no third-party deps).
#
# A file goes through three steps: it is claimed (renamed), its reports are stored, and a
# gated copy of what was stored is kept in ``archive``. A stop between any two leaves the
# claimed file, and the next pass reads it again. Nothing is stored twice then, because a
# report without an id gets one that depends only on the file.
# --------------------------------------------------------------------------- #
CLAIMED = ".reading"                # added to the name of a file while it is being read
ASIDE = "_unreadable"               # below the drop folder: files nobody could read
GIVE_UP_SEC = 60.0                  # a file still being written is finished long before
_clock = time.monotonic
_failing: dict[str, float] = {}     # claimed files that could not be read, and since when


class _Unreadable(Exception):
    """The file itself is locked or is no JSON. Whatever else goes wrong says nothing of the
    file, and must not set aside a report that is stored already."""


def _read_file(path: Path) -> tuple[bytes, int, object]:
    try:
        stamp = path.stat().st_mtime_ns     # a claim does not change it
        body = path.read_bytes()
        # The bytes, not text: some programs write UTF-16 or a byte order mark first, Windows
        # PowerShell among them, and json tells these apart.
        return body, stamp, json.loads(body)
    except (OSError, ValueError, RecursionError) as exc:
        raise _Unreadable(str(exc)) from exc


def _ingest_file(emitter, path: Path, name: str, *, cfg: AgentIngestConfig | None,
                 first_party: bool) -> tuple[int, list[dict], bool]:
    """Offer every report in one file. Returns how many, the stored ones as the gate left
    them, and whether the file held a list. Raises ``_Unreadable`` when the file could not be
    read, and another error when a report in it could not be stored; its other reports are
    stored all the same."""
    body, stamp, data = _read_file(path)
    reports = data if isinstance(data, list) else [data]
    kept: list[dict] = []
    failed: Exception | None = None
    for n, raw in enumerate(reports):
        raw = raw if isinstance(raw, dict) else {}
        try:
            ev = ingest_report(raw, cfg=cfg, first_party=first_party)
            if ev.trust == "rejected" or not usable_id(raw.get("event_id")):
                ev.event_id = hashlib.sha256(
                    f"{name}|{stamp}|{n}|".encode("utf-8", "replace") + body).hexdigest()[:32]
            # A malformed report that names no folder leaves only its stub.
            placed = ev.payload.get(REPORTED_KEY)
            if emitter.emit(ev) is not False and placed:
                kept.append(clean_report(ev.to_dict()))
        except Exception as exc:            # noqa: BLE001 - one report, not the others
            failed = exc
    if failed is not None:
        raise failed
    return len(reports), kept, isinstance(data, list)


def _keep(archive: Path, name: str, kept: list[dict], many: bool) -> None:
    archive.mkdir(parents=True, exist_ok=True)
    tmp = archive / f"{name}.tmp"
    tmp.write_bytes(json.dumps(kept if many else kept[0],
                               ensure_ascii=False).encode("utf-8", "replace"))
    tmp.replace(archive / name)


def _unreadable(emitter, name: str) -> None:
    emitter.emit(_rejected_stub({"source": {"identity": name}},
                                ["unreadable_report_file"], now_iso()))


def left_over(folder: Path) -> list[Path]:
    """Files in the drop folder that nobody will clean: those that could not be read, and
    claimed ones whose reading was cut off or fails still. They may hold anything."""
    return sorted(p for pattern in (f"{ASIDE}/*", "*.json" + CLAIMED)
                  for p in folder.glob(pattern) if p.is_file())


def _set_aside(folder: Path, path: Path, name: str) -> bool:
    """Move a file nobody could read out of the way. It is kept, because it may be the
    only copy of a report."""
    aside = folder / ASIDE
    try:
        aside.mkdir(exist_ok=True)
        target, n = aside / name, 1
        while target.exists():
            n += 1
            target = aside / f"{Path(name).stem} {n}.json"
        path.rename(target)
    except OSError:
        return False                        # in use: the next pass tries again
    return True


def _take(emitter, folder: Path, path: Path, name: str, archive: Path, *,
          cfg: AgentIngestConfig | None, first_party: bool) -> int:
    """Read one claimed file and put it where it belongs."""
    try:
        count, kept, many = _ingest_file(emitter, path, name, cfg=cfg, first_party=first_party)
        if kept:
            _keep(archive, name, kept, many)
        path.unlink()
        _failing.pop(str(path), None)
        return count
    except _Unreadable:
        since = _failing.setdefault(str(path), _clock())
        if _clock() - since < GIVE_UP_SEC or not _set_aside(folder, path, name):
            return 0
        del _failing[str(path)]
        _unreadable(emitter, name)
        return 1
    except Exception:                       # noqa: BLE001 - the other files go on
        return 0                            # the claimed file stays, and is read again


def ingest_drop_folder(emitter, folder, *, cfg: AgentIngestConfig | None = None,
                       archive=None, first_party: bool = True) -> int:
    """Ingest every *.json report file in ``folder`` through the gate/bus. Each
    file may hold one report object or a list of them. Returns the count offered.

    The delivered file holds text that never went through the gate, so ``archive``
    receives only the reports that were stored, in the form the gate gave them. The
    delivered file is then deleted. A file that is locked, or not finished yet, is tried
    again on each pass and never holds up the others; one that stays unreadable for
    ``GIVE_UP_SEC`` is recorded once and moved to ``_unreadable/``.

    ``first_party`` defaults to True because that is what this function *is*: a
    local filesystem folder, writable only by processes already running as this
    user — the same bar the commit watcher and the terminal watcher clear. It stays
    a parameter, not a constant, because the drop folder is configurable and a user
    who points it at a network share has changed the transport; pass False there.
    """
    folder = Path(folder)
    count = 0
    if archive is None:
        for f in sorted(folder.glob("*.json")):
            try:
                count += _ingest_file(emitter, f, f.name, cfg=cfg, first_party=first_party)[0]
            except Exception:               # noqa: BLE001 - the other files go on
                _unreadable(emitter, f.name)
                count += 1
        return count
    todo = [(f, f.name.removesuffix(CLAIMED)) for f in folder.glob("*.json" + CLAIMED)]
    for f in folder.glob("*.json"):
        claimed = f.with_name(f.name + CLAIMED)
        try:
            if claimed.exists():            # an earlier one of that name comes first
                continue
            f.rename(claimed)
        except OSError:                     # in use, or its writer has not finished
            continue
        todo.append((claimed, f.name))
    for f, name in sorted(todo, key=lambda item: item[1]):
        count += _take(emitter, folder, f, name, Path(archive), cfg=cfg,
                       first_party=first_party)
    return count


def watch_drop_folder_live(emitter, folder, *, stop=None, interval_sec: float = 5.0,
                           cfg: AgentIngestConfig | None = None, archive=None,
                           first_party: bool = True) -> None:
    """Poll a drop folder for agent reports until ``stop`` (a threading.Event)
    is set or KeyboardInterrupt. Each pass ingests and (if ``archive`` is given)
    moves processed report files. A single bad pass never kills the loop."""
    import threading

    stop = stop or threading.Event()
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    if archive is not None:
        Path(archive).mkdir(parents=True, exist_ok=True)
    try:
        while not stop.is_set():
            try:
                ingest_drop_folder(emitter, folder, cfg=cfg, archive=archive,
                                   first_party=first_party)
            except Exception:
                pass
            stop.wait(interval_sec)
    except KeyboardInterrupt:
        return
