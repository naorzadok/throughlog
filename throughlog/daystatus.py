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
                   comparison with the day file, so it is worked out on reading

A leaf module: `synthesize` records, the command line and the dashboard read. Reasons
are error text and fixed phrases, never captured content.
"""
from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path
from typing import Any

from throughlog import safejson
from throughlog.store import Captured

STATUS_FILE = "day_status.json"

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


def save(journal_dir: str | Path, records: dict[str, dict[str, Any]]) -> None:
    """Best effort: a status that cannot be saved must not fail the run it describes.

    Unlike settings, this file can be worked out again, so a damaged one is set aside
    and replaced rather than blocking every later run."""
    path = Path(journal_dir) / STATUS_FILE
    try:
        try:
            safejson.read_object(path)
        except ValueError:
            os.replace(path, path.with_name(path.name + ".damaged"))
        safejson.write_atomic(path, dict(sorted(records.items())))
    except OSError:
        pass


def mark_uncovered(journal_dir: str | Path, day: str) -> None:
    """The day's captured events were deleted, so whatever is captured for it next is new
    to the journal, even if the file grows back to exactly the size it had."""
    records = load(journal_dir)
    if day in records:
        records[day] = {**records[day], "size": 0}
        save(journal_dir, records)


def project_status(record: dict[str, Any] | None, pid: str) -> dict[str, Any]:
    projects = (record or {}).get("projects")
    got = projects.get(pid) if isinstance(projects, dict) else None
    return got if isinstance(got, dict) else {}


def updated(prior: dict[str, Any] | None, outcomes: dict[str, tuple[str, str]], *,
            tried: bool, size: int | None = None, now: str | None = None) -> dict[str, Any]:
    """The day's new record, from this run's ``{project: (status, reason)}``.

    Attempts count runs that asked the model for this day since it was last settled, so
    the number answers "how long has this been failing?"."""
    prior = prior or {}
    projects = {p: {"status": s, "reason": clean_reason(r)}
                for p, (s, r) in sorted(outcomes.items())}
    status, reason = FACTS_ONLY, NO_ACTIVITY
    for candidate in _WORST_FIRST:
        hits = [p["reason"] for p in projects.values() if p["status"] == candidate]
        if hits:
            status, reason = candidate, hits[0]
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
    return record


def current_status(record: dict[str, Any] | None, size: int | None = None) -> str:
    """What the day is *now*, given how big its event file is today."""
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
