"""Live capture supervisor — runs every source adapter at once, into one bus.

    python -m throughlog.cli capture                      # start live capture (Ctrl+C to stop)
    python -m throughlog.cli capture --no-agents          # skip the agent drop-folder

Each source adapter already owns a blocking live driver (``os_focus.capture_live``,
``proc_monitor.monitor_live``, ``fs_git.watch_live``,
``agent_ingest.watch_drop_folder_live``).
This module runs them concurrently — each in its own thread — all feeding a single
**thread-safe emitter** wrapped around the bus, so the privacy gate still runs on
every event before anything is persisted. Capture stays in the deterministic layer:
no LLM is ever touched here.

Lifecycle: ``start`` spawns one daemon thread per source → the main thread runs a
heartbeat loop writing ``data/daemon_status.json`` → on Ctrl+C / SIGTERM a shared
``stop`` Event is set, the workers are joined (each flushes its in-flight session),
a final status is written and the bus is closed. One source raising never takes the
supervisor down — the error is recorded and the other sources keep running.

Each source also holds its OWN stop Event, so ``cycle_source`` can restart just one
of them. That exists because the privacy allowlist is not fixed for the life of the
process: adopting a project (dashboard, ``tl init``, ``tl adopt``) rewrites
``projects.json``, and ``RegistryWatcher`` notices on the next heartbeat, rebinds
``bus.allowlist``/``bus.diff_policy`` and cycles the filesystem watcher onto the new
roots. Without it a freshly adopted folder stays unwatched until the next restart.

Two optional hotkeys (best-effort, via the ``keyboard`` lib if present):
``ctrl+shift+m`` pops a whisper note, ``ctrl+shift+p`` toggles a privacy pause that
drops events at the emitter until resumed.
"""

from __future__ import annotations

import os
import signal
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from throughlog.schema import NormalizedEvent, now_iso
from throughlog.bus import EventBus
from throughlog.lock import CaptureLock
from throughlog.store import DB_NAME, Database
from throughlog import config as cfgmod
from throughlog import titles
from throughlog.sources import (os_focus, proc_monitor, fs_git, intent_bridge,
                                agent_ingest, shell)


# --------------------------------------------------------------------------- #
# Thread-safe emitter
# --------------------------------------------------------------------------- #
class ThreadSafeEmitter:
    """Serializes bus access across source threads and carries a pause switch.

    The bus owns file handles and counters that are not safe under concurrent
    writers, so every ``emit`` is taken under a lock. While ``paused`` is set,
    events are *dropped* (a privacy pause), never buffered — nothing observed
    during a pause is persisted."""

    def __init__(self, bus: Any, *, paused: threading.Event | None = None) -> None:
        self._bus = bus
        self._lock = threading.Lock()
        self.paused = paused or threading.Event()
        self.suppressed = 0

    def emit(self, event: NormalizedEvent) -> bool:
        # The lock guards BOTH the bus write and the suppressed counter: `+= 1` is
        # not atomic, so concurrent privacy-pause drops would otherwise lose-update
        # the count under real multi-source load (risk register #7).
        with self._lock:
            if self.paused.is_set():
                self.suppressed += 1
                return False
            return self._bus.emit(event)


# --------------------------------------------------------------------------- #
# Source registry
# --------------------------------------------------------------------------- #
@dataclass
class SourceSpec:
    """A named source runner. ``run(emitter, stop)`` blocks until ``stop`` is set."""
    name: str
    run: Callable[[Any, threading.Event], None]


def fs_git_spec(roots: list[str], *,
                idle_fn: Callable[[], float] | None = None,
                exclude_dirs: list[str | Path] | None = None) -> SourceSpec | None:
    """The filesystem-watch spec for `roots`, or None when there is nothing to watch.

    Factored out of ``build_sources`` because the allowlist is not fixed for the
    life of the process: ``Supervisor.cycle_source`` rebuilds this one spec when
    ``projects.json`` changes, so a project adopted from the dashboard starts
    being watched without restarting the daemon."""
    if not roots:
        return None
    idle = idle_fn or os_focus.idle_seconds

    def _human_active() -> bool:
        return idle() < 5.0                 # input within the last 5s -> human at keyboard

    exclude = list(exclude_dirs or [])
    return SourceSpec("fs_git", lambda e, stop: fs_git.watch_live(
        e, roots, stop=stop, human_active_fn=_human_active, exclude=exclude))


