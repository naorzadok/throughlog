"""Where captured data lives: the database, and the day files older versions wrote.

The two halves share this module so that there is one place that opens either, and one
rule for reading them together (``Captured``, at the end).

**The database** (``Database``, below) is one SQLite file, ``data/throughlog.db``. This is
the only module that opens it, and only ``bus.py`` hands it captured events, after the
privacy gate; ``tests/test_database.py`` fails if either stops being true. The one other
way in is ``import_day``, for ``importer.py``.

**Reading a day.** Pages, runs, ``forget`` and clean-up ask ``Captured``. A day is
everything the database holds for it, plus every line of its day file the database does
not know, minus everything forgotten. So a day in only one of the two places, or partly in
both, is complete and counted once. See ``Captured`` for how a line counts as known, and for
the one exception: a day that was imported is read from the database.

**The day files.** Nothing writes them any more; they stay until the owner has imported
them. They were appended to all day by a process that can be killed mid-write, on a disk
that can lie about what it wrote. One cut-off line used to raise out of ``json.loads``
and take the whole run, or the whole dashboard page, down with it — thousands of good
events made unreadable by one bad one. Every reader now shares this module, so they
agree on what counts as a line, what counts as damaged, and what happens next:

- **A damaged line costs only itself**, and is *counted*, never hidden. A reader that
  silently skipped would turn data loss into a quiet day.
- **Lines are split on the newline byte and nothing else.** Events are written with
  ``ensure_ascii=False``, and ``str.splitlines`` also breaks on U+2028, U+0085 and
  friends, which are legal *inside* a JSON string: it cut intact events in two.
- **Decoding is per line**, so one invalid byte cannot make a whole file unreadable.
- **A file that cannot be opened is a different fact** and still raises ``OSError``;
  each caller already decides what an unreadable day means for it.

It imports only other leaf modules (``generated``, ``ownerfile``, ``timeline``,
``privacy/titles``), so every layer may use it.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import sqlite3
import sys
import threading
import time
import uuid
from collections import Counter, deque
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, NamedTuple

from throughlog import oldtime, ownerfile, safejson
from throughlog.generated import is_noise_event
from throughlog.oldtime import IMPORT_RECORD
from throughlog.privacy import titles
from throughlog.timeline import _prefer
from throughlog.waiting import Waiting

# NUL included: a power cut can leave a run of them where the last write should be.
BLANK = b" \t\r\n\x00"
_MUST_BE_DICT = ("source", "payload", "attribution")
_TIME = re.compile(rb'"ts_wall"\s*:\s*"(\d{4}-\d\d-\d\d)')
_SHA256 = re.compile(rb"(?<![0-9a-f])[0-9a-f]{64}(?![0-9a-f])")


def day_of(ts_wall: str) -> str:
    """The local calendar day an event belongs to, ``YYYYMMDD``, read from its own time.
    One rule for the day files and the database, or they would disagree at midnight."""
    try:
        return datetime.fromisoformat(ts_wall).strftime("%Y%m%d")
    except (ValueError, TypeError):
        # Fallback: first 10 chars "YYYY-MM-DD" -> "YYYYMMDD".
        head = (ts_wall or "")[:10].replace("-", "")
        return head or "00000000"


def parse_line(raw: bytes) -> dict[str, Any] | None:
    """The event on one line, or ``None`` when the line is damaged.

    Valid JSON of the wrong shape is damaged too: a bare number, or a ``payload`` that
    is a string, would only move the crash from here to whoever reads the event next.
    """
    try:
        ev = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError):    # covers JSONDecodeError, UnicodeDecodeError
        return None
    if not isinstance(ev, dict):
        return None
    if any(k in ev and not isinstance(ev[k], dict) for k in _MUST_BE_DICT):
        return None
    if ev.get("privacy") is not None and not isinstance(ev["privacy"], dict):
        return None
    return ev


def problem_line(status: dict[str, Any] | None) -> str:
    """What is wrong with the database according to ``daemon_status.json``, or ''."""
    status = status or {}
    error = str((status.get("errors") or {}).get("database") or "")
    if error:
        return f"Database problem: {error}"
    health = (status.get("stats") or {}).get("database") or {}
    warning = str(health.get("warning") or "")
    return f"Database warning: {warning}" if warning else ""


def iter_lines(data: bytes) -> Iterator[tuple[bytes, dict[str, Any] | None]]:
    """``(raw line, event or None)`` for every non-blank line."""
    for line in data.split(b"\n"):
        raw = line.strip(BLANK)
        if raw:
            yield raw, parse_line(raw)


def read_day(path: Path | str) -> tuple[list[dict[str, Any]], int]:
    """``(events, damaged line count)`` for one day file."""
    events: list[dict[str, Any]] = []
    damaged = 0
    for _, ev in iter_lines(Path(path).read_bytes()):
        if ev is None:
            damaged += 1
        else:
            events.append(ev)
    return events, damaged


def referenced_diffs(events_dir: Path | str) -> set[str] | None:
    """Every ``diff_ref`` still named by an event, in the day files, the database or the
    file of events waiting for it.

    ``None`` means "unknown": one of them could not be read, so the set is incomplete.
    That is deliberately *not* an empty set, which would read as "nothing is
    referenced" and delete every sidecar. A damaged line cannot say which key held a
    hash, so anything on it shaped like one counts as a reference: the worst case is a
    sidecar kept too long, not one deleted while its event still names it. Nothing at all
    to look in is unknown too: a database that went missing named its diffs until then.
    """
    refs: set[str] = set()
    files = sorted(Path(events_dir).glob("*.jsonl"))
    database = database_beside(events_dir)
    if not files and (database is None or not (database.exists()
                                               or waiting_beside(database).path.exists())):
        return None
    for path in files:
        try:
            data = path.read_bytes()
        except OSError:
            return None
        for raw, ev in iter_lines(data):
            if ev is None:
                refs.update(m.decode("ascii") for m in _SHA256.findall(raw))
                continue
            ref = (ev.get("payload") or {}).get("diff_ref")
            if isinstance(ref, str) and ref:
                refs.add(ref)
    if database is not None:                # first, or an event moved meanwhile is missed
        try:
            for raw in waiting_beside(database).lines() + damaged_beside(database).lines():
                refs.update(m.decode("ascii")
                            for m in _SHA256.findall(raw.replace(b"\0", b"")))
        except OSError:
            return None
    if database is not None and database.exists():
        try:
            with open_reader(database) as db:
                refs |= db.diff_refs()
        except StoreError:
            return None
    return refs


# --------------------------------------------------------------------------- #
# The database
# --------------------------------------------------------------------------- #
DB_NAME = "throughlog.db"
FORMAT_VERSION = 1
_APPLICATION_ID = 0x54684C67        # "ThLg": tells our file from any other SQLite file

DAMAGED_DAY = "the database holds a damaged record of this day"
SPAN_GAP_SEC = 900.0                # same quiet time as blocks.GAP_SEC (a test compares them)
GROUP_SEC = 2.0                     # how long file saves may wait to be written together
GROUP_MAX = 2_000                   # or this many events, so a burst never fills the queue
BUSY_SEC = 5.0                      # how long to wait for another program's write
RETRY_SEC = 5.0                     # how long to leave a failing database alone
MAX_PENDING = 10_000                # events held in memory while it cannot be written

NO_REPLY = "no reply recorded"
_FOREIGN = "the database file belongs to another program"
_NEWER = ("the database was written by a newer version of ThroughLog. "
          "Update ThroughLog to use it.")
_REPAIRED = ("a damaged record in the database was replaced by new data. "
             "If its day has an old day file, that still has what was in it.")

# A random mark for each run that wrote days into the journal. The journal keeps the mark
# (``daystatus``), so a database that does not know it is another one, or an older copy.
_MARKS = """CREATE TABLE IF NOT EXISTS journal_marks (
        id INTEGER PRIMARY KEY, mark TEXT NOT NULL UNIQUE)"""

_SCHEMA = (
    _MARKS,
    # One row per event that is not a file save. `body` is the whole gated event.
    """CREATE TABLE events (
        id INTEGER PRIMARY KEY, event_id TEXT UNIQUE, day TEXT NOT NULL,
        type TEXT NOT NULL, ts REAL, body TEXT NOT NULL)""",
    "CREATE INDEX events_day ON events (day)",
    # One row per file per day. `spans` is JSON: [[start, end, {action: count}], ...].
    """CREATE TABLE file_days (
        day TEXT NOT NULL, path TEXT NOT NULL, saves INTEGER NOT NULL,
        spans TEXT NOT NULL, last_event TEXT NOT NULL,
        PRIMARY KEY (day, path)) WITHOUT ROWID""",
    # Build output and editor scratch: a number per folder per day.
    """CREATE TABLE folder_counts (
        day TEXT NOT NULL, folder TEXT NOT NULL, saves INTEGER NOT NULL,
        first TEXT NOT NULL, last TEXT NOT NULL,
        PRIMARY KEY (day, folder)) WITHOUT ROWID""",
    # A short fingerprint of every save already counted, so none is counted twice.
    "CREATE TABLE save_ids (id BLOB PRIMARY KEY, day TEXT NOT NULL) WITHOUT ROWID",
    # The same kind of fingerprint for everything forgotten, and nothing else about it, so
    # that a second delivery or an import of old files cannot bring it back.
    "CREATE TABLE forgotten (id BLOB PRIMARY KEY) WITHOUT ROWID",
    "CREATE TABLE day_results (day TEXT PRIMARY KEY, status TEXT, record TEXT NOT NULL)",
    """CREATE TABLE source_health (
        source TEXT PRIMARY KEY, status TEXT NOT NULL, detail TEXT NOT NULL,
        since TEXT NOT NULL, updated TEXT NOT NULL)""",
    """CREATE TABLE model_sends (
        id INTEGER PRIMARY KEY, time TEXT NOT NULL, label TEXT NOT NULL,
        model TEXT NOT NULL, host TEXT NOT NULL, bytes INTEGER NOT NULL,
        attempts INTEGER NOT NULL, prompt_tokens INTEGER NOT NULL,
        completion_tokens INTEGER NOT NULL, result TEXT NOT NULL)""",
)


class StoreError(Exception):
    """The database could not be used. The message is fit to show a person and never
    contains captured text."""


class NotReady(StoreError):
    """Not there yet, still being created, or busy: worth trying again."""


class DamagedStore(StoreError):
    """The file is not readable as our database. It is left exactly as it is."""


class NewerFormat(StoreError):
    """Written by a later version of ThroughLog."""


def _translate(exc: Exception) -> StoreError:
    code = (getattr(exc, "sqlite_errorcode", None) or 0) & 0xFF
    if code in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB):
        return DamagedStore("the database file is damaged. It was left as it is.")
    if code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
        return NotReady("the database is busy in another program")
    if code == sqlite3.SQLITE_FULL:
        return StoreError("the disk is full")
    if code == sqlite3.SQLITE_READONLY:
        return StoreError("the database cannot be written")
    if code == sqlite3.SQLITE_CANTOPEN:
        return NotReady("the database file cannot be opened")
    return StoreError(f"database problem: {type(exc).__name__}"
                      f" {getattr(exc, 'sqlite_errorname', '')}".rstrip())


def _instant(ts: Any) -> float | None:
    """Seconds since the epoch; a time without a zone is UTC, as in ``timeline``."""
    try:
        dt = datetime.fromisoformat(ts)
        return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).timestamp()
    except (ValueError, TypeError, OverflowError, OSError):
        return None


def _text(value: Any) -> str:
    """``value`` as text SQLite accepts. A file name can hold half a character pair,
    which has no UTF-8 form; losing that one character beats losing the event."""
    return str(value).encode("utf-8", "replace").decode("utf-8")


def _dump(obj: Any) -> str:
    return _text(json.dumps(obj, ensure_ascii=False, separators=(",", ":")))


def _load(text: str) -> Any:
    try:
        return json.loads(text)
    except ValueError as exc:
        raise DamagedStore("the database holds a record that cannot be read") from exc


def _load_event(text: Any) -> dict[str, Any] | None:
    """A stored event, or None when the record is damaged. One bad record must cost only
    itself, exactly like one bad line in a day file."""
    return parse_line(text.encode("utf-8")) if isinstance(text, str) else None


def _load_spans(text: Any) -> list[list[Any]] | None:
    try:
        spans = json.loads(text)
        good = isinstance(spans, list) and all(
            isinstance(s, list) and len(s) == 3 and _instant(s[0]) is not None
            and _instant(s[1]) is not None and isinstance(s[2], dict)
            and all(isinstance(n, int) for n in s[2].values()) for s in spans)
    except (ValueError, TypeError, RecursionError):
        return None
    return spans if good else None


def fingerprint(ev: dict[str, Any]) -> bytes:
    """Eight bytes that stand for one event: its id, or its content when it has none."""
    eid = ev.get("event_id")
    what = _text(eid) if eid else "\0" + _dump(ev)
    return hashlib.blake2b(what.encode("utf-8"), digest_size=8).digest()


def line_id(day: str, ev: dict[str, Any], nth: int) -> str:
    """The id an old event without one gets when it is imported: from its day, its content
    and which of the equal lines it is, so a second import finds the first one's work.
    Titles are left out, because the clean-up may take them out of the line in between."""
    bare = titles.trim(str(ev.get("type") or ""), ev.get("payload") or {},
                       titles.nothing_inside)
    what = "\0".join((day, _dump({**ev, "payload": bare}), str(nth)))
    return "line-" + hashlib.blake2b(what.encode("utf-8"), digest_size=16).hexdigest()


def with_ids(day: str, events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """``events`` with a ``line_id`` for those without an id. Read again, they are then the
    same events and not new ones, also after an import."""
    taken = {_text(ev["event_id"]) for ev in events if ev.get("event_id")}
    out = []
    for ev in events:
        if not ev.get("event_id"):
            nth = 0
            while (eid := line_id(day, ev, nth)) in taken:
                nth += 1
            taken.add(eid)
            ev = {**ev, "event_id": eid}
        out.append(ev)
    return out


def _imported_mark(day: str) -> bytes:
    """Kept among the day's save marks, so that it is written with the day's events in one
    transaction and goes when the day does."""
    return hashlib.blake2b(f"\0imported\0{day}".encode("utf-8"), digest_size=8).digest()


def is_countable_save(ev: dict[str, Any]) -> bool:
    """Whether a save can go into a summary. One without a usable time or path has no
    place in it, and a rejected one must not be mixed with the trusted ones: those are
    kept whole instead."""
    path = (ev.get("payload") or {}).get("path")
    return (ev.get("type") == "FILE_CHANGE" and _instant(ev.get("ts_wall")) is not None
            and isinstance(path, str) and bool(path) and ev.get("trust") != "rejected")


def folder_of(ev: dict[str, Any]) -> str | None:
    """The folder a save is counted under when it is build output or editor scratch; None
    when it is a real file, which has a record of its own."""
    if not is_noise_event(ev["payload"]):
        return None
    return _text(ev["payload"]["path"]).replace("\\", "/").rpartition("/")[0]


def add_span(spans: list[list[Any]], new: list[Any]) -> list[list[Any]]:
    """``spans`` with one more ``[start, end, {action: count}]`` in it, joined to any it is
    close to. The result depends only on which saves were added, not on their order, so
    late events and imports need no special handling."""
    def key(t: str) -> tuple[float, str]:
        return (_instant(t) or 0.0, t)

    out = []
    for span in spans:
        if (key(new[0])[0] - key(span[1])[0] > SPAN_GAP_SEC
                or key(span[0])[0] - key(new[1])[0] > SPAN_GAP_SEC):
            out.append(span)
            continue
        actions = dict(span[2])
        for name, n in new[2].items():
            actions[name] = actions.get(name, 0) + n
        new = [min(span[0], new[0], key=key), max(span[1], new[1], key=key),
               dict(sorted(actions.items()))]
    return sorted(out + [new], key=lambda s: key(s[0]))


def save_span(ev: dict[str, Any]) -> list[Any]:
    """One save as a span of its own."""
    return [ev["ts_wall"], ev["ts_wall"], {str(ev["payload"].get("action") or "modified"): 1}]


def latest(events: Iterable[dict[str, Any]]) -> dict[str, Any]:
    return max(events, key=lambda e: (_instant(e.get("ts_wall")) or 0.0,
                                      str(e.get("event_id") or "")))


class FileRow(NamedTuple):
    """One file on one day. ``spans`` is None when the stored record is damaged."""
    saves: int
    spans: list[list[Any]] | None
    last: dict[str, Any] | None


class FolderRow(NamedTuple):
    saves: int
    first: str
    last: str


class CountsDiffer(StoreError):
    """A day file and the database tell different stories about how often a file was saved."""

    def __init__(self) -> None:
        super().__init__("its counts of file saves do not fit those in the database")


class Summary(NamedTuple):
    """A line of an exported day file (``file_events``, ``folder_event``) that already
    stands for several saves."""
    folder: bool
    name: str                   # the path, or the folder
    span: list[Any]             # [start, end, {action: count}]
    last: dict[str, Any]        # its latest save, as far as the line still tells


def summary_of(ev: dict[str, Any]) -> Summary | None:
    """What an exported line stands for; None for a single save or anything else."""
    if not str(ev.get("event_id") or "").startswith(_SUMMARY) or not is_countable_save(ev):
        return None
    payload = ev["payload"]
    count, start, end = payload.get("saves"), ev["ts_wall"], payload.get("until")
    if type(count) is not int or count < 1 or (_instant(end) or 0) < (_instant(start) or 0):
        return None
    name = _text(payload["path"])
    if payload.get("folder") is True:
        return Summary(True, "" if name == "." else name, [start, end, {"": count}], ev)
    actions = payload.get("actions")
    if not (isinstance(actions, dict) and all(type(n) is int for n in actions.values())
            and sum(actions.values()) == count):
        actions = {str(payload.get("action") or "modified"): count}
    single = {k: v for k, v in payload.items() if k not in ("saves", "actions", "until")}
    return Summary(False, name, [start, end, actions],
                   {**ev, "ts_wall": end, "payload": single})


def _saves_in(span: list[Any]) -> int:
    return sum(span[2].values())


def _covers(outer: list[Any], inner: list[Any]) -> bool:
    """Whether everything in ``inner`` can be part of ``outer``."""
    return ((_instant(outer[0]) or 0) <= (_instant(inner[0]) or 0)
            and (_instant(inner[1]) or 0) <= (_instant(outer[1]) or 0)
            and _saves_in(inner) <= _saves_in(outer))


def _touch(a: list[Any], b: list[Any]) -> bool:
    return ((_instant(a[0]) or 0) <= (_instant(b[1]) or 0)
            and (_instant(b[0]) or 0) <= (_instant(a[1]) or 0))


def _fit(have: list[list[Any]], given: list[list[Any]]
         ) -> tuple[list[list[Any]], list[str]]:
    """``have`` with the stretches of ``given`` it lacks, and what each one was: ``new``,
    ``known`` or ``again``. A stretch cannot say which saves it counted, so one that lies
    within another is taken to be part of it, and one that only partly overlaps another
    raises ``CountsDiffer``: adding it could count twice, leaving it out could lose saves."""
    fates = ["new"] * len(given)
    for i, one in enumerate(given):
        for j, other in enumerate(given):
            if i == j or fates[j] == "again" or not _touch(one, other):
                continue
            if _covers(other, one):
                fates[i] = "again"
                break
            if not _covers(one, other):
                raise CountsDiffer()
    inside: dict[int, int] = {}
    replaced: set[int] = set()
    for i, one in enumerate(given):
        if fates[i] == "again":
            continue
        near = [n for n, span in enumerate(have) if _touch(span, one)]
        around = next((n for n in near if _covers(have[n], one)), None)
        if around is not None:
            fates[i] = "known"
            inside[around] = inside.get(around, 0) + _saves_in(one)
        elif all(_covers(one, have[n]) for n in near) and sum(
                _saves_in(have[n]) for n in near) <= _saves_in(one):
            replaced.update(near)
        else:
            raise CountsDiffer()
    if any(n > _saves_in(have[at]) for at, n in inside.items()) or replaced & inside.keys():
        raise CountsDiffer()
    spans = [span for n, span in enumerate(have) if n not in replaced]
    for one, fate in zip(given, fates):
        if fate == "new":
            spans = add_span(spans, one)
    return spans, fates


def add_to_file(row: FileRow | None, given: list[Summary]) -> tuple[FileRow, list[str]]:
    """A file's record with exported lines worked in. Single saves have to be in it first."""
    row = row or FileRow(0, [], None)
    if row.spans is None or (row.saves and row.last is None):
        raise DamagedStore(DAMAGED_DAY)
    spans, fates = _fit(row.spans, [s.span for s in given])
    if "new" not in fates:
        return row, fates
    count = row.saves + sum(map(_saves_in, spans)) - sum(map(_saves_in, row.spans))
    lasts = [s.last for s, fate in zip(given, fates) if fate == "new"]
    return FileRow(count, spans, latest(lasts + ([row.last] if row.last else []))), fates


