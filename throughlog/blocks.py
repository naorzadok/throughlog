"""The shape of a day, as a handful of blocks instead of thousands of events.

A single day in the real store is 2,686 timeline rows. Every one of them is true
and none of them answers the question people actually ask a journal — *what did
the day look like?* You cannot see "three hours on checkout, a long meeting,
away until four, then an agent finished the migration" in a list, at any length,
because a list has no shape. This module is the missing middle: it folds an
ordered event stream into contiguous **blocks**, one per stretch of one kind of
work on one project.

**One block per (project, activity kind), split on a gap.** Both halves matter.
Splitting only on project would file an hour of calls about checkout as an hour
of coding on checkout; splitting only on kind would merge two unrelated projects
into one band. A run ends when the next event is more than :data:`GAP_SEC` later,
because a fifteen-minute hole is the point at which "still going" stops being a
believable description of the same sitting.

**Blocks may overlap, and that is information.** An agent report or a git commit
landing inside an idle stretch is the wedge of this product stated in one row:
the machine worked while you were away. Collapsing it into the idle band, or
suppressing the idle band around it, would delete exactly the fact worth seeing.
A renderer draws overlapping blocks in lanes; it does not get to merge them.

**Three rules for what joins an open block**, each written against a real failure
mode of the naive version:

* An event with **no project** joins whatever is open. Unattributed is *not the
  same as attributed elsewhere*, and a day chopped into two hundred blocks by
  events we simply could not place has no shape at all — which was the whole
  complaint.
* An open block with no project **adopts** the first project that lands in it.
  The block was about that project all along; we just had not identified it yet.
* A **point event** (a save, a commit, a command) joins a block of any working
  kind, while a **session** must match kind exactly. Otherwise a file saved
  during a screenshare would cut a meeting into three.

**Never guesses a time.** An event whose ``ts_wall`` will not parse contributes
nothing rather than landing at an invented position — the same refusal
``forget.py`` makes about time windows. It stays in the archive and the raw log,
which are the tiers that record rather than summarize.

**Machine activity is not a block.** ``System Idle Process`` and the antivirus
would be the largest bands on most days (:mod:`throughlog.sysproc`), and build
output would be the largest file count (:mod:`throughlog.generated`). Neither is
a thing that happened to the person whose day this is. The machine time is still
totalled onto :class:`DayShape` so a page can say so; it is simply not shape.

Pure, stdlib, no I/O and no clock of its own, so the same function serves the
live dashboard and the persisted daily shape written at synthesis time.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, NamedTuple, Sequence

from throughlog import activity, generated, oldtime, sysproc
from throughlog.schema import (
    AGENT_REPORT, CLIPBOARD, DEEP_WORK, FILE_CHANGE, FOCUS_SESSION, GIT_COMMIT,
    IDLE_END, IDLE_START, LONG_RUN, NARRATION, SHELL_COMMAND,
)
from throughlog.timeline import save_count

# Fifteen minutes. Short enough that lunch is a break, long enough that reading a
# page, thinking, or a build finishing is not.
GAP_SEC = 900.0

# The kinds. Three come straight from `activity.py` so the ribbon and the
# archive's "Time by activity" can never disagree about what a meeting is.
KIND_WORK = "work"              # hands on the keyboard, nothing more specific
KIND_MEETING = activity.MEETING
KIND_REVIEW = activity.REVIEW
KIND_DOCS = activity.DOCS
KIND_IDLE = "idle"              # away — the gaps a day is mostly made of
KIND_PRIVATE = "private"        # a denylisted app: deliberately not recorded
KIND_AGENT = "agent"            # your agents worked; you may not have been here
KIND_RUN = "run"                # genuine unattended compute (a real LONG_RUN)

# Kinds a point event may attach itself to. `idle` and `private` are excluded on
# purpose: a save during an idle stretch did not happen because you were there,
# and folding it in would quietly turn "away" into "working".
_ABSORBING = frozenset({KIND_WORK, KIND_MEETING, KIND_REVIEW, KIND_DOCS,
                        KIND_AGENT, KIND_RUN})

# Kinds where the hours are *yours*. `private` is in: a denylisted app is still
# your afternoon, just deliberately unrecorded, and the day is supposed to
# reconstruct to all of itself. `run` and `agent` are out for the reason the
# antivirus is out — an overnight training job and an agent finishing a migration
# are hours the machine spent, and a day is not nineteen hours long.
_ATTENDED = frozenset({KIND_WORK, KIND_MEETING, KIND_REVIEW, KIND_DOCS,
                       KIND_PRIVATE})

# Sessions carry their own span and therefore decide a block's kind. Everything
# else is a point in time that joins one.
_ANCHOR_TYPES = frozenset({FOCUS_SESSION, DEEP_WORK, LONG_RUN,
                           IDLE_START, IDLE_END})

# Types whose `duration_sec` is time actually spent, for `Block.active_sec`.
_TIMED_TYPES = frozenset({FOCUS_SESSION, DEEP_WORK, LONG_RUN})


# --------------------------------------------------------------------------- #
# The block
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class Block:
    """One contiguous stretch of one kind of work.

    ``duration_sec`` is the **span** from ``start`` to ``end`` — what a ribbon
    draws. ``active_sec`` is the summed duration of the sessions inside it — what
    a timesheet would add up. They differ whenever a block closes over a short
    gap, and blocks may overlap, so only ``active_sec`` is safe to total.
    """
    start: str                    # ISO ts of the first thing in it
    end: str                      # ISO ts of the last
    duration_sec: int             # end - start
    project_id: str | None = None
    kind: str = KIND_WORK
    active_sec: int = 0
    files: int = 0                # real files, build output and scratch excluded
    commits: int = 0
    commands: int = 0
    events: int = 0               # everything that landed in it, counted or not

    def to_dict(self) -> dict[str, Any]:
        return {"start": self.start, "end": self.end,
                "duration_sec": self.duration_sec, "project_id": self.project_id,
                "kind": self.kind, "active_sec": self.active_sec,
                "files": self.files, "commits": self.commits,
                "commands": self.commands, "events": self.events}

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Block":
        d = d or {}
        pid = d.get("project_id")
        return cls(start=str(d.get("start", "")), end=str(d.get("end", "")),
                   duration_sec=_as_int(d.get("duration_sec")),
                   project_id=str(pid) if pid else None,
                   kind=str(d.get("kind") or KIND_WORK),
                   active_sec=_as_int(d.get("active_sec")),
                   files=_as_int(d.get("files")),
                   commits=_as_int(d.get("commits")),
                   commands=_as_int(d.get("commands")),
                   events=_as_int(d.get("events")))


@dataclass(frozen=True)
class DayShape:
    """A whole day in the few dozen numbers a page needs to draw it.

    Carries no title, no path and no anchor — which is what makes it safe to
    persist into ``journal/``, the tier retention never ages out, alongside prose
    that has already been through the gate.
    """
    date: str                       # "2026-08-01"
    blocks: tuple[Block, ...] = ()
    machine_sec: int = 0            # antivirus, indexer, System Idle Process

    def to_dict(self) -> dict[str, Any]:
        return {"date": self.date, "machine_sec": self.machine_sec,
                "blocks": [b.to_dict() for b in self.blocks]}

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "DayShape":
        d = d or {}
        raw = d.get("blocks") or []
        return cls(date=str(d.get("date", "")),
                   blocks=tuple(Block.from_dict(b) for b in raw
                                if isinstance(b, dict)),
                   machine_sec=_as_int(d.get("machine_sec")))

    @property
    def active_sec(self) -> int:
        """The hours that were yours — see :data:`_ATTENDED`."""
        return sum(b.active_sec for b in self.blocks if b.kind in _ATTENDED)


# --------------------------------------------------------------------------- #
# Reading an event — tolerant, because a bad field must never lose a day
# --------------------------------------------------------------------------- #
def _as_int(v: object) -> int:
    try:
        return int(round(float(v)))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0


def _as_float(v: object) -> float:
    try:
        return float(v)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0.0


def _payload(ev: Any) -> dict[str, Any]:
    return getattr(ev, "payload", None) or {}


def _project(ev: Any) -> str | None:
    pid = getattr(getattr(ev, "attribution", None), "project_id", None)
    return str(pid) if pid else None


def _parse(ts: object) -> datetime | None:
    """ISO string -> tz-aware datetime, naive read as UTC.

    The same normalization :func:`timeline.effective_dt` performs, and for the
    same reason: the log mixes tz-aware live capture with naive replay corpora,
    and a naive value read in the host's local zone would order a day
    differently on every machine.
    """
    try:
        dt = datetime.fromisoformat(str(ts))
    except (ValueError, TypeError):
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt


def _span(ev: Any) -> tuple[datetime, datetime] | None:
    """``(start, end)`` in real time, or ``None`` when the event has no usable one.

    Sessions carry ``ended``; a shell command carries only a duration; an
    ``IDLE_END`` is back-dated by its own ``away_sec`` so an idle stretch is one
    block even when it is three hours long — and, more importantly, so a day file
    that opens with an ``IDLE_END`` (the idle began before midnight) still shows
    the morning as away rather than as nothing at all.
    """
    start = _parse(getattr(ev, "ts_wall", ""))
    if start is None:
        return None
    off = timedelta(seconds=_as_float(getattr(ev, "clock_offset_sec", 0.0)))
    start -= off
    p = _payload(ev)
    etype = getattr(ev, "type", "")

    if etype == IDLE_END:
        return start - timedelta(seconds=max(0.0, _as_float(p.get("away_sec")))), start
    if etype in (FOCUS_SESSION, DEEP_WORK, LONG_RUN, SHELL_COMMAND):
        ended = _parse(p.get("ended"))
        if ended is not None:
            ended -= off
            if ended >= start:
                return start, ended
        return start, start + timedelta(
            seconds=max(0.0, _as_float(p.get("duration_sec"))))
    if etype == FILE_CHANGE:              # a stretch of saves carries when it ended
        until = _parse(p.get("until"))
        if until is not None:
            return start, max(start, until - off)
    return start, start


def event_kind(ev: Any) -> str | None:
    """Which band an event belongs to, or ``None`` when it is not part of the shape.

    ``None`` is returned for exactly the two things the rest of the codebase has
    already decided are not work: a machine session, and a build artifact or
    save-scratch file. Both remain in the archive and in the raw log.
    """
    p = _payload(ev)
    etype = getattr(ev, "type", "")

    if etype in (IDLE_START, IDLE_END):
        return KIND_IDLE
    if etype == LONG_RUN:
        return None if sysproc.is_machine_session(p) else KIND_RUN
    if etype in (FOCUS_SESSION, DEEP_WORK):
        if sysproc.is_machine_session(p):
            return None
        # An anonymized session keeps its hours and loses everything else, so the
        # day still reconstructs to 100% of itself and a private stretch reads as
        # deliberately unrecorded rather than as a hole (privacy/app_policy.py).
        if p.get("private"):
            return KIND_PRIVATE
        act = activity.classify(str(p.get("anchor") or ""),
                                str(p.get("process") or ""))
        return act.kind or KIND_WORK
    if etype == AGENT_REPORT:
        return KIND_AGENT
    if etype == FILE_CHANGE:
        return None if generated.is_noise_event(p) else KIND_WORK
    if etype in (GIT_COMMIT, SHELL_COMMAND, NARRATION, CLIPBOARD):
        return KIND_WORK
    return None


def _session_sec(payload: dict[str, Any], all_hours: bool) -> float:
    """``all_hours`` is for what is written to disk; see `oldtime.py`."""
    return max(0.0, _as_float(payload.get("duration_sec") if all_hours
                              else oldtime.seconds(payload)))


class _Open:
    """A block still being built. Mutable; frozen on close."""

    __slots__ = ("start", "end", "project_id", "kind", "active", "files",
                 "commits", "commands", "events", "members", "all_hours")

    def __init__(self, start: datetime, end: datetime,
                 project_id: str | None, kind: str, all_hours: bool = False) -> None:
        self.all_hours = all_hours
        self.start, self.end = start, end
        self.project_id, self.kind = project_id, kind
        self.active = 0.0
        self.files = self.commits = self.commands = self.events = 0
        self.members: list[Any] = []

    def add(self, ev: Any, start: datetime, end: datetime) -> None:
        if start < self.start:
            self.start = start
        if end > self.end:
            self.end = end
        self.members.append(ev)
        etype = getattr(ev, "type", "")
        p = _payload(ev)
        count = 1
        if etype in _TIMED_TYPES:
            self.active += _session_sec(p, self.all_hours)
        elif etype == FILE_CHANGE:
            count = save_count(p)
            self.files += count
        elif etype == GIT_COMMIT:
            self.commits += 1
        elif etype == SHELL_COMMAND:
            # A coalesced loop is one event and forty runs (`sources/shell.py`).
            self.commands += max(1, _as_int(p.get("repeats")))
        self.events += count

    def freeze(self) -> Block:
        return Block(start=self.start.isoformat(), end=self.end.isoformat(),
                     duration_sec=max(0, _as_int(
                         (self.end - self.start).total_seconds())),
                     project_id=self.project_id, kind=self.kind,
                     active_sec=_as_int(self.active), files=self.files,
                     commits=self.commits, commands=self.commands,
                     events=self.events)


# --------------------------------------------------------------------------- #
# The fold
# --------------------------------------------------------------------------- #
class Group(NamedTuple):
    """A block and the events that made it, in the order they happened."""
    block: Block
    events: tuple[Any, ...]


@dataclass(frozen=True)
class Fold:
    """The whole result of folding a stream: the shape, and what it left out.

    ``excluded`` is the point of the second field. A page that draws only the
    blocks is a page that silently stopped showing the antivirus, the build
    output and any event whose timestamp would not parse — and the timeline is
    the surface people open precisely when they want to check. It is never a
    reason to *drop* an event; it is a reason to render it somewhere labelled.
    """
    groups: tuple[Group, ...] = ()
    excluded: tuple[Any, ...] = ()

    @property
    def blocks(self) -> list[Block]:
        return [g.block for g in self.groups]


def fold(events: Iterable[Any], *, gap_sec: float = GAP_SEC,
         window: tuple[datetime, datetime] | None = None,
         all_hours: bool = False) -> Fold:
    """Fold an event stream into blocks, ordered by when each one started.

    Input order does not matter: the events are sorted by their own real start
    time first, so this works equally on a reconciled timeline and on a raw
    day-file read back in arrival order.

    ``window`` clips every span into ``[lo, hi)`` and is how :func:`day_shape`
    keeps a day's shape about that day. Without it this function is deliberately
    unclipped — it describes the stream it was handed and nothing else.
    """
    prepared: list[tuple[datetime, datetime, str, str | None, Any]] = []
    excluded: list[Any] = []
    for ev in events or ():
        kind = event_kind(ev)
        span = _span(ev) if kind is not None else None
        if kind is None or span is None:  # not work, or no usable time
            excluded.append(ev)
            continue
        start, end = span
        if window is not None:
            start, end = max(start, window[0]), min(end, window[1])
            if end < start:               # wholly outside the day it is filed under
                excluded.append(ev)
                continue
        prepared.append((start, end, kind, _project(ev), ev))
    # Ties broken on the end time so a session sorts before the saves inside it
    # and opens the block they will join, rather than the other way round.
    prepared.sort(key=lambda r: (r[0], r[1]))

    out: list[Group] = []
    open_: _Open | None = None
    for start, end, kind, pid, ev in prepared:
        if open_ is not None and _joins(open_, ev, start, kind, pid, gap_sec):
            if open_.project_id is None and pid is not None:
                open_.project_id = pid    # it was this project all along
            open_.add(ev, start, end)
            continue
        if open_ is not None:
            out.append(Group(open_.freeze(), tuple(open_.members)))
        open_ = _Open(start, end, pid, kind, all_hours)
        open_.add(ev, start, end)
    if open_ is not None:
        out.append(Group(open_.freeze(), tuple(open_.members)))
    return Fold(groups=tuple(out), excluded=tuple(excluded))


def build_blocks(events: Iterable[Any], *, gap_sec: float = GAP_SEC,
                 window: tuple[datetime, datetime] | None = None) -> list[Block]:
    """Just the shape — :func:`fold` when the member events are not needed."""
    return fold(events, gap_sec=gap_sec, window=window).blocks


def _joins(open_: _Open, ev: Any, start: datetime, kind: str,
           pid: str | None, gap_sec: float) -> bool:
    if (start - open_.end).total_seconds() > gap_sec:
        return False
    if pid is not None and open_.project_id is not None and pid != open_.project_id:
        return False
    if getattr(ev, "type", "") in _ANCHOR_TYPES:
        return open_.kind == kind
    return open_.kind in _ABSORBING


def machine_seconds(events: Iterable[Any], *, all_hours: bool = False) -> int:
    """Session time that belongs to the machine, not to the day (`sysproc.py`)."""
    total = 0.0
    for ev in events or ():
        if getattr(ev, "type", "") in _TIMED_TYPES and \
                sysproc.is_machine_session(_payload(ev)):
            total += _session_sec(_payload(ev), all_hours)
    return _as_int(total)


def _day_bounds(date: str, ref: datetime | None) -> tuple[datetime, datetime] | None:
    """Local midnight to midnight for ``date``, in the zone the day was lived in.

    The zone comes from the events themselves rather than from this machine's
    clock, because the store outlives the machine that wrote it and a day file is
    named after the *local* date its events carried. ``None`` for an unrecognized
    date, which leaves the fold unclipped rather than clipping it to a guess.
    """
    key = str(date or "").replace("-", "")
    if len(key) != 8 or not key.isdigit():
        return None
    tz = ref.tzinfo if ref is not None and ref.tzinfo is not None else timezone.utc
    try:
        start = datetime(int(key[:4]), int(key[4:6]), int(key[6:]), tzinfo=tz)
    except ValueError:
        return None
    return start, start + timedelta(days=1)


def day_fold(date: str, events: Sequence[Any], *,
             gap_sec: float = GAP_SEC, all_hours: bool = False) -> Fold:
    """One day's events, folded and clipped to that day.

    Clipped, unlike :func:`fold` on its own. A machine that was switched off for
    a week comes back and reports the whole week as ``away_sec`` on one
    ``IDLE_END``; unclipped, that one event back-dates an idle band across the
    previous days and, in the real store, made "away" 723 hours against 56 hours
    of work. The same cap ``gitlog.since_arg`` puts on a catch-up ``git log``, for
    the same reason: a daemon returning from a long absence must not rewrite the
    days it was not there for.
    """
    evs = list(events or ())
    starts = [dt for dt in (_parse(getattr(e, "ts_wall", "")) for e in evs)
              if dt is not None]
    window = _day_bounds(date, min(starts) if starts else None)
    return fold(evs, gap_sec=gap_sec, window=window, all_hours=all_hours)


def day_shape(date: str, events: Sequence[Any], *,
              gap_sec: float = GAP_SEC) -> DayShape:
    """One day's events -> the persistable, title-free shape of that day. It keeps the
    hours no total counts, because the file outlives the events (`oldtime.shape` leaves them
    out when it is read)."""
    evs = list(events or ())
    return DayShape(date=str(date),
                    blocks=tuple(day_fold(date, evs, gap_sec=gap_sec,
                                          all_hours=True).blocks),
                    machine_sec=machine_seconds(evs, all_hours=True))
