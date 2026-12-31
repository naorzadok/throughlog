"""``tl forget`` — retroactive redaction of events that were already captured.

The privacy gate is *prospective*: it decides what may reach disk. Until now there
was no way to change your mind afterwards — the only control was the pause hotkey,
which you have to remember to press **before** the thing you did not want recorded.
That gap matters most for exactly the case the denylist cannot cover: a denylist
fails open by construction (``privacy/app_policy.py``), so the honest mitigation is
a way to remove what slipped through.

Shape: pure selection (``matches`` / ``select_events`` — no filesystem, trivially
testable) + a thin driver that plans, previews, and only then rewrites.

Three properties this module is built around:

* **Preview before delete, always.** Deletion here is irreversible and there is no
  undo tier behind it, so the preview *is* the safety property; ``--yes`` exists for
  scripting but is never the default.
* **At least one criterion is required.** A bare ``tl forget`` must not be able to
  mean "delete everything" — the empty selection is rejected, not treated as "all".
* **Never widen the match by accident.** An event whose timestamp cannot be parsed
  is *not* matched by a time window: the tool refuses to guess when something
  happened before deleting it.

**Two places, one answer.** Everything captured is in the database, in an old day file, or in
both, so both are searched and a match in either copy removes both. The database keeps
file saves as stretches of work ("saved 12 times, 10:02 to 10:40"), so a stretch goes as a
whole when any part of it is matched, and the day file loses the same saves. Build output
is one count per folder and day, and goes as a whole for the same reason. The preview says
when that takes more than what was asked for.

**It stays forgotten.** The database remembers a fingerprint of each removed event's id,
never its text, so a second delivery or an import of old files cannot bring it back.

**It works while capture runs.** The database change is one transaction. In the day file
the lines are overwritten with spaces where they stand, which cannot disturb an older
version that is adding to the end; past days are then rewritten without the gaps. Each day
is then read again, and again until nothing matches, because an event can be captured in
between.

**It can always be finished.** Stopped half way, the same command finds what is left: lines
and agent reports whose events are already marked forgotten count as matches, and the
clean-up runs even when nothing matches any more.

What this does NOT do is quietly leave the journal alone and pretend the job is
finished. ``journal/`` is written prose and a deterministic archive derived from
these events; the CLI says out loud which days need re-synthesizing, because a
"forget" that leaves the text in ``archive.md`` would be worse than none — it would
be a false assurance.
"""

from __future__ import annotations

import json
import os
import re
from collections import Counter
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator

from throughlog import safejson, store
from throughlog.sources.agent_ingest import ASIDE
from throughlog.store import Database, DayRows, FileRow, Known, StoreError, referenced_diffs
from throughlog.timeline import effective_dt
from throughlog.waiting import Waiting

# Payload keys whose values name an application/executable, for ``--app``.
# ``shell``/``tool`` are here because a SHELL_COMMAND names its program in those
# rather than in ``process`` — and "forget everything I ran in psql" has to reach
# it, or the command that touched a client database survives the erasure.
_PROCESS_KEYS = ("process", "app", "executable", "shell", "tool")

_DUR = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([smhd])\s*$", re.I)
_DUR_UNITS = {"s": 1.0, "m": 60.0, "h": 3600.0, "d": 86400.0}


# --------------------------------------------------------------------------- #
# Criteria (pure)
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class Criteria:
    """What to forget. Criteria of different kinds are ANDed; values within one kind
    are ORed — the predictable reading of ``--since 14:00 --app whatsapp``.

    ``dates`` selects which day *files* are considered and is therefore not an
    event-level predicate; everything else is matched per event.
    """
    since: datetime | None = None
    until: datetime | None = None
    apps: tuple[str, ...] = ()
    texts: tuple[str, ...] = ()
    projects: tuple[str, ...] = ()
    dates: tuple[str, ...] = ()

    @property
    def is_empty(self) -> bool:
        return not (self.since or self.until or self.apps or self.texts
                    or self.projects or self.dates)

    @property
    def has_event_predicate(self) -> bool:
        return bool(self.since or self.until or self.apps or self.texts or self.projects)


def parse_duration(text: str) -> timedelta:
    """``90m`` / ``2h`` / ``3d`` / ``45s`` -> timedelta. Raises ValueError otherwise."""
    m = _DUR.match(str(text or ""))
    if not m:
        raise ValueError(f"not a duration: {text!r} (use e.g. 30m, 2h, 3d)")
    return timedelta(seconds=float(m.group(1)) * _DUR_UNITS[m.group(2).lower()])


