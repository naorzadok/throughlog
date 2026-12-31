"""System-tray UI for live capture — a visible, controllable front-end.

Runs the same capture supervisor as ``throughlog.cli capture``, but in-process behind a
tray icon so the day-long recording is visible and controllable without a console:

  * the icon is **green** while recording, **amber** while paused;
  * the menu shows a live one-line status (event count, sources alive);
  * *Pause / Resume* flips the privacy pause (events are dropped while paused) —
    also bound to the global ``Ctrl+Shift+P`` hotkey;
  * *Turn on privacy mode* keeps no window titles outside tracked projects, and deletes
    those already kept, except in journals already written; the line has a tick
    while it is on;
  * *Whisper note…* pops the intent dialog — also bound to ``Ctrl+Shift+M``;
  * *Synthesize now* runs the analysis pipeline over what's captured so far;
  * *Open dashboard* raises the web dashboard in the browser — the tray serves it
    in-process, bound to this supervisor, so Pause/Resume/Synthesize work from the
    page too (the badge and control bar stay truthful);
  * *Open journal folder* / *Quit* do the obvious thing — Quit shuts the
    supervisor (and the dashboard) down cleanly (each source flushes) and writes a
    final status.

The two global hotkeys are registered here (best-effort, via the ``keyboard`` lib
if present) so they work the same whether capture runs headless or behind the tray;
when they register, their accelerators are shown right-aligned on the menu lines.

``pystray`` + ``Pillow`` are imported lazily (the ``capture`` extra), so importing
this module — and the pure :func:`status_line` / :func:`menu_label` helpers — needs
no GUI deps. No LLM is touched here; *Synthesize now* shells out to ``synthesize``.
"""

from __future__ import annotations

import os
import threading
from typing import Any

from throughlog import config as cfgmod
from throughlog import store, titles, upgrade
from throughlog.capture import build_runtime
from throughlog.lock import AlreadyRecording
from throughlog.proc import NO_WINDOW
from throughlog.sources import intent_bridge

_GREEN = (46, 160, 67, 255)     # recording
_AMBER = (219, 154, 4, 255)     # paused


def status_line(status: dict[str, Any], privacy_mode: bool = False) -> str:
    """One-line human summary from a supervisor ``status()`` dict (pure)."""
    state = "paused" if status.get("paused") else "recording"
    if privacy_mode:
        state += " · privacy mode"
    stats = status.get("stats") or {}
    written = stats.get("written", 0)
    alive = status.get("threads_alive", 0)
    n_src = len(status.get("sources") or [])
    return f"ThroughLog — {state} · {written} events · {alive}/{n_src} sources"


def problem_line(status: dict[str, Any], titles_problem: str = "") -> str:
    """What is wrong with the database or the old titles, or "" (a hidden line). Pure."""
    return (store.problem_line(status) or titles_problem)[:120]


def privacy_label(on: bool) -> str:
    """One click, so the line itself has to say beforehand that switching on deletes."""
    return ("Privacy mode is on (click to turn off)" if on else
            "Turn on privacy mode (deletes saved titles outside projects, not from journals)")


def switch_privacy(on: bool, data_dir: Any, journal_dir: Any) -> str:
    """Switch it, and say why it could not be switched, or ""."""
    try:
        titles.switch(on, data_dir, journal_dir)
    except (OSError, ValueError) as exc:
        return f"Privacy mode could not be changed: {exc}"
    return ""


def upgrade_line() -> str:
    """New defaults that are not active, or "". A click opens the choice in Settings."""
    line = upgrade.current().line
    return f"{line} Review…" if line else ""


def menu_label(base: str, shortcut: str | None) -> str:
    """Tray menu label with an optional shortcut hint shown inline (pure).

    pystray's Win32 backend builds menu text with ``MIIM_STRING`` and does NOT
    honor the ``\\t`` accelerator-column convention, so the hint is appended as
    plain parenthetical text that always renders. Only attached when the global
    hotkey actually registered, so the menu never advertises a dead shortcut."""
    return f"{base}  ({shortcut})" if shortcut else base


def _icon_image(color: tuple[int, int, int, int]):
    from PIL import Image, ImageDraw
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.ellipse((8, 8, 56, 56), fill=color)
    d.ellipse((26, 26, 38, 38), fill=(255, 255, 255, 235))   # a small "lens" dot
    return img


def _run_synthesis_async(data_dir: Any) -> None:
    """Synthesize the recent window in a subprocess (never blocks the UI).

    Routed through :mod:`throughlog.synthrun` rather than spawned here, so a tray
    press is bounded, single-flight and *logged* like every other trigger. This
    used to be a bare ``tl synthesize`` under ``pythonw``: unbounded (it globbed
    the whole corpus), and silent in both directions — no output could reach a
    console that does not exist, and the spawn itself was wrapped in a bare
    ``except: pass``. Pressing the button and not pressing it looked the same."""
    from throughlog import synthrun

    started, msg = synthrun.spawn(cfgmod.BASE_DIR, data_dir)
    synthrun.append_log(data_dir, f"tray: {msg}")
    if not started:
        print(f"[tl] {msg}")


