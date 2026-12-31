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

``import_record.json``, in ``data/`` and copied to ``journal/``, says which days are in the
database, how far each file was read, and since when the hours can be trusted.

It may run while the app records: capture keeps its events in memory for the moment a day
takes, and what it adds to today's file is read from the file after the imported part.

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

from throughlog import oldtime, ownerfile, purged, retention, safejson, store, synthrun, titles
from throughlog.lock import AlreadyRecording, CaptureLock
from throughlog.privacy import gate
from throughlog.privacy.app_policy import AppPolicy, DEFAULT_APP_POLICY
from throughlog.privacy.titles import TITLE_NOT_KEPT
from throughlog.store import IMPORT_RECORD, Database, ImportedDay, OldEvent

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
class _Prepared:
    result: DayResult
    size: int                       # bytes in the file when it was read
    read: int                       # bytes whose lines are dealt with
    lines: list[OldEvent]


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


def _prepare(path: Path, setup: Setup) -> _Prepared:
    """Every line of one day file as it is to be stored."""
    day = path.stem
    data = path.read_bytes()
    result = DayResult(day)
    out = _Prepared(result, len(data), len(data), [])
    cutoff = None if setup.privacy_mode else (
        setup.now - timedelta(days=titles.KEEP_DAYS)).timestamp()
    cleaner = titles._Cleaner(setup.projects, cutoff)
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
        result.differences["scrubbed"] += ev is not old
        if bare is not None:
            result.differences["titles"] += 1
            ev = _noted(bare)
        mark, was = store.fingerprint(old), ""
        if not old.get("event_id") and not store.is_countable_save(ev):
            was = store._dump(old)
            first = store.line_id(day, old, 0)
            ev = {**ev, "event_id": store.line_id(day, old, nth[first]) if nth[first]
                  else first}
            nth[first] += 1
            result.differences["named"] += 1
        out.lines.append(OldEvent(mark, ev, was))
    return out


def _noted(ev: dict[str, Any]) -> dict[str, Any]:
    privacy = ev.get("privacy") if isinstance(ev.get("privacy"), dict) else {}
    return {**ev, "privacy": {**privacy, "redactions": sorted(
        gate.noted(privacy) | {TITLE_NOT_KEPT})}}


# --------------------------------------------------------------------------- #
# Checking
# --------------------------------------------------------------------------- #
def _same(ev: dict[str, Any]) -> str:
    return store._dump(store._load(store._dump(ev)))


def verify(lines: list[OldEvent], done: ImportedDay) -> None:
    """Compare what the file held with what the database gives back. Raises
    :class:`CheckFailed` in words that hold no captured text."""
    what, before, after = done
    if len(what) != len(lines):
        raise CheckFailed("not every line was dealt with")
    held = {eid: ev for _, eid, ev in after.events if eid}
    had = {eid: ev for _, eid, ev in before.events if eid}
    loose = Counter(store._dump(ev) for _, eid, ev in before.events if not eid and ev)
    versions: dict[str, list[str]] = {}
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
        eid = store._text(ev["event_id"])
        versions.setdefault(eid, []).append(_same(ev))
        added += fate == "new"
    for eid, copies in versions.items():
        got = held.get(eid)
        if got is None:
            raise CheckFailed("an event is missing from the database")
        if _same(got) not in copies and got != had.get(eid):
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


# --------------------------------------------------------------------------- #
# The record
# --------------------------------------------------------------------------- #
def read_record(folder: Path | str) -> dict[str, Any]:
    """``{}`` before the first import. Raises ``UnreadableFile`` for a damaged record."""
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
    from throughlog import cli, daystatus, synthesize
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


# --------------------------------------------------------------------------- #
# Preview and import
# --------------------------------------------------------------------------- #
def _ask_deleted(setup: Setup) -> set[str]:
    try:
        return set(purged.days(setup.journal))
    except purged.Unknown as exc:
        raise Refused(f"{exc}. Without it, days you deleted could come back, so nothing "
                      "was imported.") from exc


def _check_setup(setup: Setup) -> None:
    if not setup.data.is_dir():
        raise Refused(f"There is no data folder at {setup.data}.")
    if not setup.projects:
        raise Refused("The project list is empty. Without it, every old window title would "
                      "count as private and be left out. Add your projects first.")


