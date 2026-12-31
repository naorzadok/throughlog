"""Retention — let the raw capture store age out while the journal stays forever.

The captured events (the database, and the day files older versions wrote) and the diff sidecars
older versions stored (``data/diffs/*.patch``) are the most sensitive things the product
holds and the least valuable to keep, because everything durable has already been
distilled into ``journal/``.

So: **``data/`` ages out, ``journal/`` never does.** ``archive.md`` is written from the
events before any model runs, so the record of a deleted day is the same facts in a
smaller form. The rules:

* **Report first.** :func:`plan_retention` reads and returns; :func:`apply_retention`
  deletes only the plan it is handed. Deleting takes ``tl retention --purge --yes``, or
  one recorded consent (``retention.auto_delete_agreed``) after which each full
  ``tl synthesize`` does it. Without that consent the automatic path only reports.
* **Never delete a day the journal does not hold.** A day is safely journaled when every
  project with work that day has its ``## YYYY-MM-DD`` section in that project's own
  ``archive.md``. Which project an event belongs to is recomputed from ``projects.json``,
  as in every run. Work that belongs to no project is counted in ``journal/unassigned.md``
  before the day is deleted, without any captured text.
* **Every doubt keeps the day**, and says why: no run has covered it, it changed since the
  journal was written, it has damaged records, or a file, the database or the project
  list could not be read.
* **A day that changed after it was planned is left alone.**
* **A kept copy of an agent report goes with its day.** It is found by its event's id, and
  otherwise by its own time: a copy of a day deleted earlier is removed by the next run that
  may delete. One whose day cannot be told stays, and so do all of them when the list of
  deleted days cannot be read.
* **A missing entry stops automatic deletion.** While daily entries are on, a day whose
  model-written entry failed or is still owed, for any project that worked that day, is
  kept and named. The command may delete such a day, but its report says first that the
  entry can never be written afterwards. A status that cannot be read holds the day.
* **A deleted day is written down first** (:mod:`throughlog.purged`), so an event that
  arrives for it later is added to its journal section and never replaces it. That later
  event is deleted in its turn only once a run has covered it.
* **Sidecars go when nothing names them or after their own window**, but never while a
  day that is held back still names them.
"""

from __future__ import annotations

import re
from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Iterator, Sequence

from throughlog import purged, safejson, store
from throughlog.store import referenced_diffs

_DAY_FILE = re.compile(r"^\d{8}$")
# `## YYYY-MM-DD` — the dated section header build_archive_section writes.
_ARCHIVE_HEAD = re.compile(r"(?m)^## (\d{4})-(\d{2})-(\d{2})\s*$")

DEFAULT_RAW_DAYS = 90
DEFAULT_SIDECAR_DAYS = 90

UNASSIGNED_FILE = "unassigned.md"
_UNASSIGNED_HEAD = """# Work that belonged to no project

Counted here when the captured days were deleted. Nothing else is kept of it.
"""
_TYPE_WORDS = {
    "FOCUS_SESSION": "window sessions", "DEEP_WORK": "deep work sessions",
    "FILE_CHANGE": "file saves", "GIT_COMMIT": "commits", "NARRATION": "notes",
    "SHELL_COMMAND": "commands", "AGENT_REPORT": "agent reports",
    "LONG_RUN": "long runs", "IDLE_START": "idle starts", "IDLE_END": "idle ends",
    "CLIPBOARD": "clipboard records",
}


# --------------------------------------------------------------------------- #
# Config
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class RetentionPolicy:
    """How long the raw store is kept. ``agreed`` is when the user agreed to automatic
    deletion; empty means they have not, and then only the command deletes."""
    enabled: bool = True
    raw_days: int = DEFAULT_RAW_DAYS
    sidecar_days: int = DEFAULT_SIDECAR_DAYS
    agreed: str = ""

    @property
    def is_active(self) -> bool:
        return self.enabled and self.raw_days > 0

    @property
    def deletes_by_itself(self) -> bool:
        return self.is_active and bool(self.agreed)