def add_to_folder(row: FolderRow | None, given: list[Summary]) -> tuple[FolderRow, list[str]]:
    """``add_to_file`` for build output, which has one stretch a day."""
    spans, fates = _fit([[row.first, row.last, {"": row.saves}]] if row else [],
                        [s.span for s in given])
    whole = _merge_folder(None, [t for s in spans for t in s[:2]])
    return whole._replace(saves=sum(map(_saves_in, spans))), fates


def add_summaries(files: dict[str, FileRow], folders: dict[str, FolderRow],
                  given: list[Summary]) -> list[str]:
    """Work every exported line of a day into its records, in place. What each one was, in
    order. Raises ``CountsDiffer`` or ``DamagedStore``."""
    fates = [""] * len(given)
    by_name: dict[tuple[bool, str], list[int]] = {}
    for i, one in enumerate(given):
        by_name.setdefault((one.folder, one.name), []).append(i)
    for (folder, name), at in by_name.items():
        rows, add = (folders, add_to_folder) if folder else (files, add_to_file)
        rows[name], got = add(rows.get(name), [given[i] for i in at])
        for i, fate in zip(at, got):
            fates[i] = fate
    return fates


def _merge_file(old: FileRow | None, saves: list[dict[str, Any]]) -> FileRow:
    count, spans, last = old or (0, [], None)
    spans = spans or []
    for ev in saves:
        spans = add_span(spans, save_span(ev))
    return FileRow(count + len(saves), spans, latest(saves + ([last] if last else [])))


