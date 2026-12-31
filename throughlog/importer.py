"""Bring the old day files into the database, check every day, and offer a way back.

Capture used to write one ``data/events/YYYYMMDD.jsonl`` a day. ``run`` copies those into
the database that replaced them. What it promises:

- One day is one transaction, checked before it counts. A day that does not add up is
  rolled back, named, and still read from its file. Stopping at any moment loses nothing,
  and running again adds nothing.
- The old files are never changed or deleted here. Only ``delete_old`` deletes, and only
  what the owner said yes to.
- Old events pass today's privacy rules on the way in: secrets, private programs, the
  clipboard, and titles outside projects older than 7 days. Forgotten events and deleted
  days do not come back. When a rule cannot be applied (no readable project list, no
  readable list of deleted days), nothing is imported.
- No journal day is written again because of it, and no model is called. A day whose entry
  was still owed stays owed.
- A line this program cannot handle is named and stays in its old file; the others go on.
  So is a line with the id of a different event: the database keeps one event per id.

``import_record.json``, in ``data/`` and copied to ``journal/``, says which days are in the
database, how far each file was read, and since when the hours can be trusted.

It may run while the app records: capture writes to the database only, and what it
cannot store for the moment a day takes waits and is stored right after. If an older
version ran again and added to a file, that part is read from the file after the imported
part.

This module has its own reader of day files, because it outlives the others.
"""
from __future__ import annotations

import json
import os
import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Iterable

from throughlog import (daystatus, oldtime, ownerfile, purged, retention, safejson, store, synthrun,
                        titles)
from throughlog.lock import AlreadyRecording, CaptureLock
from throughlog.privacy import gate
from throughlog.privacy.app_policy import AppPolicy, DEFAULT_APP_POLICY
from throughlog.privacy.titles import TITLE_NOT_KEPT, WINDOW_TYPES, Inside, nothing_inside, trim
from throughlog.schema import SHELL_COMMAND
from throughlog.store import IMPORT_RECORD, Database, ImportedDay, OldEvent
from throughlog.timeline import _duration, _prefer

LOCK_NAME = "import.lock"
_DAY_FILE = re.compile(r"\d{8}\.jsonl")
_SYNTH_STATE = ".synth_state.json"      # ``synthesize.SYNTH_STATE_FILE`` (a test compares)

# What happened to lines that are not in the database as they were, in the words shown.
DIFFERENCES = {
    "titles": "lost a window title (outside your projects, or in privacy mode)",
    "scrubbed": "had a secret or a private program removed",
    "clipboard": "were clipboard events, which are no longer kept",
    "forgotten": "were deleted with 'tl forget' and stay deleted",
    "repeats": "were the same event twice",
    "gone": "were file saves counted before, but forgotten or lost since, and stay out",
    "clashes": "have the id of a different event and are only in the old file",
    "elsewhere": "are already stored under another day",
    "saves": "were file saves, now stored as a count and times per file",
    "named": "had no id and got one",
    "damaged": "could not be read",
}


class Refused(Exception):
    """Nothing was imported; the message says why and what to do."""


class CheckFailed(Exception):
    """The database would not give back what the file holds."""


@dataclass
class Setup:
    """The folders and rules of one import. Nothing here reads the live settings."""
    data: Path
    journal: Path
    projects: list[dict[str, Any]]
    app_policy: AppPolicy = DEFAULT_APP_POLICY
    privacy_mode: bool = False
    now: datetime = field(default_factory=lambda: datetime.now().astimezone())

    @property
    def events(self) -> Path:
        return self.data / "events"

    @property
    def database(self) -> Path:
        return self.data / store.DB_NAME


@dataclass
class DayResult:
    day: str
    lines: int = 0
    new: int = 0                    # lines the database did not have
    known: int = 0                  # lines it already had
    types: Counter[str] = field(default_factory=Counter)
    differences: Counter[str] = field(default_factory=Counter)
    damaged_lines: list[int] = field(default_factory=list)
    clash_lines: list[int] = field(default_factory=list)
    files: int = 0                  # what the counted saves became
    folders: int = 0
    skipped: str = ""               # why the day was not looked at
    problem: str = ""               # why it is still read from its file


@dataclass
class Result:
    days: list[DayResult] = field(default_factory=list)
    other_files: list[str] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)

    @property
    def failed(self) -> list[DayResult]:
        return [d for d in self.days if d.problem]

    def total(self, name: str) -> int:
        return sum(d.differences[name] for d in self.days)


@dataclass
class _Line:
    """What an ``OldEvent`` was made from, to compare the database with."""
    number: int
    event: dict[str, Any]           # with today's rules for secrets, and all its titles
    scrubbed: bool                  # those rules changed it


@dataclass
class _Prepared:
    result: DayResult
    size: int                       # bytes in the file when it was read
    read: int                       # bytes whose lines are dealt with
    policy: AppPolicy
    inside: Inside
    lines: list[OldEvent] = field(default_factory=list)
    wholes: list[_Line] = field(default_factory=list)       # one for each of ``lines``
    # Event id -> which of ``lines`` the database is to hold, when several have the id.
    best: dict[str, int] = field(default_factory=dict)
    clashes: set[int] = field(default_factory=set)  # lines with the id of a different event


# --------------------------------------------------------------------------- #
# Reading
# --------------------------------------------------------------------------- #
def day_files(events_dir: Path) -> tuple[list[Path], list[str]]:
    """The day files, oldest first, and the names of everything else in the folder."""
    if not events_dir.is_dir():
        return [], []
    found = sorted(p for p in events_dir.iterdir() if p.is_file())
    days = [p for p in found if _DAY_FILE.fullmatch(p.name)]
    return days, [p.name for p in found if p not in days]


def waiting_days(data: Path, journal: Path) -> list[str]:
    """Days whose old file was never imported, or has more in it than when it was. For the
    notice, so it reads no day file and no database. A day the owner deleted is not waiting.
    Compared with the size of the file then, not with the part that was read: a torn last
    line is never read and would be waited for without end."""
    files = day_files(data / "events")[0]
    if not files:
        return []
    record = _days(oldtime.read_record(data))
    try:
        deleted = set(purged.days(journal))
    except purged.Unknown:
        deleted = set()             # the import itself says what is wrong
    return [p.stem for p in files if p.stem not in deleted and (
        not isinstance(entry := record.get(p.stem), dict)
        or p.stat().st_size > entry.get("size", 0))]


def _prepare(path: Path, setup: Setup) -> _Prepared:
    """Every line of one day file as it is to be stored."""
    day = path.stem
    data = path.read_bytes()
    result = DayResult(day)
    cutoff = None if setup.privacy_mode else (
        setup.now - timedelta(days=titles.KEEP_DAYS)).timestamp()
    cleaner = titles._Cleaner(setup.projects, cutoff)
    out = _Prepared(result, len(data), len(data), setup.app_policy, cleaner.inside)
    fallback = titles._day_end(day)
    nth: Counter[str] = Counter()
    parts = data.split(b"\n")
    for number, part in enumerate(parts, 1):
        raw = part.strip(store.BLANK)
        if not raw:
            continue
        result.lines += 1
        old = store.parse_line(raw)
        if old is None:
            result.differences["damaged"] += 1
            result.damaged_lines.append(number)
            if number == len(parts):    # perhaps still being written: read it again later
                out.read = len(data) - len(part)
            continue
        result.types[str(old.get("type") or "unknown")] += 1
        try:
            ev = gate.rescrub(old, setup.app_policy)
            bare = cleaner.cleaned(ev, fallback) if ev is not None else None
        except Exception:               # one odd line must cost only itself
            result.differences["damaged"] += 1
            result.damaged_lines.append(number)
            continue
        if ev is None:
            result.differences["clipboard"] += 1
            continue
        whole, scrubbed = ev, ev is not old
        result.differences["scrubbed"] += scrubbed
        if bare is not None:
            result.differences["titles"] += 1
            ev = _noted(bare)
        mark, was = store.fingerprint(old), ""
        if not old.get("event_id") and not store.is_countable_save(ev):
            was = store._dump(old)
            first = store.line_id(day, old, 0)
            eid = store.line_id(day, old, nth[first]) if nth[first] else first
            ev, whole = {**ev, "event_id": eid}, {**whole, "event_id": eid}
            nth[first] += 1
            result.differences["named"] += 1
        out.lines.append(OldEvent(mark, ev, was))
        out.wholes.append(_Line(number, whole, scrubbed))
    _find_clashes(out)
    return out


