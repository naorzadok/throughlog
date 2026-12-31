"""Terminal capture — the properties that decide whether it is honest or noise.

The adapter is worth having only if four things hold, and each of them fails
quietly rather than loudly if it breaks:

  * **The boundary is the gate's, not the adapter's.** ``SHELL_COMMAND`` is
    path-gated on ``cwd``, so a command run outside a tracked project is dropped by
    the same code that drops a file change there. The adapter narrowing its own
    reads is an optimization; it is not the enforcement.
  * **A command is a finished fact.** Emission happens when the process ends, so
    ``duration_sec`` is measured. Anything still running at shutdown is flushed —
    an interrupted three-hour build is exactly what you would notice missing.
  * **A test loop is one activity.** Forty ``pytest`` runs in one directory fold
    into one event with a count, or the journal drowns in its own detail.
  * **Trivia never reaches disk at all.** `ls`, `cd`, and a nested shell prompt
    are not work, and the cheapest place to know that is before the event exists.

Offline and psutil-free: the core is fed ``ProcTick``s directly, which is the whole
point of the pure-core/thin-driver split.
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from throughlog.privacy.allowlist import Allowlist
from throughlog.privacy.gate import Dropped, gate
from throughlog.schema import SHELL_COMMAND
from throughlog.sources import shell
from throughlog.sources.shell import (CommandTracker, ProcTick, ShellProc,
                                      is_shell_name, tool_of)
from throughlog.timeline import reconcile

CWD = "C:/proj/checkout"


def _tick(ts: str, *procs: ShellProc) -> ProcTick:
    return ProcTick(ts=ts, procs=list(procs))


def _proc(cmd: str, *, pid: int = 100, parent: str = "powershell.exe",
          cwd: str = CWD, started: str = "2026-08-08T10:00:00+03:00") -> ShellProc:
    return ShellProc(pid=pid, parent=parent, cmdline=cmd, cwd=cwd, started=started)


class ToolNaming(unittest.TestCase):
    def test_the_module_is_the_activity_not_the_interpreter(self):
        self.assertEqual(tool_of("python -m pytest tests -k gate"), "pytest")
        self.assertEqual(tool_of("py -m throughlog.cli synthesize"), "throughlog")

    def test_ordinary_commands_name_themselves(self):
        self.assertEqual(tool_of("pytest -k gate"), "pytest")
        self.assertEqual(tool_of("python script.py"), "python")
        self.assertEqual(tool_of(""), "")

    def test_a_space_in_the_program_path_does_not_rename_the_tool(self):
        # The OS split it for us; re-splitting a joined string turns
        # `C:\Program Files\nodejs\npm.cmd` into the tool "program".
        argv = [r"C:\Program Files\nodejs\npm.cmd", "run", "build"]
        self.assertEqual(tool_of(" ".join(argv), argv), "npm")
        argv = [r"C:\Program Files\Python312\python.exe", "-m", "pytest"]
        self.assertEqual(tool_of(" ".join(argv), argv), "pytest")

    def test_a_shell_lookalike_is_not_a_shell(self):
        # Exact stem match, so the language server does not inherit bash's meaning.
        self.assertTrue(is_shell_name("bash"))
        self.assertTrue(is_shell_name(r"C:\Windows\System32\WindowsPowerShell\powershell.EXE"))
        self.assertFalse(is_shell_name("bash-language-server"))
        self.assertFalse(is_shell_name("code.exe"))


class WhatIsWorth(unittest.TestCase):
    """What the tracker refuses to consider a command in the first place."""

    def setUp(self):
        self.t = CommandTracker()

    def _seen(self, proc: ShellProc) -> bool:
        return self.t._interesting(proc)

    def test_navigation_is_not_work(self):
        for junk in ("ls -la", "cd ..", "clear", "pwd", "echo hi"):
            self.assertFalse(self._seen(_proc(junk)), junk)

    def test_real_commands_are(self):
        for real in ("pytest -k gate", "git rebase -i main", "npm run build",
                     "alembic upgrade head", "cat config.json"):
            self.assertTrue(self._seen(_proc(real)), real)

    def test_a_process_no_shell_started_is_not_a_command(self):
        # The editor's own child processes are not things a person typed.
        self.assertFalse(self._seen(_proc("pytest", parent="code.exe")))

    def test_a_nested_prompt_is_not_a_command(self):
        # `bash` inside powershell is a prompt; its children arrive on their own.
        self.assertFalse(self._seen(_proc("bash")))

    def test_without_a_cwd_there_is_nothing_to_gate_on(self):
        self.assertFalse(self._seen(_proc("pytest", cwd="")))


class Lifecycle(unittest.TestCase):
    def test_a_command_is_emitted_when_it_ends_with_its_measured_duration(self):
        t = CommandTracker(coalesce_sec=0)
        p = _proc("pytest -k gate", started="2026-08-08T10:00:00+03:00")
        self.assertEqual(t.feed(_tick("2026-08-08T10:00:02+03:00", p)), [])
        out = t.feed(_tick("2026-08-08T10:00:44+03:00"))     # gone
        self.assertEqual(len(out), 1)
        ev = out[0]
        self.assertEqual(ev.type, SHELL_COMMAND)
        self.assertEqual(ev.payload["command"], "pytest -k gate")
        self.assertEqual(ev.payload["tool"], "pytest")
        self.assertEqual(ev.payload["cwd"], CWD)
        self.assertEqual(ev.payload["shell"], "powershell")
        # From the process's own start, not from the tick that first saw it.
        self.assertEqual(ev.payload["duration_sec"], 2.0)
        self.assertNotIn("repeats", ev.payload)

    def test_duration_runs_from_the_process_start_not_from_first_sight(self):
        # A build already running when capture starts still reports its real length:
        # 09:00 -> last seen alive at 10:00. The tick that *noticed* it was gone is
        # not the end — it only proves the end was somewhere in between, so the
        # measured span is a lower bound and never an inflated one.
        t = CommandTracker(coalesce_sec=0)
        p = _proc("npm run build", started="2026-08-08T09:00:00+03:00")
        t.feed(_tick("2026-08-08T10:00:00+03:00", p))
        out = t.feed(_tick("2026-08-08T10:30:00+03:00"))
        self.assertEqual(out[0].payload["duration_sec"], 3600.0)

    def test_an_unfinished_command_is_flushed_at_shutdown(self):
        t = CommandTracker()
        t.feed(_tick("2026-08-08T10:00:00+03:00", _proc("npm run build")))
        t.feed(_tick("2026-08-08T11:30:00+03:00", _proc("npm run build")))
        self.assertEqual(t._open and True, True)
        out = t.close()
        self.assertEqual([e.payload["command"] for e in out], ["npm run build"])
        self.assertEqual(out[0].payload["duration_sec"], 5400.0)

    def test_a_recycled_pid_is_a_different_command(self):
        t = CommandTracker(coalesce_sec=0)
        first = _proc("pytest", pid=7, started="2026-08-08T10:00:00+03:00")
        second = _proc("alembic upgrade head", pid=7, started="2026-08-08T10:05:00+03:00")
        t.feed(_tick("2026-08-08T10:00:01+03:00", first))
        # Same pid, new creation time: the old one ended, the new one began.
        out = t.feed(_tick("2026-08-08T10:05:01+03:00", second))
        self.assertEqual([e.payload["command"] for e in out], ["pytest"])
        out2 = t.close()
        self.assertEqual([e.payload["command"] for e in out2], ["alembic upgrade head"])

    def test_a_pathological_command_line_is_capped(self):
        t = CommandTracker(coalesce_sec=0)
        t.feed(_tick("2026-08-08T10:00:01+03:00", _proc("java -cp " + "x" * 4000)))
        out = t.close()
        self.assertEqual(len(out[0].payload["command"]), shell.MAX_COMMAND_CHARS)


class Coalescing(unittest.TestCase):
    def test_an_edit_test_loop_is_one_event_with_a_count(self):
        t = CommandTracker(coalesce_sec=120)
        t.feed(_tick("2026-08-08T09:59:00+03:00"))      # capture was already running
        for i in range(4):
            start = f"2026-08-08T10:0{i}:00+03:00"
            t.feed(_tick(f"2026-08-08T10:0{i}:01+03:00",
                         _proc("pytest -k gate", pid=100 + i, started=start)))
            self.assertEqual(t.feed(_tick(f"2026-08-08T10:0{i}:11+03:00")), [])
        out = t.close()
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0].payload["repeats"], 4)
        self.assertEqual(out[0].payload["duration_sec"], 4.0)   # summed, not averaged

    def test_the_same_command_in_a_different_directory_is_different_work(self):
        t = CommandTracker(coalesce_sec=120)
        t.feed(_tick("2026-08-08T10:00:01+03:00",
                     _proc("pytest", pid=1, cwd=CWD),
                     _proc("pytest", pid=2, cwd="C:/proj/billing")))
        out = t.close()
        self.assertEqual(sorted(e.payload["cwd"] for e in out),
                         ["C:/proj/billing", CWD])

    def test_the_window_closes_and_a_later_run_is_its_own_event(self):
        # The fold window starts when a command *finishes*, not when it starts —
        # otherwise a long build would swallow whatever ran after it.
        t = CommandTracker(coalesce_sec=120)
        t.feed(_tick("2026-08-08T10:00:01+03:00", _proc("pytest", pid=1)))
        self.assertEqual(t.feed(_tick("2026-08-08T10:00:05+03:00")), [])   # ended here
        out = t.feed(_tick("2026-08-08T10:03:00+03:00"))                   # settled
        self.assertEqual(len(out), 1)
        self.assertNotIn("repeats", out[0].payload)
        t.feed(_tick("2026-08-08T10:05:01+03:00",
                     _proc("pytest", pid=2, started="2026-08-08T10:05:00+03:00")))
        self.assertEqual(len(t.close()), 1)


class SurvivingARestart(unittest.TestCase):
    """A command is saved while it runs, and stays one record across a restart."""

    def _minute(self, m: int, *procs):
        return _tick(f"2026-08-08T10:{m:02d}:00+03:00", *procs)

    def test_a_long_command_is_saved_at_doubling_intervals(self):
        t, p, saved = CommandTracker(), _proc("python train.py"), []
        for m in range(0, 10):
            saved += [(m, e.payload["duration_sec"]) for e in t.feed(self._minute(m, p))]
        self.assertEqual(saved, [(1, 60.0), (2, 120.0), (4, 240.0), (8, 480.0)])

    def test_a_restart_mid_command_leaves_one_record_with_the_whole_duration(self):
        p = _proc("python train.py")
        first, second = CommandTracker(), CommandTracker()
        events = first.feed(self._minute(0, p)) + first.feed(self._minute(1, p))
        self.assertEqual(len(events), 1)            # then killed: no close()
        for m in range(3, 6):
            events += second.feed(self._minute(m, p))
        events += second.feed(self._minute(6)) + second.close()
        self.assertGreater(len(events), 1)
        out = reconcile([e.to_dict() for e in events])
        self.assertEqual([e["payload"]["duration_sec"] for e in out], [300.0])
        self.assertEqual(reconcile([e.to_dict() for e in reversed(events)]), out)

    def test_commands_still_running_at_close_are_never_folded_together(self):
        t = CommandTracker(coalesce_sec=120)
        t.feed(self._minute(0, _proc("pytest", pid=1), _proc("pytest", pid=2)))
        out = t.close()
        self.assertEqual(len({e.event_id for e in out}), 2)
        self.assertFalse(any("repeats" in e.payload for e in out))


class ThroughTheGate(unittest.TestCase):
    """The adapter proposes; the gate decides. These are the gate's answers."""

    def setUp(self):
        self.allow = Allowlist([CWD])

    def _event(self, cmd: str, *, cwd: str = CWD):
        t = CommandTracker(coalesce_sec=0)
        t.feed(_tick("2026-08-08T10:00:01+03:00", _proc(cmd, cwd=cwd)))
        return t.close()[0]

    def test_a_command_run_outside_a_tracked_project_is_dropped(self):
        out = gate(self._event("pytest", cwd="C:/personal/taxes"), self.allow)
        self.assertIsInstance(out, Dropped)
        self.assertEqual(out.reason, "not_in_allowlist")

    def test_a_command_inside_one_survives(self):
        out = gate(self._event("pytest -k gate"), self.allow)
        self.assertNotIsInstance(out, Dropped)
        self.assertEqual(out.payload["command"], "pytest -k gate")

    def test_a_secret_in_the_arguments_does_not_reach_disk(self):
        # The reason the command text goes through the gate rather than around it.
        ev = self._event("curl -H 'Authorization: Bearer sk-live-ABCDEF1234567890abcdef'")
        out = gate(ev, self.allow)
        self.assertNotIsInstance(out, Dropped)
        self.assertNotIn("sk-live-ABCDEF1234567890abcdef", out.payload["command"])
        self.assertTrue(out.privacy.redactions)

    def test_the_command_is_a_first_class_event_not_a_focus_annotation(self):
        out = gate(self._event("alembic upgrade head"), self.allow)
        self.assertEqual(out.type, SHELL_COMMAND)
        self.assertEqual(out.payload["tool"], "alembic")


class DriverScoping(unittest.TestCase):
    def test_a_different_drive_is_not_an_error(self):
        # commonpath raises across drives on Windows; that is "no", not a crash.
        self.assertFalse(shell._under("D:/work/thing", [os.path.abspath("C:/proj")]))

    def test_containment_is_by_path_component_not_by_prefix(self):
        roots = [os.path.abspath(CWD)]
        self.assertTrue(shell._under(CWD + "/src", roots))
        self.assertFalse(shell._under("C:/proj/checkout-personal", roots))

    def test_with_no_roots_the_driver_does_nothing_at_all(self):
        # Not "observe and discard": there is no allowlist to scope reads to, so
        # finding out whether it cared would mean reading every process's cwd.
        calls = []
        shell.watch_commands_live(type("E", (), {"emit": lambda s, e: calls.append(e)})(),
                                  [])
        self.assertEqual(calls, [])


if __name__ == "__main__":
    unittest.main()