def _merge_folder(old: FolderRow | None, times: list[str]) -> FolderRow:
    def key(t: str) -> tuple[float, str]:
        return (_instant(t) or 0.0, t)

    every = times + ([old.first, old.last] if old else [])
    return FolderRow((old.saves if old else 0) + len(times), min(every, key=key),
                     max(every, key=key))


class DayRows(NamedTuple):
    """What the database holds for one day. An event is None when its record is damaged."""
    events: list[tuple[int, str | None, dict[str, Any] | None]]    # row, event id, event
    files: dict[str, FileRow]
    folders: dict[str, FolderRow]

    @property
    def empty(self) -> bool:
        return not (self.events or self.files or self.folders)

    @property
    def broken(self) -> set[str]:
        """The files whose record is damaged."""
        return {path for path, row in self.files.items()
                if row.spans is None or row.last is None}

    @property
    def damaged(self) -> bool:
        return bool(self.broken) or any(ev is None for _, _, ev in self.events)


class Known(NamedTuple):
    """Which of some events the database already accounts for."""
    stored: dict[str, str]      # event id -> the day it is stored under
    counted: set[bytes]         # saves already in a summary
    forgotten: set[bytes]


class OldEvent(NamedTuple):
    """One line of an old day file, ready to be stored."""
    mark: bytes                 # ``fingerprint`` of the line as it was
    event: dict[str, Any]       # what is to be stored; only a countable save may lack an id
    was: str = ""               # the line's content, when it had no id and got one


class ImportedDay(NamedTuple):
    """What ``import_day`` did. ``what`` says it for every line, in order: ``new``,
    ``known`` (stored before), ``again`` (the same event earlier in the file),
    ``forgotten`` or ``elsewhere`` (stored under another day, and left there)."""
    what: list[str]
    before: DayRows
    after: DayRows
    size_before: int