def policy_from(config: dict[str, Any] | None = None) -> RetentionPolicy:
    """Read the ``retention`` block. A non-positive window disables ageing rather
    than meaning "purge everything" — the reading that cannot destroy data wins."""
    cfg = config or {}
    block = cfg.get("retention", {}) or {}
    try:
        raw = int(block.get("raw_days", DEFAULT_RAW_DAYS))
    except (TypeError, ValueError):
        raw = DEFAULT_RAW_DAYS
    try:
        side = int(block.get("sidecar_days", DEFAULT_SIDECAR_DAYS))
    except (TypeError, ValueError):
        side = DEFAULT_SIDECAR_DAYS
    return RetentionPolicy(enabled=bool(block.get("enabled", True)),
                           raw_days=max(0, raw), sidecar_days=max(0, side),
                           agreed=_agreed(block.get("auto_delete_agreed")))


def _agreed(value: Any) -> str:
    """Only a recorded time counts as consent. ``true`` or any other text does not."""
    try:
        datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return ""
    return value


# --------------------------------------------------------------------------- #
# Planning (pure-ish: reads, never writes)
# --------------------------------------------------------------------------- #
@dataclass
class DayCandidate:
    date: str
    path: Path
    bytes: int = 0
    events: int = 0
    archived: bool = True
    reason: str = ""                        # why it is held back
    sizes: tuple[int, int] = (0, 0)         # day file, database: what the plan saw
    unassigned: dict[str, int] = field(default_factory=dict)
    diffs: set[str] | None = None           # None: not known
    reports: set[str] = field(default_factory=set)
    journaled: set[str] = field(default_factory=set)    # projects with a section that day
    owed: str = ""                          # whose entry is missing, and why

    @property
    def unassigned_events(self) -> int:
        return sum(self.unassigned.values())


@dataclass
class RetentionPlan:
    cutoff: date | None = None
    sidecar_cutoff: date | None = None
    days: list[DayCandidate] = field(default_factory=list)
    held: list[DayCandidate] = field(default_factory=list)
    sidecars: list[Path] = field(default_factory=list)
    sidecar_bytes: int = 0
    kept_days: int = 0
    left_reports: int = 0                   # kept copies whose day was deleted earlier
    events_dir: Path | None = None
    journal_dir: Path | None = None

    @property
    def day_bytes(self) -> int:
        return sum(d.bytes for d in self.days)

    @property
    def events(self) -> int:
        return sum(d.events for d in self.days)

    @property
    def total_bytes(self) -> int:
        return self.day_bytes + self.sidecar_bytes

    @property
    def is_empty(self) -> bool:
        return not self.days and not self.sidecars and not self.left_reports


def parse_day(stem: str) -> date | None:
    """``"20260807"`` -> a date; ``None`` for anything else in the directory.

    Unrecognized filenames are *never* candidates. A stray file in ``data/events/``
    is somebody's, and guessing its age is how a purge eats something it shouldn't.
    """
    if not _DAY_FILE.match(stem or ""):
        return None
    try:
        return datetime.strptime(stem, "%Y%m%d").date()
    except ValueError:
        return None


def archived_sections(journal_dir: Path | str) -> dict[str, set[str]]:
    """``{project id: {YYYYMMDD}}``: the dated sections each ``archive.md`` holds.

    An unreadable archive contributes nothing, which holds its days back.
    """
    found: dict[str, set[str]] = {}
    root = Path(journal_dir)
    for archive in sorted(root.glob("project_*/archive.md")) if root.is_dir() else []:
        try:
            text = archive.read_text(encoding="utf-8")
        except (OSError, ValueError):
            continue
        found[archive.parent.name.removeprefix("project_")] = {
            "".join(m.groups()) for m in _ARCHIVE_HEAD.finditer(text)}
    return found


