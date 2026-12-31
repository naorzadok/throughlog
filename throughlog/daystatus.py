"""The true result of each day: `journal/day_status.json`.

A run used to report on itself ("done"), and a run whose every model call had failed
still reached its last line. What a reader needs to know is a property of the *day*:
was this one written, or is what the journal shows a stand-in? So each day carries a
record, and what a run says about itself is worked out from the days it touched.

* ``pending``    — captured, not written yet
* ``facts only`` — saved from the events alone, and that is all this configuration
                   asked for (no model, entries off, nothing on a tracked project)
* ``written``    — every project active that day has a real entry
* ``failed``     — an entry was attempted and the model did not deliver, or only a part
                   of the day could be read
* ``outdated``   — more was captured after the record was made. Never stored: it is a
                   comparison with the size the day has, so it is worked out on reading

A leaf module: `synthesize` records, the command line and the dashboard read. Reasons
are error text and fixed phrases, never captured content.
"""
from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterable

from throughlog import safejson
from throughlog.lock import AlreadyRecording, CaptureLock
from throughlog.store import Captured, Database, StoreError, database_beside, open_reader

STATUS_FILE = "day_status.json"
LOCK_FILE = ".day_status.lock"
LOCK_WAIT_SEC = 5.0         # a change takes milliseconds

PENDING = "pending"
FACTS_ONLY = "facts only"
WRITTEN = "written"
FAILED = "failed"
OUTDATED = "outdated"

NO_MODEL = "no model configured"
ENTRIES_OFF = "daily entries are switched off"
NO_ACTIVITY = "no tracked project activity"
DELETED_RAW = "its captured events were deleted"
PARTLY_READ = "its captured events could not be read completely"
NOT_DUE = "waiting for the project's scheduled day"

LOST = ("this is not the database the journal was written from, or it could not be read, so "
        "ThroughLog cannot tell whether anything is missing")
UNKNOWN_MARK = "?"          # in no database: what the day was written from is not known

NOT_SAVED = ("what became of the days written now could not be saved in day_status.json, so "
             "a database that is lost before the next run would not be noticed")
TITLES_GONE = ("the titles of windows a model had given to this project were deleted after "
               "7 days")
FORGOTTEN = "events it was written from were deleted, and none of that day is left for it"
KEPT_UNSORTED = "windows a model had given to this project could not be sorted this time"
STANDS = "no event of that day belongs to it any more"
NEEDS_REVIEW = ("the model gave no usable answer on 3 nights, so some windows stay without a "
                "project")
# Problems the command line spells out.
SAID = (PARTLY_READ, LOST, NOT_SAVED, TITLES_GONE, FORGOTTEN, STANDS, KEPT_UNSORTED,
        NEEDS_REVIEW)

NOT_SORTED = "the model did not say which project some windows belong to"
NIGHTS = 3                  # so often a model that answers without an answer is asked

MAX_REASON_CHARS = 200

# A day is only as good as its worst project.
_WORST_FIRST = (FAILED, PENDING, FACTS_ONLY, WRITTEN)


def clean_reason(text: Any) -> str:
    """One bounded line. Provider errors can carry a whole response body."""
    line = " ".join(str(text or "").split())
    return line if len(line) <= MAX_REASON_CHARS else line[:MAX_REASON_CHARS - 1] + "…"


def load(journal_dir: str | Path) -> dict[str, dict[str, Any]]:
    """Every recorded day. An unreadable file reads as empty — see `save`."""
    try:
        data = safejson.read_object(Path(journal_dir) / STATUS_FILE)
    except (OSError, ValueError):
        return {}
    return {d: r for d, r in (data or {}).items() if isinstance(r, dict)}


def change(journal_dir: str | Path, edit: Callable[[dict[str, Any]], None], *,
           set_aside: bool = False) -> bool:
    """Let ``edit`` change the records as they are in the file now, and save them. False
    when they could not be saved: that must not fail the run they describe.

    One program at a time, because a journal run and an import both change this file, and
    each would otherwise put back what the other had just changed. A lock that cannot be had
    does not stop the save.

    A damaged file is left alone, because it held days that ``edit`` knows nothing of. Only
    ``before_writing``, which has worked out all of them again, has it set aside."""
    path = Path(journal_dir) / STATUS_FILE
    lock = CaptureLock(journal_dir, LOCK_FILE)
    try:
        lock.acquire(wait_sec=LOCK_WAIT_SEC)
    except (AlreadyRecording, OSError):
        pass
    try:
        try:
            records = safejson.read_object(path) or {}
        except ValueError as exc:
            if not set_aside or _busy(exc):
                return False
            os.replace(path, path.with_name(path.name + ".damaged"))
            records = {}
        edit(records)
        safejson.write_atomic(path, dict(sorted(records.items())))
    except OSError:
        return False
    finally:
        lock.release()
    return True


