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

What this does NOT do is quietly leave the journal alone and pretend the job is
finished. ``journal/`` is written prose and a deterministic archive derived from
these events; the CLI says out loud which days need re-synthesizing, because a
"forget" that leaves the text in ``archive.md`` would be worse than none — it would
be a false assurance.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterable, Iterator

from throughlog.store import iter_lines, referenced_diffs
from throughlog.timeline import effective_dt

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
# Planning (reads, never writes)
# --------------------------------------------------------------------------- #
@dataclass
class DayPlan:
    date: str
    path: Path
    total: int = 0
    matched: int = 0
    damaged: int = 0                # lines nobody could read, so nobody could match
    types: dict[str, int] = field(default_factory=dict)
    samples: list[str] = field(default_factory=list)


@dataclass
class ForgetPlan:
    days: list[DayPlan] = field(default_factory=list)
    unreadable: list[str] = field(default_factory=list)
    # Per searched day, matched or not: "nothing matches" is not the whole truth when
    # part of the day could not be searched.
    damaged: dict[str, int] = field(default_factory=dict)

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
    if criteria.is_empty or not root.is_dir():
        return plan
    for path in sorted(root.glob("*.jsonl")):
        date = path.stem
        if criteria.dates and date not in criteria.dates:
            continue
        day = DayPlan(date=date, path=path)
        try:
            data = path.read_bytes()
        except OSError:
            plan.unreadable.append(str(path))
            continue
        for _, ev in iter_lines(data):
            day.total += 1
            if ev is None:                  # damaged lines are left strictly alone
                day.damaged += 1
                continue
            # A date-only selection means "this whole day"; anything else is per-event.
            hit = matches(ev, criteria) if criteria.has_event_predicate else True
            if not hit:
                continue
            day.matched += 1
            t = str(ev.get("type", "?"))
            day.types[t] = day.types.get(t, 0) + 1
            if len(day.samples) < samples_per_day:
                day.samples.append(_describe(ev))
        if day.damaged:
            plan.damaged[date] = day.damaged
        if day.matched:
            plan.days.append(day)
    return plan


def _unchecked_lines(plan: ForgetPlan) -> list[str]:
    """What this command could not look inside. Said out loud because the text someone
    wants gone may be sitting in exactly the line that could not be read."""
    out = [f"  warning: {date} has {n} damaged line(s) that could not be checked; "
           f"they are kept." for date, n in sorted(plan.damaged.items())]
    out.extend(f"  warning: could not read {bad} — left untouched."
               for bad in plan.unreadable)
    return out


def format_plan(plan: ForgetPlan, criteria: Criteria) -> str:
    if not plan.matched:
        return "\n".join(["[tl] nothing matches — nothing to forget.",
                          *_unchecked_lines(plan)])
    out: list[str] = [f"[tl] would remove {plan.matched} event(s) "
                      f"from {len(plan.days)} day(s):"]
    for d in plan.days:
        kinds = ", ".join(f"{k} x{v}" for k, v in sorted(d.types.items()))
        out.append(f"  {d.date}: {d.matched}/{d.total} events  ({kinds})")
        out.extend(d.samples)
        if d.matched > len(d.samples):
            out.append(f"    … and {d.matched - len(d.samples)} more")
    for d in plan.emptied:
        out.append(f"  note: {d.date} would be emptied completely and its day file removed.")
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
    errors: list[str] = field(default_factory=list)


def _referenced_diffs(events_dir: Path) -> set[str] | None:
    """Shared with retention through ``store.referenced_diffs``. ``None`` means "unknown",
    never "nothing is referenced": the caller skips the sidecar sweep."""
    return referenced_diffs(events_dir)


def apply_forget(events_dir: Path | str, criteria: Criteria, *,
                 diffs_dir: Path | str | None = None) -> ForgetOutcome:
    """Rewrite the affected day files without the matching events, then drop any diff
    sidecar nothing references any more.

    The rewrite is tmp+replace (the atomic idiom already used by ``write_status`` and
    ``_save_synth_state``) so an interrupted forget leaves the original day file
    intact rather than a half-written one.

    Criteria are re-evaluated here rather than replaying a list of ids from the
    preview: ids are not guaranteed unique in the log (retries/backfills de-dup at
    *reconcile* time, not at write time), and matching by id would delete the wrong
    copy. Live capture may have appended a newly-matching event since the preview, so
    the outcome reports what actually happened rather than echoing the plan.
    """
    root = Path(events_dir)
    out = ForgetOutcome()
    if criteria.is_empty or not root.is_dir():
        return out

    for path in sorted(root.glob("*.jsonl")):
        if criteria.dates and path.stem not in criteria.dates:
            continue
        try:
            data = path.read_bytes()
        except OSError as exc:
            out.errors.append(f"{path}: {exc}")
            continue
        keep: list[bytes] = []
        removed = damaged = 0
        for s, ev in iter_lines(data):
            if ev is None:
                keep.append(s)              # never silently drop what we can't read
                damaged += 1
                continue
            hit = matches(ev, criteria) if criteria.has_event_predicate else True
            if hit:
                removed += 1
            else:
                keep.append(s)
        if not removed:
            continue
        try:
            if keep:
                tmp = path.with_suffix(path.suffix + ".tmp")
                tmp.write_bytes(b"\n".join(keep) + b"\n")
                tmp.replace(path)
                out.files_rewritten += 1
            else:
                path.unlink()
                out.files_deleted += 1
        except OSError as exc:
            out.errors.append(f"{path}: {exc}")
            continue
        out.removed += removed
        out.kept += len(keep)
        out.damaged_kept += damaged

    ddir = Path(diffs_dir) if diffs_dir is not None else root.parent / "diffs"
    if out.removed and ddir.is_dir():
        live = _referenced_diffs(root)
        if live is None:
            out.errors.append("skipped the diff-sidecar sweep: a day file could not "
                              "be read, so orphans cannot be identified safely.")
        else:
            for patch in sorted(ddir.glob("*.patch")):
                if patch.stem in live:
                    continue
                try:
                    patch.unlink()
                    out.sidecars_removed += 1
                except OSError as exc:
                    out.errors.append(f"{patch}: {exc}")
    return out


def format_outcome(outcome: ForgetOutcome, plan: ForgetPlan) -> str:
    out = [f"[tl] forgot {outcome.removed} event(s); "
           f"{outcome.files_rewritten} file(s) rewritten, "
           f"{outcome.files_deleted} removed, "
           f"{outcome.sidecars_removed} diff sidecar(s) deleted."]
    days = sorted({d.date for d in plan.days})
    if days:
        # Say this plainly. The journal is derived from these events but is not
        # rewritten here, and a "forget" that leaves the text in archive.md would be
        # a false assurance rather than a partial one.
        shown = " ".join(f"--date {d}" for d in days[:3])
        out.append("[tl] journal/ is not rewritten by this command. Re-synthesize the "
                   "affected day(s) to rebuild their deterministic archive sections:")
        out.append(f"       python -m throughlog.cli synthesize {shown}"
                   + (" …" if len(days) > 3 else ""))
        out.append("[tl] LLM prose already written (overview.md, entries/) is not "
                   "regenerated without a key — check it if it may mention this.")
    if outcome.damaged_kept:
        out.append(f"[tl] {outcome.damaged_kept} damaged line(s) in the rewritten day(s) "
                   "could not be checked and were kept as they were.")
    for e in outcome.errors:
        out.append(f"  error: {e}")
    return "\n".join(out)
