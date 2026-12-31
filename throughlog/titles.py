"""Window titles outside tracked projects: how long they are kept, and privacy mode.

Two rules, both about windows that belong to no project in ``projects.json``:

- Their titles are kept ``KEEP_DAYS`` days, so work can still be linked to a project and
  untracked work can be suggested. Then only the app and the time remain.
- In privacy mode they are never stored, and what was already stored is cleaned at once.

``clean`` covers every copy: the day files, the database with its temporary files, and
the agent reports kept after reading, which are also taken through today's gate again,
because older versions kept them as the agent sent them. It changes events and never removes one, so hours
still add up, and it keeps every record at its old length: a day whose size changes counts
as changed and would be written into the journal again. Journals already written are not
changed, so a title in one of them stays; the controls say so.

**When the project list cannot be read, or the file holds no list, no title is cleaned**, because every title would
look like one outside a project. The reason is kept in ``titles_status.json``, which the
dashboard and the tray show. In privacy mode, though, new titles are then not stored at
all: that mode promises less is kept, and a title once written cannot be unwritten.
"""

from __future__ import annotations

import json
import os
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable

from throughlog import config as cfgmod
from throughlog import safejson, store
from throughlog.categorize import title_rule
from throughlog.privacy import titles
from throughlog.privacy.gate import clean_report
from throughlog.store import Database, StoreError
from throughlog.waiting import Waiting

KEEP_DAYS = 7
EVERY = timedelta(days=1)
RETRY = timedelta(minutes=10)       # after a run that could not finish
CHECK_SEC = 5.0                     # how soon a running recorder follows the switch

STATUS_NAME = "titles_status.json"
_STALE_SEC = 3600.0                 # a temporary file this old was left by a crash
_ROUNDS = 5                         # looks at one day while capture keeps changing it
_running = threading.Lock()         # one clean-up at a time in this process


# --------------------------------------------------------------------------- #
# The switch
# --------------------------------------------------------------------------- #
def mode_in(cfg: dict[str, Any]) -> bool:
    """Only a real ``true`` counts, as for every setting that deletes."""
    section = cfg.get("privacy")
    return isinstance(section, dict) and section.get("privacy_mode") is True


def switch(on: bool, data_dir: Path | str, journal_dir: Path | str) -> str:
    """Privacy mode on or off, for the dashboard and the tray. Switching it on also cleans
    the titles already held, not those in written journals; returns why that failed, or "". Raises when the setting itself
    could not be saved.

    A recorder in another process follows within seconds and cleans once more, because it
    may still have held an event from before the switch."""
    from throughlog import appconfig
    appconfig.update_privacy({"privacy_mode": bool(on)}, config_path=cfgmod.CONFIG_PATH)
    return clean(data_dir, journal_dir, everything=True).problem if on else ""


def suggestion_days(events_dir: Path | str, cfg: dict[str, Any], *,
                    now: datetime | None = None) -> list[Path]:
    """The days a project suggestion may look at: the last ``KEEP_DAYS``, and none in
    privacy mode."""
    if mode_in(cfg):
        return []
    first = (now or datetime.now()) - timedelta(days=KEEP_DAYS - 1)
    return [p for p in store.captured_days(Path(events_dir))
            if p.stem >= first.strftime("%Y%m%d")]


def mode_on() -> bool:
    """What ``config.json`` says now. False when there is none or it cannot be read."""
    try:
        return mode_in(cfgmod.load_config(cfgmod.CONFIG_PATH))
    except (OSError, ValueError):
        return False


def _stamp(path: Path) -> tuple[int, int] | None:
    try:
        st = path.stat()
    except OSError:
        return None
    return st.st_mtime_ns, st.st_size


def _never_raises(rule: titles.Inside) -> titles.Inside:
    """A project entry with a mistake in it must cost a title, not the event."""
    def inside(event_type: str, payload: Any) -> bool:
        try:
            return rule(event_type, payload)
        except Exception:           # noqa: BLE001
            return False
    return inside


class Guard:
    """Privacy mode as a running recorder sees it: asked for every event, and it looks at
    the two files again whenever one of them changed. So one click anywhere works at once.

    A ``config.json`` that cannot be read leaves the mode as it last was. If it was never
    read, new titles are not stored: that can be put right later, the opposite cannot."""

    def __init__(self) -> None:
        self._seen: Any = ()
        self._on: bool | None = None
        self._rule: titles.Inside | None = None
        self._lock = threading.Lock()

    def __call__(self) -> titles.Inside | None:
        """For ``EventBus.title_rule``. None while the mode is off."""
        with self._lock:
            seen = _stamp(cfgmod.CONFIG_PATH), _stamp(cfgmod.PROJECTS_PATH)
            if seen != self._seen:
                self._read(seen[0] is None)
                self._seen = seen
            return self._rule

    def _read(self, no_config: bool) -> None:
        try:
            self._on = False if no_config else mode_in(cfgmod.load_config(cfgmod.CONFIG_PATH))
        except (OSError, ValueError):
            pass
        if self._on is False:
            self._rule = None
            return
        projects = cfgmod.registered_projects()
        self._rule = titles.nothing_inside if projects is None else _never_raises(
            title_rule(projects))


