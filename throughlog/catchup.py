"""Going back for the days a run never reached.

An automatic run covers only the last few captured days, which is what keeps it
affordable. It also meant that a day which failed, or fell between two runs, was never
tried again once it left that window. So after its window, the default run takes a few
older days that still owe something.

* **A caught-up day writes only its own record** (archive section and daily entry). The
  project overview and today's summary describe *now*; feeding them last month's events
  would present old work as the current state. The weekly or monthly summaries that
  include the day are rebuilt afterwards.
* **It is bounded and it gives way.** A few days per run; two failures in a row, or a
  model already failing in the main run, and it stops asking. Days never saved at all
  are then still saved from their events, so an outage costs prose and not the record.
* **Finished days are not paid for twice.** Journals older than `day_status.json` say
  nothing about which days are done, so that is read once from the entries on disk.
  Entries holding a raw list are left exactly as they are: rewriting existing history is
  the owner's decision, not a side effect of a nightly run.
"""
from __future__ import annotations

import json
import re
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable

from throughlog import daystatus, safejson, synthesize

STATE_FILE = ".catch_up.json"          # periods whose summary still has to be rebuilt
_GRANULARITY = {"weekly": "week", "monthly": "month"}       # by synthesis.summary_cadence
MAX_LOOKED_AT = 15                     # days opened per run, including ones with no activity
MAX_FAILURES = 2                       # in a row, before the model is left alone

OLD_RAW = "an older entry holds a raw list, left as it is"
OLD_ENTRY = "written before results were recorded"
MODEL_DOWN = "saved from events alone, waiting for a working model"

_DAY = re.compile(r"^\d{4}-\d{2}-\d{2}$")


@dataclass
class Report:
    days: list[str] = field(default_factory=list)       # looked at, in order
    waiting: int = 0                                    # still owed after this run
    summaries: list[str] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)


# --------------------------------------------------------------------------- #
# What the journal already says about days older than the status file
# --------------------------------------------------------------------------- #
def _entries_on_disk(journal_dir: Path) -> dict[str, dict[str, bool]]:
    """``{YYYYMMDD: {project: is it raw?}}``."""
    found: dict[str, dict[str, bool]] = {}
    for path in sorted(journal_dir.glob("project_*/entries/*.md")):
        pid = path.parent.parent.name[len("project_"):]
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        for label, chunk in synthesize._iter_dated_sections(text):
            if _DAY.match(label):
                found.setdefault(label.replace("-", ""), {})[pid] = synthesize.is_raw_entry(chunk)
    return found


def adopt_existing(journal_dir: Path, days: set[str]) -> None:
    """Give each of ``days`` that has an entry but no result a record of what is there. A run
    that was killed leaves a record that holds only the day's mark, which stays."""
    records = daystatus.load(journal_dir)
    unknown = {d for d in days if not (records.get(d) or {}).get("status")}
    if not unknown:
        return
    found = {d: p for d, p in _entries_on_disk(journal_dir).items() if d in unknown}
    if not found:
        return
    state = synthesize._load_synth_state(journal_dir)
    for day, projects in found.items():
        records[day] = daystatus.updated(records.get(day), {
            pid: (daystatus.FACTS_ONLY, OLD_RAW) if raw else (daystatus.WRITTEN, OLD_ENTRY)
            for pid, raw in projects.items()}, tried=False)
        for pid, raw in projects.items():
            if not raw:                      # "" = done, hash unknown
                entry = state.setdefault(pid, {})
                entered = dict(entry.get("entered_days") or {})
                entered.setdefault(day, "")
                entry["entered_days"] = entered
    synthesize._save_synth_state(journal_dir, state)
    daystatus.save(journal_dir, {day: records[day] for day in found})