def archived_days(journal_dir: Path | str) -> set[str]:
    """The ``YYYYMMDD`` days that have a section in at least one archive."""
    return set().union(*archived_sections(journal_dir).values())


def _sizes(path: Path, db_size: int) -> tuple[int, int]:
    try:
        return path.stat().st_size, db_size
    except FileNotFoundError:
        return 0, db_size


def _examine(path: Path, captured: store.Captured, sections: dict[str, set[str]],
             statuses: dict[str, Any] | None,
             projects: Sequence[dict[str, Any]] | None,
             deleted: dict[str, dict[str, Any]] | None,
             entry_owed: Callable[[set[tuple[str, str]], str], str],
             lost: set[str]) -> DayCandidate | None:
    """One old day: whether the journal holds it, and if not, why. None: nothing there.
    ``statuses`` and ``deleted`` are None when they could not be read. ``lost`` is
    ``daystatus.lost_days``: what is there now may not be in the journal."""
    from throughlog import daystatus
    from throughlog.categorize import categorize_events
    from throughlog.schema import AGENT_REPORT, NormalizedEvent
    from throughlog.synthesize import SKIP_PROJECT_IDS
    from throughlog.timeline import reconcile, save_count

    day = path.stem
    cand = DayCandidate(date=day, path=path, archived=False)
    captured.problem = ""
    try:
        cand.sizes = _sizes(path, captured.stored_size(path))   # before reading it
        cand.bytes = sum(cand.sizes)
        raw, damaged = captured.read(path)
    except OSError:
        cand.reason = "it could not be read"
        return cand
    if captured.problem or day in captured.incomplete:
        cand.reason = captured.problem or "only a part of it could be read"
        return cand
    if not raw and not damaged:
        return None
    try:
        cand.events = sum(save_count(ev.get("payload") or {})
                          if ev.get("type") == "FILE_CHANGE" else 1 for ev in raw)
        cand.diffs = set()
        for ev in raw:
            ref = (ev.get("payload") or {}).get("diff_ref")
            if isinstance(ref, str) and ref:
                cand.diffs.add(ref)
            if ev.get("type") == AGENT_REPORT and ev.get("event_id"):
                cand.reports.add(str(ev["event_id"]))
        trusted = reconcile(raw)
        events = [NormalizedEvent.from_dict(ev) for ev in trusted]
        refused = [NormalizedEvent.from_dict(ev) for ev in raw
                   if ev.get("trust") == "rejected"]
        categorize_events(events, list(projects or []))
    except Exception as exc:
        cand.reason = f"it could not be checked ({type(exc).__name__})"
        return cand

    missing: set[str] = set()
    worked: set[tuple[str, str]] = set()
    unassigned: Counter[str] = Counter()
    for ev in events + refused:
        own = store.day_of(ev.ts_wall)
        own = own if parse_day(own) else day
        pid = ev.attribution.project_id if ev.attribution else None
        if ev.trust == "rejected" or pid in SKIP_PROJECT_IDS:
            unassigned[ev.type] += (
                save_count(ev.payload) if ev.type == "FILE_CHANGE" else 1)
        else:
            worked.add((own, str(pid)))
            if own not in sections.get(str(pid), ()):
                missing.add(str(pid))
    cand.unassigned = dict(unassigned)
    cand.journaled = {pid for pid, days in sections.items() if day in days}

    record = _record(statuses, day)
    cut_off = bool(record.get("database")) and not record.get("status")
    covered = (bool(record) and not cut_off) or bool(cand.journaled)
    recorded = record.get("size")
    before = (deleted or {}).get(day)
    unfinished = purged.same_attempt(before, cand.sizes)    # smaller, but nothing is new
    late = before is not None and not unfinished
    if projects is None:
        cand.reason = "the project list could not be read"
    elif damaged:
        cand.reason = f"{damaged} damaged record(s) that the journal does not hold"
    elif statuses is None:
        cand.reason = cand.owed = "the record of its daily entry could not be read"
    elif deleted is None:
        cand.reason = "the list of days already deleted could not be read"
    elif missing:
        cand.reason = f"no journal section yet for: {', '.join(sorted(missing))}"
    elif not covered:
        cand.reason = "no journal section yet"
    elif day in lost:
        cand.reason = daystatus.LOST
    elif cut_off:
        cand.reason = "the run that wrote its journal section did not finish"
    elif isinstance(recorded, int) and not unfinished and recorded != captured.size(path):
        cand.reason = "it changed after its journal section was written"
    elif late and not isinstance(recorded, int):
        cand.reason = "events arrived after it was deleted, and no run has covered them yet"
    else:
        cand.archived = True
        cand.owed = entry_owed(worked, day)
    return cand