def _find_clashes(ready: _Prepared) -> None:
    """Which line of each id the database is to hold, by the store's own rule, and which
    lines are not that event again but another one."""
    saves: dict[bytes, int] = {}
    for i, (mark, ev, _) in enumerate(ready.lines):
        if store.summary_of(ev) is not None:
            continue                    # counted by its times, not by its id
        if store.is_countable_save(ev):
            kept = lost = saves.setdefault(mark, i)
            if kept != i:
                lost = i                # the first one is counted
        else:
            eid = store._text(ev["event_id"])
            kept = lost = ready.best.setdefault(eid, i)
            if kept != i:
                lost = i
                if _prefer(ev, ready.lines[kept].event):
                    kept, lost = i, kept
                    ready.best[eid] = i
        if kept != lost and not _copy_of(ready.wholes[lost].event, ready.wholes[kept].event,
                                         ready.inside):
            ready.clashes.add(i)


def _noted(ev: dict[str, Any]) -> dict[str, Any]:
    privacy = ev.get("privacy") if isinstance(ev.get("privacy"), dict) else {}
    return {**ev, "privacy": {**privacy, "redactions": sorted(
        gate.noted(privacy) | {TITLE_NOT_KEPT})}}


# --------------------------------------------------------------------------- #
# Checking
# --------------------------------------------------------------------------- #
def _same(ev: dict[str, Any]) -> str:
    return store._dump(store._load(store._dump(ev)))


def _trimmed_like(ev: dict[str, Any], like: dict[str, Any], inside: Inside) -> dict[str, Any]:
    """``ev`` without the titles ``like`` lacks, taken out the way the import and the
    clean-up do it. A title that ``inside`` calls a project's stays."""
    payload, other = ev.get("payload"), like.get("payload")
    if not isinstance(payload, dict) or not isinstance(other, dict):
        return ev
    behind = other.get("satellites")
    shown = [{"anchor": w.get("title"), "process": w.get("process")}
             for w in (behind if isinstance(behind, list) else [])
             if isinstance(w, dict) and "title" in w]
    own = all(payload.get(k) == other.get(k)
              for k in (payload.keys() | other.keys()) - {"satellites"})
    return {**ev, "payload": trim(ev["type"], payload,
                                  lambda kind, w: w in shown or inside(kind, w), own=own)}


def _same_but_titles(old: dict[str, Any], got: dict[str, Any], inside: Inside) -> bool:
    """Whether two events are equal, or one is the other with titles left out. ``got`` may
    not lack a title that belongs to a project."""
    if _same(old) == _same(got):
        return True
    if old.get("type") != got.get("type") or old.get("type") not in WINDOW_TYPES:
        return False
    old, got = _noted(old), _noted(got)     # the clean-up leaves no note, the import does
    return (_same(_trimmed_like(old, got, inside)) == _same(got)
            or _same(_trimmed_like(got, old, nothing_inside)) == _same(old))


def _stamped(ev: dict[str, Any], like: dict[str, Any]) -> dict[str, Any]:
    """``ev`` with the time and version of ``like``'s check for secrets."""
    mine, other = (x.get("privacy") if isinstance(x.get("privacy"), dict) else {}
                   for x in (ev, like))
    return {**ev, "privacy": {**mine, **{k: other.get(k)
                                         for k in ("gate_version", "passed_at")}}}


def _copy_of(ev: dict[str, Any], kept: dict[str, Any], inside: Inside) -> bool:
    """Whether ``ev`` is the event ``kept`` delivered another time: all it says is in
    ``kept``, except what the receiver wrote on it. A command is reported while it runs and
    again when it ends, so there the longer one says it all."""
    ev, kept = ({k: v for k, v in x.items()
                 if k not in ("recv_ts", "clock_offset_sec", "trust", "privacy")}
                for x in (ev, kept))
    if ev.get("type") == SHELL_COMMAND and _duration(kept) >= _duration(ev):
        ev, kept = ({**x, "payload": {k: v for k, v in (x.get("payload") or {}).items()
                                      if k not in ("duration_sec", "ended", "repeats")}}
                    for x in (ev, kept))
    return _same_but_titles(ev, kept, inside)


def _is_held(ready: _Prepared, i: int, got: dict[str, Any]) -> bool:
    """Whether the stored event ``got`` is line ``i`` as an import stores it, now or
    earlier: today's rules for secrets and private programs are applied to both, and left
    out titles may be missing. Or the same event in the version the store prefers."""
    ev, line = ready.lines[i].event, ready.wholes[i]
    if got == ev or _same(got) == _same(ev):
        return True
    now = gate.rescrub(got, ready.policy)
    if now is None:
        return False
    whole = line.event
    # (A receipt stamp the line never had is no better version, only a different record.)
    if (whole.get("recv_ts") or whole.get("type") == SHELL_COMMAND) and \
            _prefer(got, whole) and _copy_of(whole, now, ready.inside):
        return True
    if line.scrubbed or now is not got:
        whole, now = _stamped(whole, got), _stamped(now, got)
    return _same_but_titles(whole, now, ready.inside)


def _compare_elsewhere(db: Database, ready: _Prepared, what: list[str]) -> None:
    """A line whose id is stored under another day must be that event, or it clashes."""
    at = [i for i, fate in enumerate(what) if fate == "elsewhere"]
    if not at:
        return
    days = set(db.known([ready.lines[i].event for i in at]).stored.values())
    held = {eid: ev for day in days for _, eid, ev in db.day_rows(day).events if eid}
    for i in at:
        got = held.get(store._text(ready.lines[i].event["event_id"]))
        if got is None:
            raise CheckFailed(store.DAMAGED_DAY)
        if not (_is_held(ready, i, got)
                or _copy_of(ready.wholes[i].event, got, ready.inside)):
            ready.clashes.add(i)


class _Counted:
    """Which record of the database accounts for a save whose id was counted before.

    Only counts, times and actions are kept of a save, and the last one of a file whole. So a
    different save of the same file, with the same action and within a stretch of others,
    cannot be told from the one that was counted."""

    def __init__(self, db: Database, ready: _Prepared, days: dict[bytes, str],
                 before: store.DayRows) -> None:
        """``days`` as from ``save_days``; ``before`` is the day without this file."""
        self.db, self.ready, self.days = db, ready, days
        self.rows = {ready.result.day: before}
        self.left: dict[tuple[str, str], list[list[Any]]] = {}  # what no line has claimed yet
        self.lasts: dict[str, set[str]] = {}

    def look(self, i: int) -> str:
        """``held``; ``other`` when the id belongs to a different save the database has;
        ``gone`` when no record accounts for it; ``damaged`` when that cannot be told."""
        mark, ev, _ = self.ready.lines[i]
        day = self.days.get(mark, self.ready.result.day)
        if day not in self.rows:
            self.rows[day] = self.db.day_rows(day)
        rows, folder = self.rows[day], store.folder_of(ev)
        if folder is not None:
            row = rows.folders.get(folder)
            spans = [] if row is None else [[row.first, row.last, {"": row.saves}]]
            span = [ev["ts_wall"], ev["ts_wall"], {"": 1}]
        else:
            row = rows.files.get(store._text(ev["payload"]["path"]))
            if row is not None and (row.last is None or row.spans is None
                                    or sum(map(store._saves_in, row.spans)) != row.saves):
                return "damaged"
            spans, span = row.spans if row else [], store.save_span(ev)
            if row and ev.get("event_id") and row.last.get("event_id") == ev["event_id"] and \
                    not (_at(row.last.get("ts_wall")) == _at(ev["ts_wall"])
                         and _is_held(self.ready, i, row.last)):
                return "other"
        key = (day, folder if folder is not None else "\0" + ev["payload"]["path"])
        free = self.left.setdefault(key, [[s, e, dict(a)] for s, e, a in spans])
        action = next(iter(span[2]))
        for stretch in free:
            if store._covers(stretch, span) and stretch[2].get(action, 0) > 0:
                stretch[2][action] -= 1
                return "held"
        if day not in self.lasts:
            self.lasts[day] = {str(r.last.get("event_id") or "")
                               for r in rows.files.values() if r.last}
        return "other" if str(ev.get("event_id") or "\0") in self.lasts[day] else "gone"