def git_spec(roots: list[str], *, diff_policy: Any = None,
             state_path: str | Path | None = None,
             poll_sec: float = 30.0) -> SourceSpec | None:
    """The local-commit watcher for `roots`, or None when there is nothing to poll.

    Factored out for the same reason as ``fs_git_spec``: it is bound to the
    allowlist, so ``_reload_registry`` has to be able to cycle it when a project is
    adopted mid-run. Repo discovery happens inside the driver (it touches the
    filesystem), so an empty return here only means "no roots at all"."""
    if not roots:
        return None
    return SourceSpec("git", lambda e, stop: fs_git.watch_commits_live(
        e, roots, stop=stop, policy=diff_policy, state_path=state_path,
        poll_sec=poll_sec))


def shell_spec(roots: list[str], *, poll_sec: float = 2.0,
               coalesce_sec: float = 120.0) -> SourceSpec | None:
    """The terminal watcher for `roots`, or None when there is nothing to scope to.

    Bound to the allowlist like the other two, and for a stricter reason: without
    roots it would have to read the working directory of every process on the
    machine to find out whether it cared. An empty allowlist means it does nothing
    at all, rather than observing everything and discarding it at the gate."""
    if not roots:
        return None
    return SourceSpec("shell", lambda e, stop: shell.watch_commands_live(
        e, roots, stop=stop, poll_sec=poll_sec, coalesce_sec=coalesce_sec))


def build_sources(cfg: dict[str, Any], roots: list[str], *,
                  enable_agents: bool = True,
                  enable_git: bool = True, enable_shell: bool = True,
                  agent_drop_dir: str | Path | None = None,
                  agent_archive_dir: str | Path | None = None,
                  exclude_dirs: list[str | Path] | None = None,
                  idle_fn: Callable[[], float] | None = None,
                  state_dir: str | Path | None = None,
                  diff_policy: Any = None) -> list[SourceSpec]:
    """Assemble the live source set from config flags. Pure wiring — returns
    specs whose ``run`` closes over the per-source args but receives the shared
    emitter + stop event at spawn time, so this is testable without any OS deps."""
    cap = (cfg or {}).get("capture", {})
    idle_fn = idle_fn or os_focus.idle_seconds
    idle_threshold = float(cap.get("idle_threshold_sec", 600.0))
    heartbeat = float(cap.get("heartbeat_sec", 2.0))

    specs: list[SourceSpec] = [
        SourceSpec("os_focus", lambda e, stop: os_focus.capture_live(
            e, stop=stop, heartbeat_sec=heartbeat, idle_threshold_sec=idle_threshold)),
        SourceSpec("proc_monitor", lambda e, stop: proc_monitor.monitor_live(
            e, idle_fn, stop=stop, idle_threshold_sec=idle_threshold)),
    ]

    fsg = fs_git_spec(roots, idle_fn=idle_fn, exclude_dirs=exclude_dirs)
    if fsg is not None:
        specs.append(fsg)

    if enable_git and cap.get("enable_git", True):
        gs = git_spec(roots, diff_policy=diff_policy,
                      state_path=(Path(state_dir) / "git_watermarks.json"
                                  if state_dir else None),
                      poll_sec=float(cap.get("git_poll_sec", 30.0)))
        if gs is not None:
            specs.append(gs)

    if enable_shell and cap.get("enable_shell", True):
        ss = shell_spec(roots, poll_sec=float(cap.get("shell_poll_sec", 2.0)),
                        coalesce_sec=float(cap.get("shell_coalesce_sec", 120.0)))
        if ss is not None:
            specs.append(ss)

    if enable_agents and agent_drop_dir is not None:
        specs.append(SourceSpec("agent_ingest", lambda e, stop: agent_ingest.watch_drop_folder_live(
            e, agent_drop_dir, stop=stop, archive=agent_archive_dir)))

    return specs