# --------------------------------------------------------------------------- #
# What the last clean-up did
# --------------------------------------------------------------------------- #
def read_status(data_dir: Path | str) -> dict[str, Any]:
    try:
        return safejson.read_object(Path(data_dir) / STATUS_NAME) or {}
    except (OSError, ValueError):
        return {}


def problem_line(data_dir: Path | str) -> str:
    """Why old titles are still there, for the dashboard and the tray, or ""."""
    problem = str(read_status(data_dir).get("problem") or "")
    return f"Old window titles could not be deleted: {problem}" if problem else ""


def _tracked(status: dict[str, Any], journal_dir: Path) -> list[dict[str, Any]] | None:
    """The project list, or None when it is not known. A missing file means "no projects"
    only where there never were any."""
    projects = cfgmod.registered_projects()
    if projects is None and not cfgmod.PROJECTS_PATH.exists() \
            and not status.get("projects_seen") \
            and not any(journal_dir.glob("project_*")):
        return []
    return projects


# --------------------------------------------------------------------------- #
# The clean-up
# --------------------------------------------------------------------------- #
@dataclass
class Outcome:
    cleaned: int = 0                # events that lost a title
    unreadable: int = 0             # damaged lines, which nothing can judge
    problems: list[str] = field(default_factory=list)

    @property
    def problem(self) -> str:
        return "; ".join(dict.fromkeys(self.problems))


def _instant(ts: Any) -> float | None:
    try:
        return datetime.fromisoformat(str(ts)).timestamp()
    except (ValueError, OSError, OverflowError):
        return None


def _day_end(day: str) -> float | None:
    try:
        return (datetime.strptime(day, "%Y%m%d") + timedelta(days=1)).timestamp()
    except (ValueError, OSError, OverflowError):
        return None


def _everything_inside(event_type: str, payload: Any) -> bool:
    return True