def _busy(exc: ValueError) -> bool:
    """The file could not be read just now, which says nothing of what is in it."""
    return isinstance(exc.__cause__, OSError)


def save(journal_dir: str | Path, records: dict[str, dict[str, Any]]) -> bool:
    """Save the records of these days. Those of other days stay as the file has them."""
    return change(journal_dir, lambda there: there.update(records))


def begin(records: dict[str, Any], marks: dict[str, str], rebuild: Iterable[str] = ()) -> None:
    """Note in ``records`` which database these days are being written from. It is saved
    before the journal has any of it: a run that is killed halfway must not leave a section
    nobody can trace. Nothing else is said of the day. One without a record gets one without
    a status, which reads as not written yet.

    A day in ``rebuild`` is about to lose what the journal has of it, so until the run has
    finished it is not what its record says: it is owed, whatever its size is by then."""
    for day in {*marks, *rebuild}:
        old = records.get(day)
        records[day] = dict(old) if isinstance(old, dict) else {}
        if day in marks:
            records[day]["database"] = marks[day]
        if day in rebuild:
            records[day].update(status=FAILED, reason=PARTLY_READ, size=0)


def recorded(journal_dir: str | Path, database: Path | None
             ) -> tuple[dict[str, dict[str, Any]], bool]:
    """``load``, and whether the file is damaged and these records are to replace it. They
    are the database's copy of them. Without a copy nothing says which days were written from
    what, so every day that has a section gets a record that keeps it until the owner decides.
    When the file or the database could not be read just now, that holds for this run only:
    the next one may find what this one could not."""
    try:
        safejson.read_object(Path(journal_dir) / STATUS_FILE)
        return load(journal_dir), False
    except ValueError as exc:
        damaged = not _busy(exc)
    copy: dict[str, dict[str, Any]] = {}
    if database is not None and database.exists():
        try:
            with open_reader(database) as db:
                copy = {d: r for d, r in db.day_results().items() if isinstance(r, dict)}
        except StoreError:
            damaged = False
    if not copy:
        from throughlog import retention
        copy = {day: updated(None, {"": (FAILED, PARTLY_READ)}, tried=False,
                             database=UNKNOWN_MARK)
                for day in retention.archived_days(journal_dir)}
    return copy, damaged


def lost_days(records: dict[str, Any], days: Iterable[str], database: Path | None) -> set[str]:
    """Those of ``days`` whose journal was not written from ``database``, as far as can be
    told, and may hold more than it has: it does not know the mark the day was written with.
    A size could not tell, because a day can grow back to the size it had. A day without a
    mark was written from its old file, or before there were marks, when that file had
    everything."""
    marks = {day: str(rec["database"]) for day in days
             if isinstance(rec := records.get(day), dict) and rec.get("database")}
    if database is None or not marks:
        return set()
    known: set[str] = set()
    if database.exists():
        try:
            with open_reader(database) as db:
                known = set(db.journal_marks())
        except StoreError:
            pass                            # no answer: keep what the journal has
    return {day for day, mark in marks.items() if mark not in known}


def before_writing(journal_dir: str | Path, paths: Iterable[Path],
                   rebuild: Iterable[str] = ()) -> tuple[set[str], dict[str, str]]:
    """For a run that has read the days at ``paths`` and is about to write them: those of
    which the journal has more than the database (``lost_days``), and the mark to record
    for each day, "" for a day the database has nothing of.

    A day the owner wants written again gets a new mark like any other, and is an ordinary
    day from then on. So does one whose events were deleted after their time: its section is
    protected already (``purged``). A day that did not change keeps the mark it has."""
    from throughlog import purged
    settled = set(rebuild)
    try:
        settled |= set(purged.days(journal_dir))
    except purged.Unknown:
        pass
    lost: set[str] = set()
    marks: dict[str, str] = {}
    folders: dict[Path, list[Path]] = {}
    for path in map(Path, paths):
        if len(path.stem) == 8 and path.stem.isdigit():
            folders.setdefault(path.parent, []).append(path)
    for folder, days in folders.items():
        database = database_beside(folder)
        records, damaged = recorded(journal_dir, database)
        if damaged:
            change(journal_dir, lambda there: there.update(records), set_aside=True)
        if database is None:
            continue
        gone = lost_days(records, [p.stem for p in days], database)
        # Marked by a run that was killed before the journal had anything of the day.
        unwritten = {day for day in gone if not records[day].get("status")}
        if unwritten:
            from throughlog.synthesize import held_back
            unwritten -= set().union(*held_back(Path(journal_dir), unwritten).values())
        settled |= unwritten
        lost |= gone - unwritten
        new = []
        with Captured(folder) as captured:
            for path in days:
                rec = records.get(path.stem) or {}
                mark = str(rec.get("database") or "")
                keep = path.stem in gone and path.stem not in settled
                if not keep and not captured.stored_size(path):
                    mark = ""
                elif not keep and (not mark or path.stem in gone
                                   or rec.get("size") != captured.size(path)):
                    new.append(path.stem)
                marks[path.stem] = mark
        if new:
            mark = _new_mark(database)
            marks.update({day: mark or ("" if day in gone else marks[day]) for day in new})
    return lost, marks