def _compare_saves(db: Database, ready: _Prepared, what: list[str],
                   before: store.DayRows) -> None:
    """A save whose id was already counted must be one the database counts, or it clashes.
    One that no record accounts for was forgotten or lost, and its fate is ``gone``."""
    at = [i for i, fate in enumerate(what)
          if fate == "known" and store.is_countable_save(ready.lines[i].event)
          and store.summary_of(ready.lines[i].event) is None]
    if not at:
        return
    counted = _Counted(db, ready, db.save_days(ready.lines[i].mark for i in at), before)
    for i in at:
        found = counted.look(i)
        if found == "damaged":
            if counted.days.get(ready.lines[i].mark, ready.result.day) != ready.result.day:
                raise CheckFailed(store.DAMAGED_DAY)
            continue                    # its times are lost; ``_file_is_held`` keeps the file
        if found == "gone":
            what[i] = "gone"
        elif found != "held":
            ready.clashes.add(i)


def _forgotten_saves(db: Database, ready: _Prepared, gone: list[int]) -> set[int]:
    """Which of these ``gone`` saves were forgotten for certain: ``forget`` keeps a mark of
    each stretch of saves, and of each build folder, it removes."""
    day = ready.result.day
    marks: dict[bytes, list[int]] = {}
    files: dict[str, list[int]] = {}
    for i in gone:
        ev = ready.lines[i].event
        if (folder := store.folder_of(ev)) is None:
            files.setdefault(store._text(ev["payload"]["path"]), []).append(i)
        else:
            one = store.folder_event(day, folder, store.FolderRow(1, "", ""))
            marks.setdefault(store.fingerprint(one), []).append(i)
    for path, at in files.items():
        row = store._merge_file(None, [ready.lines[i].event for i in at])
        for span, one in zip(row.spans, store.file_events(day, path, row)):
            marks[store.fingerprint(one)] = [
                i for i in at if store._covers(span, store.save_span(ready.lines[i].event))]
    found = _present(db, "forgotten", list(marks))
    return {i for mark, at in marks.items() if mark in found for i in at}


def _settle_saves(db: Database, ready: _Prepared, what: list[str], rows: store.DayRows,
                  days: dict[bytes, str], deleted: set[str]) -> None:
    """The fate of every counted save, for an export. One that no record accounts for was
    forgotten or lost, and nothing can tell which: it is ``gone`` and stays out, as in an
    import. One with an id that a different save has clashes, and is written too. One that
    only a deleted or damaged day accounts for is ``new``: rather twice than lost."""
    counted = _Counted(db, ready, days, rows)
    twins: dict[bytes, list[int]] = {}      # different saves of this file with one id
    for i in ready.clashes:
        if what[i] == "again" and store.is_countable_save(ready.lines[i].event):
            twins.setdefault(ready.lines[i].mark, []).append(i)
    for i, fate in enumerate(list(what)):       # as it was: a twin is settled with its first
        mark, ev, _ = ready.lines[i]
        if fate != "known" or not store.is_countable_save(ev) or store.summary_of(ev):
            continue
        found, day = counted.look(i), days[mark]
        if found in ("other", "gone"):
            # Perhaps it is not the first line with the id that was counted, but another.
            for twin in twins.get(mark, ()):
                if counted.look(twin) == "held":
                    found, what[twin] = "other", "new" if day in deleted else "known"
                    ready.clashes.discard(twin)
                    break
        if found == "gone":
            what[i] = "gone"
            for twin in twins.get(mark, ()):
                what[twin] = "gone"
        elif day in deleted or (found == "damaged" and day != ready.result.day):
            what[i] = "new"
        elif found == "other":
            ready.clashes.add(i)


def verify(ready: _Prepared, done: ImportedDay) -> None:
    """Compare what the file held with what the database gives back: every event whole
    (``_is_held``), and every record of a file or folder with what its saves add up to.
    Raises :class:`CheckFailed` in words that hold no captured text."""
    lines = ready.lines
    what, before, after, _ = done
    if len(what) != len(lines):
        raise CheckFailed("not every line was dealt with")
    held = {eid: ev for _, eid, ev in after.events if eid}
    had = {eid: ev for _, eid, ev in before.events if eid}
    loose = Counter(store._dump(ev) for _, eid, ev in before.events if not eid and ev)
    files: dict[str, list[dict[str, Any]]] = {}
    folders: dict[str, list[str]] = {}
    summaries: list[store.Summary] = []
    added = 0
    for (_, ev, was), fate in zip(lines, what):
        if (summary := store.summary_of(ev)) is not None:
            if fate != "forgotten":
                summaries.append(summary)
            continue
        if store.is_countable_save(ev):
            if fate == "new":
                folder = store.folder_of(ev)
                if folder is None:
                    files.setdefault(store._text(ev["payload"]["path"]), []).append(ev)
                else:
                    folders.setdefault(folder, []).append(ev["ts_wall"])
            continue
        if fate in ("forgotten", "elsewhere"):
            continue
        added += fate == "new"
    for eid, i in ready.best.items():
        if what[i] in ("forgotten", "elsewhere"):
            continue
        got = held.get(eid)
        if got is None:
            raise CheckFailed("an event is missing from the database")
        if not (_is_held(ready, i, got) if had.get(eid)
                else _same(got) == _same(lines[i].event)):
            raise CheckFailed("an event came back different from how it was stored")
    if len(after.events) != len(before.events) + added:
        raise CheckFailed(f"{len(before.events)} events and {added} new ones became "
                          f"{len(after.events)}")
    left = Counter(store._dump(ev) for _, eid, ev in after.events if not eid and ev)
    if left - loose or any(eid not in held for eid in had):
        raise CheckFailed("an event that was in the database before is gone or was doubled")
    if after.damaged:                   # nothing can be compared with it
        raise CheckFailed(store.DAMAGED_DAY)
    wanted_files, wanted_folders = _expected(before, files, folders, summaries)
    for name, wanted, rows in (("file", wanted_files, after.files),
                               ("folder", wanted_folders, after.folders)):
        if set(rows) != set(wanted):
            raise CheckFailed(f"a {name} is missing from the database")
        for key, row in rows.items():
            count = wanted[key].saves
            if row.saves != count:
                raise CheckFailed(f"a {name} has {row.saves} saves instead of {count}")
            if _same(row._asdict()) != _same(wanted[key]._asdict()):
                raise CheckFailed(f"the record of a {name} came back different from how it "
                                  "was stored")
    for one in summaries:
        row = (after.folders if one.folder else after.files)[one.name]
        spans = [[row.first, row.last, {"": row.saves}]] if one.folder else row.spans
        if not any(store._covers(span, one.span) for span in spans):
            raise CheckFailed("saves are missing from the times kept for their file")
    for path, saves in files.items():
        row = after.files[path]
        spans = row.spans or []
        if sum(sum(a.values()) for _, _, a in spans) != row.saves:
            raise CheckFailed("the times of a file do not add up to its saves")
        ranges = [(_at(s), _at(e)) for s, e, _ in spans]
        if not all(any(s <= _at(ev["ts_wall"]) <= e for s, e in ranges) for ev in saves):
            raise CheckFailed("a save is outside the times kept for its file")
    for folder, times in folders.items():
        row = after.folders[folder]
        if not all(_at(row.first) <= _at(t) <= _at(row.last) for t in times):
            raise CheckFailed("a save is outside the times kept for its folder")


def _expected(before: store.DayRows, files: dict[str, list[dict[str, Any]]],
              folders: dict[str, list[str]], summaries: list[store.Summary]
              ) -> tuple[dict[str, store.FileRow], dict[str, store.FolderRow]]:
    """The records of a day once these saves are in them. Raises ``StoreError`` for an
    exported line that does not fit."""
    all_files, all_folders = dict(before.files), dict(before.folders)
    for path, saves in files.items():
        all_files[path] = store._merge_file(all_files.get(path), saves)
    for folder, times in folders.items():
        all_folders[folder] = store._merge_folder(all_folders.get(folder), times)
    store.add_summaries(all_files, all_folders, summaries)
    return all_files, all_folders