@contextmanager
def _transaction(conn: sqlite3.Connection) -> Iterator[None]:
    """One all-or-nothing write. The write lock is taken at the start, so two programs
    queue instead of failing half way."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
        conn.execute("COMMIT")
    except BaseException:
        try:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise


def _size(path: Path) -> int:
    """0 when there is no such file. Asked once: a side file goes when the last program
    using the database closes, which can be right after someone saw it there."""
    try:
        return path.stat().st_size
    except FileNotFoundError:
        return 0


class Database:
    """The one connection a program holds to ``data/throughlog.db``.

    Opened on first use, so building one costs nothing and creates nothing.

    ``add_event`` is for capture. It never raises for a database problem: what cannot be
    written is put in the file of waiting events (``waiting.py``), moved over as soon as
    the database works, and ``health`` says so. Only when that file cannot be written
    either does it wait in memory. An event is on disk when ``add_event`` returns, except
    a file save, which may wait ``GROUP_SEC`` so that a build writing thousands of files
    costs a few writes. ``write_events`` is for bulk work: one transaction, all or nothing,
    and it raises.

    Events are moved over in one transaction and only then taken out of the file. A crash
    in between leaves them in both, which costs nothing: they are known by their ids.

    **Delivery.** The same event id any number of times is one event (the copy
    ``timeline._prefer`` picks) or one counted save (the first copy). Events without an id
    cannot be told apart and are all kept; saves without one are told apart by content.
    Something forgotten stays forgotten however often it is delivered.
    """

    def __init__(self, path: str | Path, *, readonly: bool = False,
                 group_sec: float = GROUP_SEC, busy_sec: float = BUSY_SEC,
                 retry_sec: float = RETRY_SEC,
                 log: Callable[[str], None] | None = None) -> None:
        self.path = Path(path)
        self.readonly = readonly
        self.group_sec, self.busy_sec, self.retry_sec = group_sec, busy_sec, retry_sec
        self._log = log or (lambda text: print(text, file=sys.stderr))
        self._logged: set[str] = set()
        self._conn: sqlite3.Connection | None = None
        self._lock = threading.RLock()          # the connection
        self._queue_lock = threading.Lock()     # what is waiting to be written
        self._pending: deque[dict[str, Any]] = deque()
        self._health_rows: dict[str, tuple[str, str, str]] = {}
        self.waiting = waiting_beside(self.path)
        self.spoiled = damaged_beside(self.path)
        self._claimed = False                   # the file of waiting events is restricted
        self._next_try = 0.0                    # the database
        self._next_file = 0.0                   # the file of waiting events
        self._error = ""
        self._file_error = ""                   # set while events are only in memory
        self._warning = ""
        self._lost = 0
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def __enter__(self) -> "Database":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # -- opening ------------------------------------------------------------ #
    def _connect(self) -> sqlite3.Connection:
        """The open connection. Raises ``StoreError``; changes nothing it refuses."""
        if self._conn is not None:
            return self._conn
        side = [Path(f"{self.path}{end}") for end in ("-wal", "-shm")]
        try:
            wal_size, size = _size(side[0]), _size(self.path)
        except OSError as exc:
            raise StoreError(f"the database cannot be opened ({type(exc).__name__})") from exc
        if wal_size and not size:
            # SQLite would treat this as a new database and delete the side file, with
            # whatever a crash left in it.
            raise DamagedStore(
                f"the database file is missing or empty, but {side[0].name} still holds "
                "data. Both were left as they are.")
        conn = None
        try:
            if self.readonly:
                if not size:
                    raise NotReady("there is no database yet")
            elif not size:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                self._claim(self.path)
            ours = self._refuse_foreign()
            if self._uses_side_files():
                # Made here first, closed to others, so SQLite never makes them open.
                # Until the file is known to be ours, those already there are left alone.
                for f in side:
                    if ours or not f.exists():
                        self._claim(f)
            conn = sqlite3.connect(
                f"{self.path.absolute().as_uri()}?mode={'ro' if self.readonly else 'rw'}",
                uri=True, timeout=self.busy_sec, isolation_level=None,
                check_same_thread=False)
            conn.execute("PRAGMA temp_store = MEMORY")   # no captured text in temp files
            if not self._is_ours(conn):
                if self.readonly:
                    raise NotReady("the database is still being created")
                self._create(conn)
            if not self.readonly:
                conn.execute("PRAGMA synchronous = FULL")    # each write reaches the disk
                conn.execute("PRAGMA secure_delete = ON")    # and deleted text leaves it
            for f in (self.path, *side):
                if f.exists():
                    self._restrict(f)
        except (sqlite3.Error, OSError) as exc:
            if conn is not None:
                conn.close()
            raise (_translate(exc) if isinstance(exc, sqlite3.Error) else StoreError(
                f"the database cannot be opened ({type(exc).__name__})")) from exc
        except StoreError:
            if conn is not None:
                conn.close()
            raise
        self._conn = conn
        return conn

    def _refuse_foreign(self) -> bool:
        """Turn away a file that says it is not ours before anything next to it is
        touched. True when it says it is ours; False when it does not say, because the
        answer is still in its side file. ``_is_ours`` decides that once it is open."""
        with open(self.path, "rb") as f:
            head = f.read(105)
        if head[:15] != b"SQLite format 3" or len(head) < 105:
            return False
        version, app = (int.from_bytes(head[i:i + 4], "big") for i in (60, 68))
        has_tables = head[103:105] != b"\0\0"
        if app != _APPLICATION_ID and (app or version or has_tables):
            raise StoreError(_FOREIGN)
        if app == _APPLICATION_ID and version > FORMAT_VERSION:
            raise NewerFormat(_NEWER)
        return app == _APPLICATION_ID

    def _uses_side_files(self) -> bool:
        with open(self.path, "rb") as f:
            head = f.read(20)
        return head[:15] == b"SQLite format 3" and head[18:19] == b"\x02"

    def _claim(self, path: Path) -> None:
        """Create ``path`` empty and restricted, unless it exists."""
        try:
            os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600))
        except FileExistsError:
            pass
        self._restrict(path)

    def _restrict(self, path: Path) -> None:
        problem = ownerfile.restrict(path)
        if problem and path.exists():       # a side file can vanish as another program closes
            self._warning = ("other accounts on this computer may be able to read the "
                             f"database: {problem}")
            self._say(self._warning)

    @staticmethod
    def _is_ours(conn: sqlite3.Connection) -> bool:
        """True for our format, False for an empty file. Anything else is refused."""
        # One statement, so another program finishing the creation cannot fall between.
        app, version, tables = conn.execute(
            "SELECT (SELECT application_id FROM pragma_application_id),"
            " (SELECT user_version FROM pragma_user_version),"
            " (SELECT count(*) FROM sqlite_master)").fetchone()
        if app == 0 and version == 0 and tables == 0:
            return False
        if app != _APPLICATION_ID:
            raise StoreError(_FOREIGN)
        if version > FORMAT_VERSION:
            raise NewerFormat(_NEWER)
        return True

    def _create(self, conn: sqlite3.Connection) -> None:
        deadline = time.monotonic() + self.busy_sec
        while True:
            try:
                # Not covered by SQLite's own waiting when two programs do it at once.
                conn.execute("PRAGMA journal_mode = WAL")
                break
            except sqlite3.OperationalError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.02)
        with _transaction(conn):
            if self._is_ours(conn):         # another program got here first
                return
            for statement in _SCHEMA:
                conn.execute(statement)
            conn.execute(f"PRAGMA application_id = {_APPLICATION_ID}")
            conn.execute(f"PRAGMA user_version = {FORMAT_VERSION}")

    def _disconnect(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            except sqlite3.Error:
                pass
            self._conn = None

    # -- writing ------------------------------------------------------------ #
    def add_event(self, ev: dict[str, Any]) -> None:
        """Store one gated event. Only the bus may call this."""
        _dump(ev)                           # an unstorable event fails here, alone
        with self._queue_lock:
            if len(self._pending) >= MAX_PENDING:
                self._lost += 1
            else:
                self._pending.append(ev)
            waiting = len(self._pending)
        self._start_timer()
        if ev.get("type") != "FILE_CHANGE" or waiting >= GROUP_MAX:
            self._flush_unless_resting()

    def set_aside(self, ev: dict[str, Any], problem: str) -> None:
        """For the bus, when ``add_event`` failed in a way nobody foresaw: the event waits
        in the file. If it got as far as the queue too, its id makes the two one."""
        try:
            with self._lock:
                kept = self._keep([ev])
        except Exception:               # an event that cannot be written down at all
            kept = False
        self.report(problem, lost=0 if kept else 1)

    def write_events(self, events: Iterable[dict[str, Any]]) -> None:
        """Store many gated events in one transaction, or raise ``StoreError``."""
        self._write(list(events), {})

    def flush(self) -> bool:
        """Write everything waiting, now. True when nothing is left, here or in the file."""
        with self._lock:
            with self._queue_lock:
                events, health = list(self._pending), dict(self._health_rows)
            if not events and not health and not self.waiting.size():
                return True
            try:
                try:
                    self._write(events, health)
                except StoreError:
                    raise
                except Exception:           # one event nobody foresaw must not hold up
                    self._write_singly(events, health)      # everything queued behind it
                else:
                    self._written(len(events), health)
                self._next_try, self._file_error = 0.0, ""
                if not self._move_over():
                    return False
            except StoreError as exc:
                self._next_try = time.monotonic() + self.retry_sec
                self._set_aside(str(exc))
                return False
            self._error = ""
            self._logged.clear()            # the same problem later is news again
            if self._warning:
                self._logged.add(self._warning)
            return True

    def drain(self) -> str:
        """``flush`` for whoever is about to remove or copy captured data and must not miss
        what is still waiting. "" when nothing is, else why."""
        with self._lock:
            self._next_file = 0.0
            return "" if self.flush() else self.health()["error"]

    def _move_over(self) -> bool:
        """Store what waits in the file. Raises ``StoreError``; the file is then as it was.
        A problem with the file itself says nothing about the database, so new events go on
        being stored and only this is left alone for a while."""
        if not self.waiting.size():
            return True
        if time.monotonic() < self._next_file:
            return False
        try:
            with self.waiting.taken() as batch:
                events, problems = [(raw, parse_line(raw)) for raw in batch.lines], []
                try:
                    self._write([ev for _, ev in events if ev is not None], {})
                except StoreError:
                    raise
                except Exception:
                    for raw, ev in events:
                        if ev is not None and (problem := self._refused(ev)):
                            batch.keep.append(raw)
                            problems.append(problem)
                if damaged := [raw for raw, ev in events if ev is None]:
                    try:
                        self._put_by(damaged)
                    except OSError as exc:
                        batch.keep += damaged
                        problems.append(f"damaged, and {self.spoiled.path.name} cannot be "
                                        f"written ({exc.strerror or exc})")
            if not batch.keep:
                return True
            self._error = f"{len(batch.keep)} events could not be stored: {problems[0]}"
        except OSError as exc:
            self._error = (f"the events in {self.waiting.path.name} cannot be moved into the "
                           f"database ({exc.strerror or exc})")
        self._next_file = time.monotonic() + self.retry_sec
        self._say(self._error)
        return False

    def _put_by(self, damaged: list[bytes]) -> None:
        """Keep lines nobody can read, each with today's date: it is of no later day."""
        there = {_spoiled_line(line)[1] for line in self.spoiled.lines()}
        lines = set(damaged)
        if not self.spoiled.path.exists():
            self._claim(self.spoiled.path)
        today = datetime.now().strftime("%Y%m%d ").encode()

        def newer(line: bytes) -> bytes | None:
            """The same line once more may be of any day up to now."""
            last, raw = _spoiled_line(line)
            return today + raw if raw in lines and last < today.decode().strip() else None
        self.spoiled.change(newer)
        self.spoiled.append([today + raw for raw in dict.fromkeys(damaged)
                             if raw not in there])
        self._say(self._spoiled_text())

    def _spoiled_text(self) -> str:
        """Asked of the file, so it is still said after a restart."""
        try:
            n = len(self.spoiled.lines()) if self.spoiled.size() else 0
        except OSError:
            return f"{self.spoiled.path.name} could not be read"
        return "" if not n else (
            f"{n} damaged record(s) could not be read. They are kept in "
            f"{self.spoiled.path.name}; delete that file when you do not need them")

    def _refused(self, ev: dict[str, Any]) -> str:
        """Store one event. "" or why that failed in a way nobody foresaw."""
        try:
            self._write([ev], {})
        except StoreError:
            raise
        except Exception as exc:
            return f"unexpected {type(exc).__name__}"
        return ""

    def _set_aside(self, problem: str) -> None:
        """Put what is queued in the file, because the database fails with ``problem``."""
        with self._queue_lock:
            events = list(self._pending)
        if events and self._keep(events):
            self._written(len(events), {})
        self.report(problem)

    def _keep(self, events: list[dict[str, Any]]) -> bool:
        """Add events to the file. False when it cannot be written either."""
        if self._file_error and time.monotonic() < self._next_file:
            return False
        try:
            path = self.waiting.path
            if not self._claimed or not path.exists():
                path.parent.mkdir(parents=True, exist_ok=True)
                self._claim(path)
                self._claimed = True
            # Without an id an event could not be told from its copy after a crash.
            self.waiting.append([_dump(
                ev if ev.get("event_id") or is_countable_save(ev)
                else {**ev, "event_id": f"waiting-{uuid.uuid4().hex}"}).encode("utf-8")
                for ev in events])
        except OSError as exc:
            self._file_error = exc.strerror or str(exc)
            self._next_file = time.monotonic() + self.retry_sec
            return False
        self._file_error = ""
        return True

    def _written(self, events: int, health: dict[str, tuple[str, str, str]]) -> None:
        """Take off the queue what is on disk now, or never will be."""
        with self._queue_lock:
            for _ in range(events):
                self._pending.popleft()
            for source, row in health.items():
                if self._health_rows.get(source) == row:
                    del self._health_rows[source]

    def _write_singly(self, events: list[dict[str, Any]],
                      health: dict[str, tuple[str, str, str]]) -> None:
        """Each leaves the queue as it is written: if the database fails half way, the
        rest is retried and nothing already stored is stored again."""
        for ev in events:
            problem = self._refused(ev)
            if problem and not self._keep([ev]):
                self.report(problem, lost=1)
            self._written(1, {})
        self._write([], health)
        self._written(0, health)

    def _flush_unless_resting(self) -> None:
        with self._lock:
            # Asked with the lock held: whoever had it may have just found the database
            # busy, and each thread finding out the same would hold up capture.
            if time.monotonic() >= self._next_try:
                self.flush()
            elif self._pending:
                self._set_aside(self._error)

    def _start_timer(self) -> None:
        with self._queue_lock:
            if self._thread is not None:
                return
            self._stop.clear()
            self._thread = threading.Thread(target=self._run, name="store", daemon=True)
            self._thread.start()

    def _run(self) -> None:
        while not self._stop.wait(self.group_sec):
            try:
                self._flush_unless_resting()
            except Exception as exc:        # the timer must outlive any surprise
                self.report(type(exc).__name__)

    def _write(self, events: list[dict[str, Any]],
               health: dict[str, tuple[str, str, str]]) -> None:
        repaired = False
        with self._writing() as conn:
            files: dict[tuple[str, str], list[dict[str, Any]]] = {}
            folders: dict[tuple[str, str], list[str]] = {}
            for ev in events:
                day, mark = _text(day_of(ev.get("ts_wall"))), fingerprint(ev)
                if conn.execute("SELECT 1 FROM forgotten WHERE id = ?", (mark,)).fetchone():
                    continue
                if not is_countable_save(ev):
                    repaired |= bool(self._put_event(conn, ev, day,
                                                     _instant(ev.get("ts_wall"))))
                    continue
                if not conn.execute("INSERT OR IGNORE INTO save_ids VALUES (?, ?)",
                                    (mark, day)).rowcount:
                    continue
                folder = folder_of(ev)
                if folder is not None:
                    folders.setdefault((day, folder), []).append(ev["ts_wall"])
                else:
                    files.setdefault((day, _text(ev["payload"]["path"])), []).append(ev)
            for (day, path), saves in files.items():
                repaired |= self._put_file(conn, day, path, saves)
            for (day, folder), times in folders.items():
                self._put_folder(conn, day, folder, times)
            for source, (status, detail, now) in health.items():
                conn.execute(
                    "INSERT INTO source_health VALUES (:source, :status, :detail, :now, :now)"
                    " ON CONFLICT (source) DO UPDATE SET"
                    " since = iif(status = :status AND detail = :detail, since, :now),"
                    " status = :status, detail = :detail, updated = :now",
                    {"source": source, "status": status, "detail": detail, "now": now})
        if repaired:
            self._warning = _REPAIRED
            self._say(_REPAIRED)

    def import_day(self, day: str, lines: list[OldEvent],
                   check: Callable[[ImportedDay], None]) -> int:
        """Store one old day file under its own day, for ``importer.py`` only. Returns the
        day's new ``day_size``.

        One transaction: ``check`` looks at the result before it becomes real, and when it
        raises, nothing was changed. From here on readers use the database for this day."""
        what: list[str] = []
        seen: set[bytes] = set()
        files: dict[str, list[dict[str, Any]]] = {}
        folders: dict[str, list[str]] = {}
        summaries: dict[int, Summary] = {}
        with self._writing() as conn:
            before, size_before = self.day_rows(day), self.day_size(day)
            loose: dict[str, list[int]] = {}
            for row, eid, ev in before.events:
                if not eid and ev is not None:
                    loose.setdefault(_dump(ev), []).append(row)
            for mark, ev, was in lines:
                own = fingerprint(ev)
                if conn.execute("SELECT 1 FROM forgotten WHERE id IN (?, ?)",
                                (mark, own)).fetchone():
                    what.append("forgotten")
                    continue
                if (summary := summary_of(ev)) is not None:
                    summaries[len(what)] = summary
                    what.append("")
                    continue
                again = (mark if is_countable_save(ev) else own) in seen
                seen.add(mark if is_countable_save(ev) else own)
                if is_countable_save(ev):
                    new = conn.execute("INSERT OR IGNORE INTO save_ids VALUES (?, ?)",
                                       (mark, day)).rowcount
                    what.append("new" if new else "again" if again else "known")
                    if new:
                        folder = folder_of(ev)
                        if folder is not None:
                            folders.setdefault(folder, []).append(ev["ts_wall"])
                        else:
                            files.setdefault(_text(ev["payload"]["path"]), []).append(ev)
                    continue
                at = _instant(ev.get("ts_wall"))
                found = conn.execute("SELECT day FROM events WHERE event_id = ?",
                                     (_text(ev["event_id"]),)).fetchone()
                if found is not None and found[0] != day:
                    what.append("elsewhere")
                elif found is None and loose.get(was):
                    # Captured without an id into both places: the same event, now named.
                    conn.execute("UPDATE events SET event_id = ?, body = ? WHERE id = ?",
                                 (_text(ev["event_id"]), _dump(ev), loose[was].pop()))
                    what.append("known")
                else:
                    self._put_event(conn, ev, day, at)
                    what.append("new" if found is None else "again" if again else "known")
            for path, saves in files.items():
                self._put_file(conn, day, path, saves)
            for folder, times in folders.items():
                self._put_folder(conn, day, folder, times)
            if summaries:
                rows = self.day_rows(day)
                fates = add_summaries(rows.files, rows.folders, list(summaries.values()))
                for (at, one), fate in zip(summaries.items(), fates):
                    what[at] = fate
                    if fate == "new" and one.folder:
                        conn.execute("INSERT OR REPLACE INTO folder_counts VALUES (?, ?, ?, ?, ?)",
                                     (day, one.name, *rows.folders[one.name]))
                    elif fate == "new":
                        self.set_file(day, one.name, rows.files[one.name])
            conn.execute("INSERT OR IGNORE INTO save_ids VALUES (?, ?)",
                         (_imported_mark(day), day))
            check(ImportedDay(what, before, self.day_rows(day), size_before))
            return self.day_size(day)

    @contextmanager
    def _writing(self) -> Iterator[sqlite3.Connection]:
        """One transaction on this connection, with SQLite's errors turned into ours."""
        with self._lock:
            if self.readonly:
                raise StoreError("the database was opened for reading only")
            conn = self._connect()
            try:
                with _transaction(conn):
                    yield conn
            except sqlite3.Error as exc:
                problem = _translate(exc)
                if isinstance(problem, DamagedStore):
                    self._disconnect()      # look at the file afresh next time
                raise problem from exc

    @staticmethod
    def _put_event(conn: sqlite3.Connection, ev: dict[str, Any], day: str,
                   at: float | None) -> bool:
        """True when it took the place of a damaged record."""
        eid = _text(ev.get("event_id") or "") or None       # NULL never clashes
        row = (day, _text(ev.get("type") or ""), at, _dump(ev), eid)
        old = conn.execute("SELECT body FROM events WHERE event_id = ?", (eid,)).fetchone()
        if old is None:
            conn.execute("INSERT INTO events (day, type, ts, body, event_id)"
                         " VALUES (?, ?, ?, ?, ?)", row)
            return False
        stored = _load_event(old[0])
        if stored is None or _prefer(ev, stored):
            conn.execute("UPDATE events SET day = ?, type = ?, ts = ?, body = ?"
                         " WHERE event_id = ?", row)
        return stored is None

    @staticmethod
    def _put_file(conn: sqlite3.Connection, day: str, path: str,
                  saves: list[dict[str, Any]]) -> bool:
        """True when the record there was damaged. Its count is kept, its times are not."""
        found = conn.execute("SELECT saves, spans, last_event FROM file_days"
                             " WHERE day = ? AND path = ?", (day, path)).fetchone()
        old = FileRow(found[0], _load_spans(found[1]), _load_event(found[2])) if found else None
        new = _merge_file(old, saves)
        conn.execute("INSERT OR REPLACE INTO file_days VALUES (?, ?, ?, ?, ?)",
                     (day, path, new.saves, _dump(new.spans), _dump(new.last)))
        return old is not None and (old.spans is None or old.last is None)

    @staticmethod
    def _put_folder(conn: sqlite3.Connection, day: str, folder: str,
                    times: list[str]) -> None:
        found = conn.execute("SELECT saves, first, last FROM folder_counts"
                             " WHERE day = ? AND folder = ?", (day, folder)).fetchone()
        conn.execute("INSERT OR REPLACE INTO folder_counts VALUES (?, ?, ?, ?, ?)",
                     (day, folder, *_merge_folder(FolderRow(*found) if found else None, times)))

    # -- removing ----------------------------------------------------------- #
    @contextmanager
    def editing(self) -> Iterator["Database"]:
        """One transaction for reading and changing what is stored, so nothing arrives in
        between. Raises ``StoreError``; then nothing was changed."""
        with self._writing():
            yield self

    def remember_forgotten(self, marks: Iterable[bytes]) -> None:
        with self._writing_already() as conn:
            conn.executemany("INSERT OR IGNORE INTO forgotten VALUES (?)",
                             [(m,) for m in marks])

    def remove_events(self, rows: Iterable[int], ids: Iterable[str] = ()) -> None:
        """By row, and by event id for copies stored under another day."""
        with self._writing_already() as conn:
            conn.executemany("DELETE FROM events WHERE id = ?", [(r,) for r in rows])
            conn.executemany("DELETE FROM events WHERE event_id = ?",
                             [(_text(i),) for i in ids])

    def replace_events(
            self, changes: Iterable[tuple[int, dict[str, Any], dict[str, Any]]]) -> int:
        """``(row, old, new)``: put ``new`` where ``old`` still is, and say how many were.
        Filled up with spaces to the old length, so the day does not count as changed and
        is not written into the journal a second time."""
        done = 0
        with self._writing_already() as conn:
            for row, old, new in changes:
                found = conn.execute("SELECT body FROM events WHERE id = ?", (row,)).fetchone()
                if found is None or _load_event(found[0]) != old:
                    continue
                conn.execute("UPDATE events SET body = ? WHERE id = ?",
                             (_dump(new).ljust(len(found[0])), row))
                done += 1
        return done

    def set_file(self, day: str, path: str, row: FileRow | None) -> None:
        """Replace one file's record for a day, or remove it."""
        with self._writing_already() as conn:
            conn.execute("DELETE FROM file_days WHERE day = ? AND path = ?", (day, path))
            if row is not None:
                conn.execute("INSERT INTO file_days VALUES (?, ?, ?, ?, ?)",
                             (day, path, row.saves, _dump(row.spans), _dump(row.last)))

    def remove_folder(self, day: str, folder: str) -> None:
        with self._writing_already() as conn:
            conn.execute("DELETE FROM folder_counts WHERE day = ? AND folder = ?",
                         (day, folder))

    def remove_day(self, day: str) -> None:
        """Everything captured on a day. What was forgotten stays on record as forgotten."""
        with self._writing_already() as conn:
            for table in ("events", "file_days", "folder_counts", "save_ids"):
                conn.execute(f"DELETE FROM {table} WHERE day = ?", (day,))

    @contextmanager
    def _writing_already(self) -> Iterator[sqlite3.Connection]:
        if self._conn is None or not self._conn.in_transaction:
            raise StoreError("changes to stored data belong inside editing()")
        yield self._conn

    def clean_up(self) -> str:
        """Make sure deleted text is in none of the database's files. Returns "" or what is
        still in the way. ``secure_delete`` already overwrites it in place; this rewrites
        the file without its empty pages and empties the write-ahead file, which still
        holds earlier copies of the pages."""
        deadline = time.monotonic() + self.busy_sec
        with self._lock:
            try:
                conn = self._connect()
                try:
                    conn.execute("VACUUM")
                except sqlite3.OperationalError:
                    pass                    # busy or no room: overwritten in place already
                while conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]:
                    if time.monotonic() >= deadline:
                        return "another program is still reading the database"
                    time.sleep(0.05)
            except (sqlite3.Error, StoreError) as exc:
                return str(_translate(exc) if isinstance(exc, sqlite3.Error) else exc)
        return ""

    def save_source_health(self, states: dict[str, tuple[str, str]], *,
                           now: str | None = None) -> None:
        """``{source: (status, detail)}``, written with the next group. Not captured data."""
        now = now or datetime.now().astimezone().isoformat(timespec="seconds")
        with self._queue_lock:
            for source, (status, detail) in states.items():
                self._health_rows[_text(source)] = (_text(status), _text(detail), now)
        self._start_timer()

    def save_day_results(self, records: dict[str, dict[str, Any]]) -> None:
        """What became of each day (``daystatus``), one row per day. Raises. The journal
        writes a day as ``YYYY-MM-DD``; here it is ``YYYYMMDD``, as in every other table."""
        with self._writing() as conn:
            conn.executemany(
                "INSERT OR REPLACE INTO day_results VALUES (?, ?, ?)",
                [(day.replace("-", ""), _text(rec.get("status") or ""), _dump(rec))
                 for day, rec in records.items()])

    def add_journal_mark(self) -> str:
        """A new mark. Raises. Call it after reading the days that are to be written: then
        a database that knows the mark has everything they were written from."""
        mark = secrets.token_hex(8)
        with self._writing() as conn:
            conn.execute(_MARKS)            # a database made before there were marks
            conn.execute("INSERT INTO journal_marks (mark) VALUES (?)", (mark,))
        return mark

    def save_model_send(self, send: dict[str, Any], row_id: int | None = None) -> int:
        """Add a send, or fill in the row ``row_id``. Raises. See ``SendLog``."""
        values = tuple(_text(send.get(k) or "") for k in ("label", "model", "host")) + tuple(
            int(send.get(k) or 0) for k in
            ("bytes", "attempts", "prompt_tokens", "completion_tokens")) + (
            _text(send.get("result") or NO_REPLY),)
        with self._writing() as conn:
            if row_id is not None:
                conn.execute(
                    "UPDATE model_sends SET label = ?, model = ?, host = ?, bytes = ?,"
                    " attempts = ?, prompt_tokens = ?, completion_tokens = ?, result = ?"
                    " WHERE id = ?", (*values, row_id))
                return row_id
            now = datetime.now().astimezone().isoformat(timespec="seconds")
            return int(conn.execute(
                "INSERT INTO model_sends (time, label, model, host, bytes, attempts,"
                " prompt_tokens, completion_tokens, result) VALUES (?,?,?,?,?,?,?,?,?)",
                (now, *values)).lastrowid or 0)

    # -- state -------------------------------------------------------------- #
    def report(self, problem: str, *, lost: int = 0) -> None:
        """Remember a failure and say it once, not once per event."""
        self._error = problem
        self._lost += lost
        self._say(f"not recording to the database: {problem.rstrip('.')}. " + (
            f"Events are held in memory only ({self._file_error})." if self._file_error else
            f"Events are kept in {self.waiting.path.name} until it works."))

    def _say(self, text: str) -> None:
        if text in self._logged:
            return
        self._logged.add(text)
        try:
            self._log(f"[tl] {text}")
        except Exception:
            pass                            # no console (pythonw): `health` still says it

    def health(self) -> dict[str, Any]:
        """``pending`` events are in memory only, ``waiting`` is the size of the file with
        those the database could not take, and ``lost`` counts events nothing holds.
        ``warning`` also names records that are kept but that nobody can read."""
        error = self._error
        if error and self._file_error:
            error = f"{error.rstrip('.')}. Events are held in memory only"
        warning = ". ".join(filter(None, (self._warning, self._spoiled_text())))
        return {"ok": not error, "error": error, "warning": warning,
                "pending": len(self._pending), "waiting": self.waiting.size(),
                "lost": self._lost}

    def close(self) -> None:
        """Write what is waiting and let go of the file. Using it again reopens it."""
        with self._queue_lock:
            thread, self._thread = self._thread, None
        self._stop.set()
        if thread is not None and thread is not threading.current_thread():
            thread.join()
        with self._lock:
            if not self.readonly:
                self.flush()
            self._disconnect()

    # -- reading ------------------------------------------------------------ #
    def _conn_for_read(self) -> sqlite3.Connection:
        return self._connect()

    def _rows(self, sql: str, args: Any = ()) -> list[tuple[Any, ...]]:
        with self._lock:
            try:
                return self._conn_for_read().execute(sql, args).fetchall()
            except sqlite3.Error as exc:
                self._disconnect()
                raise _translate(exc) from exc

    def days(self) -> list[str]:
        """Every day that holds anything captured, oldest first."""
        return [r[0] for r in self._rows(
            "SELECT day FROM events UNION SELECT day FROM file_days"
            " UNION SELECT day FROM folder_counts ORDER BY 1")]

    def texts(self, day: str) -> Iterator[tuple[str, dict[str, Any] | None]]:
        """Everything readable that is stored for a day, record by record, for the audit:
        ``(text, event or None when it is not a readable event)``."""
        for (body,) in self._rows("SELECT body FROM events WHERE day = ? ORDER BY id", (day,)):
            yield _text(body), _load_event(body)
        for path, spans, last in self._rows(
                "SELECT path, spans, last_event FROM file_days WHERE day = ?", (day,)):
            yield json.dumps({"path": _text(path)}, ensure_ascii=False), None
            yield _text(spans), None
            yield _text(last), _load_event(last)
        for (folder,) in self._rows("SELECT folder FROM folder_counts WHERE day = ?", (day,)):
            yield json.dumps({"path": _text(folder)}, ensure_ascii=False), None

    def commit_ids(self) -> set[str]:
        """The ids of every commit recorded here."""
        return {r[0] for r in self._rows(
            "SELECT event_id FROM events WHERE event_id GLOB 'gitc-*'")}

    def day_counts(self) -> dict[str, dict[str, int]]:
        """``{day: {event type: how many}}``, each file save counted as one."""
        out: dict[str, dict[str, int]] = {}
        for day, kind, n in self._rows(
                "SELECT day, type, count(*) FROM events GROUP BY 1, 2 UNION ALL"
                " SELECT day, 'FILE_CHANGE', sum(saves) FROM file_days GROUP BY 1 UNION ALL"
                " SELECT day, 'FILE_CHANGE', sum(saves) FROM folder_counts GROUP BY 1"
                " ORDER BY 1"):
            counts = out.setdefault(day, {})
            counts[kind] = counts.get(kind, 0) + n
        return out

    def events(self, day: str | None = None) -> Iterator[dict[str, Any]]:
        """Whole events in the order they arrived (``timeline.reconcile`` gives the real
        order), one day in memory at a time. File saves are in ``file_days``."""
        for d in [day] if day is not None else self.days():
            for (body,) in self._rows("SELECT body FROM events WHERE day = ? ORDER BY id",
                                      (d,)):
                yield _load(body)

    def file_days(self, day: str) -> list[dict[str, Any]]:
        """Per file: path, saves, spans (start, end, actions) and the latest save whole."""
        return [{"path": path, "saves": saves,
                 "spans": [{"start": s, "end": e, "actions": a} for s, e, a in _load(spans)],
                 "last_event": _load(last)}
                for path, saves, spans, last in self._rows(
                    "SELECT path, saves, spans, last_event FROM file_days"
                    " WHERE day = ? ORDER BY path", (day,))]

    def folder_counts(self, day: str) -> list[dict[str, Any]]:
        """Build output and editor scratch: how many saves per folder, first and last."""
        return [dict(zip(("folder", "saves", "first", "last"), row)) for row in self._rows(
            "SELECT folder, saves, first, last FROM folder_counts"
            " WHERE day = ? ORDER BY folder", (day,))]

    # What ``Captured`` and ``forget`` read. A damaged record comes back as None instead of
    # raising, so it costs only itself.
    def day_rows(self, day: str) -> DayRows:
        return DayRows(
            [(row, eid, _load_event(body)) for row, eid, body in self._rows(
                "SELECT id, event_id, body FROM events WHERE day = ? ORDER BY id", (day,))],
            {path: FileRow(saves, _load_spans(spans), _load_event(last))
             for path, saves, spans, last in self._rows(
                "SELECT path, saves, spans, last_event FROM file_days"
                " WHERE day = ? ORDER BY path", (day,))},
            {folder: FolderRow(*row) for folder, *row in self._rows(
                "SELECT folder, saves, first, last FROM folder_counts"
                " WHERE day = ? ORDER BY folder", (day,))})

    def known(self, events: list[dict[str, Any]]) -> Known:
        """What the database already has of ``events``."""
        def among(sql: str, values: list[Any]) -> Iterator[tuple[Any, ...]]:
            for i in range(0, len(values), 500):
                part = values[i:i + 500]
                yield from self._rows(sql + f" IN ({','.join('?' * len(part))})", tuple(part))

        marks = list({fingerprint(ev) for ev in events})
        ids = list({_text(ev["event_id"]) for ev in events
                    if ev.get("event_id") and not is_countable_save(ev)})
        return Known(
            dict(among("SELECT event_id, day FROM events WHERE event_id", ids)),
            {r[0] for r in among("SELECT id FROM save_ids WHERE id", marks)},
            {r[0] for r in among("SELECT id FROM forgotten WHERE id", marks)})

    def snapshot(self, day: str, lines: list[dict[str, Any]]) -> tuple[DayRows, Known]:
        """``day_rows`` and ``known`` as of one moment, so an event stored between the two
        cannot be missing from both."""
        with self._lock:
            if self._conn_for_read().in_transaction:
                return self.day_rows(day), self.known(lines)
            self._rows("BEGIN")
            try:
                return self.day_rows(day), self.known(lines)
            finally:
                if self._conn is not None and self._conn.in_transaction:
                    self._conn.execute("COMMIT")

    def marks_in(self, table: str, marks: Iterable[bytes]) -> set[bytes]:
        """Which of ``marks`` are in ``save_ids`` or ``forgotten``."""
        if table not in ("save_ids", "forgotten"):
            raise ValueError(table)
        want = set(marks)
        return want & {bytes(r[0]) for r in self._rows(f"SELECT id FROM {table}")}

    def save_days(self, marks: Iterable[bytes]) -> dict[bytes, str]:
        """The day each of these saves is counted under, for those that are counted."""
        want = set(marks)
        return {bytes(mark): day for mark, day in self._rows("SELECT id, day FROM save_ids")
                if mark in want}

    def is_imported(self, day: str) -> bool:
        """Whether the day's old file was imported here and checked."""
        return bool(self._rows("SELECT 1 FROM save_ids WHERE id = ?", (_imported_mark(day),)))

    def diff_refs(self) -> set[str]:
        """Every hash in a record that names an old diff file."""
        return {m.decode("ascii") for (body,) in self._rows(
                    "SELECT body FROM events WHERE instr(body, '\"diff_ref\"') UNION ALL"
                    " SELECT last_event FROM file_days WHERE instr(last_event, '\"diff_ref\"')")
                for m in _SHA256.findall(body.encode("utf-8"))}

    def day_size(self, day: str) -> int:
        """Bytes of captured data for a day; changes whenever the day does."""
        return int(self._rows(
            "SELECT (SELECT coalesce(sum(length(body)), 0) FROM events WHERE day = :d)"
            " + (SELECT coalesce(sum(length(spans) + length(last_event) + saves), 0)"
            "    FROM file_days WHERE day = :d)"
            " + (SELECT coalesce(sum(saves), 0) FROM folder_counts WHERE day = :d)",
            {"d": day})[0][0])

    def is_forgotten(self, ev: dict[str, Any]) -> bool:
        """For the bus, before it stores an event. Any doubt means no: recording
        something twice is a smaller fault than not recording it."""
        if time.monotonic() < self._next_try or not self._lock.acquire(timeout=0.25):
            return False
        try:
            return bool(self._rows("SELECT 1 FROM forgotten WHERE id = ?", (fingerprint(ev),)))
        except StoreError as exc:
            self._next_try = time.monotonic() + self.retry_sec
            self.report(str(exc))
            return False
        finally:
            self._lock.release()

    def day_results(self) -> dict[str, dict[str, Any]]:
        return {day: _load(rec) for day, rec in self._rows(
            "SELECT day, record FROM day_results ORDER BY day")}

    def journal_marks(self) -> list[str]:
        """Every mark, oldest first; none in a database made before there were marks."""
        if not self._rows("SELECT 1 FROM sqlite_master WHERE name = 'journal_marks'"):
            return []
        return [r[0] for r in self._rows("SELECT mark FROM journal_marks ORDER BY id")]

    def source_health(self) -> dict[str, dict[str, str]]:
        return {r[0]: dict(zip(("status", "detail", "since", "updated"), r[1:]))
                for r in self._rows("SELECT * FROM source_health ORDER BY source")}

    def model_sends(self) -> list[dict[str, Any]]:
        """Every send, oldest first: when, what for, where to, how big, what came back."""
        names = ("time", "label", "model", "host", "bytes", "attempts", "prompt_tokens",
                 "completion_tokens", "result")
        return [dict(zip(names, row)) for row in self._rows(
            f"SELECT {', '.join(names)} FROM model_sends ORDER BY id")]