def _record(statuses: dict[str, Any] | None, day: str) -> dict[str, Any]:
    record = (statuses or {}).get(day)
    return record if isinstance(record, dict) else {}


def _entry_owed(statuses: dict[str, Any], worked: set[tuple[str, str]], day: str, *,
                has_model: bool) -> str:
    """Which projects' entries for the day are failed or still to come, and why.

    The same reading as ``catchup.owed``, per project. A project the day's record does not
    mention counts as owed: nothing shows that its entry was written. One only the record
    mentions counts too: a model may have placed the day's events there, and this module
    does not ask one."""
    from throughlog import daystatus
    out = []
    recorded = _record(statuses, day).get("projects")
    also = {(day, pid) for pid in recorded} if isinstance(recorded, dict) else set()
    for own, pid in sorted(worked | also):
        record = _record(statuses, own)
        got = (daystatus.project_status(record, pid)
               if isinstance(record.get("projects"), dict) else record)
        status, reason = got.get("status"), str(got.get("reason") or "")
        pid = pid or "some of its windows"
        if not status:
            # An event stamped another day is not recorded there by the run that read it.
            if own == day:
                out.append(f"{pid} (no record of it)")
        elif status in (daystatus.FAILED, daystatus.PENDING) or (
                has_model and status == daystatus.FACTS_ONLY
                and reason in (daystatus.NO_MODEL, daystatus.ENTRIES_OFF)):
            out.append(f"{pid} ({status}: {reason})" if reason else f"{pid} ({status})")
    return "no written entry for " + ", ".join(out) if out else ""


def _referenced_diffs(events_dir: Path) -> set[str] | None:
    """Shared with forget through ``store.referenced_diffs``. ``None`` means "unknown",
    never "nothing is referenced": the caller skips the sidecar sweep."""
    return referenced_diffs(events_dir)


def _set_aside(events_dir: Path | None) -> list[Path]:
    """The folder of agent files nobody could read, when there are any, and the files whose
    reading was cut off. Clean-up cannot tell how old their content is, or what it is."""
    from throughlog.sources.agent_ingest import ASIDE, left_over
    if events_dir is None:
        return []
    try:
        return sorted({p.parent if p.parent.name == ASIDE else p
                       for p in left_over(events_dir.parent / "agent_drop")})
    except OSError:
        return []


def _reports_folder(events_dir: Path) -> Path:
    return events_dir.parent / "agent_drop" / "_processed"


def _day_is_gone(events_dir: Path, journal_dir: Path) -> Callable[[Any], bool]:
    """Whether a kept report belongs to a day that was deleted and holds nothing now. An
    event that arrived later brings its day back, and then its report stays with it."""
    try:
        gone = set(purged.days(journal_dir))
        with store.Captured(events_dir) as captured:
            gone -= {path.stem for path in captured.paths()}
            if captured.problem:
                gone = set()
    except (purged.Unknown, OSError, store.StoreError):
        gone = set()

    def goes(report: Any) -> bool:
        if not gone or not isinstance(report, dict):
            return False
        stamp = report.get("ts_wall")
        try:
            datetime.fromisoformat(stamp)
        except (TypeError, ValueError):
            return False
        return store.day_of(stamp) in gone
    return goes