def _at(ts: Any) -> float:
    return store._instant(ts) or 0.0


def _spans_hold(spans: list[list[Any]], wanted: list[list[Any]]) -> bool:
    """Whether ``wanted``, stretches that count different saves, can all be part of
    ``spans``, action by action."""
    left = [Counter(actions) for _, _, actions in spans]
    for start, end, actions in wanted:
        i = next((i for i, (s, e, _) in enumerate(spans)
                  if _at(s) <= _at(start) and _at(end) <= _at(e)), None)
        if i is None or any(left[i][name] < n for name, n in actions.items()):
            return False
        left[i].subtract(actions)
    return True


def _file_is_held(ready: _Prepared, row: store.FileRow | None, saves: list[int]) -> bool:
    """Whether a file's record counts all these lines, at their times and by what was done,
    and ends with the last of them or a later save. The last save is all a record keeps
    whole."""
    events = [ready.lines[i].event for i in saves]
    if row is None or row.saves < len(saves) or \
            sum(map(store._saves_in, row.spans)) != row.saves or \
            not _spans_hold(row.spans, store._merge_file(None, events).spans):
        return False
    last = store.latest(events + [row.last])
    if (_at(last.get("ts_wall")), str(last.get("event_id") or "")) != \
            (_at(row.last.get("ts_wall")), str(row.last.get("event_id") or "")):
        return False
    same = [i for i in saves if ready.lines[i].event.get("event_id") == row.last.get("event_id")
            and _at(ready.lines[i].event["ts_wall"]) == _at(row.last.get("ts_wall"))]
    return not same or any(_is_held(ready, i, row.last) for i in same)


# --------------------------------------------------------------------------- #
# The record
# --------------------------------------------------------------------------- #
def read_record(folder: Path | str) -> dict[str, Any]:
    """``{}`` before the first import. Raises ``UnreadableFile`` for a damaged record: what
    is written next is built on it, so the other folder's copy does not stand in here."""
    return safejson.read_object(Path(folder) / IMPORT_RECORD) or {}


def _record(setup: Setup, folder: Path | None = None) -> dict[str, Any]:
    folder = folder or setup.data
    other = setup.journal if folder == setup.data else setup.data
    try:
        return read_record(folder)
    except safejson.UnreadableFile as exc:
        raise Refused(f"{folder / IMPORT_RECORD} is damaged. It says which days are in the "
                      f"database. Copy {other / IMPORT_RECORD} over it and try again.") from exc


def _days(record: dict[str, Any]) -> dict[str, Any]:
    days = record.get("days")
    return days if isinstance(days, dict) else {}


def _save_record(setup: Setup, record: dict[str, Any]) -> None:
    safejson.write_atomic(setup.data / IMPORT_RECORD, record)
    safejson.write_atomic(setup.journal / IMPORT_RECORD, record)


def _entry(ready: _Prepared, db_size: int) -> dict[str, Any]:
    r = ready.result
    return {"read": ready.read, "size": ready.size, "db_size": db_size, "lines": r.lines,
            "types": dict(sorted(r.types.items())),
            "differences": {k: n for k, n in sorted(r.differences.items()) if n},
            "damaged_lines": r.damaged_lines}


def _finished(setup: Setup, path: Path) -> set[str]:
    """The projects whose journal entry for this day is up to date. Asked before the day is
    stored, because the import changes how its events look, and an entry that is still owed
    must not be taken for one that only looks different.

    An entry is up to date when the day still has the fingerprint it was written from. When
    a model had to place some of its events, that cannot be worked out here; then the day's
    size at that time decides."""
    from throughlog import cli, synthesize
    day = path.stem
    state = safejson.read_object(setup.journal / _SYNTH_STATE) or {}
    owned = {pid: project["entered_days"][day] for pid, project in state.items()
             if isinstance(project, dict) and isinstance(project.get("entered_days"), dict)
             and project["entered_days"].get(day)}
    done: set[str] = set()
    for bodies in (True, False) if owned else ():
        events, _ = cli.read_days([path])
        cli.attribute(events, setup.projects, client=None, use_commit_bodies=bodies)
        for pid, group in synthesize.group_by_project(events).items():
            if owned.get(pid) == synthesize._day_fingerprints(group).get(day):
                done.add(pid)
        if done >= owned.keys():
            return done
    if owned and any(ev.attribution.method == "needs_review" for ev in events):
        record = daystatus.load(setup.journal).get(day) or {}
        with store.Captured(setup.events) as captured:
            same = record.get("size") == captured.size(path)
        done |= {pid for pid in owned if same and daystatus.project_status(record, pid).get(
            "status") in (daystatus.WRITTEN, daystatus.FACTS_ONLY)}
    return done


def _settle_entries(journal: Path, day: str, finished: dict[str, str] | set[str]) -> dict[str, str]:
    """Record a finished journal day as done whatever its events look like, because their
    form is about to change and nothing else did. Just before the day is stored, so that no
    stop in between lets the next night write it again. Returns the fingerprints that were
    there; given those, it puts them back."""
    path = journal / _SYNTH_STATE
    state = safejson.read_object(path)
    was: dict[str, str] = {}
    for pid, project in (state or {}).items():
        entered = project.get("entered_days") if isinstance(project, dict) else None
        if pid in finished and isinstance(entered, dict) and day in entered:
            new = finished[pid] if isinstance(finished, dict) else ""
            if entered[day] != new:
                was[pid], entered[day] = entered[day], new
    if was:
        safejson.write_atomic(path, state)
    return was


def _settle_size(setup: Setup, day: str, entry: dict[str, Any]) -> None:
    """The journal remembers how big a day was when it was written, to see that it changed.
    Give a day that did not change since the size it has now. One that did keeps its old
    size, so it is still looked at.

    Done after the day is on record, and again by the next import if that was cut off or a
    journal run was writing the same file. A failure costs one more look at the day: its
    entry is known by its content."""
    def settle(records: dict[str, Any]) -> None:
        record = records.get(day)
        if isinstance(record, dict) and record.get("size") == entry["was"]:
            record["size"] = size

    size = entry["db_size"] + store.not_imported(entry["size"], entry)
    if "was" not in entry or entry["was"] == size:
        return
    if (setup.journal / daystatus.STATUS_FILE).exists() \
            and not synthrun.is_running(synthrun.read_status(setup.data)):
        daystatus.change(setup.journal, settle)


# --------------------------------------------------------------------------- #
# Preview and import
# --------------------------------------------------------------------------- #
def _ask_deleted(setup: Setup) -> set[str]:
    try:
        return set(purged.days(setup.journal))
    except purged.Unknown as exc:
        raise Refused(f"{exc}. Without it, days you deleted could come back, so nothing "
                      "was done.") from exc


def _check_setup(setup: Setup) -> None:
    if not setup.data.is_dir():
        raise Refused(f"There is no data folder at {setup.data}.")
    if not setup.projects:
        raise Refused("The project list is empty. Without it, every old window title would "
                      "count as private and be left out. Add your projects first.")


def _fate_counts(ready: _Prepared, what: Iterable[str]) -> None:
    result = ready.result
    files, folders = set(), set()
    for i, ((_, ev, _), fate) in enumerate(zip(ready.lines, what)):
        if i in ready.clashes and fate in ("again", "elsewhere", "known"):
            result.differences["clashes"] += 1
            result.clash_lines.append(ready.wholes[i].number)
            continue
        if fate == "new":
            result.new += 1
        elif fate == "known":
            result.known += 1
        else:
            result.differences["repeats" if fate == "again" else fate] += 1
        if store.is_countable_save(ev) and fate in ("new", "known"):
            result.differences["saves"] += 1
            folder = store.folder_of(ev)
            if folder is None:
                files.add(ev["payload"]["path"])
            else:
                folders.add(folder)
    result.files, result.folders = len(files), len(folders)