def parse_when(text: str, *, now: datetime) -> datetime:
    """Parse a user-facing instant into a tz-aware datetime in ``now``'s zone.

    Accepts ``HH:MM`` (today), ``YYYY-MM-DD``, ``YYYYMMDD`` and full ISO-8601. A bare
    time means *today* because that is what someone reaching for this command means
    at 14:05 when they say "since 14:00".
    """
    s = str(text or "").strip()
    if not s:
        raise ValueError("empty timestamp")
    if re.fullmatch(r"\d{1,2}:\d{2}", s):
        hh, mm = s.split(":")
        return now.replace(hour=int(hh), minute=int(mm), second=0, microsecond=0)
    if re.fullmatch(r"\d{8}", s):
        s = f"{s[:4]}-{s[4:6]}-{s[6:]}"
    dt = datetime.fromisoformat(s)          # raises ValueError on junk
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=now.tzinfo)


def parse_date_key(text: str) -> str:
    """``2026-08-07`` / ``20260807`` -> the ``YYYYMMDD`` day-file key."""
    s = re.sub(r"[^0-9]", "", str(text or ""))
    if len(s) != 8:
        raise ValueError(f"not a date: {text!r} (use YYYYMMDD or YYYY-MM-DD)")
    return s


# --------------------------------------------------------------------------- #
# Matching (pure)
# --------------------------------------------------------------------------- #
def _iter_strings(obj: Any) -> Iterator[str]:
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, dict):
        for v in obj.values():
            yield from _iter_strings(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _iter_strings(v)


def _iter_process_names(obj: Any) -> Iterator[str]:
    """Every value stored under a process-ish key, at any depth — so a denied app
    seen only as a background *satellite* is still found by ``--app``."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k in _PROCESS_KEYS and isinstance(v, str):
                yield v
            else:
                yield from _iter_process_names(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _iter_process_names(v)


def matches(ev: dict, criteria: Criteria) -> bool:
    """True if this persisted event dict should be forgotten.

    ``--title`` searches **every** string in the payload rather than one blessed
    field. Someone forgetting a client name wants it gone from window titles, file
    paths, commit messages and narration alike, and over-matching here costs a bit
    of extra journal detail while under-matching leaves the thing they asked to
    remove sitting on disk.
    """
    if criteria.is_empty:
        return False                        # never a wildcard — see the module docstring

    if criteria.since or criteria.until:
        when = effective_dt(ev)
        if when is None:
            return False                    # refuse to guess when it happened
        if criteria.since and when < criteria.since:
            return False
        if criteria.until and when > criteria.until:
            return False

    payload = ev.get("payload") or {}
    if criteria.apps:
        names = [n.lower() for n in _iter_process_names(payload)]
        if not any(a in n for a in criteria.apps for n in names):
            return False

    if criteria.texts:
        blob = "\n".join(_iter_strings(payload)).lower()
        if not any(t in blob for t in criteria.texts):
            return False

    if criteria.projects:
        pid = str((ev.get("attribution") or {}).get("project_id", ""))
        if pid not in criteria.projects:
            return False

    return True


def select_events(events: Iterable[dict], criteria: Criteria) -> list[str]:
    """The ``event_id``s that match — the pure core, used by the preview and tests."""
    return [str(e.get("event_id", "")) for e in events if matches(e, criteria)]


# --------------------------------------------------------------------------- #
# Working out one day (pure)
# --------------------------------------------------------------------------- #
@dataclass
class _Line:
    start: int                      # where it is in the file
    raw: bytes
    ev: dict[str, Any] | None


def _lines_of(data: bytes) -> list[_Line]:
    out, at = [], 0
    for line in data.split(b"\n"):
        raw = line.strip(store.BLANK)
        if raw:
            out.append(_Line(at + line.index(raw), raw, store.parse_line(raw)))
        at += len(line) + 1
    return out


@dataclass
class _Decision:
    """What goes from one day, in both places."""
    lines: list[_Line] = field(default_factory=list)
    rows: list[int] = field(default_factory=list)
    ids: set[str] = field(default_factory=set)
    files: dict[str, FileRow | None] = field(default_factory=dict)
    folders: list[str] = field(default_factory=list)
    marks: set[bytes] = field(default_factory=set)
    # For the preview:
    total: int = 0
    damaged: int = 0
    alongside: int = 0              # saves that go only because of the stretch they are in
    types: Counter = field(default_factory=Counter)
    shown: list[dict[str, Any]] = field(default_factory=list)

    @property
    def matched(self) -> int:
        return sum(self.types.values())

    @property
    def in_database(self) -> bool:
        return bool(self.rows or self.files or self.folders)


def _hit(ev: dict[str, Any], criteria: Criteria) -> bool:
    # A date-only selection means "this whole day"; anything else is per-event.
    return matches(ev, criteria) if criteria.has_event_predicate else True


def _hits_between(ev: dict[str, Any], start: str, end: str, criteria: Criteria) -> bool:
    """Like ``_hit`` for something that lasted: the time window only has to touch it."""
    if criteria.since or criteria.until:
        first, last = (effective_dt({"ts_wall": t}) for t in (start, end))
        if first is None or last is None:
            return False
        if (criteria.since and last < criteria.since) or (
                criteria.until and first > criteria.until):
            return False
    return _hit(ev, replace(criteria, since=None, until=None))


def _inside(ts: str, span: list[Any]) -> bool:
    at, first, last = (effective_dt({"ts_wall": t}) for t in (ts, span[0], span[1]))
    return at is not None and first is not None and last is not None and first <= at <= last


def _after_removal(row: FileRow, gone: list[list[Any]], saves: list[dict[str, Any]],
                   path: str) -> FileRow | None:
    """A file's record without the stretches in ``gone``; None when nothing is left."""
    spans = [s for s in row.spans or [] if s not in gone]
    if not spans:
        return None
    count = max(row.saves - sum(sum(s[2].values()) for s in gone),
                sum(sum(s[2].values()) for s in spans))
    last = row.last or {}
    if any(_inside(last.get("ts_wall", ""), s) for s in spans):
        return FileRow(count, spans, last)
    left = [ev for ev in saves if any(_inside(ev["ts_wall"], s) for s in spans)]
    if left:
        return FileRow(count, spans, store.latest(left))
    # The record of the latest save is itself forgotten. What can still be said about the
    # one before it is when it was and what kind it was.
    start, end, actions = spans[-1]
    action = next(iter(actions)) if len(actions) == 1 else "modified"
    return FileRow(count, spans, {
        "event_id": "", "type": "FILE_CHANGE", "ts_wall": end, "trust": last.get("trust", ""),
        "source": last.get("source") or {}, "payload": {"path": path, "action": action}})


def _decide(day: str, lines: list[_Line], rows: DayRows, known: Known,
            criteria: Criteria) -> _Decision:
    out = _Decision()
    events = [line for line in lines if line.ev is not None]
    out.damaged = len(lines) - len(events)
    saves: dict[str, list[_Line]] = {}
    noise: dict[str, list[_Line]] = {}
    whole: list[_Line] = []
    # Forgotten already, but still in the file: an earlier run was stopped half way.
    left_over: list[_Line] = []
    for line in events:
        if not store.is_countable_save(line.ev):
            whole.append(line)
        elif store.fingerprint(line.ev) in known.forgotten:
            left_over.append(line)
        elif (folder := store.folder_of(line.ev)) is not None:
            noise.setdefault(folder, []).append(line)
        else:
            saves.setdefault(line.ev["payload"]["path"], []).append(line)

    def take(line: _Line) -> None:
        out.lines.append(line)
        out.marks.add(store.fingerprint(line.ev))
        out.types[str(line.ev.get("type", "?"))] += 1
        out.shown.append(line.ev)

    for line in left_over:
        out.total += 1
        take(line)

    # Events: a match in either copy removes every copy. An import gives an event without an
    # id one made from its content. That id says which row is the line's copy, also when the
    # row no longer has the title the line matches by.
    in_rows = {eid for _, eid, _ in rows.events if eid}
    nth: Counter[str] = Counter()
    marks: list[bytes] = []
    for line in whole:
        mark = store.fingerprint(line.ev)
        if not line.ev.get("event_id"):
            first = store.line_id(day, line.ev, 0)
            eid = store.line_id(day, line.ev, nth[first]) if nth[first] else first
            nth[first] += 1
            if eid in in_rows:
                mark = store.fingerprint({"event_id": eid})
        marks.append(mark)
    gone = {mark for mark, line in zip(marks, whole)
            if _hit(line.ev, criteria) or store.fingerprint(line.ev) in known.forgotten}
    gone |= {store.fingerprint(ev) for _, _, ev in rows.events
             if ev is not None and _hit(ev, criteria)}
    in_file = set(marks)
    for mark, line in zip(marks, whole):
        out.total += 1
        if mark in gone:
            take(line)
            if line.ev.get("event_id"):
                out.ids.add(str(line.ev["event_id"]))
    for row, eid, ev in rows.events:
        mark = store.fingerprint(ev if ev is not None else {"event_id": eid, "row": row})
        out.total += mark not in in_file
        if mark in gone:
            out.rows.append(row)
            out.marks.add(mark)
            if eid:
                out.ids.add(str(eid))
            if mark not in in_file:
                out.types[str(ev.get("type", "?"))] += 1
                out.shown.append(ev)
        elif ev is None and mark not in in_file:
            out.damaged += 1

    # Files: whole stretches, worked out over what either place knows of them.
    for path in sorted(saves.keys() | rows.files.keys()):
        here, row = saves.get(path, []), rows.files.get(path)
        counted = [line.ev for line in here if store.fingerprint(line.ev) in known.counted]
        out.total += len(here) + max((row.saves if row else 0) - len(counted), 0)
        if row is not None and (row.spans is None or row.last is None):
            # When it was saved is unknown, so only its name can be matched.
            about = {"type": "FILE_CHANGE", "payload": {"path": path}}
            if _hit(about, criteria):
                out.files[path] = None
                out.types["FILE_CHANGE"] += max(row.saves - len(counted), 0)
                out.shown.append(about)
            else:
                out.damaged += 1
            row = None
        spans: list[list[Any]] = list(row.spans) if row else []
        for line in here:
            summary = store.summary_of(line.ev)
            spans = store.add_span(spans, summary.span if summary else store.save_span(line.ev))
        in_row = list(store.file_events(day, path, row)) if row else []
        removed: list[list[Any]] = []
        for span in spans:
            part = [line for line in here if _inside(line.ev["ts_wall"], span)]
            direct = [line for line in part if _hit(line.ev, criteria)]
            stored = [ev for ev in in_row if _inside(ev["ts_wall"], span)]
            if not direct and not any(
                    _hits_between(ev, span[0], span[1], criteria) for ev in stored) and not any(
                    _hits_between(line.ev, span[0], span[1], criteria) for line in part):
                continue
            for line in part:
                take(line)
            out.alongside += len(part) - len(direct)
            dropped = [s for s in (row.spans if row else []) if _inside(s[0], span)]
            removed += dropped
            # An export writes a stretch as one line, and that copy may be put back. It is
            # numbered by where the stretch starts, in the database or over both places.
            out.marks |= {store.fingerprint(ev) for ev in stored}
            out.marks.add(store.stretch_mark(day, path, span[0]))
            only_stored = sum(sum(s[2].values()) for s in dropped) - len(
                [ev for ev in counted if _inside(ev["ts_wall"], span)])
            if only_stored > 0:
                out.types["FILE_CHANGE"] += only_stored
                if not part:
                    out.shown += stored
        if removed:
            out.files[path] = _after_removal(row, removed, counted, path)
            if row.last.get("event_id"):
                out.marks |= {store.fingerprint(row.last)} if any(
                    _inside(row.last["ts_wall"], s) for s in removed) else set()

    # Build output: one count per folder.
    for folder in sorted(noise.keys() | rows.folders.keys()):
        here, count = noise.get(folder, []), rows.folders.get(folder)
        counted_n = sum(store.fingerprint(line.ev) in known.counted for line in here)
        only_stored = max((count.saves if count else 0) - counted_n, 0)
        out.total += len(here) + only_stored
        direct = [line for line in here if _hits_between(
            line.ev, line.ev["ts_wall"], line.ev["payload"].get("until") or line.ev["ts_wall"],
            criteria)]
        summary = store.folder_event(day, folder, count) if count else None
        if not direct and not (summary and _hits_between(
                summary, count.first, count.last, criteria)):
            continue
        for line in here:
            take(line)
        out.alongside += len(here) - len(direct)
        out.marks.add(store.stretch_mark(day, folder, "folder"))
        if count:
            out.folders.append(folder)
            out.types["FILE_CHANGE"] += only_stored
            if not here:
                out.shown.append(summary)
    out.types = +out.types
    return out


# --------------------------------------------------------------------------- #
# Planning (reads, never writes)
# --------------------------------------------------------------------------- #
@dataclass
class DayPlan:
    date: str
    path: Path
    total: int = 0
    matched: int = 0
    damaged: int = 0                # records nobody could read, so nobody could match
    alongside: int = 0
    types: dict[str, int] = field(default_factory=dict)
    samples: list[str] = field(default_factory=list)


@dataclass
class ForgetPlan:
    days: list[DayPlan] = field(default_factory=list)
    unreadable: list[str] = field(default_factory=list)
    # Per searched day, matched or not: "nothing matches" is not the whole truth when
    # part of the day could not be searched.
    damaged: dict[str, int] = field(default_factory=dict)
    problem: str = ""               # why the database could not be searched
    reports: int = 0                # agent reports kept after they were read
    report_samples: list[str] = field(default_factory=list)
    report_errors: list[str] = field(default_factory=list)
    not_searched: list[Path] = field(default_factory=list)      # copies nobody looks into

    @property
    def is_empty(self) -> bool:
        return not self.matched and not self.reports

    @property
    def matched(self) -> int:
        return sum(d.matched for d in self.days)

    @property
    def emptied(self) -> list[DayPlan]:
        return [d for d in self.days if d.matched and d.matched >= d.total]


def _describe(ev: dict) -> str:
    """One short line identifying an event in the preview. Shows the content the
    user is about to delete — confirming blind would be the worse failure."""
    p = ev.get("payload") or {}
    who = (p.get("anchor") or p.get("path") or p.get("message") or p.get("note")
           or p.get("summary") or p.get("process") or "")
    who = str(who).replace("\n", " ")
    if len(who) > 76:
        who = who[:73] + "..."
    return f"  {str(ev.get('ts_wall', ''))[11:16]}  {ev.get('type', '?'):<14} {who}"


def plan_forget(events_dir: Path | str, criteria: Criteria, *,
                samples_per_day: int = 3) -> ForgetPlan:
    """Work out what would go. Reads only; the caller decides whether to apply."""
    plan = ForgetPlan()
    root = Path(events_dir)
    # Empty criteria select nothing, here and in apply_forget. Belt and braces: the
    # CLI rejects it too, but "no filters" must never be able to reach the rewrite
    # loop as "match everything".
    if criteria.is_empty:
        return plan
    path = store.database_beside(root)
    db = store.open_reader(path) if path is not None and path.exists() else None
    ids: set[str] = set()
    aside = store.WaitingDays(root)
    try:
        try:
            aside.read()
            if aside.damaged:
                plan.damaged[aside.damaged_in] = aside.damaged
        except OSError:
            plan.unreadable.append(str(aside.file.path))
            aside = None
        for path in _day_paths(root, criteria, db, plan, aside):
            try:
                lines = _lines_of(path.read_bytes()) if path.exists() else []
                lines += _waiting_lines(path.stem, lines, aside)
            except OSError:
                plan.unreadable.append(str(path))
                continue
            rows, known = _nothing_stored()
            if db is not None and not plan.problem:
                try:
                    rows, known = db.snapshot(path.stem, [x.ev for x in lines if x.ev])
                except StoreError as exc:
                    plan.problem = str(exc)
            found = _decide(path.stem, lines, rows, known, criteria)
            if found.damaged:
                plan.damaged[path.stem] = found.damaged
            ids |= found.ids
            if found.matched:
                plan.days.append(DayPlan(
                    date=path.stem, path=path, total=found.total + found.damaged,
                    matched=found.matched, damaged=found.damaged, alongside=found.alongside,
                    types=dict(found.types),
                    samples=[_describe(ev) for ev in found.shown[:samples_per_day]]))
        for day in _whole_days(criteria) if aside is not None else ():
            if n := aside.damaged_of(day):
                own = next((d for d in plan.days if d.date == day), None)
                if own is None:
                    own = DayPlan(date=day, path=root / f"{day}.jsonl")
                    plan.days.append(own)
                own.total += n
                own.matched += n
                own.types["unreadable"] = n
        folder = _reports_folder(root)
        goes = _report_test(folder, criteria, ids, db)
        picked = [r for _, reports in _report_files(folder, plan.report_errors)
                  for r in reports if goes(r)]
        plan.not_searched = _not_searched(root)
        plan.reports = len(picked)
        plan.report_samples = [_describe_report(r) for r in picked[:samples_per_day]]
    finally:
        if db is not None:
            db.close()
    return plan


def _not_searched(root: Path) -> list[Path]:
    """Files that may hold the same text and that this command never opens: report files
    that could not be read, and old copies of events in the data folder."""
    if store.database_beside(root) is None:     # a folder of its own, with nothing beside it
        return []
    from throughlog import importer     # only needed for this
    aside = root.parent / "agent_drop" / ASIDE
    return sorted({p for p in aside.glob("*") if p.is_file()}
                  | set(importer.old_copies(root.parent)))


def _describe_report(report: dict[str, Any]) -> str:
    payload = report.get("payload")
    return _describe({**report, "payload": payload if isinstance(payload, dict) else {}})


def _whole_days(criteria: Criteria) -> tuple[str, ...]:
    """The days that go whatever is in them, so also what nobody can read of them."""
    return () if criteria.has_event_predicate else tuple(dict.fromkeys(criteria.dates))


def _nothing_stored() -> tuple[DayRows, Known]:
    return DayRows([], {}, {}), Known({}, set(), set())


def _waiting_lines(day: str, lines: list[_Line], aside: store.WaitingDays | None
                   ) -> list[_Line]:
    """The day's events the database could not take yet, without copies of ``lines``."""
    waits = aside.read().get(day, []) if aside is not None else []
    there = {store.fingerprint(x.ev) for x in lines if x.ev} if waits else set()
    return [_Line(-1, raw, ev) for raw, ev in waits if store.fingerprint(ev) not in there]


def _day_paths(root: Path, criteria: Criteria, db: Database | None,
               told: "ForgetPlan | ForgetOutcome",
               aside: store.WaitingDays | None) -> list[Path]:
    paths = set(root.glob("*.jsonl"))
    if aside is not None:
        paths |= {root / f"{day}.jsonl" for day in aside.read()}
    if db is not None:
        try:
            paths |= {root / f"{day}.jsonl" for day in db.days()}
        except StoreError as exc:
            told.problem = str(exc)
    return sorted(p for p in paths if not criteria.dates or p.stem in criteria.dates)


def _unchecked(where: str, n: int) -> str:
    """``where`` is a day, or a file beside the database, which the owner may delete."""
    return (f"  warning: {where} has {n} damaged record(s) that could not be checked; they "
            "are kept." + ("" if where.isdigit() else
                           " If they may hold it, delete that file from the data folder."))


def _unchecked_lines(plan: ForgetPlan) -> list[str]:
    """What this command could not look inside. Said out loud because the text someone
    wants gone may be sitting in exactly the line that could not be read."""
    out = [_unchecked(where, n) for where, n in sorted(plan.damaged.items())]
    out.extend(f"  warning: could not read {bad} — left untouched."
               for bad in plan.unreadable)
    out.extend(f"  warning: agent report {bad}" for bad in plan.report_errors)
    if plan.not_searched:
        out.append("  warning: these files are not searched. If one may hold the text, delete "
                   "it yourself:")
        out.extend(f"    {path}" for path in plan.not_searched[:20])
        if len(plan.not_searched) > 20:
            out.append(f"    and {len(plan.not_searched) - 20} more")
    if plan.problem:
        out.append(f"  warning: the database could not be searched: {plan.problem}")
    return out


def format_plan(plan: ForgetPlan, criteria: Criteria) -> str:
    if plan.is_empty:
        return "\n".join(["[tl] nothing matches — nothing to forget.",
                          *_unchecked_lines(plan)])
    out: list[str] = []
    if plan.matched:
        out.append(f"[tl] would remove {plan.matched} event(s) "
                   f"from {len(plan.days)} day(s):")
    for d in plan.days:
        kinds = ", ".join(f"{k} x{v}" for k, v in sorted(d.types.items()))
        out.append(f"  {d.date}: {d.matched}/{d.total} events  ({kinds})")
        out.extend(d.samples)
        if d.matched > len(d.samples):
            out.append(f"    … and {d.matched - len(d.samples)} more")
        if d.alongside:
            out.append(f"    includes {d.alongside} file save(s) from the same stretch of "
                       "work as a match. A stretch is removed as a whole.")
    for d in plan.emptied:
        out.append(f"  note: {d.date} would be emptied completely.")
    if plan.reports:
        out.append(f"[tl] would remove {plan.reports} processed agent report(s), kept after they "
                   "were read:")
        out.extend(plan.report_samples)
        if plan.reports > len(plan.report_samples):
            out.append(f"    … and {plan.reports - len(plan.report_samples)} more")
    out.extend(_unchecked_lines(plan))
    return "\n".join(out)


# --------------------------------------------------------------------------- #
# Applying (writes)
# --------------------------------------------------------------------------- #
@dataclass
class ForgetOutcome:
    removed: int = 0
    kept: int = 0
    files_rewritten: int = 0
    files_deleted: int = 0
    sidecars_removed: int = 0
    damaged_kept: int = 0
    reports_removed: int = 0
    unchecked: str = ""             # what is left that nobody could read, among the waiting
    problem: str = ""               # why the database could not be changed
    errors: list[str] = field(default_factory=list)


def _referenced_diffs(events_dir: Path) -> set[str] | None:
    """Shared with retention through ``store.referenced_diffs``. ``None`` means "unknown",
    never "nothing is referenced": the caller skips the sidecar sweep."""
    return referenced_diffs(events_dir)


def _was_imported(path: Path) -> bool:
    try:
        record = safejson.read_object(path.parent.parent / store.IMPORT_RECORD) or {}
    except (OSError, ValueError):
        return True                     # keeping the blanks is always safe
    days = record.get("days")
    return isinstance(days, dict) and path.stem in days


def _remove_lines(path: Path, lines: list[_Line], out: ForgetOutcome) -> None:
    """Overwrite ``lines`` with spaces where they stand, then close the gaps."""
    if not lines:
        return
    with open(path, "r+b") as f:
        for line in lines:
            f.seek(line.start)
            if f.read(len(line.raw)) != line.raw:
                raise OSError("it changed while it was being read. Run the same command again")
            f.seek(line.start)
            f.write(b" " * len(line.raw))
        f.flush()
        os.fsync(f.fileno())
    out.files_rewritten += 1
    if path.stem >= datetime.now().strftime("%Y%m%d"):
        return                      # capture may be adding to it: the blanks can stay
    keep = [raw for raw, _ in store.iter_lines(path.read_bytes())]
    try:
        if keep and _was_imported(path):
            # The import record says how far this file was read, so its lines stay put.
            with open(path, "ab") as f:
                f.write(b"\n")
        elif keep:
            tmp = path.with_suffix(path.suffix + ".tmp")
            tmp.write_bytes(b"\n".join(keep) + b"\n")
            tmp.replace(path)
        else:
            path.unlink()
            out.files_rewritten -= 1
            out.files_deleted += 1
    except OSError:                 # still held open by capture; the text is gone already
        with open(path, "ab") as f:
            f.write(b"\n")          # a new size, so the day still counts as changed


def _remove_waiting(file: Waiting | None, day: str, marks: set[bytes]) -> None:
    def new(raw: bytes) -> bytes | None:
        ev = store.parse_line(raw)
        goes = ev is not None and store.day_of(ev.get("ts_wall")) == day \
            and store.fingerprint(ev) in marks
        return b"" if goes else None
    if file is not None:
        file.change(new)


def _reports_folder(events_dir: Path) -> Path:
    return events_dir.parent / "agent_drop" / "_processed"


def _report_files(folder: Path, errors: list[str]) -> Iterator[tuple[Path, list[Any]]]:
    """Agent reports are kept after they are read in, which is one more copy of the same
    text."""
    for path in sorted(folder.glob("*.json")) if folder.is_dir() else []:
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError, RecursionError):
            errors.append(f"{path}: could not be checked; it is kept.")
            continue
        yield path, data if isinstance(data, list) else [data]