def plan_retention(data_dir: Path | str, journal_dir: Path | str,
                   policy: RetentionPolicy, *, today: date,
                   projects: Sequence[dict[str, Any]] | None,
                   automatic: bool = False, writes_entries: bool = False,
                   has_model: bool = False) -> RetentionPlan:
    """What *would* age out. Reads only — this is the function the nightly path runs.

    ``today`` is injected rather than read from the clock so the decision is testable
    and so a caller can never get a different answer than the one it just printed.
    ``projects`` is the registry; None means it could not be read, which holds every day.
    ``automatic`` holds back a day whose written entry is missing; otherwise the day is
    listed with ``owed`` set, for the report to say so. Without ``writes_entries`` no entry
    is owed. ``has_model`` is whether one is configured now.
    """
    from throughlog import daystatus
    plan = RetentionPlan()
    if not policy.is_active:
        return plan

    root = Path(data_dir)
    events_dir = root / "events"
    plan.events_dir, plan.journal_dir = events_dir, Path(journal_dir)
    plan.cutoff = today - timedelta(days=policy.raw_days)
    plan.sidecar_cutoff = (today - timedelta(days=policy.sidecar_days)
                           if policy.sidecar_days > 0 else None)

    sections = archived_sections(journal_dir)
    statuses: dict[str, Any] | None
    deleted: dict[str, dict[str, Any]] | None
    try:
        statuses = safejson.read_object(Path(journal_dir) / daystatus.STATUS_FILE) or {}
    except (OSError, ValueError):
        statuses = None
    try:
        deleted = purged.days(journal_dir)
    except purged.Unknown:
        deleted = None

    lost = daystatus.lost_days(statuses or {}, statuses or {}, store.database_beside(events_dir))

    def entry_owed(worked: set[tuple[str, str]], day: str) -> str:
        return (_entry_owed(statuses or {}, worked, day, has_model=has_model)
                if writes_entries else "")

    with store.Captured(events_dir) as captured:
        for path in captured.paths():
            day = parse_day(path.stem)
            cand = None
            if day is not None and day < plan.cutoff:
                cand = _examine(path, captured, sections, statuses, projects,
                                deleted, entry_owed, lost)
                if cand is not None and cand.owed and automatic and cand.archived:
                    cand.archived, cand.reason = False, cand.owed
            if cand is None:
                plan.kept_days += 1
            else:
                (plan.days if cand.archived else plan.held).append(cand)

    from throughlog.forget import _report_files
    goes = _day_is_gone(events_dir, plan.journal_dir)
    plan.left_reports = sum(goes(r) for _, reports in _report_files(
        _reports_folder(events_dir), []) for r in reports)

    unsure = any(d.diffs is None for d in plan.held)
    held_diffs = set().union(*(d.diffs or () for d in plan.held))
    diffs_dir = root / "diffs"
    if diffs_dir.is_dir() and not unsure:
        # An orphan is collectable at any age; anything else waits for its window.
        live = _referenced_diffs(events_dir)
        for patch in sorted(diffs_dir.glob("*.patch")):
            try:
                stat = patch.stat()
            except OSError:
                continue
            aged = (plan.sidecar_cutoff is not None
                    and date.fromtimestamp(stat.st_mtime) < plan.sidecar_cutoff)
            orphan = live is not None and patch.stem not in live
            if (aged or orphan) and patch.stem not in held_diffs:
                plan.sidecars.append(patch)
                plan.sidecar_bytes += stat.st_size
    return plan


def _mb(n: int) -> str:
    return f"{n / 1048576:.1f} MB" if n >= 1048576 else f"{n / 1024:.0f} KB"


