"""What is actually collected — measured from the store, not claimed from the docs.

``gate.py --audit`` has always answered *"would any of this leak?"*. It could never
answer the question people actually ask first, which is *"what is in there at all?"*
Answering that from source means reading a gate, three adapters and a schema and
trusting that they still match; answering it from the store is a fact.

So this module counts the persisted events by type and, within each type, **which
payload keys are present and how often**. Two properties make that safe to render
anywhere, including into a web page:

* **Key names only, never values.** The output describes the *shape* of the store,
  not its contents. There is no code path here that can emit a window title, a path,
  or a commit message — which is what lets the Settings page show it without the
  inventory itself becoming a new disclosure surface.
* **Presence, not schema.** Counting what is really on disk is the point: a key the
  gate is supposed to strip showing up here is a bug report, and a key the docs
  promise that never appears is a different bug report. A schema-derived list would
  agree with the documentation by construction and catch neither.

:data:`KEY_MEANING` translates the keys into what a person would call them, because
"`anchor: 412`" is not an answer to "what do you collect about my windows?".
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

from throughlog.store import captured_days, read_captured
from throughlog.timeline import save_count

# Plain-English gloss per payload key. Anything unlisted still gets counted and
# shown — an unexplained key is far better than a silently omitted one.
KEY_MEANING: dict[str, str] = {
    "anchor": "window title of the app you were in",
    "process": "executable name",
    "active_file": "file open in the editor, parsed from the window title",
    "satellites": "other windows visible in the background",
    "duration_sec": "how long the session lasted",
    "activity_score": "keystroke/mouse counts (counts only, never the keys)",
    "kps": "keystrokes per second (a rate, never the keys)",
    "mouse_score": "mouse activity count",
    "saves": "how many times you saved during the session",
    "mode": "typing / reading / idle classification",
    "meaningful": "whether the session cleared the noise floor",
    "intent": "what the session looked like it was for, + which signal decided",
    "project_hint": "the project this session looked like it belonged to",
    "started": "when the session started",
    "ended": "when the session ended",
    "private": "this session was on the sensitive-app denylist: duration only",
    "idle_after_sec": "idle time that ended the session",
    "away_sec": "how long you were away",
    "path": "file path, inside a tracked project only",
    "action": "created / modified / deleted",
    "actor": "human or agent",
    "diff_digest": "what changed structurally: file, +N/-M, symbol names — never a code line",
    "diff_ref": "pointer to a diff file stored by an earlier version",
    "diff_lines": "how many diff lines were kept (a count, not the diff)",
    "diff_truncated": "whether the kept diff hit its size cap",
    "repo": "repository path",
    "message": "commit subject line",
    "body": "commit message body (opt-in)",
    "diffstat": "per-file +/- counts (opt-in)",
    "files": "file names touched by the commit",
    "author": "commit author",
    "sha": "commit hash",
    "note": "narration you typed yourself",
    "kind": "what kind of thing it was (older clipboard events)",
    "length": "size of copied text, from older clipboard events",
    "preview": "scrubbed clipboard excerpt stored by an earlier version",
    "host": "site named in an older clipboard event",
    "cmdline": "command line of a long-running process (scrubbed)",
    "cpu_pct": "CPU use of a long-running process",
    "cpu_peak": "peak CPU use of a long-running process",
    "pid": "process id",
    "unattended": "whether the process ran with nobody at the keyboard",
    "command": "a command you ran in a tracked project folder (scrubbed)",
    "cwd": "the directory a command ran in, inside a tracked project only",
    "shell": "which shell started the command",
    "saves": "how many times the file was saved in that stretch (a count)",
    "actions": "how many of those saves changed, created or deleted it (counts)",
    "until": "when that stretch of saves ended",
    "folder": "whether this is a count for a whole folder of build output",
    "repeats": "how many times the same command repeated (a count)",
    "summary": "an AI agent's own summary of what it did",
    "tool": "which agent/tool reported, or the tool a command invoked",
    "status": "how the agent's task finished",
    "session_id": "the agent session this belongs to",
}

# Keys that would be a red flag if they ever appeared: the gate is supposed to strip
# these. Listing them by name means the audit *notices* rather than just counting.
SHOULD_NEVER_PERSIST = ("diff", "content", "text", "raw", "keystrokes", "clipboard_raw")


@dataclass
class Inventory:
    events: int = 0
    days: set[str] = field(default_factory=set)
    types: dict[str, int] = field(default_factory=dict)
    keys: dict[str, dict[str, int]] = field(default_factory=dict)
    redactions: dict[str, int] = field(default_factory=dict)
    unexpected: dict[str, int] = field(default_factory=dict)

    def all_keys(self) -> dict[str, int]:
        merged: dict[str, int] = {}
        for per_type in self.keys.values():
            for k, n in per_type.items():
                merged[k] = merged.get(k, 0) + n
        return merged


def observe(events: Iterable[dict], inv: Inventory | None = None) -> Inventory:
    """Fold persisted event dicts into an inventory. Pure; no filesystem."""
    inv = inv if inv is not None else Inventory()
    for ev in events:
        if not isinstance(ev, dict):
            continue
        payload = ev.get("payload") or {}
        # A stretch of file saves comes back from the store as one event with a count.
        n = save_count(payload) if isinstance(payload, dict) else 1
        inv.events += n
        etype = str(ev.get("type", "?"))
        inv.types[etype] = inv.types.get(etype, 0) + n
        day = str(ev.get("ts_wall", ""))[:10]
        if day:
            inv.days.add(day)
        for r in (ev.get("privacy") or {}).get("redactions", []) or []:
            inv.redactions[str(r)] = inv.redactions.get(str(r), 0) + 1
        per_type = inv.keys.setdefault(etype, {})
        if not isinstance(payload, dict):
            continue
        for key, value in payload.items():
            if value is None or value == "" or value == [] or value == {}:
                continue                    # a key present but empty is not collection
            k = str(key)
            per_type[k] = per_type.get(k, 0) + n
            if k in SHOULD_NEVER_PERSIST:
                inv.unexpected[k] = inv.unexpected.get(k, 0) + n
    return inv


def scan_events(paths: Iterable[Path | str], inv: Inventory | None = None) -> Inventory:
    """Fold one or more captured days. Unreadable days and unparseable records are
    skipped — an inventory that crashes on a bad line tells you nothing at all."""
    inv = inv if inv is not None else Inventory()
    for path in paths:
        try:
            rows, _ = read_captured(path)
        except OSError:
            continue
        observe(rows, inv)
    return inv


def scan_events_dir(events_dir: Path | str, *, limit_days: int | None = None) -> Inventory:
    """Inventory the most recent ``limit_days`` captured days (all of them by default)."""
    files = captured_days(events_dir)
    if limit_days:
        files = files[-limit_days:]
    return scan_events(files)


def rows(inv: Inventory) -> list[tuple[str, str, int, str]]:
    """``(event_type, key, count, meaning)`` — the shared shape both renderers use,
    sorted by type then by how often the key actually appears."""
    out: list[tuple[str, str, int, str]] = []
    for etype in sorted(inv.keys, key=lambda t: -inv.types.get(t, 0)):
        for key, n in sorted(inv.keys[etype].items(), key=lambda kv: (-kv[1], kv[0])):
            out.append((etype, key, n, KEY_MEANING.get(key, "")))
    return out


def render_text(inv: Inventory) -> str:
    if not inv.events:
        return "data inventory   : (no events)"
    out = [f"data inventory   : {inv.events} events over {len(inv.days)} day(s)"]
    for etype in sorted(inv.types, key=lambda t: -inv.types[t]):
        out.append(f"  {etype} x{inv.types[etype]}")
        for key, n in sorted(inv.keys.get(etype, {}).items(),
                             key=lambda kv: (-kv[1], kv[0])):
            gloss = KEY_MEANING.get(key, "")
            pct = round(100 * n / inv.types[etype])
            out.append(f"      {key:<16} {pct:>3}%" + (f"  — {gloss}" if gloss else ""))
    if inv.unexpected:
        out.append(f"  !! keys the gate should have stripped: {inv.unexpected}")
    return "\n".join(out)
