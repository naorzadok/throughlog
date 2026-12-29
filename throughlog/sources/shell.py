"""Terminal work — the half of the day that left no trace.

Before this, the only command the journal ever recorded was a ``LONG_RUN``: a
process burning ≥50% CPU for ≥30 minutes with nobody at the keyboard. Everything
a person actually *does* in a terminal — `pytest -k gate`, `git rebase -i main`,
`npm run build`, `alembic upgrade head` — ran and vanished. A day of debugging
read as a day of editing files, because the edits were all that survived.

The observation is process-shaped, not history-file-shaped, and that is a
deliberate choice rather than a convenience:

  * A shell history file (PSReadLine, ``.bash_history``) has the command but no
    **cwd** — and cwd is the whole boundary. Without it there is no way to tell a
    command run in a tracked project from one run in a personal folder, so
    capturing from history would mean capturing everything and sorting it out
    afterwards. That is the inverse of how every other adapter here works.
  * A process has a cwd, a start time, a parent, and an end. It answers "where",
    "when" and "how long" from the same observation, with no shell integration to
    install and nothing to configure per shell.

The cost is honest and stated: a command shorter than the poll interval is never
seen. `ls` and `cd` are invisible, which is fine — they are on the noise list
anyway. `pytest` and a build are not.

``CommandTracker`` is the pure, clock-injected core: feed it process ticks in
time order and it returns ``SHELL_COMMAND`` events as commands finish. No psutil,
no clock, no filesystem. The live driver (``watch_commands_live``) lazily imports
psutil and is the only part that touches the OS.

**This adapter enforces nothing.** It scopes its reads to the allowlist so it does
not sit there reading the cwd of every process on the machine, but the decision
that a command may be persisted is the gate's alone — ``SHELL_COMMAND`` is
path-gated on ``cwd`` exactly like ``FILE_CHANGE`` is on ``path``. A second,
weaker copy of that judgement living in an adapter is the thing that drifts.
"""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass, field
from datetime import datetime
from typing import Sequence

from throughlog.schema import NormalizedEvent, make_event, SHELL_COMMAND

# Poll interval. A command has to outlive one tick to be seen at all, so this is
# the resolution of the whole adapter, not just its cost. Two seconds keeps a
# `pytest` or a build while leaving a full process scan ~1% of one core.
DEFAULT_POLL_SEC = 2.0

# How long an identical command in the same directory folds into the previous one
# instead of emitting again. An edit→test loop is one activity, not forty events;
# the fold keeps the count (`repeats`) so the loop is still visible as a loop.
DEFAULT_COALESCE_SEC = 120.0

# A command line long enough to be a classpath or a bundler invocation is noise in
# a journal, and the tail is the least informative part of it.
MAX_COMMAND_CHARS = 500

# Parent processes whose children are "something a person ran". Matched on the
# stem (`.exe` stripped), exactly — the same discipline as the app denylist, so
# `bash-language-server` is not mistaken for `bash`.
DEFAULT_SHELLS: frozenset[str] = frozenset({
    "cmd", "powershell", "pwsh", "windowsterminal", "conhost", "openconsole",
    "bash", "zsh", "sh", "fish", "dash", "ksh", "csh", "tcsh", "nu", "xonsh",
    "git-bash", "mintty", "alacritty", "wezterm", "kitty", "gnome-terminal",
    "konsole", "xterm", "iterm2", "terminal", "tmux", "screen",
})

# Commands that are navigation and looking-around, not work. Deliberately short:
# every entry here is a thing whose *presence* in a journal tells you nothing, and
# a longer list starts eating real signal (`cat` a config while debugging is a
# clue; `ls` never is). Matched on the tool name only, never on arguments.
DEFAULT_TRIVIAL: frozenset[str] = frozenset({
    "ls", "dir", "cd", "chdir", "pwd", "clear", "cls", "exit", "logout",
    "echo", "history", "which", "where", "whoami", "true", "false",
})


def _stem(name: str) -> str:
    """Executable stem, lowercased: ``C:\\...\\PowerShell.exe`` -> ``powershell``."""
    base = os.path.basename(str(name or "").strip().strip('"').replace("\\", "/"))
    for ext in (".exe", ".com", ".bat", ".cmd", ".app"):
        if base.lower().endswith(ext):
            base = base[: -len(ext)]
            break
    return base.lower()


def is_shell_name(name: str) -> bool:
    """Whether `name` is a shell/terminal host whose children are user commands."""
    return _stem(name) in DEFAULT_SHELLS


def tool_of(cmdline: str, argv: Sequence[str] | None = None) -> str:
    """The tool a command line invokes, as a person would name it.

    ``python -m pytest`` is *pytest*, not python: the interpreter is a detail and
    the module is the activity. Only the ``-m`` case is special-cased — one
    well-defined rule beats a pile of per-tool heuristics that each fail differently.

    `argv` is authoritative when given, and the OS hands it to us already split, so
    the driver passes it rather than letting this re-split a joined string. On
    Windows that is not a nicety: ``C:\\Program Files\\nodejs\\npm.cmd`` splits on
    the space in *Program Files* and the tool comes out as ``program``.
    """
    parts = [str(a) for a in argv] if argv else str(cmdline or "").split()
    if not parts:
        return ""
    tool = _stem(parts[0])
    if tool in ("python", "python3", "py", "pythonw") and len(parts) >= 3 and parts[1] == "-m":
        return _stem(parts[2].split(".")[0])
    return tool