def _foresee(db: Database | None, ready: _Prepared) -> list[str]:
    """What ``import_day`` would say, without writing."""
    day, lines = ready.result.day, ready.lines
    rows = db.day_rows(day) if db else store.DayRows([], {}, {})
    stored = db.known([ev for _, ev, _ in lines]).stored if db else {}
    marks = _present(db, "save_ids", [m for m, ev, _ in lines if store.is_countable_save(ev)])
    gone = _present(db, "forgotten", [x for m, ev, _ in lines
                                      for x in (m, store.fingerprint(ev))])
    loose = Counter(store._dump(ev) for _, eid, ev in rows.events if not eid and ev)
    seen: set[bytes] = set()
    what = []
    summaries: dict[int, store.Summary] = {}
    files: dict[str, list[dict[str, Any]]] = {}
    folders: dict[str, list[str]] = {}
    for mark, ev, was in lines:
        save = store.is_countable_save(ev)
        own = mark if save else store.fingerprint(ev)
        if mark in gone or store.fingerprint(ev) in gone:
            what.append("forgotten")
            continue
        if (summary := store.summary_of(ev)) is not None:
            summaries[len(what)] = summary
            what.append("")
            continue
        again = own in seen
        seen.add(own)
        at = stored.get(store._text(ev.get("event_id") or "")) if not save else None
        if at is not None and at != day:
            what.append("elsewhere")
        elif again:
            what.append("again")
        elif at is not None or (save and mark in marks):
            what.append("known")
        elif was and loose[was] > 0:
            loose[was] -= 1
            what.append("known")
        else:
            what.append("new")
            if save and (folder := store.folder_of(ev)) is not None:
                folders.setdefault(folder, []).append(ev["ts_wall"])
            elif save:
                files.setdefault(store._text(ev["payload"]["path"]), []).append(ev)
    if rows.broken:
        raise CheckFailed(store.DAMAGED_DAY)
    if summaries:
        all_files, all_folders = _expected(rows, files, folders, [])
        fates = store.add_summaries(all_files, all_folders, list(summaries.values()))
        for at, fate in zip(summaries, fates):
            what[at] = fate
    if db is not None:
        _compare_elsewhere(db, ready, what)
        _compare_saves(db, ready, what, rows)
    _fate_counts(ready, what)
    return what


def _present(db: Database | None, table: str, marks: list[bytes]) -> set[bytes]:
    return db.marks_in(table, marks) if db is not None and marks else set()


def _reader(setup: Setup) -> Database | None:
    if not setup.database.exists():
        return None
    try:
        db = store.open_reader(setup.database)
        db.days()
        return db
    except store.StoreError as exc:
        raise Refused(f"The database cannot be read: {exc}") from exc


def _unchanged(path: Path, entry: Any, db: Database | None, day: str) -> bool:
    return (isinstance(entry, dict) and db is not None and
            entry.get("size") == path.stat().st_size and db.is_imported(day))


def _done(path: Path, entry: Any, db: Database | None, day: str) -> bool:
    """Imported, unchanged, and still readable. A damaged record is worth another try."""
    return _unchanged(path, entry, db, day) and not db.day_rows(day).damaged


def preview(setup: Setup) -> Result:
    """What ``run`` would do. Writes nothing."""
    _check_setup(setup)
    deleted = _ask_deleted(setup)
    entries = _days(_record(setup))
    paths, others = day_files(setup.events)
    out = Result(other_files=others)
    db = _reader(setup)
    try:
        for path in paths:
            day = path.stem
            if day in deleted:
                out.days.append(DayResult(day, skipped="deleted"))
                continue
            ready = None
            try:
                if _done(path, entries.get(day), db, day):
                    out.days.append(DayResult(day, skipped="done"))
                    continue
                ready = _prepare(path, setup)
                _foresee(db, ready)
            except Exception as exc:    # one day must not stop the others
                out.days.append(_failed(day, ready, exc))
                continue
            out.days.append(ready.result)
    finally:
        if db is not None:
            db.close()
    return out


def _words(exc: Exception) -> str:
    if isinstance(exc, OSError):        # its text may hold a path
        return f"a file could not be used: {exc.strerror or type(exc).__name__}"
    if isinstance(exc, (CheckFailed, Refused, store.StoreError, safejson.UnreadableFile)):
        return str(exc)
    return f"it could not be handled ({type(exc).__name__})"    # nor captured text


def _failed(day: str, ready: _Prepared | None, exc: Exception) -> DayResult:
    result = ready.result if ready else DayResult(day)
    result.problem = _words(exc)
    return result


def run(setup: Setup, *, say: Callable[[str], None] = lambda text: None) -> Result:
    """Import every day file. Raises :class:`Refused` before anything is written; after
    that, a day with a problem is in the result and the others go on."""
    _check_setup(setup)
    _ask_deleted(setup)
    if synthrun.is_running(synthrun.read_status(setup.data)):
        raise Refused("The journal is being written right now. Run the import again when "
                      "that has finished.")
    lock = CaptureLock(setup.data, LOCK_NAME)
    try:
        lock.acquire()
    except AlreadyRecording as exc:
        raise Refused("Another import is already running.") from exc
    try:
        return _run(setup, say)
    finally:
        lock.release()


def _run(setup: Setup, say: Callable[[str], None]) -> Result:
    record = _record(setup)
    if not record:                      # the copy in the journal outlives a lost data/
        record = {"version": 1, "switched": _record(setup, setup.journal).get("switched")
                  or setup.now.isoformat(timespec="seconds")}
    record["days"] = _days(record)
    paths, others = day_files(setup.events)
    # A failed day whose file has gone since stays on record: ``export`` has to name it.
    failed = record.get("unverified") or {}
    record["unverified"] = {d: failed[d] for d in failed.keys() - {p.stem for p in paths}}
    _save_record(setup, record)
    out = Result(other_files=others)
    today = datetime.now().strftime("%Y%m%d")
    with Database(setup.database) as db:
        try:
            db.days()
        except store.StoreError as exc:
            raise Refused(f"The database cannot be used: {exc}") from exc
        for path in paths:
            result = _one_day(setup, db, path, record, today)
            out.days.append(result)
            if result.problem:
                record["unverified"][result.day] = result.problem
                try:
                    _save_record(setup, record)
                except OSError as exc:
                    note = f"The import record could not be saved: {_words(exc)}"
                    if note not in out.problems:
                        out.problems.append(note)
                say(f"{result.day}: not imported, still read from its file. {result.problem}")
            elif not result.skipped:
                say(f"{result.day}: {result.new} added, {result.known} already there")
    return out


def _one_day(setup: Setup, db: Database, path: Path, record: dict[str, Any],
             today: str) -> DayResult:
    day = path.stem
    entries = record["days"]
    ready: _Prepared | None = None
    settled: dict[str, str] = {}
    stored = False
    try:
        if day in _ask_deleted(setup):
            return DayResult(day, skipped="deleted")
        before = entries.get(day)
        if _done(path, before, db, day):
            _settle_size(setup, day, before)
            return DayResult(day, skipped="done")
        ready = _prepare(path, setup)
        with store.Captured(setup.events) as captured:
            unread = store.not_imported(ready.size, captured.imported(day))
        # The journal reads stretches of saves either way, so only these change a day.
        changed = any(ready.result.differences[k]
                      for k in ("titles", "scrubbed", "named", "clipboard"))
        finished = _finished(setup, path) if day < today and changed else set()
        kept: list[ImportedDay] = []

        def check(done: ImportedDay) -> None:
            verify(ready, done)
            _compare_elsewhere(db, ready, done.what)
            _compare_saves(db, ready, done.what, done.before)
            # Deleting a day may have begun while its file was read.
            if day in _ask_deleted(setup):
                raise CheckFailed("the day was deleted in the meantime")
            kept.append(done)
            settled.update(_settle_entries(setup.journal, day, finished))

        db_size = db.import_day(day, ready.lines, check)
        stored = True
        _fate_counts(ready, kept[0].what)
        entry = {**_entry(ready, db_size), "was": kept[0].size_before + unread}
        if isinstance(before, dict) and (before.get("file_deleted")
                                         or before.get("size", 0) > ready.size):
            entry["file_deleted"] = True        # the database has more than this file
        entries[day] = entry
        try:
            _save_record(setup, record)
        except BaseException:
            # The day is stored, but not on record: a later save must not claim it is.
            entries.pop(day)
            if before is not None:
                entries[day] = before
            raise
        _settle_size(setup, day, entry)
        return ready.result
    except Exception as exc:            # one day must not stop the others
        if settled and not stored:
            try:
                _settle_entries(setup.journal, day, settled)
            except (OSError, ValueError):
                pass                    # the entry was up to date, so nothing is lost
        return _failed(day, ready, exc)