# --------------------------------------------------------------------------- #
# Which days still owe something (pure)
# --------------------------------------------------------------------------- #
def owed(records: dict[str, dict[str, Any]], sizes: dict[str, int], *,
         has_model: bool, writes_entries: bool) -> list[str]:
    """Days to go back for: least-tried first, then newest.

    Least-tried first so one day the model can never manage does not hold up the rest."""
    out = []
    for day, size in sizes.items():
        rec = records.get(day)
        status = daystatus.current_status(rec, size)
        if status == daystatus.OUTDATED or not (rec or {}).get("status") \
                or rec.get("reason") == daystatus.PARTLY_READ:
            # The last needs a day that can be read, not a model.
            out.append(day)
        elif has_model and (
                status in (daystatus.PENDING, daystatus.FAILED)
                or (status == daystatus.FACTS_ONLY and (
                    rec.get("reason") == daystatus.NO_MODEL
                    or (writes_entries and rec.get("reason") == daystatus.ENTRIES_OFF)))):
            out.append(day)

    def tried(day: str) -> int:
        n = (records.get(day) or {}).get("attempts")
        return n if isinstance(n, int) else 0
    return sorted(sorted(out, reverse=True), key=tried)


# --------------------------------------------------------------------------- #
# The catch-up itself
# --------------------------------------------------------------------------- #
def run(files: dict[str, Path], *, journal_dir: Path, client: Any, options: Any,
        limit: int, model_ok: bool,
        run_day: Callable[[Path, dict[str, int], Any], Any], total: Any,
        projects: list[dict[str, Any]] | None = None) -> Report:
    """Catch up on ``files`` (``{day: path}``, already without the main run's days).

    ``run_day(path, sizes, client)`` runs the ordinary pipeline over one day in catch-up
    mode; its day counts and problems are added to ``total``, the main run's result.
    ``projects`` decides what a rebuilt summary may send to a cloud model."""
    report = Report()
    journal_dir = Path(journal_dir)
    sizes = daystatus.day_sizes(list(files.values()))
    adopt_existing(journal_dir, set(sizes))
    has_model = client is not None
    asking = has_model and model_ok
    periods = _owed_periods(journal_dir)
    later: set[str] = set()         # periods of a day that raised, for the next run to build
    gran = _GRANULARITY.get(options.summary_cadence)

    def save_periods() -> None:
        try:
            _save_periods(journal_dir, periods)
        except OSError as exc:      # the days come first, and it is only about their summary
            said = f"summaries that are still to be written were not noted: {exc}"
            if said not in report.problems:
                report.problems.append(said)

    def still_owed(ask: bool) -> list[str]:
        return [d for d in owed(daystatus.load(journal_dir), sizes, has_model=ask,
                                writes_entries=options.write_entries)
                if d not in report.days]

    used = failures = 0
    while len(report.days) < MAX_LOOKED_AT and (used < limit or not asking):
        queue = still_owed(asking)
        if not queue:
            break
        day = queue[0]
        report.days.append(day)
        # Noted before the text changes: a run that stops in between leaves a day in which
        # the next one finds nothing new, and a summary that may name what was deleted.
        period = synthesize._period_key(day, gran) if gran else ""
        noted = bool(period) and period not in periods
        if noted:
            periods[period] = gran
            save_periods()
        try:
            got = run_day(files[day], {day: sizes[day]}, client if asking else None)
        except Exception as exc:              # noqa: BLE001 — one bad day, not the rest
            _record(journal_dir, day, daystatus.updated(
                daystatus.load(journal_dir).get(day),
                {"": (daystatus.FAILED, f"{type(exc).__name__}: {exc}")},
                tried=True, size=sizes[day]))
            total.days_failed += 1
            report.problems.append(f"{day}: {type(exc).__name__}: {exc}")
            used += 1
            if noted:
                later.add(period)
            continue
        if got.changed:
            later.discard(period)
        elif noted:                           # else its summary would be paid for again
            del periods[period]
            save_periods()
        for name in ("days_written", "days_skipped", "days_failed", "days_facts_only"):
            setattr(total, name, getattr(total, name) + getattr(got, name))
        total.problems.extend(p for p in got.problems   # it is about the file, not the day
                              if p != daystatus.NOT_SAVED or p not in total.problems)
        total.partial.extend(got.partial)
        if not got.projects and not got.days_failed:
            continue                          # nothing tracked that day: costs no slot
        used += 1
        if has_model and not asking:
            _mark_waiting(journal_dir, day)
        failures = failures + 1 if got.days_failed else 0
        if asking and failures >= MAX_FAILURES:
            asking = False

    _rebuild(journal_dir, periods, client if asking else None, has_model, report, projects,
             later)
    save_periods()
    total.summaries.extend(pk for pk in report.summaries if pk not in total.summaries)
    total.problems.extend(report.problems)
    # Nothing is dropped for being tried this run: a day that failed again still waits.
    report.waiting = len(owed(daystatus.load(journal_dir), sizes, has_model=has_model,
                              writes_entries=options.write_entries))
    return report


