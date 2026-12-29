"""Intent bridge — the human's own voice, fed deterministically.

Narration (the "whisper" floor) is a short typed note of what the human is doing,
optionally retroactive ("since 2pm" relabels an earlier window). When the note is
meaningful it becomes the session's intent; when it's terse or absent we record
that and do NOT invent intent (case C6).

Deterministic and stdlib-only in the core; the prompt dialog is imported lazily.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta

from throughlog.schema import NormalizedEvent, make_event, NARRATION
from throughlog.intent.ladder import is_meaningful_narration

# "since 2pm" / "since 14:30" — retroactively frame an earlier window.
_SINCE_RE = re.compile(r"\bsince\s+([0-9]{1,2}(?::[0-9]{2})?\s*(?:am|pm)?)\b", re.IGNORECASE)


def parse_retroactive(note: str, ref_dt: datetime) -> tuple[str, str | None]:
    """Split a narration note into (cleaned_note, retroactive_since_iso | None)."""
    m = _SINCE_RE.search(note)
    if not m:
        return note.strip(), None
    raw = m.group(1).strip().lower().replace(" ", "")
    since = None
    for fmt in ("%I:%M%p", "%H:%M", "%I%p", "%H"):
        try:
            p = datetime.strptime(raw, fmt)
            since = ref_dt.replace(hour=p.hour, minute=p.minute, second=0, microsecond=0)
            if since > ref_dt:                 # a time later than now means yesterday
                since -= timedelta(days=1)
            break
        except ValueError:
            continue
    cleaned = _SINCE_RE.sub("", note).strip(" -,;")
    return cleaned, (since.isoformat() if since else None)


def make_narration(text: str, ts: str) -> NormalizedEvent:
    """Build a NARRATION event, parsing retroactive framing and flagging whether
    the note actually carries intent (so the ladder never fabricates from filler)."""
    try:
        ref = datetime.fromisoformat(ts)
    except (ValueError, TypeError):
        ref = datetime.now().astimezone()
    cleaned, since = parse_retroactive(text.strip(), ref)
    payload: dict = {"note": cleaned, "meaningful": is_meaningful_narration(cleaned)}
    if since:
        payload["retroactive_since"] = since
    return make_event(NARRATION, kind="intent", adapter="intent_bridge",
                      payload=payload, ts_wall=ts)


# --------------------------------------------------------------------------- #
# Live prompt — a lazy dialog.
# --------------------------------------------------------------------------- #
def whisper_prompt(emitter) -> None:
    """Pop a one-line dialog asking what the human is doing; emit a NARRATION."""
    import tkinter as tk
    from tkinter import simpledialog
    from throughlog.schema import now_iso

    root = tk.Tk()
    root.withdraw()
    root.attributes("-topmost", True)
    raw = simpledialog.askstring(
        "Whisper — Intent Note",
        'What are you working on?\n\nTip: add "since 2pm" to relabel an earlier window.',
        parent=root)
    root.destroy()
    if raw and raw.strip():
        emitter.emit(make_narration(raw.strip(), now_iso()))