class _Cleaner:
    def __init__(self, projects: list[dict[str, Any]] | None, cutoff: float | None) -> None:
        # Without a project list no title can be judged, so none is taken out.
        self.inside = _everything_inside if projects is None else title_rule(projects)
        self.cutoff = cutoff        # None: every title, however new
        self.out = Outcome()
        self._seen: set[str] = set()

    def _count(self, ev: dict[str, Any]) -> None:
        """One event is one, in however many places it was."""
        self._seen.add(str(ev.get("event_id") or json.dumps(ev, sort_keys=True)))
        self.out.cleaned = len(self._seen)

    def _due(self, ev: dict[str, Any], fallback: float | None) -> bool:
        """Old enough by its own time, or by when it arrived if a sender's clock was
        ahead."""
        if self.cutoff is None:
            return True
        known = [t for t in (_instant(ev.get("ts_wall")), _instant(ev.get("recv_ts")))
                 if t is not None]
        at = min(known) if known else fallback
        return at is not None and at <= self.cutoff

    def cleaned(self, ev: dict[str, Any], fallback: float | None) -> dict[str, Any] | None:
        """The event without its title, or None when it stays as it is."""
        payload = ev.get("payload")
        if not isinstance(payload, dict) or ev.get("type") not in titles.WINDOW_TYPES:
            return None
        if not self._due(ev, fallback):
            return None
        kept = titles.trim(ev["type"], payload, self.inside)
        return None if kept is payload else {**ev, "payload": kept}

    def _over(self, day: str) -> bool:
        """Whether no title of that day may still be kept."""
        end = _day_end(day)
        return self.cutoff is None or (end is not None and end <= self.cutoff)

    # -- day files ---------------------------------------------------------- #
    def file(self, path: Path) -> None:
        for _ in range(_ROUNDS):
            try:
                if self._file_once(path):
                    return
            except FileNotFoundError:
                return
            except OSError as exc:
                self.out.problems.append(f"{path.name}: {exc.strerror or type(exc).__name__}")
                return
        self.out.problems.append(f"{path.name} kept changing")

    def _file_once(self, path: Path) -> bool:
        """Overwrites each line where it stands, because capture may have the file open.
        False when a line was no longer what was read."""
        changes, at, damaged = [], 0, 0
        for line in path.read_bytes().split(b"\n"):
            raw = line.strip(store.BLANK)
            if raw:
                ev = store.parse_line(raw)
                damaged += ev is None
                new = self.cleaned(ev, _day_end(path.stem)) if ev else None
                if new is not None:
                    changes.append((at + line.index(raw), raw, new))
            at += len(line) + 1
        settled = True
        if changes:
            with open(path, "r+b") as f:
                for start, raw, new in changes:
                    f.seek(start)
                    if f.read(len(raw)) != raw:
                        settled = False
                        continue
                    text = json.dumps(new, ensure_ascii=False,
                                      separators=(",", ":")).encode("utf-8", "replace")
                    if len(text) > len(raw):        # a number written differently
                        f.seek(0, os.SEEK_END)
                        f.write(b"\n" + text + b"\n")
                        text = b""
                    f.seek(start)
                    f.write(text.ljust(len(raw)))
                    self._count(new)
                f.flush()
                os.fsync(f.fileno())
        if settled:
            self.out.unreadable += damaged
        return settled

    # -- events waiting for the database -------------------------------------- #
    def waiting(self, file: Waiting) -> None:
        def new(raw: bytes) -> bytes | None:
            ev = store.parse_line(raw)
            if ev is None:                  # what it holds cannot be judged
                empty = store.without_text(raw)
                if raw != empty and self._over(store.last_day(raw)):
                    return empty
                self.out.unreadable += 1
                return None
            bare = self.cleaned(ev, _day_end(store.day_of(ev.get("ts_wall"))))
            if bare is None:
                return None
            self._count(bare)
            return json.dumps(bare, ensure_ascii=False,
                              separators=(",", ":")).encode("utf-8", "replace")
        try:
            file.change(new)
        except OSError as exc:
            self.out.problems.append(
                f"{file.path.name}: {exc.strerror or str(exc) or type(exc).__name__}")

    # -- database ----------------------------------------------------------- #
    def database_day(self, db: Database, day: str) -> bool:
        """True when something was changed. Judged outside the transaction, which would
        keep capture waiting; an event that changed meanwhile is looked at again."""
        changed = False
        for _ in range(_ROUNDS):
            todo = []
            for row, _eid, ev in db.day_rows(day).events:
                new = self.cleaned(ev, _day_end(day)) if ev else None
                if new is not None:
                    todo.append((row, ev, new))
                    self._count(new)
            if not todo:
                return changed
            with db.editing():
                done = db.replace_events(todo)
            changed = changed or done > 0
        self.out.problems.append(f"the database's day {day} kept changing")
        return changed

    # -- agent reports ------------------------------------------------------ #
    def reports(self, folder: Path) -> None:
        for path in sorted(folder.glob("*.json")) if folder.is_dir() else []:
            try:
                self._report(path)
            except FileNotFoundError:
                pass
            except Exception:           # noqa: BLE001 - one file, not the others
                self.out.problems.append(
                    f"the agent report {path.name} could not be read or changed")

    def _report(self, path: Path) -> None:
        seen = path.stat()
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        many = data if isinstance(data, list) else [data]
        bare = [(self.cleaned(r, seen.st_mtime) if isinstance(r, dict) else None) or r
                for r in many]
        new = [clean_report(r) for r in bare]
        if all(a is b for a, b in zip(new, many)):
            return
        tmp = path.with_suffix(".tmp")
        tmp.write_bytes(json.dumps(new if isinstance(data, list) else new[0],
                                   ensure_ascii=False).encode("utf-8", "replace"))
        os.utime(tmp, ns=(seen.st_atime_ns, seen.st_mtime_ns))   # still when it arrived
        tmp.replace(path)
        for a, b in zip(bare, many):
            if a is not b:
                self._count(a)


def _drop_leftovers(folder: Path, pattern: str) -> None:
    """Copies left by a rewrite that was interrupted. One in use is younger."""
    for tmp in folder.glob(pattern):
        try:
            if time.time() - tmp.stat().st_mtime > _STALE_SEC:
                tmp.unlink()
        except OSError:
            pass                    # tried again tomorrow


def clean(data_dir: Path | str, journal_dir: Path | str, *, now: datetime | None = None,
          everything: bool | None = None) -> Outcome:
    """Take the titles outside tracked projects out of every copy: those older than
    ``KEEP_DAYS``, or all of them in privacy mode (``everything``). Never raises; what went
    wrong is in the outcome and in the status file."""
    data_dir = Path(data_dir)
    now = now or datetime.now().astimezone()
    everything = mode_on() if everything is None else everything
    with _running:
        try:
            return _clean(data_dir, Path(journal_dir), now, everything)
        except Exception as exc:            # noqa: BLE001 - must never stop its caller
            out = Outcome(problems=[f"unexpected {type(exc).__name__}"])
            _save(data_dir, now, everything, out, unfinished=True)
            return out