def open_reader(path: str | Path) -> Database:
    """A connection that cannot write, for everything that only shows or reads data."""
    return Database(path, readonly=True)


# --------------------------------------------------------------------------- #
# Reading a day from both places
# --------------------------------------------------------------------------- #
# Only the latest save of a file is kept whole, so what was read from its commit or diff
# belongs to the span that save is in and to no other.
_OF_ONE_SAVE = ("diff_digest", "diff_ref", "diff_lines", "diff_truncated", "body")


def file_events(day: str, path: str, row: FileRow) -> Iterator[dict[str, Any]]:
    """A file's day as one FILE_CHANGE per span: ``ts_wall`` is when it started, ``until``
    when it ended, ``saves`` how many, ``actions`` how many of each."""
    last = row.last or {"type": "FILE_CHANGE", "payload": {}}
    at = _instant(last.get("ts_wall"))
    for start, end, actions in row.spans or []:
        payload = dict(last.get("payload") or {})
        action = payload.get("action")
        if at is None or not (_instant(start) or 0) <= at <= (_instant(end) or 0):
            payload = {k: v for k, v in payload.items() if k not in _OF_ONE_SAVE}
            action = next(iter(actions)) if len(actions) == 1 else "modified"
        payload.update(path=path, action=action or "modified", saves=sum(actions.values()),
                       actions=actions, until=end)
        yield {**last, "event_id": _summary_id(day, path, start), "ts_wall": start,
               "payload": payload}