def _elapsed(start: str, end: str) -> float:
    try:
        return (datetime.fromisoformat(end) - datetime.fromisoformat(start)).total_seconds()
    except (TypeError, ValueError):
        return 0.0


@dataclass(frozen=True)
class ShellProc:
    """One observed process that a shell started.

    ``started`` is the process's own creation time, not the tick that noticed it —
    a command that began before the first poll still reports its real duration.
    ``(pid, started)`` is the identity: a recycled pid is a different command.
    """
    pid: int
    parent: str                # parent process name; "" when it is not a shell
    cmdline: str
    cwd: str
    started: str = ""
    argv: tuple[str, ...] = ()   # as the OS split it; naming the tool uses this


@dataclass
class ProcTick:
    """One scan: every shell-child process alive right now."""
    ts: str
    procs: list[ShellProc] = field(default_factory=list)


# First save of a command that is still running.
CHECKPOINT_SEC = 60.0


def command_event_id(pid: int, started: str, command: str) -> str:
    """The same process always gets the same id, so a command seen before and after a
    restart is one record once ``timeline.reconcile`` has run."""
    digest = hashlib.sha256(f"{pid}|{started}|{command}".encode("utf-8", "replace"))
    return f"cmd-{digest.hexdigest()[:24]}"


class CommandTracker:
    """Turns ticks of live processes into finished-command events.

    A command is emitted when it *ends*, so its duration is a measured fact rather
    than a guess. Anything still running when capture stops is flushed by
    :meth:`close` — an interrupted three-hour build is exactly the thing worth
    keeping, and dropping it would be the one failure mode that looks like the
    tool simply missed the day's biggest event.
    """

    def __init__(self, *, coalesce_sec: float = DEFAULT_COALESCE_SEC,
                 trivial: frozenset[str] | None = None,
                 shells: frozenset[str] | None = None) -> None:
        self.coalesce_sec = float(coalesce_sec)
        self.trivial = DEFAULT_TRIVIAL if trivial is None else frozenset(trivial)
        self.shells = DEFAULT_SHELLS if shells is None else frozenset(shells)
        self._open: dict[tuple[int, str], dict] = {}
        self._pending: dict[tuple[str, ...], dict] = {}   # (cwd, command[, id]) -> record
        self._since = ""                # first tick: anything older outlived a restart

    # -- observation -------------------------------------------------------- #
    def _interesting(self, p: ShellProc) -> bool:
        if not p.cwd or not p.cmdline:
            return False
        if _stem(p.parent) not in self.shells:
            return False
        tool = tool_of(p.cmdline, p.argv)
        if not tool or tool in self.trivial:
            return False
        # A shell launched from a shell is a nested prompt, not a command. Its own
        # children are what we are here for, and they arrive on their own.
        return tool not in self.shells

    def feed(self, tick: ProcTick) -> list[NormalizedEvent]:
        self._since = self._since or tick.ts
        saved: list[NormalizedEvent] = []
        alive: dict[tuple[int, str], ShellProc] = {
            (p.pid, p.started): p for p in tick.procs if self._interesting(p)}

        for key, proc in alive.items():
            rec = self._open.get(key)
            if rec is None:
                self._open[key] = {"proc": proc,
                                   "start": proc.started or tick.ts,
                                   "last": tick.ts}
            else:
                rec["last"] = tick.ts
                ran = _elapsed(rec["start"], tick.ts)
                if ran >= rec.get("next_save", CHECKPOINT_SEC):
                    # Saved while it runs, at doubling intervals, so a killed capture
                    # loses at most half of a long command and never the command.
                    rec["next_save"] = ran * 2
                    rec["saved"] = True
                    saved.append(self._build(self._record(rec, tick.ts)))

        for key in [k for k in self._open if k not in alive]:
            self._finish(self._open.pop(key), tick.ts)

        return saved + self._flush(tick.ts)

    def close(self) -> list[NormalizedEvent]:
        """Finish every in-flight command and release everything still pending."""
        out = self._flush("", force=True)
        # Still running: the next capture may see these same processes finish, so each
        # goes out under its own id and is never folded into another command's record.
        out += [self._build(self._record(rec, rec["last"])) for rec in self._open.values()]
        self._open.clear()
        return out

    # -- coalescing --------------------------------------------------------- #
    @staticmethod
    def _record(rec: dict, ts: str) -> dict:
        proc: ShellProc = rec["proc"]
        return {"proc": proc, "command": proc.cmdline.strip()[:MAX_COMMAND_CHARS],
                "start": rec["start"], "ended": rec["last"],
                "duration": _elapsed(rec["start"], rec["last"]),
                "repeats": 1, "settled": ts or rec["last"]}

    def _finish(self, rec: dict, ts: str) -> None:
        proc: ShellProc = rec["proc"]
        new = self._record(rec, ts)
        key: tuple[str, ...] = (proc.cwd, new["command"])
        if rec.get("saved") or _elapsed(rec["start"], self._since) > 0:
            # Already on disk under its own id (or may be, from before a restart).
            # Folding it into a neighbour would count it twice.
            key += (command_event_id(proc.pid, rec["start"], new["command"]),)
        pend = self._pending.get(key)
        if pend is None:
            self._pending[key] = new
        else:
            pend["repeats"] += 1
            pend["ended"] = max(pend["ended"], rec["last"])
            pend["duration"] += _elapsed(rec["start"], rec["last"])
            pend["settled"] = ts or rec["last"]

    def _flush(self, now: str, *, force: bool = False) -> list[NormalizedEvent]:
        out: list[NormalizedEvent] = []
        for key in list(self._pending):
            rec = self._pending[key]
            if force or _elapsed(rec["settled"], now) >= self.coalesce_sec:
                out.append(self._build(self._pending.pop(key)))
        return out

    def _build(self, rec: dict) -> NormalizedEvent:
        proc: ShellProc = rec["proc"]
        payload = {
            "command": rec["command"],       # gate scrubs secrets + normalizes ~
            "tool": tool_of(rec["command"], proc.argv),
            "cwd": proc.cwd,                 # gate path-gates on this
            "shell": _stem(proc.parent),
            "duration_sec": round(max(0.0, rec["duration"]), 1),
            "started": rec["start"],
            "ended": rec["ended"],
        }
        if rec["repeats"] > 1:
            payload["repeats"] = rec["repeats"]
        ev = make_event(SHELL_COMMAND, kind="os", adapter="shell",
                        payload=payload, ts_wall=rec["start"])
        ev.event_id = command_event_id(proc.pid, rec["start"], rec["command"])
        return ev