# --------------------------------------------------------------------------- #
# Supervisor
# --------------------------------------------------------------------------- #
class Supervisor:
    def __init__(self, bus: Any, sources: list[SourceSpec], *,
                 status_path: str | Path | None = None, heartbeat_sec: float = 30.0,
                 paused: threading.Event | None = None,
                 on_tick: Callable[[], None] | None = None) -> None:
        self.bus = bus
        self.paused = paused or threading.Event()
        self.emitter = ThreadSafeEmitter(bus, paused=self.paused)
        self.sources = list(sources)
        self.status_path = Path(status_path) if status_path else None
        # Taken in start(), so every way of starting capture goes through it.
        self.lock = CaptureLock(self.status_path.parent) if self.status_path else None
        self.heartbeat_sec = float(heartbeat_sec)
        # `on_tick` runs once per heartbeat on the supervisor's own thread. It is how
        # config/registry reload is injected without Supervisor knowing about config.
        self.on_tick = on_tick
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        # Each source ALSO gets its own stop Event, so one can be cycled (stopped and
        # respawned with a new spec) without disturbing the others. The shared
        # `_stop` still ends everything; per-source events are set alongside it.
        self._source_stops: dict[str, threading.Event] = {}
        self._lifecycle = threading.Lock()
        self.started_at = ""
        self.errors: dict[str, str] = {}

    # -- lifecycle ---------------------------------------------------------- #
    def start(self, *, wait_sec: float = 0.0) -> None:
        """Start every source. Raises `lock.AlreadyRecording`, having started nothing,
        when another process records into the same data folder."""
        if self.lock is not None:
            self.lock.acquire(wait_sec=wait_sec)
        self.started_at = now_iso()
        with self._lifecycle:
            for spec in self.sources:
                self._spawn(spec)

    def _spawn(self, spec: SourceSpec) -> None:
        """Start one source in its own thread with its own stop Event. Caller holds
        the lifecycle lock."""
        stop = threading.Event()
        if self._stop.is_set():
            stop.set()                  # shutting down: don't start new work
        self._source_stops[spec.name] = stop
        self.errors.pop(spec.name, None)
        t = threading.Thread(target=self._run_source, args=(spec, stop),
                             name=f"tl-{spec.name}", daemon=True)
        t.start()
        self._threads.append(t)

    def _run_source(self, spec: SourceSpec, stop: threading.Event) -> None:
        try:
            spec.run(self.emitter, stop)
        except Exception as exc:        # one bad source never kills the supervisor
            self.errors[spec.name] = f"{type(exc).__name__}: {exc}"

    def cycle_source(self, name: str, spec: SourceSpec | None,
                     *, timeout: float = 10.0) -> None:
        """Stop the source named `name` (if running) and start `spec` in its place.

        `spec=None` just retires it — used when the allowlist empties out and there
        is nothing left to watch. Blocking: the old thread is joined before the new
        one starts, so two watchers never race on the same roots."""
        with self._lifecycle:
            old = self._source_stops.pop(name, None)
            if old is not None:
                old.set()
            self.sources = [s for s in self.sources if s.name != name]

        if old is not None:             # join outside the lock — the driver may be slow
            for t in list(self._threads):
                if t.name == f"tl-{name}" and t.is_alive():
                    t.join(timeout)
        self._threads = [t for t in self._threads if t.is_alive()]

        if spec is None:
            return
        with self._lifecycle:
            self.sources.append(spec)
            self._spawn(spec)

    def stop(self) -> None:
        self._stop.set()
        for ev in list(self._source_stops.values()):
            ev.set()

    def join(self, timeout: float | None = 10.0) -> None:
        for t in self._threads:
            t.join(timeout)
        # A source that will not stop may still write, so it keeps the lock until the
        # process ends.
        if self.lock is not None and not any(t.is_alive() for t in self._threads):
            self.lock.release()

    @property
    def stopped(self) -> bool:
        return self._stop.is_set()

    def toggle_pause(self) -> None:
        if self.paused.is_set():
            self.paused.clear()
        else:
            self.paused.set()

    # -- status ------------------------------------------------------------- #
    def status(self, *, alive: bool = True) -> dict[str, Any]:
        stats, errors = self.bus.stats(), dict(self.errors)
        database = stats.get("database") or {}
        if database.get("error") or database.get("lost"):
            errors["database"] = (database["error"] or "working again") + (
                f" ({database['lost']} events are only in the day files)"
                if database["lost"] else "")
        return {
            "alive": alive,
            "pid": os.getpid(),
            "started": self.started_at,
            "heartbeat": now_iso(),
            "paused": self.paused.is_set(),
            "sources": [s.name for s in self.sources],
            "threads_alive": sum(1 for t in self._threads if t.is_alive()),
            "errors": errors,
            "stats": stats,
        }

    def _record_health(self, *, alive: bool) -> None:
        """Keep each source's state in the database too, so a gap in a day can be told
        apart from a source that was not running. Only the kind of failure is kept: the
        message can hold a path that never went through the gate."""
        store = getattr(self.bus, "store", None)
        if store is None:
            return
        running = ("stopped" if not alive else "paused" if self.paused.is_set() else "ok")
        states = {s.name: (running, "") for s in self.sources}
        for name, error in list(self.errors.items()):
            kind = error.partition(":")[0]
            states[name] = ("failed", kind if kind.isidentifier() else "")
        store.save_source_health(states)

    def write_status(self, *, alive: bool = True) -> None:
        self._record_health(alive=alive)
        if self.status_path is None:
            return
        import json
        self.status_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.status_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(self.status(alive=alive), ensure_ascii=False, indent=2),
                       encoding="utf-8")
        tmp.replace(self.status_path)   # atomic swap so readers never see a half file

    def note(self, name: str, problem: str) -> None:
        """A problem that did not stop a source, or "" once it is gone."""
        if problem:
            self.errors[name] = problem
        else:
            self.errors.pop(name, None)

    def beat(self) -> None:
        """One heartbeat. Every way of running capture calls it, so none of them misses a
        changed setting."""
        self.write_status()
        self._sync_bus()
        if self.on_tick is not None:
            try:
                self.on_tick()
            except Exception as exc:       # a reload failure must never stop capture
                self.note("on_tick", f"{type(exc).__name__}: {exc}")

    def run_forever(self) -> None:
        """Blocking. Installs signal handlers (main thread only), runs the
        heartbeat loop, and shuts down cleanly on stop."""
        self._install_signal_handlers()
        self.start()
        try:
            while not self._stop.is_set():
                self.beat()
                self._stop.wait(self.heartbeat_sec)
        except KeyboardInterrupt:
            pass
        finally:
            self.stop()
            self.join()
            self.write_status(alive=False)

    def _sync_bus(self) -> None:
        """Force recent events to disk even if nothing new arrives to trigger it."""
        sync = getattr(self.bus, "sync", None)
        if sync is None:
            return
        try:
            sync()
        except Exception as exc:       # a sync failure must never stop capture
            self.errors["sync"] = f"{type(exc).__name__}: {exc}"

    def _install_signal_handlers(self) -> None:
        def _handler(signum: int, frame: Any) -> None:
            self._stop.set()
        for name in ("SIGINT", "SIGTERM", "SIGBREAK"):
            sig = getattr(signal, name, None)
            if sig is None:
                continue
            try:
                signal.signal(sig, _handler)
            except (ValueError, OSError):
                pass            # not in main thread / unsupported -> rely on KeyboardInterrupt