def folder_event(day: str, folder: str, row: FolderRow) -> dict[str, Any]:
    return {"event_id": _summary_id(day, folder, "folder"), "ts_wall": row.first,
            "type": "FILE_CHANGE", "source": {"kind": "fs", "adapter": "fs_git"},
            "trust": "validated",
            "payload": {"path": folder or ".", "action": "modified", "generated": True,
                        "folder": True, "saves": row.saves, "until": row.last}}


_SUMMARY = "saves-"


def _summary_id(*parts: str) -> str:
    return _SUMMARY + hashlib.blake2b("\0".join(parts).encode("utf-8", "replace"),
                                      digest_size=8).hexdigest()


def stretch_mark(day: str, name: str, start: str) -> bytes:
    """The ``fingerprint`` of the line an export writes for one stretch of saves, or with
    ``"folder"`` as its start for a folder of build output."""
    return fingerprint({"event_id": _summary_id(day, name, start)})


def _combine(day: str, lines: list[dict[str, Any]], rows: DayRows,
             known: Known) -> tuple[list[dict[str, Any]], int, bool]:
    """``(events, damaged records nothing made up for, whether counts of saves did not
    fit)``. The reader's rule; see ``Captured``. The order is the day file's, then whatever
    only the database has."""
    stored = {eid: ev for _, eid, ev in rows.events if eid and ev is not None}
    loose = Counter(_dump(ev) for _, eid, ev in rows.events if not eid and ev is not None)
    unreadable = {eid for _, eid, ev in rows.events if ev is None}
    broken = rows.broken
    out: list[dict[str, Any]] = []
    place: dict[str, int] = {}
    seen: set[bytes] = set()
    files: dict[str, list[dict[str, Any]]] = {}
    folders: dict[str, list[str]] = {}
    summaries: dict[tuple[bool, str], list[Summary]] = {}
    nth: Counter[str] = Counter()
    for ev in lines:
        mark = fingerprint(ev)
        if mark in known.forgotten:
            continue
        if (summary := summary_of(ev)) is not None:
            summaries.setdefault((summary.folder, summary.name), []).append(summary)
            continue
        if is_countable_save(ev):
            path = _text(ev["payload"]["path"])
            if mark in seen or (mark in known.counted and path not in broken):
                continue
            seen.add(mark)
            folder = folder_of(ev)
            if folder is not None:
                folders.setdefault(folder, []).append(ev["ts_wall"])
            else:
                files.setdefault(path, []).append(ev)
            continue
        if not ev.get("event_id"):
            first = line_id(day, ev, 0)
            eid = line_id(day, ev, nth[first]) if nth[first] else first
            nth[first] += 1
            if eid in stored or eid in unreadable:      # an import gave it one
                place[eid] = len(out)
                out.append(stored.get(eid) or {**ev, "event_id": eid})
                continue
            loose[_dump(ev)] -= 1           # the same one, not another
            out.append(ev)
            continue
        eid = _text(ev["event_id"])
        if eid in place:
            if _prefer(ev, out[place[eid]]):
                out[place[eid]] = ev
        elif eid in stored or eid not in known.stored or eid in unreadable:
            place[eid] = len(out)
            out.append(stored[eid] if eid in stored and not _prefer(ev, stored[eid]) else ev)
    for _, eid, ev in rows.events:
        if ev is None:
            continue
        if eid:
            if eid not in place:
                out.append(ev)
        elif loose[_dump(ev)] > 0:
            loose[_dump(ev)] -= 1
            out.append(ev)
    damaged = len([1 for _, eid, ev in rows.events if ev is None and eid not in place])
    unsettled = False
    for path in sorted(files.keys() | rows.files.keys()
                       | {name for folder, name in summaries if not folder}):
        stored_row = row = rows.files.get(path)
        if path in broken:
            row = None
        if path in files:
            row = _merge_file(row, files[path])
        if (False, path) in summaries:
            try:
                row, _ = add_to_file(row, summaries[False, path])
            except StoreError:          # what the database has is shown, and the reader told
                unsettled = True
        if path in broken:
            damaged += (row.saves if row else 0) < stored_row.saves
        if row is not None:
            out.extend(file_events(day, path, row))
    for folder in sorted(folders.keys() | rows.folders.keys()
                         | {name for is_folder, name in summaries if is_folder}):
        row = rows.folders.get(folder)
        if folder in folders:
            row = _merge_folder(row, folders[folder])
        if (True, folder) in summaries:
            try:
                row, _ = add_to_folder(row, summaries[True, folder])
            except StoreError:
                unsettled = True
        if row is not None:
            out.append(folder_event(day, folder, row))
    return out, damaged, unsettled