def _report_test(folder: Path, criteria: Criteria, ids: set[str],
                 db: Database | None) -> Callable[[Any], bool]:
    """Whether a report goes: it matches, or its event does or was forgotten before."""
    def event_id(report: dict[str, Any]) -> str:
        return str(report.get("event_id") or "")

    named = {event_id(r) for _, reports in _report_files(folder, [])
             for r in reports if isinstance(r, dict)} - {""}
    forgotten: set[bytes] = set()
    if db is not None and named:
        try:
            forgotten = db.known([{"event_id": i} for i in named]).forgotten
        except StoreError:
            pass                    # the caller has already said it cannot be read

    def goes(report: Any) -> bool:
        if not isinstance(report, dict):
            return False
        eid = event_id(report)
        if eid and (eid in ids or store.fingerprint({"event_id": eid}) in forgotten):
            return True
        if criteria.dates and store.day_of(report.get("ts_wall")) not in criteria.dates:
            return False
        shaped = isinstance(report.get("payload") or {}, dict) and isinstance(
            report.get("attribution") or {}, dict)
        return shaped and _hit(report, criteria)

    return goes


def remove_reports(folder: Path, goes: Callable[[Any], bool], errors: list[str]) -> int:
    """Delete the processed agent reports ``goes`` picks. Shared with retention."""
    removed = 0
    for path, reports in _report_files(folder, errors):
        keep = [r for r in reports if not goes(r)]
        if len(keep) == len(reports):
            continue
        try:
            if keep:
                tmp = path.with_suffix(".tmp")
                tmp.write_text(json.dumps(keep, ensure_ascii=False), encoding="utf-8")
                tmp.replace(path)
            else:
                path.unlink()
            removed += len(reports) - len(keep)
        except OSError as exc:
            errors.append(f"{path}: {exc}")
    return removed


