"""Only one process records into a data folder, whichever way each was started.

These tests start real processes, because the lock is only worth having if the
operating system enforces it between processes and releases it when one is killed.
Each child runs the real command (`capture`, `tray` or `up`) against a temporary
folder, with one harmless source in place of the real ones: nothing about this
computer is recorded, no tray icon appears, and the live dashboard port is not used.
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from throughlog.lock import AlreadyRecording, CaptureLock
from throughlog.store import captured_days, read_captured
from throughlog.timeline import reconcile

ROUTES = ("capture", "tray", "up")
WAIT = 40.0

_CHILD = r'''
import os, sys, threading, types
from pathlib import Path
root, base, name, port, mode, route = sys.argv[1:7]
sys.path.insert(0, root)
base = Path(base)
sys.modules["keyboard"] = None

class Icon:
    def __init__(self, *a, **k): self._stop = threading.Event()
    def run(self, *a, **k): self._stop.wait()
    def stop(self): self._stop.set()
    def __getattr__(self, _): return lambda *a, **k: None
class Menu:
    SEPARATOR = None
    def __init__(self, *a): pass
fake = types.ModuleType("pystray")
fake.Icon, fake.Menu, fake.MenuItem = Icon, Menu, (lambda *a, **k: None)
sys.modules["pystray"] = fake

from throughlog import capture, cli, config, server, tray
config.BASE_DIR = cli.BASE_DIR = base
config.CONFIG_PATH = base / "config.json"
config.PROJECTS_PATH = base / "projects.json"
server.DEFAULT_PORT = int(port)
tray._icon_image = lambda *a, **k: None
tray.RESTART_WAIT_SEC = 0.0

def source(emitter, stop):
    from throughlog.sources.shell import CommandTracker, ProcTick, ShellProc
    proc = ShellProc(pid=7, parent="powershell.exe", cmdline="python train.py",
                     cwd=str(base / "proj"), started="2026-08-08T10:00:00+03:00")
    minutes = {"begin": (0, 1), "finish": (3, 4, 5)}.get(mode, ())
    tracker, events = CommandTracker(), []
    for m in minutes:
        events += tracker.feed(ProcTick(ts=f"2026-08-08T10:0{m}:00+03:00", procs=[proc]))
    if mode == "finish":
        events += tracker.feed(ProcTick(ts="2026-08-08T10:06:00+03:00", procs=[]))
        events += tracker.close()
    for ev in events:
        emitter.emit(ev)
    (base / f"started-{name}").write_text("yes")
    stop.wait()

capture.build_sources = lambda *a, **k: [capture.SourceSpec("fake", source)]
args = {"capture": ["--no-hotkeys"], "tray": [],
        "up": ["--no-browser", "--port", port]}[route]
sys.exit(cli.main([route, *args]))
'''


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class _Case:
    """One temporary install and the processes started in it."""

    def __init__(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.base = Path(self._tmp.name)
        (self.base / "proj").mkdir()
        (self.base / "config.json").write_text("{}", encoding="utf-8")
        (self.base / "projects.json").write_text(json.dumps({"projects": [
            {"id": "p", "name": "P", "signals": {"paths": [str(self.base / "proj")]}}]}),
            encoding="utf-8")
        self.procs: list[subprocess.Popen] = []

    def __enter__(self) -> "_Case":
        return self

    def __exit__(self, *_exc) -> None:
        for p in self.procs:
            self.kill(p)
        self._tmp.cleanup()

    def start(self, route: str, name: str, *, mode: str = "idle",
              port: int | None = None) -> subprocess.Popen:
        log = open(self.base / f"{name}.log", "wb")
        with log:
            p = subprocess.Popen(
                [sys.executable, "-c", _CHILD, str(ROOT), str(self.base), name,
                 str(port or _free_port()), mode, route],
                stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                cwd=self.base, env={**os.environ, "PYTHONUNBUFFERED": "1",
                                    "PYTHONIOENCODING": "utf-8"})
        self.procs.append(p)
        return p

    @staticmethod
    def kill(p: subprocess.Popen) -> None:
        if p.poll() is None:
            p.kill()
        p.wait(WAIT)

    def log(self, name: str) -> str:
        return (self.base / f"{name}.log").read_text(encoding="utf-8", errors="replace")

    def started(self, name: str) -> bool:
        return (self.base / f"started-{name}").exists()

    def wait_for(self, what, name: str) -> None:
        end = time.monotonic() + WAIT
        while not what():
            if time.monotonic() > end:
                raise AssertionError(f"timed out waiting for {name}:\n{self.log(name)}")
            time.sleep(0.05)


class OneRecorder(unittest.TestCase):
    def _pair(self, first: str, second: str) -> str:
        """'' when the second start recorded nothing and said why, else the problem."""
        with _Case() as c:
            c.start(first, "a")
            c.wait_for(lambda: c.started("a"), "a")
            b = c.start(second, "b")
            c.wait_for(lambda: "already" in c.log("b") or c.started("b"), "b")
            if second != "up" and b.wait(WAIT) != 1:
                return f"{first}+{second}: exit code {b.returncode}"
            time.sleep(0.3)
            if c.started("b"):
                return f"{first}+{second}: both recorded"
        return ""

    def test_every_combination_of_start_routes_leaves_one_recorder(self):
        pairs = [(a, b) for a in ROUTES for b in ROUTES]
        with ThreadPoolExecutor(3) as pool:
            problems = [r for r in pool.map(lambda p: self._pair(*p), pairs) if r]
        self.assertEqual(problems, [])

    def test_two_started_at_the_same_moment_leave_one_recorder(self):
        with _Case() as c:
            procs = [c.start("capture", n) for n in "abc"]
            c.wait_for(lambda: sum(p.poll() is not None for p in procs) >= 2, "a")
            c.wait_for(lambda: any(c.started(n) for n in "abc"), "a")
            self.assertEqual(sum(c.started(n) for n in "abc"), 1)

    def _commands(self, c) -> list[float]:
        """How long each stored command ran, as the records of every recorder add up."""
        days = captured_days(c.base / "data" / "events")
        return [e["payload"]["duration_sec"] for day in days for e in reconcile(
            read_captured(day)[0]) if e["type"] == "SHELL_COMMAND"]

    def test_a_killed_recorder_never_blocks_the_next_and_its_command_stays_one(self):
        with _Case() as c:
            a = c.start("capture", "a", mode="begin")
            c.wait_for(lambda: c.started("a"), "a")
            status = c.base / "data" / "daemon_status.json"
            c.wait_for(status.exists, "a")          # a fresh heartbeat is left behind
            c.kill(a)
            before = self._commands(c)
            self.assertEqual(len(before), 1)
            self.assertLess(before[0], 300.0)
            c.start("capture", "b", mode="finish")
            c.wait_for(lambda: c.started("b"), "b")
            self.assertEqual(self._commands(c), [300.0])

    def test_the_second_dashboard_on_a_port_is_refused(self):
        from throughlog.server import make_server
        with tempfile.TemporaryDirectory() as d:
            port, where = _free_port(), {"journal_dir": Path(d),
                                         "data_dir_path": Path(d), "registry": {}}
            one = make_server("127.0.0.1", port, **where)
            try:
                with self.assertRaises(OSError):
                    make_server("127.0.0.1", port, **where).server_close()
            finally:
                one.server_close()


class TheLockItself(unittest.TestCase):
    def test_it_names_the_holder_and_frees_on_release(self):
        with tempfile.TemporaryDirectory() as d:
            one, two = CaptureLock(d), CaptureLock(d)
            one.acquire()
            try:
                with self.assertRaises(AlreadyRecording) as caught:
                    two.acquire()
                self.assertEqual(caught.exception.pid, os.getpid())
            finally:
                one.release()
            two.acquire()
            two.release()


if __name__ == "__main__":
    unittest.main()