def journal_line(data_dir: Any) -> str:
    """The last synthesis result, for the menu. Capture running is not the same fact as
    the journal being written, and only the first used to be shown here."""
    from throughlog import synthrun

    line = synthrun.status_line(synthrun.read_status(data_dir))
    if len(line) > 120:
        line = line[:119] + "…"
    return f"Journal: {line or 'never written yet'}"


# How long a new tray waits for the one it replaces to finish closing.
RESTART_WAIT_SEC = 5.0


def _relaunch() -> None:
    """Start a fresh detached tray with the same arguments. Called only once the old
    one has released its port and watches; a failure is logged, never raised."""
    import subprocess
    import sys

    flags = NO_WINDOW | (0x00000008 | 0x00000200 if os.name == "nt" else 0)  # DETACHED|NEW_GROUP
    try:
        subprocess.Popen([sys.executable, "-m", "throughlog.cli", *sys.argv[1:]],
                         cwd=str(cfgmod.BASE_DIR), stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         creationflags=flags)
        print("[tl] tray restarting.")
    except Exception as exc:                       # noqa: BLE001
        print(f"[tl] tray restart failed: {exc}")


def run_tray(*, enable_agents: bool = True,
             enable_git: bool = True, enable_shell: bool = True,
             heartbeat_sec: float = 30.0) -> None:
    """Build the runtime, start capture, and block on the tray icon until Quit."""
    import pystray

    rt = build_runtime(enable_agents=enable_agents,
                       enable_git=enable_git, enable_shell=enable_shell,
                       heartbeat_sec=heartbeat_sec)
    sup, bus = rt.sup, rt.bus
    try:
        sup.start(wait_sec=RESTART_WAIT_SEC)
    except AlreadyRecording:
        bus.close()
        raise

    hb_stop = threading.Event()

    def _heartbeat() -> None:
        while not hb_stop.is_set():
            try:
                sup.beat()
            except Exception:
                pass
            hb_stop.wait(heartbeat_sec)

    threading.Thread(target=_heartbeat, name="tl-tray-heartbeat", daemon=True).start()

    # In-app nightly synthesis, exactly as ``cmd_up`` runs it. The tray is what
    # autostart actually launches, so without this the whole no-admin scheduling
    # story — ``schedule.synthesize_at`` — was dead config on the one process that
    # is running at 22:30. Nothing fires it but this timer and a manual press.
    from throughlog import appconfig, nightly as nightlymod

    try:
        cfg = cfgmod.load_config()
    except Exception:
        cfg = {}
    nightly = nightlymod.NightlyTimer(appconfig.nightly_time(cfg), base_dir=cfgmod.BASE_DIR)
    nightly.start()
    if nightly.target:
        print(f"[tl] nightly synthesis at {nightly.target} (while the tray is open).")

    # In-process dashboard, bound to *this* supervisor, so the tray is a complete
    # front-end: Pause/Resume/Synthesize work from the browser (``has_capture`` is
    # True) and the badge stays truthful. Served on the same port ``tl up`` uses; if
    # that port is already taken (a ``tl up`` is already serving), skip serving and
    # just point "Open dashboard" at the one that's already there.
    import webbrowser

    from throughlog.server import Controller, DEFAULT_PORT, make_server

    dash_host, dash_port = "127.0.0.1", DEFAULT_PORT
    dash_url = f"http://{dash_host}:{dash_port}/"
    httpd: Any = None
    try:
        projects = cfgmod.load_projects() if cfgmod.PROJECTS_PATH.exists() else []
    except Exception:
        projects = []
    registry = {p["id"]: p.get("name", p["id"]) for p in projects}
    try:
        httpd = make_server(dash_host, dash_port, journal_dir=rt.journal_dir,
                            data_dir_path=rt.data_dir, registry=registry,
                            projects=projects, controller=Controller(supervisor=sup))
        threading.Thread(target=httpd.serve_forever, name="tl-tray-dashboard",
                         daemon=True).start()
        print(f"[tl] dashboard at {dash_url}")
    except OSError:
        httpd = None
        print(f"[tl] dashboard already running at {dash_url} — "
              "'Open dashboard' will use it.")

    icon = pystray.Icon("tl", _icon_image(_GREEN), "ThroughLog")

    def _refresh() -> None:
        icon.icon = _icon_image(_AMBER if sup.paused.is_set() else _GREEN)
        icon.update_menu()

    def _do_pause() -> None:
        sup.toggle_pause()
        _refresh()

    def _do_whisper() -> None:
        threading.Thread(target=lambda: intent_bridge.whisper_prompt(sup.emitter),
                         daemon=True).start()

    def on_pause(_icon: Any, _item: Any) -> None:
        _do_pause()

    def _problem() -> str:
        return problem_line(sup.status(), sup.errors.get("privacy mode", "")
                            or titles.problem_line(rt.data_dir))

    def on_privacy(_icon: Any, _item: Any) -> None:
        # What was shown when it was clicked decides, not what a second click finds.
        turn_on = not titles.mode_on()

        def _switch() -> None:
            sup.note("privacy mode", switch_privacy(turn_on, rt.data_dir, rt.journal_dir))
            _refresh()

        threading.Thread(target=_switch, daemon=True).start()

    def on_whisper(_icon: Any, _item: Any) -> None:
        _do_whisper()

    # Global hotkeys — same bindings as headless capture, so muscle memory carries
    # over and the menu hints below are truthful. Best-effort; the menu only shows
    # a shortcut when its registration actually succeeded.
    pause_hk = whisper_hk = None
    try:
        import keyboard

        keyboard.add_hotkey("ctrl+shift+m", _do_whisper)
        keyboard.add_hotkey("ctrl+shift+p", _do_pause)
        pause_hk, whisper_hk = "Ctrl+Shift+P", "Ctrl+Shift+M"
    except Exception as exc:                      # no keyboard lib / no permission
        print(f"[tl] hotkeys unavailable ({exc}); menu items still work by click.")

    def on_synthesize(_icon: Any, _item: Any) -> None:
        threading.Thread(target=_run_synthesis_async, args=(rt.data_dir,),
                         daemon=True).start()

    def on_open(_icon: Any, _item: Any) -> None:
        try:
            rt.journal_dir.mkdir(parents=True, exist_ok=True)
            os.startfile(str(rt.journal_dir))   # noqa: this is Windows-only by design
        except Exception:
            pass

    def on_open_dashboard(_icon: Any, _item: Any) -> None:
        try:
            webbrowser.open(dash_url)
        except Exception:
            pass

    def on_new_defaults(_icon: Any, _item: Any) -> None:
        try:
            webbrowser.open(dash_url + "settings")
        except Exception:
            pass

    restart = threading.Event()

    def on_restart(_icon: Any, _item: Any) -> None:
        # Relaunch happens *after* teardown (below): the new tray must not race this
        # one for the dashboard port or the capture watches.
        restart.set()
        on_quit(_icon, _item)

    def on_quit(_icon: Any, _item: Any) -> None:
        hb_stop.set()
        nightly.stop()
        if httpd is not None:
            try:
                httpd.shutdown()   # from this (non-serving) thread — unblocks serve_forever
            except Exception:
                pass
        sup.stop()
        icon.stop()

    icon.menu = pystray.Menu(
        pystray.MenuItem(lambda _i: status_line(sup.status(), titles.mode_on()), None,
                         enabled=False),
        pystray.MenuItem(lambda _i: _problem(), None, enabled=False,
                         visible=lambda _i: bool(_problem())),
        pystray.MenuItem(lambda _i: upgrade_line(), on_new_defaults,
                         visible=lambda _i: bool(upgrade_line())),
        pystray.MenuItem(lambda _i: journal_line(rt.data_dir), None, enabled=False),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem(lambda _i: menu_label(
            "Resume capture" if sup.paused.is_set() else "Pause capture", pause_hk),
            on_pause),
        pystray.MenuItem(lambda _i: privacy_label(titles.mode_on()), on_privacy,
                         checked=lambda _i: titles.mode_on()),
        pystray.MenuItem(menu_label("Whisper note…", whisper_hk), on_whisper),
        pystray.MenuItem("Synthesize now", on_synthesize),
        pystray.MenuItem("Open dashboard", on_open_dashboard, default=True),
        pystray.MenuItem("Open journal folder", on_open),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Restart", on_restart),
        pystray.MenuItem("Quit", on_quit),
    )

    print(f"[tl] tray running — {len(rt.roots)} allowlist root(s), data: {rt.data_dir}")
    if not rt.roots:
        print("[tl] WARNING: no allowlist roots — fs watching is off.")
    if pause_hk:
        print("[tl] hotkeys: ctrl+shift+m whisper · ctrl+shift+p pause")
    print("[tl] double-click the tray icon (or right-click → Open dashboard) to raise "
          "the dashboard; right-click to pause / whisper / synthesize / quit.")

    try:
        icon.run()
    finally:
        hb_stop.set()
        nightly.stop()
        if pause_hk:
            try:
                import keyboard
                keyboard.remove_all_hotkeys()
            except Exception:
                pass
        if httpd is not None:
            try:
                httpd.shutdown()
            except Exception:
                pass
            try:
                httpd.server_close()
            except Exception:
                pass
        sup.stop()
        sup.join()
        sup.write_status(alive=False)
        bus.close()
        print(f"[tl] tray stopped. {bus.stats()}")
        if restart.is_set():
            _relaunch()