# --------------------------------------------------------------------------- #
# Hotkeys (optional, lazy)
# --------------------------------------------------------------------------- #
def _register_hotkeys(sup: Supervisor) -> bool:
    """Best-effort whisper + privacy-pause hotkeys. Returns True if registered."""
    try:
        import keyboard
    except Exception:
        return False

    def _whisper() -> None:
        try:
            intent_bridge.whisper_prompt(sup.emitter)
        except Exception:
            pass

    try:
        keyboard.add_hotkey("ctrl+shift+m", _whisper)
        keyboard.add_hotkey("ctrl+shift+p", sup.toggle_pause)
        return True
    except Exception:
        return False


# --------------------------------------------------------------------------- #
# Registry reload — the allowlist is not fixed for the life of the process
# --------------------------------------------------------------------------- #
StatFn = Callable[[Path], "tuple[int, int] | None"]


def _default_stat(p: Path) -> tuple[int, int] | None:
    try:
        st = p.stat()
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_size)


class RegistryWatcher:
    """Detects edits to `config.json` / `projects.json` by (mtime_ns, size).

    Pure and injectable (`stat_fn`) so the reload logic is testable without touching
    a real clock or filesystem. A file that does not exist has signature ``None``, so
    creating or deleting one counts as a change — adopting a project on a machine
    that had no ``projects.json`` yet is exactly that case."""

    def __init__(self, paths: list[Path] | list[str], *, stat_fn: StatFn | None = None) -> None:
        self._paths = [Path(p) for p in paths]
        self._stat = stat_fn or _default_stat
        self._sig = self._signature()

    def _signature(self) -> tuple[tuple[int, int] | None, ...]:
        return tuple(self._stat(p) for p in self._paths)

    def changed(self) -> bool:
        """True exactly once per distinct change; updates the stored signature."""
        sig = self._signature()
        if sig == self._sig:
            return False
        self._sig = sig
        return True


