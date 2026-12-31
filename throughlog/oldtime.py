"""Hours recorded before the switch to the database, which no total may count.

The old recorder counted the lock screen and system programs as time at work, and nothing in
a stored event tells those minutes from real ones. The import (`importer.py`) notes when it
first ran; every hour before that is left out of totals, of what the dashboard shows and of
what a model is sent. The rule is applied on reading only. The events, `archive.md`, the
entries and the day shapes keep their durations, also when a day is written again: the raw
events age out, and then the journal has the only copy, which a later stage may need.

A leaf: it reads the import record and nothing else, for itself and for `store.py`.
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
_TIMED_LINE = re.compile(r"(?m)^- (\d\d:\d\d) .*$")
_SECONDS = re.compile(r"\(\d+s(?=[,)])")


def read_record(folder: Path | str) -> dict[str, Any]:
    """The import record of a data or journal folder, ``{}`` when it has none. The other
    folder's copy stands in for a damaged one; raises ``UnreadableFile`` or ``OSError`` when
    that is no use either. The other folder is looked for where it is by default, ``data``
    and ``journal`` side by side, or the journal inside the data: this has no settings to
    ask, so the copy in a journal kept elsewhere is not found."""
    folder = Path(folder)
    try:
        return safejson.read_object(folder / IMPORT_RECORD) or {}
    except (OSError, ValueError):
        others = [folder.parent / "data", folder.parent] if folder.name == "journal" else \
            [folder.parent / "journal", folder / "journal"]
        for other in others:
            try:
                if record := safejson.read_object(other / IMPORT_RECORD):
                    return record
            except (OSError, ValueError):
                pass
        raise


def until(folder: Path | str) -> datetime | None:
    """When the first import began, by the record of ``folder``; ``None`` without one, or
    when neither copy of it can be read."""
    try:
        record = read_record(folder)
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
            # A block that was under way at the switch has hours of both kinds in one sum.
            return datetime.fromisoformat(block.start).astimezone() < switch
        except (TypeError, ValueError):
            return True
    return replace(day, blocks=tuple(replace(b, active_sec=0) if old(b) else b
                                     for b in day.blocks),
                   machine_sec=0)       # one number for the day, so it cannot be split


def without_hours(archive_md: str, folder: Path | str) -> str:
    """An archive or entries text for showing or for a model: sessions from before the switch
    lose their seconds. So do the totals of their days, the day of the switch included,
    because a total cannot be split. The file stays as it is."""
    switch = until(folder)
    if switch is None:
        return archive_md
    last, clock = switch.date().isoformat(), f"{switch:%H:%M}"

    def untimed(lines: str, day: str) -> str:
        return _TIMED_LINE.sub(
            lambda m: _SECONDS.sub(f"({NOT_TIMED}", m.group())
            if day < last or m.group(1) <= clock else m.group(), lines)
    out = []
    for part in _DAY_HEAD.split(archive_md):
        if part.startswith("## ") and part[3:13] <= last:
            part = _TIMED_LISTS.sub(lambda m: untimed(m.group(), part[3:13]),
                                    _TOTALS.sub("", part))
        out.append(part)
    return "".join(out)


def note(folder: Path | str, days: Iterable[str]) -> str:
    """What a page says when any of ``days`` (``YYYY-MM-DD``) has hours left out, else ``""``."""
    switch = until(folder)
    if switch is None or not any(d <= switch.date().isoformat() for d in days):
        return ""
    return (f"Hours before {switch:%Y-%m-%d} are not counted: the old recorder "
            "included the lock screen and system programs.")
