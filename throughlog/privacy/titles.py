"""What is left of a window that belongs to no tracked project: its app and its time.

A window title is the most personal thing ThroughLog captures and, outside a project, the
least useful: "2 h in the browser" is all a work journal needs. This is the one rule for
it, used by the gate in privacy mode, by the clean-up after 7 days (``throughlog.titles``)
and before anything goes into a prompt or a journal, so the three can never disagree.

Which windows belong to a project is not decided here. The caller passes ``inside``, which
``categorize.title_rule`` builds from the current ``projects.json``.

A keep-list, never a drop-list: a detail some future adapter adds is gone by itself.
Each background window is judged on its own, because a private one is often open behind
project work, and a project's own behind something private.
"""

from __future__ import annotations

import re
from pathlib import PureWindowsPath
from typing import Any, Callable, Mapping

from throughlog.schema import DEEP_WORK, FOCUS_SESSION, LONG_RUN

# ``inside(event type, payload)``: is this one window part of a tracked project?
Inside = Callable[[str, Mapping[str, Any]], bool]

WINDOW_TYPES = frozenset({FOCUS_SESSION, DEEP_WORK, LONG_RUN})

KEEP_KEYS = ("duration_sec", "ended", "mode", "private", "started", "unattended")

# Named in the event's audit trail when the gate took a title out.
TITLE_NOT_KEPT = "title_outside_project"


# What the archive appends for the windows open behind the work.
_ALSO = re.compile(r"[ \t]*[—–-][ \t]*also:.*$", re.IGNORECASE | re.MULTILINE)


def without_background(text: str) -> str:
    """Journal text without its "also: ..." lists. Archives written before titles were
    judged one by one can name windows of no project there."""
    return _ALSO.sub("", text)


# One line of the archive's own window list, and the list it stands in. The heading has lost
# its marks where ``ask`` split the text, and has more of them among late records.
_SESSION = re.compile(r"- (\S*) — (.*) \(((?:\d+s|not timed)(?:, [^()]*)?)\).*")
_LIST = re.compile(r"#{0,6} *Sessions\s*")
_APP = re.compile(r"[\w.+-]+\.exe", re.IGNORECASE)


def for_cloud(text: str, inside: Inside) -> str:
    """Journal text as a cloud model may see it: no "also: ..." lists, and in a raw list of
    windows no title that ``inside`` does not know. A local model may have given such a
    window to a project, and older archives hold them too. The line no longer names the app,
    so a window that counts only by its app is left out as well. Never write this back.

    A list ends at a heading after an empty line. Without one it is the rest of a title that
    held a line break, which older archives have as it was."""
    out, listed, before = [], False, ""
    for line in without_background(text).splitlines():
        if _LIST.fullmatch(line):
            listed = True
        elif line.startswith(("#", "---")) and not before.strip():
            listed = False
        elif listed and line.strip():
            session = _SESSION.fullmatch(line)
            title = session[2] if session else line
            if not (_APP.fullmatch(title) or inside(FOCUS_SESSION, {"anchor": title})):
                if not session:
                    before = line
                    continue
                line = f"- {session[1]} — a window ({session[3]})"
        before = line
        out.append(line)
    return "\n".join(out)


def nothing_inside(_type: str, _payload: Mapping[str, Any]) -> bool:
    """The rule when the project list is unknown and no title may be kept."""
    return False


def _app(window: Mapping[str, Any]) -> dict[str, Any]:
    name = PureWindowsPath(str(window.get("process") or "")).name
    return {"process": name} if name else {}


def _background(windows: Any, event_type: str, inside: Inside) -> list[Any]:
    kept = []
    for window in windows if isinstance(windows, list) else []:
        if not isinstance(window, dict):
            continue
        bare = _app(window)
        if window != bare and inside(event_type, {"anchor": window.get("title"),
                                                  "process": window.get("process")}):
            kept.append(window)
        elif bare:
            kept.append(bare)
    return kept


def trim(event_type: str, payload: dict[str, Any], inside: Inside,
         *, own: bool = False) -> dict[str, Any]:
    """``payload`` without the titles that belong to no project. The same object when
    there is nothing to take out. ``own``: the window itself is known to be a project's,
    so only the ones behind it are judged."""
    if event_type not in WINDOW_TYPES:
        return payload
    main = {k: v for k, v in payload.items() if k != "satellites"}
    bare = {**_app(payload), **{k: payload[k] for k in KEEP_KEYS if k in payload}}
    out = main if main == bare or own or inside(event_type, main) else bare
    if "satellites" in payload:
        background = _background(payload["satellites"], event_type, inside)
        if background or out is main:
            out = {**out, "satellites": background}
    return payload if out == payload else out