def _reload_registry(sup: Supervisor, bus: EventBus, *, exclude_dirs: list[Path],
                     state_dir: Path | None = None, enable_git: bool = True,
                     enable_shell: bool = True,
                     log: Callable[[str], None] | None = None) -> list[Path]:
    """Re-read config + projects, swap the live allowlist/diff-policy, and cycle the
    filesystem watcher onto the new roots. Returns the new roots.

    `EventBus.allowlist`, `.diff_policy` and `.app_policy` are read fresh on every ``emit``, so a
    single attribute rebind is enough to move the boundary — and rebinding beats
    mutating because ``Allowlist`` normalizes its roots in ``__init__``, keeping the
    invariant "the allowlist is exactly what projects.json says" literally true."""
    cfg = cfgmod.load_config() if cfgmod.CONFIG_PATH.exists() else {}
    projects = cfgmod.load_projects() if cfgmod.PROJECTS_PATH.exists() else []

    roots = cfgmod.allowlist_roots(cfg, projects)
    policy = cfgmod.diff_policy_from(cfg, projects)
    bus.allowlist = cfgmod.build_allowlist(cfg, projects)
    bus.diff_policy = policy
    bus.app_policy = cfgmod.app_policy_from(cfg)

    sup.cycle_source("fs_git", fs_git_spec(
        [str(r) for r in roots], exclude_dirs=list(exclude_dirs)))
    # The commit watcher is bound to the allowlist too — a newly adopted repo has to
    # start being polled without a restart, exactly like its working tree. Keyed on
    # whether it is *enabled*, not on whether it is currently running: the first
    # adopted project is precisely the case where it is enabled and idle (no roots
    # at startup meant no spec), and that is the run where it matters most.
    if enable_git:
        sup.cycle_source("git", git_spec(
            [str(r) for r in roots], diff_policy=policy,
            state_path=(state_dir / "git_watermarks.json") if state_dir else None))
    # Same reasoning for the terminal watcher, and the same idle-until-adopted case:
    # with no roots there was no spec at startup, and the commands run in the folder
    # the user just adopted are happening right now.
    if enable_shell:
        sup.cycle_source("shell", shell_spec([str(r) for r in roots]))
    if log is not None:
        log(f"[tl] registry reloaded — allowlist roots: {len(roots)}")
    return roots


# --------------------------------------------------------------------------- #
# Runtime construction (shared by the CLI entry and the tray UI)
# --------------------------------------------------------------------------- #
@dataclass
class Runtime:
    """Everything the supervisor needs, already wired from config — so both the
    headless ``capture`` entry and the tray UI build it the same way."""
    sup: Supervisor
    bus: Any
    roots: list[Path]
    journal_dir: Path
    data_dir: Path