# How often one day is read again while capture keeps adding matches to it.
_MAX_ROUNDS = 10


def _forget_day(path: Path, criteria: Criteria, db: Database | None, beside: Path | None,
                aside: store.WaitingDays | None, ids: set[str], out: ForgetOutcome) -> None:
    """One day, until a fresh look at every place finds nothing more to remove."""
    removed = 0
    counted: set[bytes] = set()     # gone from the database, its line found a round later
    for _ in range(_MAX_ROUNDS):
        try:
            lines = _lines_of(path.read_bytes()) if path.exists() else []
            lines += _waiting_lines(path.stem, lines, aside)
        except OSError as exc:
            out.errors.append(f"{path}: {exc}")
            return
        found = _decide(path.stem, lines, *_nothing_stored(), criteria)
        if db is not None and not out.problem and (found.matched or beside.exists()):
            try:
                with db.editing():
                    found = _decide(path.stem, lines, *db.snapshot(
                        path.stem, [x.ev for x in lines if x.ev]), criteria)
                    db.remember_forgotten(found.marks)
                    db.remove_events(found.rows, found.ids)
                    for name, row in found.files.items():
                        db.set_file(path.stem, name, row)
                    for folder in found.folders:
                        db.remove_folder(path.stem, folder)
            except StoreError as exc:
                out.problem = str(exc)
        if not found.matched:
            if removed:
                out.kept += found.total + found.damaged
                out.damaged_kept += found.damaged
            return
        ids |= found.ids
        try:
            _remove_lines(path, [x for x in found.lines if x.start >= 0], out)
            if aside is not None:
                _remove_waiting(aside.file, path.stem, found.marks)
        except OSError as exc:
            out.errors.append(f"{path}: {exc}")
            return
        here = found.matched - sum(store.fingerprint(x.ev) in counted for x in found.lines)
        counted |= found.marks
        removed += found.matched
        out.removed += here
    out.errors.append(f"{path}: matching events kept arriving, so some may be left. "
                      "Run the same command again.")