def database_beside(events_dir: Path | str) -> Path | None:
    """The database that belongs to a folder of day files. Only a data folder's own
    ``events`` folder has one: a copy of a day file somewhere else is read as it is."""
    folder = Path(events_dir)
    return folder.parent / DB_NAME if folder.name == "events" else None


def waiting_beside(database: Path | str) -> Waiting:
    """The events a database could not take yet."""
    path = Path(database)
    return Waiting(path.with_name(path.name + ".waiting"))


def damaged_beside(database: Path | str) -> Waiting:
    """Lines from there that nobody can read, kept until the owner deletes the file."""
    path = Path(database)
    return Waiting(path.with_name(path.name + ".waiting.damaged"))


def _spoiled_line(line: bytes) -> tuple[str, bytes]:
    """``(last day it may be of, the damaged line)``."""
    found = re.match(rb"(\d{8}) ", line)
    return (found[1].decode(), line[9:]) if found else ("99999999", line)


def told_day(raw: bytes) -> str:
    """The day a damaged line still names as its own, or "" when that cannot be told. Text
    saved as UTF-16 is read too."""
    days = {m.decode("ascii") for m in _TIME.findall(raw.replace(b"\0", b""))}
    try:
        return datetime.fromisoformat(*days).strftime("%Y%m%d")
    except (TypeError, ValueError):         # none, several, or no real date
        return ""


def last_day(raw: bytes) -> str:
    """The last day a damaged line may be of; no real day when that cannot be told."""
    return told_day(raw) or _spoiled_line(raw)[0]


def without_text(raw: bytes) -> bytes:
    """A damaged line with nothing left but its day, so the loss stays known."""
    until, _ = _spoiled_line(raw)
    head = b"" if until == "99999999" else raw[:9]
    day = told_day(raw)
    return head + (f'{{"ts_wall":"{day[:4]}-{day[4:6]}-{day[6:]}"' if day else "{").encode()


def size_of(waiting: list[tuple[bytes, dict[str, Any]]]) -> int:
    """In characters, like ``Database.day_size``."""
    return sum(len(raw.decode("utf-8")) for raw, _ in waiting)


class WaitingDays:
    """The waiting events beside a folder of day files, read again only when they changed."""

    def __init__(self, events_dir: Path | str) -> None:
        database = database_beside(events_dir)
        self.file = waiting_beside(database) if database is not None else None
        self.spoiled = damaged_beside(database) if database is not None else None
        self._seen: tuple[list[bytes], list[bytes]] = [], []
        self._unsure: list[tuple[str, str]] = []    # (its day or "", the last day it may be)
        self._days: dict[str, list[tuple[bytes, dict[str, Any]]]] = {}

    def read(self) -> dict[str, list[tuple[bytes, dict[str, Any]]]]:
        """``(line, event)`` by day. Raises ``OSError``. Read this before the database: an
        event moved over in between is then seen twice, and counted once, rather than not
        at all. The damaged ones that were put by come second for the same reason."""
        if self.file is None:
            return self._days
        lines, spoiled = self.file.lines(), self.spoiled.lines()
        if (lines, spoiled) != self._seen:
            self._days, self._unsure = {}, []
            for raw in lines:
                ev = parse_line(raw)
                if ev is None:
                    self._unsure.append((told_day(raw), "99999999"))
                else:
                    self._days.setdefault(day_of(ev.get("ts_wall")), []).append((raw, ev))
            self._unsure += [(told_day(raw), _spoiled_line(raw)[0]) for raw in spoiled]
            self._seen = lines, spoiled
        return self._days

    @property
    def damaged(self) -> int:
        """Lines nobody can read, as of the last ``read``."""
        return len(self._unsure)

    @property
    def damaged_in(self) -> str:
        """The name of the file that holds them."""
        return (self.spoiled if len(self._seen[1]) == self.damaged else self.file).path.name

    def damaged_of(self, day: str) -> int:
        """How many of them name this day."""
        return sum(told == day for told, _ in self._unsure)

    def may_lack(self, day: str) -> bool:
        """Whether one of them is of this day, or may be."""
        return any(told == day if told else day <= last for told, last in self._unsure)

    def remove_damaged(self, day: str) -> int:
        """Remove those that name this day. Raises ``OSError``."""
        if self.file is None:
            return 0

        def new(raw: bytes) -> bytes | None:
            return b"" if parse_line(raw) is None and told_day(raw) == day else None
        return self.file.change(new) + self.spoiled.change(new)


def not_imported(size: int, entry: dict[str, Any] | None) -> int:
    """How much of a day file this big is not in the database, by its import record. The
    same rule as ``_lines_after``."""
    return size - entry["read"] if entry and size >= entry["read"] else size


def _lines_after(path: Path | str, start: int) -> tuple[list[dict[str, Any]], int]:
    """``read_day`` for what was added after the first ``start`` bytes. A file that is
    smaller than that is not the file that was imported, so all of it is read."""
    with open(path, "rb") as f:
        if f.seek(0, os.SEEK_END) < start:
            start = 0
        f.seek(start)
        found = [ev for _, ev in iter_lines(f.read())]
    events = [ev for ev in found if ev is not None]
    return events, len(found) - len(events)