def build_runtime(*, enable_agents: bool = True,
                  enable_git: bool = True, enable_shell: bool = True,
                  heartbeat_sec: float = 30.0,
                  cfg: dict[str, Any] | None = None,
                  projects: list[dict[str, Any]] | None = None,
                  follow_files: bool | None = None) -> Runtime:
    """Resolve config -> allowlist -> bus -> sources -> Supervisor (not started).

    ``follow_files``: go by ``config.json`` and ``projects.json`` as they change. By
    default only when neither was passed in, so a test or simulator stays hermetic."""
    if follow_files is None:
        follow_files = cfg is None and projects is None
    cfg = cfg if cfg is not None else (
        cfgmod.load_config() if cfgmod.CONFIG_PATH.exists() else {})
    # A damaged project list must not cost the day: nothing in a folder is watched until it
    # is repaired, and the clean-up of titles reports it to the dashboard and the tray.
    projects = projects if projects is not None else (cfgmod.registered_projects() or [])

    roots = cfgmod.allowlist_roots(cfg, projects)
    allow = cfgmod.build_allowlist(cfg, projects)
    ddir = cfgmod.data_dir(cfg)
    journal_dir = cfgmod.BASE_DIR / cfg.get("paths", {}).get("journal_dir", "journal")
    diff_policy = cfgmod.diff_policy_from(cfg, projects)
    bus = EventBus(ddir / "events", allow, diff_policy=diff_policy,
                   app_policy=cfgmod.app_policy_from(cfg),
                   store=Database(ddir / DB_NAME))

    agent_drop = cfgmod.agent_drop_dir(cfg)
    agent_archive = agent_drop / "_processed"

    sources = build_sources(
        cfg, [str(r) for r in roots],
        enable_agents=enable_agents,
        enable_git=enable_git, enable_shell=enable_shell, agent_drop_dir=agent_drop,
        agent_archive_dir=agent_archive, exclude_dirs=[ddir, journal_dir],
        state_dir=ddir, diff_policy=diff_policy)

    sup = Supervisor(bus, sources, status_path=ddir / "daemon_status.json",
                     heartbeat_sec=heartbeat_sec)

    # Adopting a project from the dashboard rewrites projects.json; without this the
    # new folder stays unwatched until the daemon is restarted, which reads as "the
    # tool is broken". The clean-up of old window titles goes by the same two files.
    if follow_files:
        bus.title_rule = titles.Guard()
        sup.sources.append(SourceSpec("titles", lambda _e, stop: titles.keep_clean(
            ddir, journal_dir, stop, flush=bus.store.flush,
            report=lambda problem: sup.note("titles", problem))))
        watcher = RegistryWatcher([cfgmod.CONFIG_PATH, cfgmod.PROJECTS_PATH])

        def _on_tick() -> None:
            if watcher.changed():
                _reload_registry(sup, bus, exclude_dirs=[ddir, journal_dir],
                                 state_dir=ddir, enable_git=enable_git,
                                 enable_shell=enable_shell, log=print)
                sup.note("on_tick", "")

        sup.on_tick = _on_tick

    return Runtime(sup, bus, roots, journal_dir, ddir)


# --------------------------------------------------------------------------- #
# Top-level entry
# --------------------------------------------------------------------------- #
def run_capture(*, enable_agents: bool = True,
                enable_git: bool = True, enable_shell: bool = True,
                heartbeat_sec: float = 30.0,
                hotkeys: bool = True, cfg: dict[str, Any] | None = None,
                projects: list[dict[str, Any]] | None = None) -> Supervisor:
    """Build the bus + sources from config and run the supervisor until stopped."""
    rt = build_runtime(enable_agents=enable_agents,
                       enable_git=enable_git, enable_shell=enable_shell,
                       heartbeat_sec=heartbeat_sec,
                       cfg=cfg, projects=projects)
    sup, bus, roots = rt.sup, rt.bus, rt.roots

    print(f"[tl] capture starting — sources: {[s.name for s in sup.sources]}")
    print(f"[tl] allowlist roots: {len(roots)} | data: {rt.data_dir}")
    if not roots:
        print("[tl] WARNING: no allowlist roots — fs watching is off. "
              "Add project signal paths or privacy.allowlist_extra.")
    if hotkeys and _register_hotkeys(sup):
        print("[tl] hotkeys: ctrl+shift+m whisper · ctrl+shift+p pause")
    print("[tl] Ctrl+C to stop.")

    try:
        sup.run_forever()
    finally:
        bus.close()
        print(f"[tl] capture stopped. {bus.stats()}")
    return sup