def _sweep(root: Path, diffs_dir: Path, db: Database | None, out: ForgetOutcome) -> None:
    """Remove what deleted events leave behind. Takes nothing that is still captured, so it
    is safe to run whether or not this run removed anything."""
    if db is not None:
        left = db.clean_up()
        if left:
            out.errors.append(f"deleted text may still be in the database's temporary "
                              f"file: {left}. Run the same command again later.")
    # Left by a rewrite that was interrupted.
    for tmp in [*root.glob("*.jsonl.tmp"), *_reports_folder(root).glob("*.tmp")]:
        try:
            tmp.unlink()
        except OSError as exc:
            out.errors.append(f"{tmp}: {exc}")
    patches = sorted(diffs_dir.glob("*.patch")) if diffs_dir.is_dir() else []
    if not patches:
        return
    live = _referenced_diffs(root)
    if live is None:
        out.errors.append("skipped the diff-sidecar sweep: the captured events could "
                          "not all be read, so orphans cannot be identified safely.")
        return
    for patch in patches:
        if patch.stem in live:
            continue
        try:
            patch.unlink()
            out.sidecars_removed += 1
        except OSError as exc:
            out.errors.append(f"{patch}: {exc}")


def _diffs_folder(root: Path, diffs_dir: Path | str | None) -> Path:
    return Path(diffs_dir) if diffs_dir is not None else root.parent / "diffs"


