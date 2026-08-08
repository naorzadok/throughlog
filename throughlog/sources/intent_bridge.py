"""Intent bridges — the human's own voice + the clipboard, fed deterministically.

Two low-effort, high-value intent signals that the OS can't infer:

  * narration (the "whisper" floor) — a short typed note of what the human is
    doing, optionally retroactive ("since 2pm" relabels an earlier window). When
    the note is meaningful it becomes the session's intent; when it's terse or
    absent we record that and do NOT invent intent (case C6).

  * clipboard — captured then handed to the gate, which types/summarizes it and
    drops credential-shaped content. Raw clipboard text is never persisted
    (case C7). This adapter only de-dups and forwards; the gate does the redaction.

    The one thing it does add is **where the copy happened**: the clipboard is a
    single global resource shared by every app on the machine, so the optional
    scrubbed preview is the widest thing in the product that isn't bounded by a
    directory. ``resolve_focus_scope`` answers "which folder was the user in", the
    adapter parks the answer on the ``_focus_path`` transient, and the *gate*
    decides whether that folder is a tracked project. This adapter enforces
    nothing — same division as ``sources/shell.py``.

Deterministic and stdlib-only in the core. The live driver lazily uses a clipboard
library + a tiny prompt dialog.
"""

from __future__ import annotations

import os
import re
from datetime import datetime, timedelta
from pathlib import PureWindowsPath
from typing import Sequence

from throughlog.privacy.gate import FOCUS_PATH_KEY
from throughlog.schema import NormalizedEvent, make_event, NARRATION, CLIPBOARD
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
# Where the copy happened — the clipboard's missing boundary
# --------------------------------------------------------------------------- #
# Window titles are segmented by these, the same set `os_focus.extract_active_file`
# splits on. Kept as a local copy rather than imported: this module's rule is about
# *segments of a title*, and tying it to a private constant in another adapter would
# make one of them impossible to change without silently changing the other.
_TITLE_SEP_RE = re.compile(r" [-—|–] ")

# A tracked folder's own name only means something in a window title if it is
# distinctive. Two characters ("ui", "db", "go") collide with ordinary prose in a
# chat or a browser tab; three is the shortest that reads as a deliberate name.
MIN_ROOT_NAME_CHARS = 3


def _title_segments(title: str) -> list[str]:
    return [s.strip().strip('"') for s in _TITLE_SEP_RE.split(title) if s.strip()]


def _absolute_path_in(segments: Sequence[str]) -> str | None:
    """The first title segment that is an absolute path, file *or* directory.

    Deliberately not ``os_focus.extract_active_file``: that one answers a different
    question (which *file* is open) and requires an extension, so it never sees the
    terminal titled with its working directory — which is exactly the window whose
    location we are most sure about.
    """
    for part in segments:
        p = PureWindowsPath(part)
        if len(p.drive) == 2 and p.drive[1] == ":" and len(p.parts) > 1:
            return part                       # C:\dev\proj  /  C:\dev\proj\retry.py
        if part.startswith("/") and part.count("/") >= 2:
            return part                       # /home/dev/proj (bare "/" is not a scope)
    return None


def resolve_focus_scope(title: str, roots: Sequence[str]) -> str | None:
    """The folder the focused window appears to be working in, or None.

    Two rungs, strongest first — the same never-fabricate discipline as
    ``intent/ladder.py``. None is a real answer, not a failure: it costs a clipboard
    preview, which is by far the cheap side of the trade.

      1. **An absolute path in the title.** An editor showing a full path, or a
         terminal titled with its directory. Unambiguous, so it wins outright, and
         it is the only rung that does not consult ``roots`` at all.
      2. **A tracked root's own folder name as a whole title segment.** The common
         editor case — ``client.py - smart-activity-logger - Visual Studio Code``,
         where the folder name is the only thing tying the window to a project.
         Resolved **only when exactly one** root matches, mirroring ``adopt.py``'s
         workspace-name rule: two projects both called ``api`` mean we do not know
         which, and guessing would file one project's clipboard under another.

    The returned path is a *claim about location*, never a permission — the gate
    still runs it through the allowlist, so a stale or over-wide ``roots`` here can
    only ever fail to resolve, never widen what is kept.
    """
    segments = _title_segments((title or "").strip())
    if not segments:
        return None

    hit = _absolute_path_in(segments)
    if hit:
        return hit

    lowered = {s.casefold() for s in segments}
    matched = {r for r in roots
               if (name := os.path.basename(str(r).rstrip("/\\")).casefold())
               and len(name) >= MIN_ROOT_NAME_CHARS and name in lowered}
    return next(iter(matched)) if len(matched) == 1 else None