def format_plan(plan: RetentionPlan, policy: RetentionPolicy, *,
                purged: bool = False) -> str:
    verb = "removed" if purged else "would remove"
    if not policy.is_active:
        return ("[tl] retention is off (retention.enabled=false or raw_days=0) — "
                "nothing ages out; the captured events keep growing.")
    out = [f"[tl] retention: raw events {policy.raw_days}d, "
           f"diff sidecars {policy.sidecar_days}d. "
           f"journal/ is never purged."]
    if plan.cutoff:
        out.append(f"     cutoff {plan.cutoff.isoformat()} — "
                   f"{plan.kept_days} newer day(s) are kept.")
    if plan.is_empty:
        out.append("[tl] nothing is old enough to age out.")
    else:
        if plan.days:
            span = f"{plan.days[0].date}..{plan.days[-1].date}"
            out.append(f"[tl] {verb} {len(plan.days)} day(s) ({span}), "
                       f"{plan.events} event(s), {_mb(plan.day_bytes)}.")
            loose = sum(d.unassigned_events for d in plan.days)
            if loose:
                out.append(f"     {loose} of those events belong to no project. They "
                           f"{'were' if purged else 'will be'} counted per day in "
                           f"journal/{UNASSIGNED_FILE}; nothing else is kept of them.")
            owed = [d for d in plan.days if d.owed]
            if owed:
                out.append(f"[tl] WARNING: {len(owed)} of those days still miss a written "
                           "entry. Once a day is deleted, its entry can never be written:")
                out += [f"       {d.date}: {d.owed}" for d in owed]
        if plan.sidecars:
            out.append(f"[tl] {verb} {len(plan.sidecars)} diff sidecar(s), "
                       f"{_mb(plan.sidecar_bytes)}.")
        if plan.left_reports:
            out.append(f"[tl] {verb} {plan.left_reports} agent report(s) kept from days that "
                       "were deleted earlier.")
    if plan.held:
        # Naming these is the point: a silent hold-back looks identical to a bug.
        out.append(f"[tl] holding back {len(plan.held)} old day(s) that are not safely "
                   f"in the journal:")
        out += [f"       {d.date}: {d.reason}" for d in plan.held[:6]]
        if len(plan.held) > 6:
            out.append(f"       and {len(plan.held) - 6} more")
        out.append("     `python -m throughlog.cli synthesize --date <day>` writes a missing "
                   "section. `forget --date <day>` deletes a day whatever its state.")
    if aside := _set_aside(plan.events_dir):
        out.append("[tl] agent files that could not be read are kept as they were delivered, "
                   "and are never cleaned up. Delete them yourself: "
                   + ", ".join(map(str, aside[:20]))
                   + (f", and {len(aside) - 20} more" if len(aside) > 20 else ""))
    if not purged and not plan.is_empty:
        out.append("[tl] nothing was deleted. To actually purge: "
                   "python -m throughlog.cli retention --purge --yes")
    if policy.agreed:
        out.append(f"[tl] automatic deletion is on (agreed {policy.agreed[:10]}). "
                   "Turn it off with: tl retention --stop-auto")
    else:
        out.append("[tl] automatic deletion is off. To agree to it once: "
                   "tl retention --allow-auto")
    return "\n".join(out)