def finish_forget(events_dir: Path | str, criteria: Criteria, *,
                  diffs_dir: Path | str | None = None) -> ForgetOutcome:
    """The clean-up alone, for when nothing matches: an earlier run may have been stopped
    before it got there. Removes no captured event, so it needs no preview."""
    root = Path(events_dir)
    out = ForgetOutcome()
    if criteria.is_empty:
        return out
    beside = store.database_beside(root)
    db = Database(beside) if beside is not None and beside.exists() else None
    try:
        _sweep(root, _diffs_folder(root, diffs_dir), db, out)
    finally:
        if db is not None:
            db.close()
    return out


def apply_forget(events_dir: Path | str, criteria: Criteria, *,
                 diffs_dir: Path | str | None = None) -> ForgetOutcome:
    """Remove the matches from the database, the events waiting for it, the day files and
    the processed agent reports, then drop any diff sidecar nothing references any more.

    The database goes first, in one transaction per day that also remembers what was
    forgotten. If anything stops this half way, running it again finishes the job: what is
    left is found by its text or by the mark of its event.

    Criteria are re-evaluated here rather than replaying a list from the preview. Live
    capture may have added a newly-matching event since, so the outcome reports what
    actually happened rather than echoing the plan.
    """
    root = Path(events_dir)
    out = ForgetOutcome()
    if criteria.is_empty:
        return out
    beside = store.database_beside(root)
    # Opened even when there is none yet: what is forgotten has to be remembered before
    # old files are imported into a new one.
    db = Database(beside) if beside is not None and root.parent.is_dir() else None
    ids: set[str] = set()
    try:
        listed = db if db is not None and beside.exists() else None
        aside = store.WaitingDays(root)
        try:
            aside.read()
        except OSError as exc:
            out.errors.append(f"{aside.file.path}: {exc}")
            aside = None
        for path in _day_paths(root, criteria, listed, out, aside):
            _forget_day(path, criteria, db, beside, aside, ids, out)
        if aside is not None:
            try:
                out.removed += sum(map(aside.remove_damaged, _whole_days(criteria)))
                aside.read()
                if aside.damaged:
                    out.unchecked = _unchecked(aside.damaged_in, aside.damaged)
            except OSError as exc:
                out.errors.append(f"{aside.file.path}: {exc}")
        stored = db if db is not None and beside.exists() else None
        folder = _reports_folder(root)
        out.reports_removed += remove_reports(
            folder, _report_test(folder, criteria, ids, stored), out.errors)
        if out.problem:
            out.errors.append(f"the database could not be changed: {out.problem}. "
                              "Run the same command again.")
            stored = None
        _sweep(root, _diffs_folder(root, diffs_dir), stored, out)
    finally:
        if db is not None:
            db.close()
    return out