# --------------------------------------------------------------------------- #
# Live driver — lazy psutil, scoped to the allowlist.
# --------------------------------------------------------------------------- #
def _under(path: str, roots: list[str]) -> bool:
    try:
        real = os.path.abspath(path)
    except (OSError, ValueError):
        return False
    for r in roots:
        try:
            if os.path.commonpath([real, r]) == r:
                return True
        except ValueError:                    # different drives on Windows
            continue
    return False


def watch_commands_live(emitter, roots, *, stop=None, poll_sec: float = DEFAULT_POLL_SEC,
                        **cfg) -> None:
    """Scan for shell children under `roots`, emit each command as it finishes.

    ``cwd`` is read **once per process**, at first sight, for two reasons: it is a
    separate syscall per process and would dominate the poll cost otherwise, and a
    process that later chdirs out of a tracked folder was still started in it —
    where the work began is the honest attribution.
    """
    import threading

    from throughlog.schema import now_iso

    stop = stop or threading.Event()
    norm = [os.path.abspath(r) for r in (roots or [])]
    if not norm:
        return
    import psutil

    tracker = CommandTracker(**cfg)
    known: dict[int, tuple[float, ShellProc | None]] = {}   # pid -> (create_time, proc|None)
    try:
        while not stop.is_set():
            table = {}
            for p in psutil.process_iter(["pid", "ppid", "name", "cmdline", "create_time"]):
                try:
                    table[p.info["pid"]] = p
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    continue

            live: list[ShellProc] = []
            for pid, p in table.items():
                info = p.info
                created = info.get("create_time") or 0.0
                cached = known.get(pid)
                if cached is not None and cached[0] == created:
                    if cached[1] is not None:
                        live.append(cached[1])
                    continue

                parent = table.get(info.get("ppid"))
                pname = (parent.info.get("name") or "") if parent is not None else ""
                proc: ShellProc | None = None
                if pname and is_shell_name(pname):
                    try:
                        cwd = p.cwd() or ""
                    except (psutil.NoSuchProcess, psutil.AccessDenied, OSError):
                        cwd = ""
                    if cwd and _under(cwd, norm):
                        argv = tuple(info.get("cmdline") or ())
                        proc = ShellProc(
                            pid=pid, parent=pname,
                            cmdline=" ".join(argv),
                            cwd=cwd, argv=argv,
                            started=datetime.fromtimestamp(created).astimezone().isoformat(
                                timespec="seconds") if created else now_iso())
                known[pid] = (created, proc)
                if proc is not None:
                    live.append(proc)

            for dead in [pid for pid in known if pid not in table]:
                known.pop(dead, None)

            for ev in tracker.feed(ProcTick(ts=now_iso(), procs=live)):
                emitter.emit(ev)
            stop.wait(poll_sec)
    except KeyboardInterrupt:
        pass
    finally:
        for ev in tracker.close():
            try:
                emitter.emit(ev)
            except Exception:
                pass