def _record(journal_dir: Path, day: str, record: dict[str, Any]) -> None:
    daystatus.save(journal_dir, {day: record})


def _mark_waiting(journal_dir: Path, day: str) -> None:
    """A model is configured but not working, so "no model configured" would be untrue."""
    rec = daystatus.load(journal_dir).get(day)
    if rec and rec.get("reason") == daystatus.NO_MODEL:
        _record(journal_dir, day, {**rec, "status": daystatus.PENDING, "reason": MODEL_DOWN})


# --------------------------------------------------------------------------- #
# Weekly / monthly summaries that include a caught-up day
# --------------------------------------------------------------------------- #
def _owed_periods(journal_dir: Path) -> dict[str, str]:
    """``{period: "week" | "month"}`` left over from a run that could not rebuild them."""
    try:
        data = json.loads((journal_dir / STATE_FILE).read_text(encoding="utf-8"))
        return {str(k): v for k, v in data["periods"].items() if v in ("week", "month")}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return {}


def _save_periods(journal_dir: Path, periods: dict[str, str]) -> None:
    path = journal_dir / STATE_FILE
    if periods or path.exists():
        safejson.write_atomic(path, {"periods": periods})


def note_period(journal_dir: Path, period_key: str, period: str, *, owed: bool) -> None:
    """Remember a summary that a model still has to write, or that it now has."""
    periods = _owed_periods(journal_dir)
    if owed != (period_key in periods):
        if owed:
            periods[period_key] = period
        else:
            del periods[period_key]
        _save_periods(journal_dir, periods)


def note_before_writing(journal_dir: Path, days: Iterable[str], cadence: str) -> list[str]:
    """Note the summaries of ``days`` before their text changes, for a run that stops halfway.
    Returns those not owed already, for ``take_back``. A failure to save never stops a run."""
    gran = _GRANULARITY.get(cadence)
    owed_before = _owed_periods(journal_dir)
    noted = sorted({synthesize._period_key(d, gran) for d in days} - set(owed_before)) \
        if gran else []
    if noted:
        with suppress(OSError):
            _save_periods(journal_dir, {**owed_before, **dict.fromkeys(noted, gran)})
    return noted


def take_back(journal_dir: Path, noted: Iterable[str]) -> None:
    """The run came to its end, so what it only noted beforehand is not owed."""
    for period_key in noted:
        with suppress(OSError):
            note_period(journal_dir, period_key, "", owed=False)


def has_owed_periods(journal_dir: Path) -> bool:
    return bool(_owed_periods(journal_dir))


def _rebuild(journal_dir: Path, periods: dict[str, str], client: Any, has_model: bool,
             report: Report, projects: list[dict[str, Any]] | None,
             later: set[str]) -> None:
    """Rebuild each owed summary once. A summary already there is replaced only by one the
    model wrote; until then it stays owed. Those in ``later`` are left for the next run."""
    for pk, gran in sorted(periods.items()):
        if pk in later or (client is None and has_model):
            continue
        got = synthesize.refresh_period_summary(journal_dir, pk, gran, client=client,
                                                projects=projects)
        if got.error:
            report.problems.append(got.error)
        if got.body and not got.kept:
            report.summaries.append(pk)
        if not got.owed:
            del periods[pk]
