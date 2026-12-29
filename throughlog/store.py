"""Where captured data lives: the day files, and the database written beside them.

The two halves share this module so that there is one place that opens either.

**The database** (``Database``, below) is one SQLite file, ``data/throughlog.db``. This is
the only module that opens it, and only ``bus.py`` hands it captured events, after the
privacy gate; ``tests/test_database.py`` fails if either stops being true. Until every
reader has moved over, the day files are still written as before and still read.

**The day files.** A day file is appended to all day by a process that can be killed mid-write, on a disk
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

It imports only other leaf modules (``generated``, ``ownerfile``, ``timeline``), so every
layer may use it.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import sys
import threading
import time
from collections import deque
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator

from throughlog import ownerfile
from throughlog.generated import is_noise_event
from throughlog.timeline import _prefer

# NUL included: a power cut can leave a run of them where the last write should be.
_BLANK = b" \t\r\n\x00"
_MUST_BE_DICT = ("source", "payload", "attribution")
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


def iter_lines(data: bytes) -> Iterator[tuple[bytes, dict[str, Any] | None]]:
    """``(raw line, event or None)`` for every non-blank line."""
    for line in data.split(b"\n"):
        raw = line.strip(_BLANK)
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
    """Every ``diff_ref`` still named by an event, across all day files.

    ``None`` means "unknown": a day file could not be read, so the set is incomplete.
    That is deliberately *not* an empty set, which would read as "nothing is
    referenced" and delete every sidecar. A damaged line cannot say which key held a
    hash, so anything on it shaped like one counts as a reference: the worst case is a
    sidecar kept too long, not one deleted while its event still names it.
    """
    refs: set[str] = set()
    for path in sorted(Path(events_dir).glob("*.jsonl")):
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
    return refs


# --------------------------------------------------------------------------- #
# The database
# --------------------------------------------------------------------------- #
DB_NAME = "throughlog.db"
FORMAT_VERSION = 1
_APPLICATION_ID = 0x54684C67        # "ThLg": tells our file from any other SQLite file

SPAN_GAP_SEC = 900.0                # same quiet time as blocks.GAP_SEC (a test compares them)
GROUP_SEC = 2.0                     # how long file saves may wait to be written together
GROUP_MAX = 2_000                   # or this many events, so a burst never fills the queue
BUSY_SEC = 5.0                      # how long to wait for another program's write
RETRY_SEC = 5.0                     # how long to leave a failing database alone
MAX_PENDING = 10_000                # events held in memory while it cannot be written

NO_REPLY = "no reply recorded"

_SCHEMA = (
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


def _is_countable_save(ev: dict[str, Any], at: float | None) -> bool:
    """Whether a save can go into a summary. One without a usable time or path has no
    place in it, and a rejected one must not be mixed with the trusted ones: those are
    kept whole instead."""
    path = (ev.get("payload") or {}).get("path")
    return (ev.get("type") == "FILE_CHANGE" and at is not None
            and isinstance(path, str) and bool(path) and ev.get("trust") != "rejected")


def _add_save(spans: list[list[Any]], ts: str, action: str) -> list[list[Any]]:
    """``spans`` with one more save in it. The result depends only on which saves were
    added, not on their order, so late events and imports need no special handling."""
    def key(t: str) -> tuple[float, str]:
        return (_instant(t) or 0.0, t)

    new = [ts, ts, {action: 1}]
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


class Database:
    """The one connection a program holds to ``data/throughlog.db``.

    Opened on first use, so building one costs nothing and creates nothing.

    ``add_event`` is for capture. It never raises for a database problem: what cannot be
    written waits in memory and is retried, and ``health`` says so. An event is on disk
    when it returns, except a file save, which may wait ``GROUP_SEC`` so that a build
    writing thousands of files costs a few writes. ``write_events`` is for bulk work: one
    transaction, all or nothing, and it raises.

    **Delivery.** The same event id any number of times is one event (the copy
    ``timeline._prefer`` picks) or one counted save (the first copy). Events without an id
    cannot be told apart and are all kept.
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
        self._next_try = 0.0
        self._error = ""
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
        wal_size = side[0].stat().st_size if side[0].exists() else 0
        size = self.path.stat().st_size if self.path.exists() else 0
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
            if self._uses_side_files():
                # Made here first, closed to others, so SQLite never makes them open.
                for f in side:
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
            raise StoreError("the database file belongs to another program")
        if version > FORMAT_VERSION:
            raise NewerFormat("the database was written by a newer version of ThroughLog. "
                              "Update ThroughLog to use it.")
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

    def write_events(self, events: Iterable[dict[str, Any]]) -> None:
        """Store many gated events in one transaction, or raise ``StoreError``."""
        self._write(list(events), {})

    def flush(self) -> bool:
        """Write everything waiting, now. True when nothing is left."""
        with self._lock:
            with self._queue_lock:
                events, health = list(self._pending), dict(self._health_rows)
            if not events and not health:
                return True
            try:
                try:
                    self._write(events, health)
                except StoreError:
                    raise
                except Exception:           # one event nobody foresaw must not hold up
                    self._write_singly(events)      # everything queued behind it
            except StoreError as exc:
                self._next_try = time.monotonic() + self.retry_sec
                self.report(str(exc))
                return False
            with self._queue_lock:
                for _ in events:
                    self._pending.popleft()
                for source, row in health.items():
                    if self._health_rows.get(source) == row:
                        del self._health_rows[source]
            self._next_try, self._error = 0.0, ""
            self._logged.clear()            # the same problem later is news again
            if self._warning:
                self._logged.add(self._warning)
            return True

    def _write_singly(self, events: list[dict[str, Any]]) -> None:
        for ev in events:
            try:
                self._write([ev], {})
            except StoreError:
                raise
            except Exception as exc:
                self.report(f"unexpected {type(exc).__name__}", lost=1)

    def _flush_unless_resting(self) -> None:
        if time.monotonic() >= self._next_try:
            self.flush()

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
        with self._writing() as conn:
            files: dict[tuple[str, str], list[dict[str, Any]]] = {}
            folders: dict[tuple[str, str], list[str]] = {}
            for ev in events:
                at = _instant(ev.get("ts_wall"))
                day = _text(day_of(ev.get("ts_wall")))
                if not _is_countable_save(ev, at):
                    self._put_event(conn, ev, day, at)
                    continue
                if not self._first_time(conn, ev, day):
                    continue
                path = _text(ev["payload"]["path"])
                if is_noise_event(ev["payload"]):
                    folder = path.replace("\\", "/").rpartition("/")[0]
                    folders.setdefault((day, folder), []).append(ev["ts_wall"])
                else:
                    files.setdefault((day, path), []).append(ev)
            for (day, path), saves in files.items():
                self._put_file(conn, day, path, saves)
            for (day, folder), times in folders.items():
                self._put_folder(conn, day, folder, times)
            for source, (status, detail, now) in health.items():
                conn.execute(
                    "INSERT INTO source_health VALUES (:source, :status, :detail, :now, :now)"
                    " ON CONFLICT (source) DO UPDATE SET"
                    " since = iif(status = :status AND detail = :detail, since, :now),"
                    " status = :status, detail = :detail, updated = :now",
                    {"source": source, "status": status, "detail": detail, "now": now})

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
                   at: float | None) -> None:
        eid = _text(ev.get("event_id") or "") or None       # NULL never clashes
        row = (day, _text(ev.get("type") or ""), at, _dump(ev), eid)
        old = conn.execute("SELECT body FROM events WHERE event_id = ?", (eid,)).fetchone()
        if old is None:
            conn.execute("INSERT INTO events (day, type, ts, body, event_id)"
                         " VALUES (?, ?, ?, ?, ?)", row)
        elif _prefer(ev, _load(old[0])):
            conn.execute("UPDATE events SET day = ?, type = ?, ts = ?, body = ?"
                         " WHERE event_id = ?", row)

    @staticmethod
    def _first_time(conn: sqlite3.Connection, ev: dict[str, Any], day: str) -> bool:
        eid = ev.get("event_id")
        if not eid:
            return True
        digest = hashlib.blake2b(_text(eid).encode("utf-8"), digest_size=8).digest()
        return conn.execute("INSERT OR IGNORE INTO save_ids VALUES (?, ?)",
                            (digest, day)).rowcount == 1

    @staticmethod
    def _put_file(conn: sqlite3.Connection, day: str, path: str,
                  saves: list[dict[str, Any]]) -> None:
        old = conn.execute("SELECT saves, spans, last_event FROM file_days"
                           " WHERE day = ? AND path = ?", (day, path)).fetchone()
        count, spans = (old[0], _load(old[1])) if old else (0, [])
        for ev in saves:
            spans = _add_save(spans, ev["ts_wall"],
                              str(ev["payload"].get("action") or "modified"))
        last = max(saves + ([_load(old[2])] if old else []),
                   key=lambda e: (_instant(e.get("ts_wall")) or 0.0,
                                  str(e.get("event_id") or "")))
        conn.execute("INSERT OR REPLACE INTO file_days VALUES (?, ?, ?, ?, ?)",
                     (day, path, count + len(saves), _dump(spans), _dump(last)))

    @staticmethod
    def _put_folder(conn: sqlite3.Connection, day: str, folder: str,
                    times: list[str]) -> None:
        old = conn.execute("SELECT saves, first, last FROM folder_counts"
                           " WHERE day = ? AND folder = ?", (day, folder)).fetchone()
        every = times + ([old[1], old[2]] if old else [])
        conn.execute("INSERT OR REPLACE INTO folder_counts VALUES (?, ?, ?, ?, ?)",
                     (day, folder, (old[0] if old else 0) + len(times),
                      min(every, key=lambda t: (_instant(t) or 0.0, t)),
                      max(every, key=lambda t: (_instant(t) or 0.0, t))))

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
        self._say(f"not recording to the database: {problem.rstrip('.')}. "
                  "The day files are still being written.")

    def _say(self, text: str) -> None:
        if text in self._logged:
            return
        self._logged.add(text)
        try:
            self._log(f"[tl] {text}")
        except Exception:
            pass                            # no console (pythonw): `health` still says it

    def health(self) -> dict[str, Any]:
        """``lost`` counts events this database will never hold; the day files have them."""
        return {"ok": not self._error, "error": self._error, "warning": self._warning,
                "pending": len(self._pending), "lost": self._lost}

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

    def _rows(self, sql: str, args: tuple[Any, ...] = ()) -> list[tuple[Any, ...]]:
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

    def day_results(self) -> dict[str, dict[str, Any]]:
        return {day: _load(rec) for day, rec in self._rows(
            "SELECT day, record FROM day_results ORDER BY day")}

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
