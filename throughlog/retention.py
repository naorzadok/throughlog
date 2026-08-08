"""Retention — let the raw capture store age out while the journal stays forever.

The thin log (``data/events/*.jsonl``) and the diff sidecars (``data/diffs/*.patch``)
are the *most* sensitive artifacts the product holds: raw window titles, per-file
paths, and (when the opt-in toggle is on) scrubbed code. They are also the least
valuable to keep, because everything durable has already been distilled out of them
into ``journal/``. Keeping them forever is pure accumulating risk for no recall.

So: **``data/`` ages out, ``journal/`` never does.** ``archive.md`` is deterministic
and factual and is written from the events *before* any LLM runs, which is what makes
this trade safe — the permanent record of a purged day is not prose someone might
have to trust, it is the same facts in a smaller form. The three rules below are the
whole design:

* **Report first, always.** :func:`plan_retention` reads and returns; nothing deletes
  without an explicit ``tl retention --purge --yes``. A tool that silently removed
  months of history on upgrade would be indefensible however good the default is, so
  the automatic (nightly) path is wired to the *report*, never the purge.
* **Never purge a day the journal has not absorbed.** :func:`archived_days` looks for
  each candidate day's ``## YYYY-MM-DD`` section in the project ``archive.md`` files;
  a day with no section is held back and named, because deleting it would destroy the
  work outright rather than compact it. This is the one guard that turns "delete old
  raw data" from lossy into lossless. The archive is the right oracle here and
  ``.synth_state.json`` is not: the archive is written deterministically on **every**
  run before any LLM, whereas the state file only exists when ``skip_unchanged`` or
  per-project scheduling happens to be on, so a missing state file proves nothing.
* **Sidecars follow their referents, plus their own window.** A ``.patch`` goes when
  it is older than ``sidecar_days`` *or* when nothing references it any more (the same
  orphan rule ``forget.py`` uses) — whichever comes first.

Shape is the repo's usual: pure planning over an injected clock (no filesystem writes,
no ``datetime.now`` inside the decision) + a thin apply driver.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

_DAY_FILE = re.compile(r"^\d{8}$")
# `## YYYY-MM-DD` — the dated section header build_archive_section writes.
_ARCHIVE_HEAD = re.compile(r"(?m)^## (\d{4})-(\d{2})-(\d{2})\s*$")

DEFAULT_RAW_DAYS = 90
DEFAULT_SIDECAR_DAYS = 90


# --------------------------------------------------------------------------- #
# Config
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class RetentionPolicy:
    """How long the raw store is kept. ``enabled`` gates the *reporting* only — the
    purge always requires an explicit command, so there is no configuration value
    that can cause a deletion on its own."""
    enabled: bool = True
    raw_days: int = DEFAULT_RAW_DAYS
    sidecar_days: int = DEFAULT_SIDECAR_DAYS

    @property
    def is_active(self) -> bool:
        return self.enabled and self.raw_days > 0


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
                           raw_days=max(0, raw), sidecar_days=max(0, side))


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


@dataclass
class RetentionPlan:
    cutoff: date | None = None
    sidecar_cutoff: date | None = None
    days: list[DayCandidate] = field(default_factory=list)
    held: list[DayCandidate] = field(default_factory=list)
    sidecars: list[Path] = field(default_factory=list)
    sidecar_bytes: int = 0
    kept_days: int = 0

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
        return not self.days and not self.sidecars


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


def archived_days(journal_dir: Path | str) -> set[str]:
    """The ``YYYYMMDD`` keys that appear as a dated section in some ``archive.md``.

    The archive is the permanent record a purge is trading against, so "is this day in
    an archive?" is exactly the question "would deleting the raw file lose anything?"
    — not a proxy for it. An unreadable archive contributes nothing, which holds its
    days back rather than releasing them.
    """
    found: set[str] = set()
    root = Path(journal_dir)
    if not root.is_dir():
        return found
    for archive in sorted(root.glob("project_*/archive.md")):
        try:
            text = archive.read_text(encoding="utf-8")
        except OSError:
            continue
        for m in _ARCHIVE_HEAD.finditer(text):
            found.add(m.group(1) + m.group(2) + m.group(3))
    return found


def _count_events(path: Path) -> tuple[int, int]:
    """(events, bytes) for a day file. Unreadable -> (0, 0), and the caller keeps it."""
    try:
        raw = path.read_bytes()
    except OSError:
        return 0, 0
    return sum(1 for line in raw.splitlines() if line.strip()), len(raw)


def _referenced_diffs(events_dir: Path) -> set[str] | None:
    """Every ``diff_ref`` named by a surviving event. ``None`` = unknown (a day file
    could not be read), which suppresses orphan collection — same fail-toward-keeping
    contract as ``forget._referenced_diffs``."""
    refs: set[str] = set()
    for path in sorted(events_dir.glob("*.jsonl")):
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            return None
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                ref = (json.loads(line).get("payload") or {}).get("diff_ref")
            except json.JSONDecodeError:
                continue
            if isinstance(ref, str) and ref:
                refs.add(ref)
    return refs


def plan_retention(data_dir: Path | str, journal_dir: Path | str,
                   policy: RetentionPolicy, *, today: date) -> RetentionPlan:
    """What *would* age out. Reads only — this is the function the nightly path runs.

    ``today`` is injected rather than read from the clock so the decision is testable
    and so a caller can never get a different answer than the one it just printed.
    """
    plan = RetentionPlan()
    if not policy.is_active:
        return plan

    root = Path(data_dir)
    events_dir = root / "events"
    plan.cutoff = today - timedelta(days=policy.raw_days)
    plan.sidecar_cutoff = (today - timedelta(days=policy.sidecar_days)
                           if policy.sidecar_days > 0 else None)

    known = archived_days(journal_dir)
    if events_dir.is_dir():
        for path in sorted(events_dir.glob("*.jsonl")):
            day = parse_day(path.stem)
            if day is None or day >= plan.cutoff:
                plan.kept_days += 1
                continue
            events, size = _count_events(path)
            if not size:                     # unreadable -> not a candidate
                plan.kept_days += 1
                continue
            cand = DayCandidate(date=path.stem, path=path, bytes=size, events=events,
                                archived=path.stem in known)
            (plan.days if cand.archived else plan.held).append(cand)

    diffs_dir = root / "diffs"
    if diffs_dir.is_dir():
        # An orphan is collectable at any age; anything else waits for its window.
        live = _referenced_diffs(events_dir) if events_dir.is_dir() else None
        for patch in sorted(diffs_dir.glob("*.patch")):
            try:
                stat = patch.stat()
            except OSError:
                continue
            aged = (plan.sidecar_cutoff is not None
                    and date.fromtimestamp(stat.st_mtime) < plan.sidecar_cutoff)
            orphan = live is not None and patch.stem not in live
            if aged or orphan:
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
                "nothing ages out; data/events keeps growing.")
    out = [f"[tl] retention: raw events {policy.raw_days}d, "
           f"diff sidecars {policy.sidecar_days}d. "
           f"journal/ is never purged."]
    if plan.cutoff:
        out.append(f"     cutoff {plan.cutoff.isoformat()} — "
                   f"{plan.kept_days} day file(s) newer than that are kept.")
    if plan.is_empty:
        out.append("[tl] nothing is old enough to age out.")
    else:
        if plan.days:
            span = f"{plan.days[0].date}..{plan.days[-1].date}"
            out.append(f"[tl] {verb} {len(plan.days)} day file(s) ({span}), "
                       f"{plan.events} event(s), {_mb(plan.day_bytes)}.")
        if plan.sidecars:
            out.append(f"[tl] {verb} {len(plan.sidecars)} diff sidecar(s), "
                       f"{_mb(plan.sidecar_bytes)}.")
    if plan.held:
        # Naming these is the point: a silent hold-back looks identical to a bug.
        names = ", ".join(d.date for d in plan.held[:6])
        more = f" (+{len(plan.held) - 6} more)" if len(plan.held) > 6 else ""
        out.append(f"[tl] holding back {len(plan.held)} old day(s) the journal has "
                   f"not absorbed: {names}{more}")
        out.append("     run `python -m throughlog.cli synthesize --date <day>` first; "
                   "purging them would lose the work, not compact it.")
    if not purged and not plan.is_empty:
        out.append("[tl] nothing was deleted. To actually purge: "
                   "python -m throughlog.cli retention --purge --yes")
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
        bits.append(f"{len(plan.days)} day file(s) / {plan.events} event(s) "
                    f"({_mb(plan.day_bytes)})")
    if plan.sidecars:
        bits.append(f"{len(plan.sidecars)} diff sidecar(s) ({_mb(plan.sidecar_bytes)})")
    if not bits:
        return None
    out = [f"[tl] retention: {' and '.join(bits)} are past the {policy.raw_days}d "
           f"window and could be purged (nothing was deleted).",
           "     review with `python -m throughlog.cli retention --status`, "
           "purge with `retention --purge --yes`."]
    if plan.held:
        out.append(f"     {len(plan.held)} old day(s) are held back — the journal has "
                   f"no archive section for them yet.")
    return "\n".join(out)


# --------------------------------------------------------------------------- #
# Applying (writes)
# --------------------------------------------------------------------------- #
@dataclass
class PurgeOutcome:
    days_removed: int = 0
    events_removed: int = 0
    sidecars_removed: int = 0
    bytes_freed: int = 0
    errors: list[str] = field(default_factory=list)


def apply_retention(plan: RetentionPlan) -> PurgeOutcome:
    """Delete exactly what the plan listed — no re-scanning, no re-deciding.

    Taking the plan as the input (rather than re-deriving it) is deliberate: the user
    confirmed a *specific* printed list, and a purge that quietly widened between the
    preview and the delete would break the only safety property this command has.
    """
    out = PurgeOutcome()
    for cand in plan.days:
        try:
            cand.path.unlink()
        except OSError as exc:
            out.errors.append(f"{cand.path}: {exc}")
            continue
        out.days_removed += 1
        out.events_removed += cand.events
        out.bytes_freed += cand.bytes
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
    out = [f"[tl] purged {outcome.days_removed} day file(s) "
           f"({outcome.events_removed} events) and {outcome.sidecars_removed} "
           f"sidecar(s); {_mb(outcome.bytes_freed)} freed.",
           "[tl] journal/ untouched — the archive keeps the facts for those days."]
    for e in outcome.errors:
        out.append(f"  error: {e}")
    return "\n".join(out)
