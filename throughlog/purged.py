"""Which captured days clean-up has deleted, so nothing later mistakes a rest for the whole.

Once a day's captured events are gone, its journal is the only record of it. An event can
still arrive for that day (a late agent report, a commit replayed by ``tl adopt``, an old
store being imported), and a day rebuilt from that one event would replace the whole
section. So clean-up writes the day down here *before* it deletes anything, and synthesis,
``adopt`` and any importer ask first.

* **Where**: ``journal/purged_days.json`` and an identical ``journal/purged_days.copy.json``.
  In the journal because that is the folder that is never cleaned up; twice because losing
  the list would mean losing the days on it. The copy is written first.
* **How to ask**: :func:`days`. One good copy is enough. When there is a file but no copy
  can be read it raises :class:`Unknown`: then no day may be deleted, imported or replaced
  as if it had never been purged. No file at all means nothing was ever purged.
* **What is in it**, per ``YYYYMMDD``: when, how many times, which projects had a section
  that day, and how many events belonged to no project, by type. No captured text.
"""

from __future__ import annotations

from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

from throughlog import safejson

FILES = ("purged_days.json", "purged_days.copy.json")


class Unknown(ValueError):
    """There is a list of deleted days, and no copy of it can be read."""


def _read(journal_dir: Path | str) -> tuple[list[dict[str, Any] | None], bool]:
    """Each copy's content (None: missing or unreadable), and whether one is unreadable."""
    copies: list[dict[str, Any] | None] = []
    damaged = False
    for name in FILES:
        try:
            copies.append(safejson.read_object(Path(journal_dir) / name))
        except (OSError, ValueError):
            copies.append(None)
            damaged = True
    return copies, damaged


def _times(record: Any) -> int:
    n = record.get("times") if isinstance(record, dict) else None
    return n if isinstance(n, int) and n > 0 else 1


def days(journal_dir: Path | str) -> dict[str, dict[str, Any]]:
    """Every deleted day. Raises :class:`Unknown` when that cannot be told."""
    copies, damaged = _read(journal_dir)
    if damaged and not any(c is not None for c in copies):
        raise Unknown(f"the list of deleted days could not be read (journal/{FILES[0]})")
    found: dict[str, dict[str, Any]] = {}
    for copy in copies:
        for day, record in (copy or {}).items():
            # A damaged record still says the day was purged, for every project.
            record = record if isinstance(record, dict) else {}
            old = found.get(day)
            if old is None or _times(record) > _times(old) or (
                    _times(record) == _times(old) and not record.get("open")):
                found[day] = record
    return found


def _save(journal_dir: Path | str, found: dict[str, dict[str, Any]]) -> None:
    for name in reversed(FILES):
        safejson.write_atomic(Path(journal_dir) / name, dict(sorted(found.items())))


def repair(journal_dir: Path | str) -> None:
    """Make both copies whole again when one was lost. Best effort."""
    copies, _ = _read(journal_dir)
    if copies[0] == copies[1]:
        return
    try:
        _save(journal_dir, days(journal_dir))
    except (OSError, Unknown):
        pass


def protects(record: dict[str, Any], project_id: str) -> bool:
    """Whether the journal held this project's part of the day when it was deleted."""
    projects = record.get("projects")
    return not isinstance(projects, list) or project_id in projects


def same_attempt(record: dict[str, Any] | None, sizes: tuple[int, int]) -> bool:
    """Whether ``sizes`` (day file, database) is what an unfinished deletion left. The
    database goes first, so it may already be empty."""
    if not record or not record.get("open"):
        return False
    before = record.get("sizes")
    return (isinstance(before, list) and len(before) == 2 and before[0] == sizes[0]
            and sizes[1] in (before[1], 0))


def mark(journal_dir: Path | str, day: str, *, projects: Iterable[str],
         unassigned: dict[str, int], sizes: tuple[int, int]
         ) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """Write the day down before it is deleted. ``(record before, record now)``.

    Counts add up over the times a day is deleted, and an unfinished deletion that is
    tried again counts once. Raises when it cannot be saved: then delete nothing."""
    found = days(journal_dir)
    before = found.get(day)
    if same_attempt(before, sizes):
        return before, before
    old = before or {}
    known = old.get("projects")
    counts = Counter({k: n for k, n in (old.get("unassigned") or {}).items()
                      if isinstance(n, int)})
    counts.update(unassigned)
    now: dict[str, Any] = {
        "when": datetime.now().isoformat(timespec="seconds"),
        "times": _times(old) + 1 if before is not None else 1,
        "projects": sorted({*(known if isinstance(known, list) else ()), *projects}),
        "unassigned": dict(sorted(counts.items())), "sizes": list(sizes), "open": True}
    _save(journal_dir, {**found, day: now})
    return before, now


def put_back(journal_dir: Path | str, day: str, before: dict[str, Any] | None) -> None:
    """The deletion did not start after all. Best effort: a day marked for nothing only
    costs repeated lines in the journal."""
    try:
        found = days(journal_dir)
        found.pop(day, None)
        _save(journal_dir, found if before is None else {**found, day: before})
    except (OSError, Unknown):
        pass


def finish(journal_dir: Path | str, day: str) -> None:
    """The day is gone from everywhere. Best effort, like ``put_back``."""
    try:
        found = days(journal_dir)
        if day in found:
            _save(journal_dir, {**found, day: {**found[day], "open": False}})
    except (OSError, Unknown):
        pass