class Captured:
    """Everything captured, whichever of the two places holds it. For every reader.

    **The rule.** A day is what the database holds for it, plus every line of its day file
    the database does not know, minus everything forgotten.

    - An event is known when its id is stored, a save when its fingerprint is among those
      already counted. Where both hold a copy of an event, ``timeline._prefer`` picks.
    - An event without an id is known by its whole content, and as often as it was stored.
    - A damaged database record counts as not there, so the day file's copy is used. If
      there is none it is counted as damaged, like a damaged line.
    - An exported line that counts several saves is worked into the database's count, not
      added to it. Where the two cannot both be right, ``problem`` says so.
    - File saves always come back as spans and counts, wherever they were read from, so a
      day looks the same before and after it is imported.
    - Of a day that was imported and checked, only what was added to its file since is
      read. Its old lines may hold titles the import left out. This needs both the import
      record and the database's own mark; without either, the whole file is read. So it is
      when the database fails, and its old lines make up for damaged records.
    - A database that is there but gives no answer leaves the day files alone, and
      ``problem`` says so. No day is whole then, however whole its file: what is recorded
      now goes to the database only.
    - A day neither place gives back whole is in ``incomplete``. What is read of it is
      still returned, but must not replace anything written from the whole day.

    A day is named by the path its day file has or would have, so callers that already
    handle day files need nothing else. Days that exist only in the database are included.
    """

    def __init__(self, events_dir: Path | str) -> None:
        self.events_dir = Path(events_dir)
        self.problem = ""
        self.incomplete: set[str] = set()
        self._record_lost = False
        path = database_beside(self.events_dir)
        self._db = open_reader(path) if path is not None and path.exists() else None
        self._aside = WaitingDays(self.events_dir)
        self._record: dict[str, Any] | None = None

    def __enter__(self) -> "Captured":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def close(self) -> None:
        if self._db is not None:
            self._db.close()

    def _ask(self, what: Callable[[Database], Any]) -> Any:
        """The database's answer, or None when there is none to be had."""
        if self._db is None:
            return None
        try:
            return what(self._db)
        except StoreError as exc:
            self.problem = f"the database could not be read: {exc}"
            return None

    def _waiting(self) -> dict[str, list[tuple[bytes, dict[str, Any]]]] | None:
        """The events the database could not take yet. None when they cannot be read."""
        try:
            days = self._aside.read()
        except OSError:
            self.problem = f"{self._aside.file.path.name} could not be read"
            return None
        return days

    def _lacks_damaged(self, day: str) -> bool:
        """After ``_waiting``: whether a line nobody can read is or may be of this day."""
        if not self._aside.may_lack(day):
            return False
        self.problem = (f"{self._aside.damaged_in} holds damaged records that are or may be "
                        "of this day. Delete that file when you do not need them")
        return True

    def _entry(self, day: str) -> dict[str, Any] | None:
        """What the import record says of a day, whatever the database says. The copy in
        the journal is used when the one in ``data/`` is damaged."""
        if self._record is None:
            try:
                self._record = oldtime.read_record(self.events_dir.parent)
            except (OSError, ValueError):
                self._record, self._record_lost = {}, True
        days = self._record.get("days")
        entry = days.get(day) if isinstance(days, dict) else None
        if not isinstance(entry, dict) or not all(
                isinstance(entry.get(k), int) for k in ("read", "size", "db_size")):
            return None
        return entry

    def imported(self, day: str) -> dict[str, Any] | None:
        """The import record's entry for a day the database answers for, else None."""
        entry = self._entry(day) if self._db is not None else None
        return entry if entry and self._ask(lambda db: db.is_imported(day)) else None

    def _what_is_short(self, path: Path | str, day: str, answered: bool) -> str:
        """Why a day file that is read without the imported part may be less than what was
        captured, or "": its old file was deleted after the import, and what is there came
        later, or the day went on in a database that is lost now. Without any import record
        only a database that does not answer (``answered``) leaves that open; one that does
        has shown what it holds."""
        if database_beside(self.events_dir) is None:
            return ""
        entry = self._entry(day)
        name = Path(path).name
        if entry is None:
            return "" if answered or not self._record_lost else (
                f"{IMPORT_RECORD} cannot be read either, so {name} may be only a part of "
                "its day")
        went_on = day >= str(self._record.get("switched") or "9999")[:10].replace("-", "")
        try:
            whole = not entry.get("file_deleted") and not went_on and \
                Path(path).stat().st_size >= entry["size"]
        except OSError:
            whole = False
        if whole:
            return ""
        return f"{name} is only a part of its day, and the database with the rest " + (
            "is missing" if self._db is None else
            "does not have that day" if answered else "cannot be read")

    def _made_up_for(self, path: Path | str, end: int, day: str, rows: DayRows,
                     known: Known) -> tuple[list[dict[str, Any]], Known]:
        """The lines of the imported part of a day file whose record in the database is
        damaged since, and ``known`` with what the database says of them."""
        unreadable = {eid for _, eid, ev in rows.events if ev is None}
        broken = rows.broken
        found: list[dict[str, Any]] = []
        marks: list[bytes] = []
        nth: Counter[str] = Counter()
        try:
            with open(path, "rb") as f:
                part = f.read(end)
        except OSError:
            return [], known
        for _, ev in iter_lines(part):
            if ev is None:
                continue
            mark = fingerprint(ev)
            if is_countable_save(ev):
                wanted = _text(ev["payload"]["path"]) in broken
            elif ev.get("event_id"):
                wanted = _text(ev["event_id"]) in unreadable
            else:
                first = line_id(day, ev, 0)
                eid = line_id(day, ev, nth[first]) if nth[first] else first
                nth[first] += 1
                wanted = eid in unreadable
                ev = {**ev, "event_id": eid}
            if wanted:
                found.append(ev)
                marks.append(mark)
        more = self._ask(lambda db: (db.known(found), db.marks_in("forgotten", marks)))
        if not found or more is None:
            return [], known
        got, gone = more
        return ([ev for ev, mark in zip(found, marks) if mark not in gone],
                Known({**known.stored, **got.stored}, known.counted | got.counted,
                      known.forgotten | got.forgotten))

    def paths(self) -> list[Path]:
        """Every day there is, oldest first, as the path of its day file."""
        found = set(self.events_dir.glob("*.jsonl"))
        found |= {self.events_dir / f"{day}.jsonl" for day in self._waiting() or {}}
        days = self._ask(Database.days)
        if days is None and database_beside(self.events_dir) is not None:
            # No answer: a day whose old file is gone must not vanish without a word.
            self._entry("")
            listed = (self._record or {}).get("days")
            days = [d for d in listed if self._entry(d)] if isinstance(listed, dict) else []
        found |= {self.events_dir / f"{day}.jsonl" for day in days or []}
        return sorted(found)

    def texts(self, path: Path | str) -> list[tuple[str, dict[str, Any] | None]]:
        """``Database.texts`` for the day a path names, and what still waits for it."""
        day = Path(path).stem
        self._waiting()
        self._lacks_damaged(day)
        return [*((raw.decode("utf-8"), ev) for raw, ev in (self._waiting() or {}).get(day, [])),
                *(self._ask(lambda db: list(db.texts(day))) or [])]

    def read(self, path: Path | str) -> tuple[list[dict[str, Any]], int]:
        """``(events, damaged count)`` for one day. ``OSError`` when nothing holds it, or
        nothing that can be read; then the day is in ``incomplete`` too."""
        day = Path(path).stem
        lines: list[dict[str, Any]] = []
        damaged, missing, entry = 0, None, None
        aside = self._waiting()
        if aside is None or self._lacks_damaged(day):
            self.incomplete.add(day)
        waits = [ev for _, ev in (aside or {}).get(day, [])]
        try:
            entry = self.imported(day)
            lines, damaged = _lines_after(path, entry["read"]) if entry else read_day(path)
        except OSError as exc:
            missing = exc
        held = self._ask(lambda db: db.snapshot(day, lines + waits))
        if held is None and entry and entry["read"] and missing is None:
            lines, damaged = read_day(path)     # the database fails: all the file has
        rows, known = held or (DayRows([], {}, {}), Known({}, set(), set()))
        if held is None or entry is None:
            if short := self._what_is_short(path, day, held is not None):
                self.incomplete.add(day)
                self.problem = f"{self.problem}. {short}" if self.problem else short
        if held is None and self._db is not None:
            self.incomplete.add(day)            # there may well be more in there
        if missing is not None:
            if rows.empty and not waits:
                raise missing
            if not isinstance(missing, FileNotFoundError):
                self.problem = f"the day file {Path(path).name} could not be read"
                self.incomplete.add(day)
        elif entry and entry["read"] and rows.damaged:
            old, known = self._made_up_for(path, entry["read"], day, rows, known)
            lines = old + lines
        events, more, unsettled = _combine(day, lines + waits, rows, known)
        if unsettled:
            self.problem = f"{Path(path).name}: its counts of file saves do not fit those " \
                           "in the database, whose counts were used"
        if more or unsettled:
            self.incomplete.add(day)
        return events, damaged + more

    def stored_size(self, path: Path | str) -> int:
        """How much of a day the database itself holds, or is to hold."""
        day = Path(path).stem
        return self.waiting_size(day) + (self._ask(lambda db: db.day_size(day)) or 0)

    def waiting_size(self, day: str) -> int:
        return size_of((self._waiting() or {}).get(day, []))

    def size(self, path: Path | str) -> int | None:
        """How big a day is; a different number means the day changed. None when nothing
        holds it, and when that cannot be told.

        It is the size of the day in the database, plus what is not in there yet: events
        that wait, and an old file or the part of it that was not imported. So a day nobody
        imported keeps the size it was recorded with, and ``importer`` converts that size
        when it moves the day."""
        day = Path(path).stem
        size = self._ask(lambda db: db.day_size(day)) if self._db is not None else 0
        if size is None:
            return None
        try:
            size += not_imported(Path(path).stat().st_size, self.imported(day))
        except FileNotFoundError:
            pass
        except OSError:
            return None
        return size + self.waiting_size(day) or None


def captured_days(events_dir: Path | str) -> list[Path]:
    """``Captured.paths`` on its own."""
    with Captured(events_dir) as captured:
        return captured.paths()


def read_captured(path: Path | str) -> tuple[list[dict[str, Any]], int]:
    """``Captured.read`` for one day on its own."""
    with Captured(Path(path).parent) as captured:
        return captured.read(path)


class SendLog:
    """Keeps the record of what was sent to a model. A row is written before the send, so
    a run that is killed half way still shows where its prompt went. A record that cannot
    be written is reported once and never stops the call. The file is opened for each
    record only: a model call takes seconds, and no caller has to remember to close it."""

    def __init__(self, path: str | Path, *, log: Callable[[str], None] | None = None) -> None:
        self.path = Path(path)
        self._log = log or (lambda text: print(text, file=sys.stderr))
        self._failed = False

    def record_send(self, send: dict[str, Any], row_id: int | None = None) -> int | None:
        try:
            with Database(self.path, log=self._log) as db:
                return db.save_model_send(send, row_id)
        except Exception as exc:
            if not self._failed:
                self._failed = True
                reason = str(exc) if isinstance(exc, StoreError) else type(exc).__name__
                try:
                    self._log(f"[tl] could not record what was sent to the model: {reason}")
                except Exception:
                    pass
            return None