def _new_mark(database: Path) -> str:
    """When the database cannot be written now, its newest mark says almost as much."""
    if not database.exists():
        return ""
    try:
        with Database(database) as db:
            try:
                return db.add_journal_mark()
            except StoreError:
                return (db.journal_marks() or [""])[-1]
    except StoreError:
        return ""


def mark_uncovered(journal_dir: str | Path, day: str) -> None:
    """The day's captured events were deleted, so whatever is captured for it next is new
    to the journal, even if the day grows back to exactly the size it had."""
    records = load(journal_dir)
    if day in records:
        record = {**records[day], "size": 0}
        record.pop("database", None)
        save(journal_dir, {day: record})


def project_status(record: dict[str, Any] | None, pid: str) -> dict[str, Any]:
    projects = (record or {}).get("projects")
    got = projects.get(pid) if isinstance(projects, dict) else None
    return got if isinstance(got, dict) else {}


def updated(prior: dict[str, Any] | None, outcomes: dict[str, tuple[str, str]], *,
            tried: bool, size: int | None = None, now: str | None = None,
            database: str | None = None,
            unanswered: dict[str, Any] | None = None) -> dict[str, Any]:
    """The day's new record, from this run's ``{project: (status, reason)}``. ``database``
    is its mark (``before_writing``): None keeps the one it has, "" leaves it out. The same
    holds for ``unanswered`` (``count_night``) and {}.

    Attempts count runs that asked the model for this day since it was last settled, so
    the number answers "how long has this been failing?"."""
    prior = prior or {}
    projects = {p: {"status": s, "reason": clean_reason(r)}
                for p, (s, r) in sorted(outcomes.items())}
    status, reason = FACTS_ONLY, NO_ACTIVITY
    for candidate in _WORST_FIRST:
        hits = [p["reason"] for p in projects.values() if p["status"] == candidate]
        if hits:
            # What another project still waits for must not hide behind a settled reason.
            status, reason = candidate, min(hits, key=lambda r: r == NEEDS_REVIEW)
            break
    attempts = prior.get("attempts")
    attempts = attempts if isinstance(attempts, int) else 0
    if tried:
        attempts = attempts + 1 if prior.get("status") in (FAILED, PENDING) else 1
    record: dict[str, Any] = {
        "status": status, "reason": reason, "attempts": attempts,
        "updated": now or datetime.now().isoformat(timespec="seconds"),
        "projects": projects}
    size = prior.get("size") if size is None else size
    if isinstance(size, int):
        record["size"] = size
    database = prior.get("database") if database is None else database
    if database:
        record["database"] = database
    unanswered = prior.get("unanswered") if unanswered is None else unanswered
    if unanswered:
        record["unanswered"] = unanswered
    return record


def given_up(record: dict[str, Any] | None, size: int | None) -> bool:
    """The model has had its ``NIGHTS`` for the windows of this day, and nothing was
    captured for it since."""
    return project_status(record, "").get("reason") == NEEDS_REVIEW and (
        size is None or (record or {}).get("size") == size)


def count_night(record: dict[str, Any] | None, today: str) -> dict[str, Any]:
    """Count one more night on which the model replied without a usable answer. Runs on one
    date are one night. What comes after giving up, new events or ``--redo``, starts again."""
    old = (record or {}).get("unanswered")
    if not isinstance(old, dict) or not isinstance(old.get("nights"), int) \
            or project_status(record, "").get("reason") == NEEDS_REVIEW:
        return {"nights": 1, "last": today}
    return {"nights": old["nights"] + (old.get("last") != today), "last": today}


def current_status(record: dict[str, Any] | None, size: int | None = None) -> str:
    """What the day is *now*, given how big it is today."""
    status = (record or {}).get("status")
    if status not in _WORST_FIRST:
        return PENDING
    recorded = (record or {}).get("size")
    if (size is not None and isinstance(recorded, int) and recorded != size
            and status in (WRITTEN, FACTS_ONLY)):
        return OUTDATED
    return status


def day_sizes(paths: list[Any]) -> dict[str, int]:
    """``{YYYYMMDD: size}`` for the paths named after a day. Taken *before* reading:
    an event that lands in between then makes the day outdated, not silently missed."""
    out: dict[str, int] = {}
    for p in map(Path, paths):
        if len(p.stem) == 8 and p.stem.isdigit():
            with Captured(p.parent) as captured:
                size = captured.size(p)
            if size is not None:
                out[p.stem] = size
    return out