def format_outcome(outcome: ForgetOutcome, plan: ForgetPlan,
                   still: Iterable[str] = ()) -> str:
    """``still`` names the changed days whose journal section no ordinary run writes again,
    because the day can no longer be read completely."""
    out = [f"[tl] forgot {outcome.removed} event(s); "
           f"{outcome.files_rewritten} file(s) rewritten, "
           f"{outcome.files_deleted} removed, "
           f"{outcome.sidecars_removed} diff sidecar(s) deleted."]
    if outcome.reports_removed:
        out.append(f"[tl] {outcome.reports_removed} processed agent report(s) deleted.")
    still = sorted(still)
    if still:
        out.append("[tl] NOT forgotten in the journal: it still has the text for the day(s) "
                   "below. They can no longer be read completely, so an ordinary run leaves "
                   "them as they are. This writes one again from what can be read; it says "
                   "what is lost and asks first:")
        out += [f"       python -m throughlog.cli synthesize --date {d} --rebuild-partial"
                for d in still]
    days = sorted({d.date for d in plan.days} - set(still))
    if days:
        # Say this plainly. The journal is derived from these events but is not
        # rewritten here, and a "forget" that leaves the text in archive.md would be
        # a false assurance rather than a partial one.
        out.append("[tl] journal/ is not rewritten by this command. Re-synthesize the "
                   "affected day(s) to rebuild their deterministic archive sections:")
        out += [f"       python -m throughlog.cli synthesize --date {d}" for d in days]
    if days or still:
        out.append("[tl] LLM prose already written (overview.md, entries/) is not "
                   "regenerated without a key — check it if it may mention this.")
    if outcome.damaged_kept:
        out.append(f"[tl] {outcome.damaged_kept} damaged record(s) in the changed day(s) "
                   "could not be checked and were kept as they were.")
    if outcome.unchecked:
        out.append(outcome.unchecked)
    for e in outcome.errors:
        out.append(f"  error: {e}")
    return "\n".join(out)