def retention_notice(plan: RetentionPlan, policy: RetentionPolicy) -> str | None:
    """A one-or-two-line nudge for the automatic path, or ``None`` when there is
    nothing to say.

    This is what the nightly/`tl synthesize` run prints, and returning ``None`` on a
    quiet day is the whole reason it is separate from :func:`format_plan`: a message
    that appears every single night is a message nobody reads, and this one has to
    still register on the night it finally matters.
    """
    if not policy.is_active:
        return None
    bits: list[str] = []
    if plan.days:
        bits.append(f"{len(plan.days)} day(s) / {plan.events} event(s) "
                    f"({_mb(plan.day_bytes)})")
    if plan.sidecars:
        bits.append(f"{len(plan.sidecars)} diff sidecar(s) ({_mb(plan.sidecar_bytes)})")
    if plan.left_reports:
        bits.append(f"{plan.left_reports} agent report(s)")
    if not bits:
        return held_notice(plan)
    out = [f"[tl] retention: {' and '.join(bits)} are past the {policy.raw_days}d "
           f"window and could be purged (nothing was deleted).",
           "     review with `python -m throughlog.cli retention --status`, "
           "purge with `retention --purge --yes`, or agree once to automatic deletion "
           "with `retention --allow-auto`."]
    owed = sum(1 for d in plan.days if d.owed)
    if owed:
        out.append(f"     {owed} of those days still miss a written entry, which can never "
                   "be written once they are purged. The review names them.")
    if plan.held:
        out.append(f"     {len(plan.held)} old day(s) are held back: they are not "
                   f"safely in the journal.")
    return "\n".join(out)


def held_notice(plan: RetentionPlan) -> str | None:
    """One line when old days stay although nobody asked for that. One damaged line can
    hold back every old day, and without this the nightly run would never say so. Days that
    wait for their entry are left to :func:`missing_entries_notice`."""
    kept = [d for d in plan.held if not d.owed]
    if not kept:
        return None
    more = "" if len({d.reason for d in kept}) == 1 else ", and other reasons"
    return (f"[tl] retention: {len(kept)} old day(s) are held back: {kept[0].reason}{more}. "
            "See `python -m throughlog.cli retention --status`.")


def missing_entries_notice(plan: RetentionPlan) -> str | None:
    """Names the old days automatic deletion keeps for want of their entry."""
    kept = [d for d in plan.held if d.owed]
    if not kept:
        return None
    out = [f"[tl] retention: {len(kept)} old day(s) are kept until their entry is written:"]
    out += [f"       {d.date}: {d.reason}" for d in kept[:6]]
    if len(kept) > 6:
        out.append(f"       and {len(kept) - 6} more (`retention --status`)")
    return "\n".join(out)


# --------------------------------------------------------------------------- #
# Applying (writes)
# --------------------------------------------------------------------------- #
@dataclass
class PurgeOutcome:
    days_removed: int = 0
    events_removed: int = 0
    sidecars_removed: int = 0
    reports_removed: int = 0
    bytes_freed: int = 0
    errors: list[str] = field(default_factory=list)


@contextmanager
def _waiting_out(plan: RetentionPlan, day: str) -> Iterator[int]:
    """Holds the events that still wait for the database, and lets go of those of ``day``
    once its deletion ended well. Gives their size."""
    aside = store.WaitingDays(plan.events_dir)
    if aside.file is None or not aside.file.size():
        yield 0
        return
    with aside.file.taken() as batch:
        own = []
        for raw in batch.lines:
            ev = store.parse_line(raw)
            if ev is not None and store.day_of(ev.get("ts_wall")) == day:
                own.append((raw, ev))
            else:
                batch.keep.append(raw)
        yield store.size_of(own)


def _delete_day(cand: DayCandidate, plan: RetentionPlan, db: store.Database | None,
                waiting: int) -> None:
    """Everything before the day file goes. Raises, and then nothing was deleted."""
    if _sizes(cand.path, waiting + (db.day_size(cand.date) if db else 0)) != cand.sizes:
        raise ValueError("it changed after the list was made, so it was kept")
    before, record = purged.mark(plan.journal_dir, cand.date, projects=cand.journaled,
                                 unassigned=cand.unassigned, sizes=cand.sizes)
    try:
        if record.get("unassigned"):
            _list_unassigned(plan.journal_dir / UNASSIGNED_FILE, cand.date,
                             record["unassigned"])
        if db is not None:
            db.remove_day(cand.date)
    except Exception:
        purged.put_back(plan.journal_dir, cand.date, before)
        raise