def _save(data_dir: Path, now: datetime, everything: bool, out: Outcome, *,
          unfinished: bool, seen: bool = False) -> None:
    before = read_status(data_dir)
    try:
        safejson.write_atomic(data_dir / STATUS_NAME, {
            "last_run": now.isoformat(timespec="seconds"),
            "everything": everything,
            "cleaned": out.cleaned,
            "unreadable_lines_kept": out.unreadable,
            "problem": out.problem,
            "unfinished": unfinished,
            "projects_seen": bool(seen or before.get("projects_seen"))})
    except (OSError, ValueError):
        pass                        # the clean-up itself does not depend on it


def _clean(data_dir: Path, journal_dir: Path, now: datetime, everything: bool) -> Outcome:
    if not data_dir.is_dir():
        return Outcome()
    status = read_status(data_dir)
    projects = _tracked(status, journal_dir)
    kept_reports = data_dir / "agent_drop" / "_processed"
    if projects is None:
        worker = _Cleaner(None, None)
        worker.reports(kept_reports)        # a secret goes whatever the project list says
        out = worker.out
        out.problems.insert(0, "the project list (projects.json) could not be read")
        _save(data_dir, now, everything, out, unfinished=bool(status.get("unfinished")))
        return out
    seen = bool(projects)
    cutoff = None if everything else (now - timedelta(days=KEEP_DAYS)).timestamp()
    worker = _Cleaner(projects, cutoff)
    out = worker.out
    events_dir = data_dir / "events"

    def wanted(day: str) -> bool:
        """Skips only days too new to hold anything due."""
        end = _day_end(day)
        return cutoff is None or end is None or end - 2 * 86400 <= cutoff \
            or end - 2 * 86400 > now.timestamp()

    for path in sorted(events_dir.glob("*.jsonl")):
        if wanted(path.stem):
            worker.file(path)
    worker.reports(kept_reports)
    _drop_leftovers(events_dir, "*.jsonl.tmp")
    _drop_leftovers(kept_reports, "*.tmp")

    unfinished = False
    beside = store.database_beside(events_dir)
    if beside is not None:              # before the database, which these move into
        worker.waiting(store.waiting_beside(beside))
        worker.waiting(store.damaged_beside(beside))
    if beside is not None and beside.exists():
        db = Database(beside)
        try:
            changed = False
            for day in db.days():
                if wanted(day) and worker.database_day(db, day):
                    # Noted first: if this stops half way, the next run still empties
                    # the database's temporary file.
                    if not changed and not status.get("unfinished"):
                        _save(data_dir, now, everything, out, unfinished=True, seen=seen)
                    changed = True
            if changed or status.get("unfinished"):
                left = db.clean_up()
                if left:
                    unfinished = True
                    out.problems.append(left)
        except StoreError as exc:
            unfinished = True
            out.problems.append(str(exc))
        finally:
            db.close()
    _save(data_dir, now, everything, out, unfinished=unfinished, seen=seen)
    return out


# --------------------------------------------------------------------------- #
# Keeping at it
# --------------------------------------------------------------------------- #
def _due_again(data_dir: Path, now: datetime) -> bool:
    status = read_status(data_dir)
    last = _instant(status.get("last_run"))
    wait = RETRY if status.get("problem") or status.get("unfinished") else EVERY
    return last is None or not 0 <= now.timestamp() - last < wait.total_seconds()


def keep_clean(data_dir: Path | str, journal_dir: Path | str, stop: threading.Event, *,
               flush: Callable[[], Any] = lambda: None,
               report: Callable[[str], None] = lambda problem: None,
               clock: Callable[[], datetime] = lambda: datetime.now().astimezone(),
               check_sec: float = CHECK_SEC) -> None:
    """Until ``stop``: clean at the start, once a day, and when privacy mode is switched on.
    ``flush`` writes out what capture still holds in memory; ``report`` gets the problem of
    each run, or ""."""
    data_dir = Path(data_dir)
    was_on = None
    while not stop.is_set():
        on = mode_on()
        if was_on is None or (on and not was_on) or _due_again(data_dir, clock()):
            flush()
            report(clean(data_dir, journal_dir, now=clock(), everything=on).problem)
        was_on = on
        stop.wait(check_sec)
