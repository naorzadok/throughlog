"""Reading the thin log, tolerating a damaged line.

A day file is appended to all day by a process that can be killed mid-write, on a disk
that can lie about what it wrote. One cut-off line used to raise out of ``json.loads``
and take the whole run, or the whole dashboard page, down with it — thousands of good
events made unreadable by one bad one. Every reader now shares this module, so they
agree on what counts as a line, what counts as damaged, and what happens next:

- **A damaged line costs only itself**, and is *counted*, never hidden. A reader that
  silently skipped would turn data loss into a quiet day.
- **Lines are split on the newline byte and nothing else.** Events are written with
  ``ensure_ascii=False``, and ``str.splitlines`` also breaks on U+2028, U+0085 and
  friends, which are legal *inside* a JSON string: it cut intact events in two.
- **Decoding is per line**, so one invalid byte cannot make a whole file unreadable.
- **A file that cannot be opened is a different fact** and still raises ``OSError``;
  each caller already decides what an unreadable day means for it.

A leaf module: it imports nothing from the package, so every layer may use it.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Iterator

# NUL included: a power cut can leave a run of them where the last write should be.
_BLANK = b" \t\r\n\x00"
_MUST_BE_DICT = ("source", "payload", "attribution")
_SHA256 = re.compile(rb"(?<![0-9a-f])[0-9a-f]{64}(?![0-9a-f])")


def parse_line(raw: bytes) -> dict[str, Any] | None:
    """The event on one line, or ``None`` when the line is damaged.

    Valid JSON of the wrong shape is damaged too: a bare number, or a ``payload`` that
    is a string, would only move the crash from here to whoever reads the event next.
    """
    try:
        ev = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError):    # covers JSONDecodeError, UnicodeDecodeError
        return None
    if not isinstance(ev, dict):
        return None
    if any(k in ev and not isinstance(ev[k], dict) for k in _MUST_BE_DICT):
        return None
    if ev.get("privacy") is not None and not isinstance(ev["privacy"], dict):
        return None
    return ev


def iter_lines(data: bytes) -> Iterator[tuple[bytes, dict[str, Any] | None]]:
    """``(raw line, event or None)`` for every non-blank line."""
    for line in data.split(b"\n"):
        raw = line.strip(_BLANK)
        if raw:
            yield raw, parse_line(raw)


def read_day(path: Path | str) -> tuple[list[dict[str, Any]], int]:
    """``(events, damaged line count)`` for one day file."""
    events: list[dict[str, Any]] = []
    damaged = 0
    for _, ev in iter_lines(Path(path).read_bytes()):
        if ev is None:
            damaged += 1
        else:
            events.append(ev)
    return events, damaged


def referenced_diffs(events_dir: Path | str) -> set[str] | None:
    """Every ``diff_ref`` still named by an event, across all day files.

    ``None`` means "unknown": a day file could not be read, so the set is incomplete.
    That is deliberately *not* an empty set, which would read as "nothing is
    referenced" and delete every sidecar. A damaged line cannot say which key held a
    hash, so anything on it shaped like one counts as a reference: the worst case is a
    sidecar kept too long, not one deleted while its event still names it.
    """
    refs: set[str] = set()
    for path in sorted(Path(events_dir).glob("*.jsonl")):
        try:
            data = path.read_bytes()
        except OSError:
            return None
        for raw, ev in iter_lines(data):
            if ev is None:
                refs.update(m.decode("ascii") for m in _SHA256.findall(raw))
                continue
            ref = (ev.get("payload") or {}).get("diff_ref")
            if isinstance(ref, str) and ref:
                refs.add(ref)
    return refs