def _list_unassigned(path: Path, day: str, counts: dict[str, int]) -> None:
    """Add or replace the day's section, with the totals of every time it was deleted.
    Counts only: a title or a path here would
    outlive the deletion it stands for."""
    text = path.read_text(encoding="utf-8") if path.exists() else _UNASSIGNED_HEAD
    parts = re.split(r"(?m)^(?=## )", text)
    sections = {p.split("\n", 1)[0].strip("# \r"): p.strip() for p in parts[1:]}
    label = f"{day[:4]}-{day[4:6]}-{day[6:]}"
    sections[label] = "\n".join([f"## {label}", "", *(
        f"- {_TYPE_WORDS.get(kind, 'other events')}: {n}"
        for kind, n in sorted(counts.items()))])
    body = "\n\n".join([parts[0].strip(), *(sections[k] for k in sorted(sections))])
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(body + "\n", encoding="utf-8")
    tmp.replace(path)


def apply_retention(plan: RetentionPlan) -> PurgeOutcome:
    """Delete exactly what the plan listed — no re-scanning, no re-deciding.

    Taking the plan as the input (rather than re-deriving it) is deliberate: the user
    confirmed a *specific* printed list, and a purge that quietly widened between the
    preview and the delete would break the only safety property this command has.
    """
    from throughlog import daystatus
    out = PurgeOutcome()
    reports: set[str] = set()
    beside = store.database_beside(plan.events_dir) if plan.events_dir else None
    db = store.Database(beside) if beside and beside.exists() else None
    try:
        for cand in plan.days:
            try:
                with _waiting_out(plan, cand.date) as waiting:
                    if db is None:
                        _delete_day(cand, plan, None, waiting)
                    else:
                        with db.editing():
                            _delete_day(cand, plan, db, waiting)
                # After the database: a day file that cannot be removed is still whole,
                # and the next plan lists it again.
                cand.path.unlink(missing_ok=True)
                purged.finish(plan.journal_dir, cand.date)
                daystatus.mark_uncovered(plan.journal_dir, cand.date)
            except (OSError, ValueError, store.StoreError) as exc:
                out.errors.append(f"{cand.date}: {exc}")
                continue
            reports |= cand.reports
            out.days_removed += 1
            out.events_removed += cand.events
            out.bytes_freed += cand.bytes
        if db is not None:
            # Every time, not only after a deletion: an interrupted run may have left some.
            try:
                left = db.clean_up()
            except store.StoreError as exc:
                left = str(exc)
            if left:
                out.errors.append("deleted text may still be in the database's temporary "
                                  f"file: {left}. It is cleared when ThroughLog is closed.")
    finally:
        if db is not None:
            db.close()
    if plan.events_dir is not None and plan.journal_dir is not None:
        from throughlog.forget import remove_reports
        gone = _day_is_gone(plan.events_dir, plan.journal_dir)      # after the deletions
        out.reports_removed = remove_reports(
            _reports_folder(plan.events_dir),
            lambda r: gone(r) or (isinstance(r, dict)
                                  and str(r.get("event_id") or "") in reports),
            out.errors)
    for patch in plan.sidecars:
        try:
            size = patch.stat().st_size
            patch.unlink()
        except OSError as exc:
            out.errors.append(f"{patch}: {exc}")
            continue
        out.sidecars_removed += 1
        out.bytes_freed += size
    return out


def format_outcome(outcome: PurgeOutcome) -> str:
    out = [f"[tl] purged {outcome.days_removed} day(s) "
           f"({outcome.events_removed} events) and {outcome.sidecars_removed} "
           f"sidecar(s); {_mb(outcome.bytes_freed)} freed.",
           "[tl] nothing in the journal was deleted; it keeps the facts for those days."]
    if outcome.reports_removed:
        out.append(f"[tl] {outcome.reports_removed} processed agent report(s) deleted.")
    for e in outcome.errors:
        out.append(f"  error: {e}")
    return "\n".join(out)