# --------------------------------------------------------------------------- #
# Going back
# --------------------------------------------------------------------------- #
@dataclass
class Exported:
    written: list[Path] = field(default_factory=list)
    left_out: list[str] = field(default_factory=list)   # deleted days with something left
    problems: list[str] = field(default_factory=list)   # days to look at, in words
    # Days with no old file and no import: usual now, but a deleted file looks the same.
    no_old_file: list[str] = field(default_factory=list)


def _written_together(db: Database, setup: Setup, day: str, path: Path | None,
                      deleted: set[str]) -> tuple[list[dict[str, Any]] | None, list[str], int]:
    """``(events, what is wrong with them, files with saves left out)`` of one day: all the
    database holds, and every readable line of the old file that it does not. ``None``
    instead of the events when the old file alone gives back all the database has, so that
    it can stay as it is.

    A save the database counted but no longer has is left out: it may have been forgotten
    (``_settle_saves``). In any other doubt something is given twice and named."""
    rows, why = db.day_rows(day), []
    ready = _Prepared(DayResult(day), 0, 0, setup.app_policy, nothing_inside)
    enough = path is not None and (rows.empty or db.is_imported(day))
    try:
        if path is not None:
            ready = _prepare(path, setup)
    except Exception as exc:            # one day must not stop the others
        why.append(f"its old file could not be used, so what only that file has is missing "
                   f"({_words(exc)})")
        enough = rows.empty
    lines = ready.lines
    single = [store.is_countable_save(ev) for _, ev, _ in lines]
    gone = _present(db, "forgotten", [x for mark, ev, _ in lines
                                      for x in (mark, store.fingerprint(ev))])
    counted = db.save_days(one.mark for one, save in zip(lines, single) if save)
    stored = db.known([one.event for one, save in zip(lines, single) if not save]).stored
    what, seen, summaries = [], set(), []
    for (mark, ev, _), save in zip(lines, single):
        if mark in gone or store.fingerprint(ev) in gone:
            what.append("forgotten")
        elif not save:
            at = stored.get(store._text(ev["event_id"]), day)
            what.append("new" if at == day else "elsewhere")
        elif (summary := store.summary_of(ev)) is not None:
            summaries.append(summary)
            what.append("")
        else:
            what.append("again" if mark in seen else
                        "known" if mark in counted else "new")
            seen.add(mark)
    try:
        _compare_elsewhere(db, ready, what)
    except CheckFailed:
        pass                            # these lines are written here in any case
    _settle_saves(db, ready, what, rows, counted, deleted)
    clashes = {i for i in ready.clashes if what[i] not in ("forgotten", "gone")}
    gone_files = {store._text(lines[i].event["payload"]["path"])
                  for i, fate in enumerate(what) if fate == "gone"}

    events, all_given = _events_together(ready, what, rows, clashes)
    damaged = any(ev is None and eid not in events for _, eid, ev in rows.events)
    out = [ev for versions in events.values() for ev in versions]
    out += [ev for _, eid, ev in rows.events if not eid and ev is not None]

    files: dict[bool, dict[str, list[dict[str, Any]]]] = {True: {}, False: {}}
    folders: dict[bool, dict[str, list[str]]] = {True: {}, False: {}}
    for i, (mark, ev, _) in enumerate(lines):       # True: the database lacks it
        add = what[i] == "new" or (i in clashes and what[i] in ("known", "again"))
        if not single[i] or not (add or (what[i] == "known" and counted[mark] == day)):
            continue
        if (folder := store.folder_of(ev)) is not None:
            folders[add].setdefault(folder, []).append(ev["ts_wall"])
        else:
            files[add].setdefault(store._text(ev["payload"]["path"]), []).append(ev)
    try:
        own = _expected(store.DayRows([], {}, {}), files[False], folders[False], summaries)
        all_given &= (all(p in own[0] and own[0][p][:2] == row[:2]
                          for p, row in rows.files.items())
                      and all(own[1].get(f) == row for f, row in rows.folders.items()))
    except store.StoreError:
        all_given = False
    if enough and all_given and not (rows.damaged or clashes or "forgotten" in what or gone_files):
        return None, why, 0

    for name, row in rows.files.items():
        saves, held = files[False].get(name, []), sum(map(store._saves_in, row.spans or []))
        if name not in rows.broken and held == row.saves:
            continue
        damaged |= len(saves) < row.saves
        if len(saves) > row.saves:      # some were forgotten, and nothing tells which
            damaged, saves = True, []
            gone_files.add(name)
        rows.files[name] = (row._replace(saves=held) if held > len(saves) else
                            store._merge_file(None, saves) if saves else
                            store.FileRow(0, [], None))
    all_files, all_folders = _expected(rows, files[True], folders[True], [])
    twice = _add_all(all_files, all_folders, summaries)
    for name, row in all_files.items():
        out += store.file_events(day, name, row)
    out += [store.folder_event(day, name, row) for name, row in all_folders.items()]
    if damaged:
        why.append("some of its records in the database are damaged")
    if twice:
        why.append("the counts of file saves in its old file and in the database do not fit, "
                   "so some may be counted twice")
    if clashes:
        numbers = _numbers(sorted({ready.wholes[i].number for i in clashes}))
        why.append(f"line {numbers} of its old file has the id of a different event. Both are "
                   "kept, but a program that reads day files shows only one event per id")
    if ready.result.damaged_lines:
        why.append(f"line {_numbers(ready.result.damaged_lines)} of its old file cannot be "
                   "read and is only there")
    return sorted(out, key=lambda ev: _at(ev.get("ts_wall"))), why, len(gone_files)


def _events_together(ready: _Prepared, what: list[str], rows: store.DayRows, clashes: set[int]
                     ) -> tuple[dict[str, list[dict[str, Any]]], bool]:
    """Every event with an id that the day's rows or its file hold, in the fuller of two
    records, and whether the file says all that the rows do. Different events with one id
    are all kept, and their lines added to ``clashes``."""
    events = {eid: [ev] for _, eid, ev in rows.events if eid and ev is not None}
    left = set(events)                  # what no line has given back yet
    loose = Counter(store._dump(ev) for _, eid, ev in rows.events if not eid and ev is not None)
    for i, (_, ev, was) in enumerate(ready.lines):
        if what[i] not in ("new", "elsewhere") or store.is_countable_save(ev):
            continue
        eid, whole = store._text(ev["event_id"]), ready.wholes[i].event
        if was and eid not in events and loose[was] > 0:
            loose[was] -= 1             # captured without an id into both places
            continue
        versions = events.setdefault(eid, [])
        for n, got in enumerate(versions):
            now = gate.rescrub(got, ready.policy)
            says_all = _is_held(ready, i, got) or _copy_of(whole, got, ready.inside)
            says_no_more = now is not None and _copy_of(now, whole, ready.inside)
            if says_all or says_no_more:
                if says_no_more and n == 0:
                    left.discard(eid)
                if not says_all or (says_no_more and _prefer(ev, got)):
                    versions[n] = ev
                break
        else:
            if versions:
                clashes.add(i)
            versions.append(ev)
    return events, not left and not +loose


def _add_all(files: dict[str, store.FileRow], folders: dict[str, store.FolderRow],
             summaries: list[store.Summary]) -> bool:
    """``store.add_summaries``, but counts that do not fit are added up, and then it is
    True: rather a save twice than one lost."""
    twice = False
    by_name: dict[tuple[bool, str], list[store.Summary]] = {}
    for one in summaries:
        by_name.setdefault((one.folder, one.name), []).append(one)
    for (folder, name), given in by_name.items():
        try:
            store.add_summaries(files, folders, given)
        except store.StoreError:
            twice = True
            if folder:
                row = store._merge_folder(folders.get(name), [t for s in given for t in s.span[:2]])
                old = folders[name].saves if name in folders else 0
                folders[name] = row._replace(
                    saves=old + sum(store._saves_in(s.span) for s in given))
                continue
            count, spans, last = files.get(name) or (0, [], None)
            for one in given:
                spans = store.add_span(spans or [], one.span)
            files[name] = store.FileRow(
                count + sum(store._saves_in(s.span) for s in given), spans,
                store.latest([s.last for s in given] + ([last] if last else [])))
    return twice