def _os_focus():
    """Imported lazily and through a function so the pure core stays importable
    without dragging in the focus adapter (and so tests can monkeypatch one name)."""
    from throughlog.sources import os_focus
    return os_focus


class ClipboardCapture:
    """De-dups consecutive identical clipboard contents; emits CLIPBOARD events
    with RAW content for the gate to type/redact. Never persists raw itself."""

    def __init__(self) -> None:
        self._last = ""

    def is_new(self, text: str) -> bool:
        """Whether ``observe`` would emit for this text. Public so the driver can
        skip the (comparatively expensive) focus probe on the overwhelming majority
        of ticks, where the clipboard has not changed since the last one."""
        t = (text or "").strip()
        return bool(t) and t != self._last

    def observe(self, text: str, ts: str,
                focus_path: str | None = None) -> NormalizedEvent | None:
        t = (text or "").strip()
        if not t or t == self._last:
            return None
        self._last = t
        payload: dict = {"content": t}
        if focus_path:
            # A transient: `schema.to_dict` will not serialize it and `from_dict`
            # will not read one back, so it exists only between here and the gate.
            payload[FOCUS_PATH_KEY] = str(focus_path)
        return make_event(CLIPBOARD, kind="intent", adapter="intent_bridge",
                          payload=payload, ts_wall=ts)


# --------------------------------------------------------------------------- #
# Live drivers — lazy optional deps (clipboard lib + a prompt dialog).
# --------------------------------------------------------------------------- #
def watch_clipboard_live(emitter, *, stop=None, interval_sec: float = 3.0,
                         roots_fn=None, focus_fn=None) -> None:
    """Poll the clipboard, de-dup, and forward CLIPBOARD events for the gate to
    type/redact. Runs until ``stop`` (a threading.Event) is set or
    KeyboardInterrupt. Raw clipboard content is never persisted here.

    ``roots_fn`` is a callable rather than a list because the allowlist changes
    while capture runs (adopt a project from the dashboard and ``_reload_registry``
    rebinds it on the next heartbeat). Its siblings — ``fs_git``, ``git``, ``shell``
    — are *cycled* onto new roots instead, because they hold OS watches bound to
    specific directories; this one holds nothing, it only consults the roots once
    per copy. Reading them live is both simpler and strictly fresher, and it avoids
    resetting the de-dup state every time anything in ``config.json`` is saved.

    ``focus_fn`` is the window probe, injectable so tests never touch the desktop.
    Both default to "no scope", which the gate reads as out-of-scope: an unwired
    caller loses a preview, it does not gain an unbounded one.
    """
    import threading
    import pyperclip
    from throughlog.schema import now_iso

    stop = stop or threading.Event()
    focus_fn = focus_fn or _os_focus().focused_window
    cap = ClipboardCapture()

    def _scope() -> str | None:
        if roots_fn is None:
            return None
        try:
            win = focus_fn()
            return resolve_focus_scope(getattr(win, "title", ""), roots_fn() or [])
        except Exception:
            return None            # a blind probe scopes nothing; it never blocks a copy

    try:
        while not stop.is_set():
            try:
                text = pyperclip.paste()
                ev = cap.observe(text, now_iso(), _scope() if cap.is_new(text) else None)
                if ev is not None:
                    emitter.emit(ev)
            except Exception:
                pass
            stop.wait(interval_sec)
    except KeyboardInterrupt:
        return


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