def _fate_counts(result: DayResult, lines: list[OldEvent], what: Iterable[str]) -> None:
    files, folders = set(), set()
    for (_, ev, _), fate in zip(lines, what):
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
    _fate_counts(ready.result, lines, what)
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
    record["unverified"] = {}
    _save_record(setup, record)
    paths, others = day_files(setup.events)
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
            return DayResult(day, skipped="done")
        ready = _prepare(path, setup)
        # The journal reads stretches of saves either way, so only these change a day.
        changed = any(ready.result.differences[k]
                      for k in ("titles", "scrubbed", "named", "clipboard"))
        finished = _finished(setup, path) if day < today and changed else set()
        kept: list[ImportedDay] = []

        def check(done: ImportedDay) -> None:
            verify(ready.lines, done)
            # Deleting a day may have begun while its file was read.
            if day in _ask_deleted(setup):
                raise CheckFailed("the day was deleted in the meantime")
            kept.append(done)
            settled.update(_settle_entries(setup.journal, day, finished))

        db_size = db.import_day(day, ready.lines, check)
        stored = True
        _fate_counts(ready.result, ready.lines, kept[0].what)
        entry = _entry(ready, db_size)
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
def export(setup: Setup, folder: Path) -> list[Path]:
    """Write the days recorded since the switch as day files, for a version that has no
    database. File saves are one line per stretch: single saves are no longer known. Never
    writes over a file. All days when nothing was imported."""
    folder = Path(folder)
    if _inside(folder, setup.events):
        raise Refused("Choose a folder outside data/events: the old files stay as they are.")
    if not setup.database.exists():
        raise Refused(f"There is no database in {setup.data}.")
    since = oldtime.until(setup.data)
    first = since.strftime("%Y%m%d") if since else ""
    written = []
    with _reader(setup) as db:
        days = [d for d in db.days() if d >= first and _DAY_FILE.fullmatch(f"{d}.jsonl")]
        there = [d for d in days if (folder / f"{d}.jsonl").exists()]
        if there:
            raise Refused(f"{folder} already has {there[0]}.jsonl. Nothing was written; "
                          "choose an empty folder.")
        folder.mkdir(parents=True, exist_ok=True)
        for day in days:
            rows = db.day_rows(day)
            events = [ev for _, _, ev in rows.events if ev is not None]
            for path, row in rows.files.items():
                events += store.file_events(day, path, row)
            events += [store.folder_event(day, f, row) for f, row in rows.folders.items()]
            events.sort(key=lambda ev: _at(ev.get("ts_wall")))
            target = folder / f"{day}.jsonl"
            with open(target, "xb") as f:
                ownerfile.restrict(target)
                for ev in events:
                    f.write(json.dumps(ev, ensure_ascii=False, separators=(",", ":"))
                            .encode("utf-8", "replace") + b"\n")
            written.append(target)
    return written


def _inside(path: Path, folder: Path) -> bool:
    path, folder = path.resolve(), folder.resolve()
    return path == folder or folder in path.parents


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
            shown = ", ".join(map(str, d.damaged_lines[:20]))
            more = len(d.damaged_lines) - 20
            out.append(f"  {d.day}: unreadable line {shown}" + (f" and {more} more"
                                                                if more > 0 else ""))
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
    ``tl retention --purge`` used to delete without leaving one."""
    deleted = _ask_deleted(setup)
    held = {p.stem for p in day_files(setup.events)[0]}
    db = _reader(setup)
    if db is not None:
        with db:
            held |= set(db.days())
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
    give back. "" when it could go. Compares the content of every line, because a record
    can be damaged or missing long after the import was checked."""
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
        held = {eid: ev for _, eid, ev in rows.events if eid}
        stored = db.known([ev for _, ev, _ in ready.lines]).stored \
            if "elsewhere" in what else {}
        for other in {stored[store._text(ev["event_id"])]
                      for (_, ev, _), fate in zip(ready.lines, what) if fate == "elsewhere"}:
            held.update((eid, ev) for _, eid, ev in db.day_rows(other).events if eid)
        files: dict[str, dict[bytes, dict[str, Any]]] = {}
        folders: dict[str, dict[bytes, str]] = {}
        for (mark, ev, _), fate in zip(ready.lines, what):
            if fate == "forgotten" or store.summary_of(ev) is not None:
                continue
            if store.is_countable_save(ev):
                folder = store.folder_of(ev)
                if folder is not None:
                    folders.setdefault(folder, {})[mark] = ev["ts_wall"]
                else:
                    files.setdefault(store._text(ev["payload"]["path"]), {})[mark] = ev
                continue
            got = held.get(store._text(ev["event_id"]))
            if got is None or got.get("type") != ev.get("type"):
                return "the database no longer holds everything in it"
        for name, saves in files.items():
            row = rows.files.get(name)
            if row is None or row.saves < len(saves) or \
                    sum(map(store._saves_in, row.spans)) != row.saves or \
                    not all(any(_at(s) <= _at(ev["ts_wall"]) <= _at(e)
                                for s, e, _ in row.spans) for ev in saves.values()):
                return "the database no longer holds all of its file saves"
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
    out.backups = _backups(setup)
    return out


def _backups(setup: Setup) -> list[Path]:
    out: list[Path] = []
    for folder, below, names in os.walk(setup.data):
        here = Path(folder)
        if here == setup.data:
            below[:] = [d for d in below if d not in _NOT_BACKUPS]
        inside_backup = any(_BACKUP_NAME.search(p)
                            for p in here.relative_to(setup.data).parts)
        for name in sorted(names):
            path = here / name
            if name.startswith(store.DB_NAME) and not _BACKUP_NAME.search(name):
                continue
            if here == setup.events and _DAY_FILE.fullmatch(name):
                continue
            copy = ".jsonl" in name and re.match(r"\d{8}", name)
            if inside_backup or copy or _BACKUP_NAME.search(name):
                out.append(path)
    return out


def delete_old(setup: Setup, paths: Iterable[Path]) -> tuple[list[Path], list[str]]:
    """Delete files ``old_files`` listed and the owner agreed to. ``(deleted, problems)``.
    Each is compared with the database again right before it goes, because either may have
    changed since the question."""
    days, backups = set(day_files(setup.events)[0]), set(_backups(setup))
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
                    # Saved first: the day must keep its size, and all of a new file of
                    # this name would be new.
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