def _best_record(setup: Setup) -> dict[str, Any]:
    """The import record, or its copy when it is missing or damaged; ``{}`` without either."""
    for folder in (setup.data, setup.journal):
        try:
            if record := read_record(folder):
                return record
        except (OSError, ValueError):
            pass
    return {}


def _only_in_old_file(entry: dict[str, Any] | None, path: Path | None) -> list[str]:
    """What an imported day lost with its old file, by the import record."""
    if entry is None:
        return [] if path else ["its old file is gone, and the import record does not say "
                                "whether that had more"]
    if path is not None and not entry.get("file_deleted") and \
            path.stat().st_size >= entry.get("size", 0):
        return []
    out = []
    if (entry.get("differences") or {}).get("clashes"):
        out.append("an event that shared its id with another one was only in its old file, "
                   "which is gone")
    if entry.get("damaged_lines"):
        out.append(f"line {_numbers(entry['damaged_lines'])}, which could not be read, was "
                   "only in its old file, which is gone")
    return out


def export(setup: Setup, folder: Path) -> Exported:
    """Write day files for a version that has no database. Each one is the complete day, from
    the database and the old file together, so it takes the place of the old file and nothing
    is left to combine by hand. A day is not written only when its old file alone gives back
    all the database has.

    Lines from an old file pass the rules of an import. File saves are one line per stretch:
    single saves are no longer known. Never writes over a file. A day the owner deleted is
    left out, and named when its old file is still there; one with something missing or
    unsettled is named too. Days that only the database ever had cannot be told from days
    whose old file was deleted before an import, so ``no_old_file`` lists them without
    calling them incomplete. Never changes ``data/events``, nor the database, except that
    events still waiting for it are stored first."""
    folder = Path(folder)
    if _inside(folder, setup.events):
        raise Refused("Choose a folder outside data/events: the old files stay as they are.")
    _check_setup(setup)
    if not setup.database.exists():
        raise Refused(f"There is no database in {setup.data}.")
    deleted = _ask_deleted(setup)
    if there := day_files(folder)[0]:
        raise Refused(f"{folder} already has {there[0].name}. Nothing was written; "
                      "choose an empty folder.")
    record = _best_record(setup)
    entries, unverified = _days(record), record.get("unverified") or {}
    files = {p.stem: p for p in day_files(setup.events)[0]}
    out = Exported()
    waiting = store.waiting_beside(setup.database)
    if waiting.size():
        with Database(setup.database) as db:
            db.drain()
        if waiting.size():
            out.problems.append("Some events could not be stored in the database yet. They are "
                                f"only in {waiting.path.name}, not in any file written here.")
    if store.damaged_beside(setup.database).size():
        out.problems.append(f"{store.damaged_beside(setup.database).path.name} holds damaged "
                            "records nobody can read. They are not in any file written here.")
    with _reader(setup) as db:
        db._rows("BEGIN")       # one moment for all of it, while the app may be recording
        held = set(db.days())
        if odd := {d for d in held if not _DAY_FILE.fullmatch(f"{d}.jsonl")}:
            held -= odd
            out.problems.append("The database has events without a usable date. They are not "
                                "in any file written here.")
        out.left_out = sorted(held & deleted)
        folder.mkdir(parents=True, exist_ok=True)
        for day in sorted((held | files.keys()) - deleted):
            path = files.get(day)
            try:
                events, why, gone = _written_together(db, setup, day, path, deleted)
            except Exception as exc:    # one day must not stop the others
                out.problems.append(f"{_label(day)} could not be written ({_words(exc)}). Keep "
                                    "the database and its old file.")
                continue
            if path is None and day in unverified:
                why.append("its old file is gone and was not imported, so what only that file "
                           "had is missing")
            elif db.is_imported(day):
                why += _only_in_old_file(entries.get(day), path)
            elif path is None:
                out.no_old_file.append(day)
            if why:
                out.problems.append(f"{_label(day)} is not complete: {'; '.join(why)}.")
            if gone:
                out.problems.append(
                    f"{_label(day)}: saves of {gone} file{'s' * (gone != 1)} were counted before "
                    "but are no longer in the database: forgotten or lost. They are left out. "
                    "The old file still holds them, so take that file out of data/events before "
                    "you start the older version.")
            if events is None:
                continue
            target = folder / f"{day}.jsonl"
            with open(target, "xb") as f:
                ownerfile.restrict(target)
                for ev in events:
                    f.write(json.dumps(ev, ensure_ascii=False, separators=(",", ":"))
                            .encode("utf-8", "replace") + b"\n")
            out.written.append(target)
        for day in sorted(files.keys() & deleted):
            out.problems.append(f"{_label(day)} was deleted, but its old file is still in "
                                "data/events and the older version would show it. Take that "
                                "file out before you start the older version.")
        for day in sorted((entries.keys() | unverified.keys()) - held - deleted - files.keys()):
            if day in unverified or (entries[day].get("lines") and not db.is_imported(day)):
                out.problems.append(f"{_label(day)} could not be written: its old file is gone "
                                    "and the database does not have it.")
    return out


def _label(day: str) -> str:
    return f"{day[:4]}-{day[4:6]}-{day[6:]}"


def _inside(path: Path, folder: Path) -> bool:
    path, folder = path.resolve(), folder.resolve()
    return path == folder or folder in path.parents


def _numbers(lines: list[int]) -> str:
    more = len(lines) - 20
    return ", ".join(map(str, lines[:20])) + (f" and {more} more" if more > 0 else "")


def sentences(result: Result, *, done: bool) -> list[str]:
    """The result in words, for a preview or for what was done. No captured text."""
    looked = [d for d in result.days if not d.skipped and not d.problem]
    new, known = sum(d.new for d in looked), sum(d.known for d in looked)
    out = [f"{'Imported' if done else 'To import'}: {len(looked)} days, {new} events"
           + (f" ({known} more are already in the database)" if known else "") + "."]
    for kind, n in sorted(sum((d.types for d in looked), Counter()).items()):
        out.append(f"  {kind}: {n} in the old files")
    if looked:
        out.append("Different from the old files:")
        for name, words in DIFFERENCES.items():
            n = result.total(name)
            if n:
                more = (f" ({sum(d.files for d in looked)} daily records of files and "
                        f"{sum(d.folders for d in looked)} of build folders)"
                        if name == "saves" else "")
                out.append(f"  {n} {words}{more}")
        if out[-1].endswith("files:"):
            out[-1] = "Nothing is different from the old files."
    for d in looked:
        if d.damaged_lines:
            out.append(f"  {d.day}: unreadable line {_numbers(d.damaged_lines)}")
        if d.clash_lines:
            out.append(f"  {d.day}: line {_numbers(d.clash_lines)} has the id of a different "
                       "event. The database keeps one event per id, so the other is only in "
                       "the old file, and that file has to stay.")
    for why, words in (("done", "were imported before"),
                       ("deleted", "were deleted by you and stay deleted")):
        n = sum(d.skipped == why for d in result.days)
        if n:
            out.append(f"{n} days {words}.")
    for d in result.failed:
        out.append(f"{d.day} was NOT imported and is still read from its file: {d.problem}")
    out += result.problems
    if result.other_files:
        out.append(f"{len(result.other_files)} other files in data/events were left alone.")
    return out


# --------------------------------------------------------------------------- #
# Days an older version deleted
# --------------------------------------------------------------------------- #
def unrecorded_deleted_days(setup: Setup) -> list[str]:
    """Days in the journal with no captured events left and no note that they were deleted.
    ``tl retention --purge`` used to delete without leaving one.

    Refused while the database is missing or is not the one the journal was written from:
    a lost day would look like a deleted one, and noting it would keep its copies out."""
    deleted = _ask_deleted(setup)
    held = {p.stem for p in day_files(setup.events)[0]}
    db = _reader(setup)
    if db is None:
        raise Refused(f"There is no database at {setup.database}, so days that were lost "
                      "cannot be told from days you deleted. Nothing was done. If you have "
                      "not imported your old files yet, run `tl import` first.")
    with db:
        held |= set(db.days())
    try:
        records = safejson.read_object(setup.journal / daystatus.STATUS_FILE) or {}
    except (OSError, ValueError) as exc:
        raise Refused(f"{daystatus.STATUS_FILE} in the journal could not be read, so days "
                      "that were lost cannot be told from days you deleted. Nothing was "
                      "done.") from exc
    if lost := sorted(daystatus.lost_days(records, records, setup.database) - deleted):
        more = f" and {len(lost) - 6} more" if len(lost) > 6 else ""
        raise Refused(
            "The journal was written from another database for "
            + ", ".join(f"{d[:4]}-{d[4:6]}-{d[6:]}" for d in lost[:6]) + more
            + ", so days that were lost cannot be told from days you deleted. Nothing was "
              "done.")
    return sorted(retention.archived_days(setup.journal) - held - deleted)


