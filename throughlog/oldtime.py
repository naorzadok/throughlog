"""Hours recorded before the switch to the database, which no total may count.

The old recorder counted the lock screen and system programs as time at work, and nothing in
a stored event tells those minutes from real ones. The import (`importer.py`) notes when it
first ran; every hour before that is left out of totals and shown as not counted. The events
themselves keep what they said: the rule is applied on reading, so a later stage can work the
hours out again, and a day's content hash does not move.

A leaf: it reads the import record and nothing else.
"""

from __future__ import annotations

import re
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

from throughlog import safejson
from throughlog.schema import DEEP_WORK, FOCUS_SESSION, LONG_RUN

IMPORT_RECORD = "import_record.json"     # in `data/` and in `journal/`
NOT_TIMED = "not timed"                  # in place of the seconds, where a line shows them
_OLD = "_old_time"                       # a transient: never on disk, never in a hash
_TIMED = frozenset({FOCUS_SESSION, DEEP_WORK, LONG_RUN})
_DAY_HEAD = re.compile(r"(?m)^(?=## \d{4}-\d{2}-\d{2}\s*$)")
_TOTALS = re.compile(r"(?ms)^### Time by activity\s*$.*?(?=^#{2,3} |^---|\Z)")
_TIMED_LISTS = re.compile(r"(?ms)^### (?:Sessions|Machine activity)\s*$.*?(?=^#{2,3} |\Z)")
_SECONDS = re.compile(r"\(\d+s(?=[,)])")


def until(folder: Path | str) -> datetime | None:
    """When the first import began, from the record in ``folder``; ``None`` without one, or
    with one that cannot be read."""
    try:
        record = safejson.read_object(Path(folder) / IMPORT_RECORD) or {}
        return datetime.fromisoformat(record.get("switched") or "").astimezone()
    except (OSError, ValueError, TypeError, AttributeError):
        return None


def mark(events: list[Any], folder: Path | str) -> list[Any]:
    """Note on each session from before the switch that its hours do not count."""
    switch = until(folder)
    for ev in events if switch else ():
        if ev.type in _TIMED:
            try:
                old = datetime.fromisoformat(ev.ts_wall).astimezone() < switch
            except (TypeError, ValueError):
                old = True               # no time to place it by, so none to count
            if old:
                ev.payload[_OLD] = True
    return events


def is_old(payload: dict[str, Any] | None) -> bool:
    return bool((payload or {}).get(_OLD))


def seconds(payload: dict[str, Any] | None) -> Any:
    """The session's ``duration_sec`` as stored, or 0 when its hours do not count."""
    return 0 if is_old(payload) else (payload or {}).get("duration_sec")


def shape(day: Any, folder: Path | str) -> Any:
    """A saved day shape without the hours from before the switch. The file stays as it is."""
    switch = until(folder)
    if switch is None or day.date > switch.date().isoformat():
        return day

    def old(block: Any) -> bool:
        try:
            return datetime.fromisoformat(block.end).astimezone() <= switch
        except (TypeError, ValueError):
            return True
    return replace(day, blocks=tuple(replace(b, active_sec=0) if old(b) else b
                                     for b in day.blocks),
                   machine_sec=0 if day.date < switch.date().isoformat() else day.machine_sec)


def without_hours(archive_md: str, folder: Path | str) -> str:
    """An archive for showing: days before the switch lose their seconds and totals. The day
    of the switch was partly recorded since, so it stays as it was written."""
    switch = until(folder)
    if switch is None:
        return archive_md
    out = []
    for part in _DAY_HEAD.split(archive_md):
        if part.startswith("## ") and part[3:13] < switch.date().isoformat():
            part = _TIMED_LISTS.sub(
                lambda m: _SECONDS.sub(f"({NOT_TIMED}", m.group()), _TOTALS.sub("", part))
        out.append(part)
    return "".join(out)


def note(folder: Path | str, days: Iterable[str]) -> str:
    """What a page says when any of ``days`` (``YYYY-MM-DD``) has hours left out, else ``""``."""
    switch = until(folder)
    if switch is None or not any(d <= switch.date().isoformat() for d in days):
        return ""
    return (f"Hours before {switch:%Y-%m-%d} are not counted: the old recorder "
            "included the lock screen and system programs.")