def record_deleted_days(setup: Setup, days: Iterable[str]) -> None:
    sections = retention.archived_sections(setup.journal)
    for day in days:
        purged.mark(setup.journal, day, unassigned={}, sizes=(0, 0),
                    projects=sorted(p for p, held in sections.items() if day in held))
        purged.finish(setup.journal, day)


# --------------------------------------------------------------------------- #
# The old files
# --------------------------------------------------------------------------- #
@dataclass
class OldFiles:
    days: list[Path] = field(default_factory=list)      # imported, checked, not today's
    kept: dict[str, str] = field(default_factory=dict)  # day file -> why it must stay
    backups: list[Path] = field(default_factory=list)   # other copies of events in data/
    damaged: dict[str, int] = field(default_factory=dict)   # day -> lines nobody could read

    def size(self, paths: Iterable[Path]) -> int:
        return sum(p.stat().st_size for p in paths if p.exists())


_BACKUP_NAME = re.compile(r"(^|[._-])(backup|bak|old|orig)([._-]|\d|$)", re.IGNORECASE)
_NOT_BACKUPS = {"demo", "events_replay"}


def _not_held(db: Database, path: Path, entry: dict[str, Any], setup: Setup) -> str:
    """Why an old file must stay: something in it that the database, as it is now, does not
    give back. "" when it could go. Asked again long after the import was checked, because
    a record can be damaged or lost since.

    Every event is compared whole (``_is_held``). File saves are compared with what is kept
    of them: count, times and action, and the last save whole; for build folders and lines
    of an export, count and times."""
    day = path.stem
    try:
        ready = _prepare(path, setup)
        what = _foresee(db, ready)
        rows = db.day_rows(day)
        if ready.result.lines != entry.get("lines") or \
                ready.result.damaged_lines != entry.get("damaged_lines"):
            return "its lines are not the ones that were imported"
        if rows.damaged:
            return store.DAMAGED_DAY
        if "new" in what:
            return "the database no longer holds everything in it"
        if clash := ready.result.clash_lines:
            return (f"line {_numbers(clash)}: two different events have one id, and the "
                    "database holds only one of them")
        held = {eid: ev for _, eid, ev in rows.events if eid}
        for eid, i in ready.best.items():
            if what[i] in ("forgotten", "elsewhere"):       # that one was compared before
                continue
            got = held.get(eid)
            if got is None or not _is_held(ready, i, got):
                return "an event in the database is not what the file says"
        gone = [i for i, fate in enumerate(what) if fate == "gone"]
        if set(gone) - _forgotten_saves(db, ready, gone):
            return ("the database no longer holds some file saves in it: forgotten or lost. If "
                    "you forgot them, delete this file yourself")
        files: dict[str, dict[bytes, int]] = {}
        folders: dict[str, dict[bytes, str]] = {}
        for i, ((mark, ev, _), fate) in enumerate(zip(ready.lines, what)):
            if fate in ("forgotten", "gone") or not store.is_countable_save(ev):
                continue
            if (one := store.summary_of(ev)) is not None:
                row = (rows.folders if one.folder else rows.files).get(one.name)
                spans = [] if row is None else \
                    [[row.first, row.last, {"": row.saves}]] if one.folder else row.spans
                if not _spans_hold(spans, [one.span]):
                    return "the database no longer holds all of its file saves"
            elif (folder := store.folder_of(ev)) is not None:
                folders.setdefault(folder, {}).setdefault(mark, ev["ts_wall"])
            else:
                files.setdefault(store._text(ev["payload"]["path"]), {}).setdefault(mark, i)
        for name, saves in files.items():
            if not _file_is_held(ready, rows.files.get(name), list(saves.values())):
                return "the database no longer holds all of its file saves as they were"
        for name, times in folders.items():
            row = rows.folders.get(name)
            if row is None or row.saves < len(times) or \
                    not all(_at(row.first) <= _at(t) <= _at(row.last) for t in times.values()):
                return "the database no longer holds all of its file saves"
    except Exception as exc:            # in doubt it stays
        return _words(exc)
    return ""


def old_files(setup: Setup) -> OldFiles:
    """What could be deleted once the owner trusts the database: every line of a day file
    is looked up in it first. Deletes nothing."""
    out = OldFiles()
    entries = _days(_record(setup))
    today = datetime.now().strftime("%Y%m%d")
    db = _reader(setup)
    try:
        for path in day_files(setup.events)[0]:
            entry = entries.get(path.stem)
            if path.stem >= today:
                out.kept[path.name] = "still being written"
            elif not _unchanged(path, entry, db, path.stem):
                out.kept[path.name] = "not imported into the database, or changed since"
            elif why := _not_held(db, path, entry, setup):
                out.kept[path.name] = why
            else:
                out.days.append(path)
                if entry.get("damaged_lines"):
                    out.damaged[path.stem] = len(entry["damaged_lines"])
    finally:
        if db is not None:
            db.close()
    out.backups = old_copies(setup.data)
    return out


def old_copies(data: Path) -> list[Path]:
    """Copies of captured events in the data folder that nothing reads."""
    out: list[Path] = []
    for folder, below, names in os.walk(data):
        here = Path(folder)
        if here == data:
            below[:] = [d for d in below if d not in _NOT_BACKUPS]
        inside_backup = any(_BACKUP_NAME.search(p)
                            for p in here.relative_to(data).parts)
        for name in sorted(names):
            path = here / name
            if name.startswith(store.DB_NAME) and not _BACKUP_NAME.search(name):
                continue
            if here == data / "events" and _DAY_FILE.fullmatch(name):
                continue
            copy = ".jsonl" in name and re.match(r"\d{8}", name)
            if inside_backup or copy or _BACKUP_NAME.search(name):
                out.append(path)
    return out


def delete_old(setup: Setup, paths: Iterable[Path]) -> tuple[list[Path], list[str]]:
    """Delete files ``old_files`` listed and the owner agreed to. ``(deleted, problems)``.
    Each is compared with the database again right before it goes, because either may have
    changed since the question."""
    days, backups = set(day_files(setup.events)[0]), set(old_copies(setup.data))
    today = datetime.now().strftime("%Y%m%d")
    record = _record(setup)
    done, problems = [], []
    db = _reader(setup)
    try:
        for path in paths:
            entry = before = None
            try:
                if path in days:
                    size = path.stat().st_size
                    entry = _days(record).get(path.stem)
                    if path.stem >= today or not _unchanged(path, entry, db, path.stem):
                        problems.append(f"{path.name}: kept, it is not a checked old file")
                        continue
                    if why := _not_held(db, path, entry, setup):
                        problems.append(f"{path.name}: kept, {why}")
                        continue
                    before = dict(entry)
                    # Saved first: all of a new file of this name would be new.
                    entry.pop("was", None)
                    entry.update(read=0, size=size, db_size=db.day_size(path.stem),
                                 file_deleted=True)
                    _save_record(setup, record)
                    if path.stat().st_size != size:
                        raise OSError(0, "it changed just now")
                elif path not in backups:
                    problems.append(f"{path.name}: kept, it is not a checked old file")
                    continue
                path.unlink()
                done.append(path)
            except (OSError, store.StoreError) as exc:
                problems.append(f"{path.name}: {_words(exc)}")
                if before is not None:          # it is still there, so still imported
                    entry.clear()
                    entry.update(before)
                    try:
                        _save_record(setup, record)
                    except OSError:
                        pass                    # then all of the file is read: no loss
    finally:
        if db is not None:
            db.close()
    return done, problems
