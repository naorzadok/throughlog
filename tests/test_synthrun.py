"""B1/B6 — how a synthesis run is bounded, locked, and reported on.

The bug these lock down was not a wrong answer, it was no answer: three triggers
each spawned an unbounded ``tl synthesize`` under ``pythonw``, where a print is a
no-op and the spawn itself was inside ``except Exception: pass``. So the tests
here care about exactly two properties — that a run covers the days it claims to,
and that *something on disk* says what happened either way.

All pure/offline: the window and status decisions take injected inputs, and the one
driver test spawns a trivial ``python -c`` rather than the real pipeline.
"""
import json
import os
import shutil
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from throughlog import synthrun


def _paths(*names):
    return [Path("/data/events") / n for n in names]


# --------------------------------------------------------------------------- #
class WindowDays(unittest.TestCase):
    def test_absent_config_is_the_default_window(self):
        self.assertEqual(synthrun.window_days(None), synthrun.DEFAULT_WINDOW_DAYS)
        self.assertEqual(synthrun.window_days({}), synthrun.DEFAULT_WINDOW_DAYS)
        self.assertEqual(synthrun.window_days({"synthesis": {}}),
                         synthrun.DEFAULT_WINDOW_DAYS)

    def test_explicit_value_wins(self):
        self.assertEqual(synthrun.window_days({"synthesis": {"run_window_days": 7}}), 7)

    def test_zero_means_every_day_on_disk(self):
        self.assertEqual(synthrun.window_days({"synthesis": {"run_window_days": 0}}), 0)

    def test_junk_and_negatives_fall_back_rather_than_meaning_all(self):
        # The failure mode of a typo here is the unbounded run this module exists to
        # prevent, so ambiguity resolves toward the bounded answer, never toward 0.
        for bad in ("three", None, -1, [], {}):
            self.assertEqual(synthrun.window_days({"synthesis": {"run_window_days": bad}}),
                             synthrun.DEFAULT_WINDOW_DAYS, bad)


class SelectWindow(unittest.TestCase):
    def test_takes_the_most_recent_n_days(self):
        got = synthrun.select_window(
            _paths("20260801.jsonl", "20260802.jsonl", "20260803.jsonl",
                   "20260804.jsonl"), 2)
        self.assertEqual([p.name for p in got], ["20260803.jsonl", "20260804.jsonl"])

    def test_zero_days_is_the_whole_corpus(self):
        names = ["20260801.jsonl", "20260802.jsonl"]
        got = synthrun.select_window(_paths(*names), 0)
        self.assertEqual([p.name for p in got], names)

    def test_fewer_files_than_the_window_is_not_an_error(self):
        got = synthrun.select_window(_paths("20260801.jsonl"), 30)
        self.assertEqual([p.name for p in got], ["20260801.jsonl"])

    def test_empty_corpus(self):
        self.assertEqual(synthrun.select_window([], 3), [])

    def test_windows_by_filename_not_by_input_order(self):
        got = synthrun.select_window(
            _paths("20260804.jsonl", "20260801.jsonl", "20260803.jsonl"), 2)
        self.assertEqual([p.name for p in got], ["20260803.jsonl", "20260804.jsonl"])

    def test_an_undated_file_is_never_windowed_out(self):
        # We cannot place it in time, and dropping it would silently lose a corpus
        # someone deliberately pointed us at.
        got = synthrun.select_window(
            _paths("20260801.jsonl", "20260802.jsonl", "20260803.jsonl",
                   "custom.jsonl"), 1)
        self.assertEqual([p.name for p in got], ["20260803.jsonl", "custom.jsonl"])


# --------------------------------------------------------------------------- #
class StatusFile(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="tl_synthrun_"))

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_absent_and_unreadable_both_read_as_nothing(self):
        self.assertEqual(synthrun.read_status(self.dir), {})
        synthrun.status_path(self.dir).write_text("{not json", encoding="utf-8")
        self.assertEqual(synthrun.read_status(self.dir), {})

    def test_write_merges_rather_than_replaces(self):
        synthrun.write_status(self.dir, state="running", pid=42, window="3 days")
        synthrun.write_status(self.dir, state="ok", days_written=2)
        got = synthrun.read_status(self.dir)
        self.assertEqual(got["state"], "ok")
        self.assertEqual(got["pid"], 42)          # untouched key survives
        self.assertEqual(got["window"], "3 days")

    def test_write_is_valid_json_for_another_process(self):
        synthrun.write_status(self.dir, state="ok")
        json.loads(synthrun.status_path(self.dir).read_text(encoding="utf-8"))


class IsRunning(unittest.TestCase):
    def _st(self, **kw):
        base = {"state": "running", "pid": 123,
                "started": datetime.now().isoformat(timespec="seconds")}
        base.update(kw)
        return base

    def test_live_pid_and_recent_start(self):
        self.assertTrue(synthrun.is_running(self._st(), alive_fn=lambda p: True))

    def test_dead_pid_frees_the_button(self):
        self.assertFalse(synthrun.is_running(self._st(), alive_fn=lambda p: False))

    def test_a_stale_start_is_dead_even_with_a_live_pid(self):
        old = (datetime.now() - timedelta(seconds=synthrun.STALE_AFTER_SEC + 60))
        self.assertFalse(synthrun.is_running(
            self._st(started=old.isoformat(timespec="seconds")),
            alive_fn=lambda p: True))

    def test_a_finished_or_missing_state_is_never_running(self):
        self.assertFalse(synthrun.is_running({}, alive_fn=lambda p: True))
        self.assertFalse(synthrun.is_running(self._st(state="ok"),
                                             alive_fn=lambda p: True))

    def test_a_liveness_check_never_signals_the_process(self):
        # os.kill(pid, 0) TERMINATES the target on Windows, so the textbook POSIX
        # probe would abort the very run it was asking about. Probe ourselves: if
        # this ever regresses, the test process dies rather than reporting a pass.
        self.assertTrue(synthrun._pid_alive(os.getpid()))
        self.assertFalse(synthrun._pid_alive(0))
        self.assertFalse(synthrun._pid_alive(-1))


class StatusLine(unittest.TestCase):
    def test_nothing_has_ever_run_renders_nothing(self):
        self.assertEqual(synthrun.status_line({}), "")

    def test_in_flight(self):
        st = {"state": "running", "pid": 1, "window": "3 days",
              "started": "2026-08-09T23:38:00"}
        line = synthrun.status_line(st, now=datetime(2026, 8, 9, 23, 40))
        self.assertIn("23:38", line)
        self.assertIn("3 days", line)

    def test_a_killed_run_says_so_instead_of_spinning_forever(self):
        st = {"state": "running", "pid": 1,
              "started": (datetime.now()
                          - timedelta(seconds=synthrun.STALE_AFTER_SEC + 60)
                          ).isoformat(timespec="seconds")}
        self.assertIn("did not finish", synthrun.status_line(st))

    def test_a_finished_run_reports_what_it_wrote(self):
        st = {"state": "ok", "started": "2026-08-09T22:30:00",
              "finished": "2026-08-09T22:31:00", "days_written": 3, "days_skipped": 24}
        line = synthrun.status_line(st)
        self.assertIn("22:31", line)
        self.assertIn("3 days written", line)
        self.assertIn("24 unchanged", line)

    def test_an_error_is_surfaced_not_swallowed(self):
        st = {"state": "error", "started": "2026-08-09T22:30:00",
              "last_error": "no API key"}
        self.assertIn("no API key", synthrun.status_line(st))


class RunLog(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="tl_synthlog_"))

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_appends_timestamped_lines(self):
        synthrun.append_log(self.dir, "first")
        synthrun.append_log(self.dir, "second")
        text = synthrun.log_path(self.dir).read_text(encoding="utf-8")
        self.assertIn("first", text)
        self.assertIn("second", text)
        self.assertEqual(len(text.strip().splitlines()), 2)

    def test_stays_under_the_cap(self):
        p = synthrun.log_path(self.dir)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("x" * (synthrun.LOG_MAX_BYTES + 5000), encoding="utf-8")
        synthrun.append_log(self.dir, "after the trim")
        self.assertLess(p.stat().st_size, synthrun.LOG_MAX_BYTES)
        self.assertIn("after the trim", p.read_text(encoding="utf-8"))

    def test_an_unwritable_dir_never_raises(self):
        synthrun.append_log(synthrun.log_path(self.dir) / "not-a-dir", "swallowed")


# --------------------------------------------------------------------------- #
class Spawn(unittest.TestCase):
    """The driver. Spawns a trivial child, not the pipeline."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="tl_spawn_"))
        self._argv = synthrun.build_argv
        synthrun.build_argv = lambda extra=None: [
            sys.executable, "-c", "print('child ran')", *(extra or [])]

    def tearDown(self):
        synthrun.build_argv = self._argv
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_a_run_records_itself_and_the_childs_output(self):
        started, msg = synthrun.spawn(self.dir, self.dir, wait=True)
        self.assertTrue(started, msg)
        st = synthrun.read_status(self.dir)
        self.assertEqual(st["state"], "running")   # the CHILD owns the finish state
        self.assertTrue(st["started"])
        log = synthrun.log_path(self.dir).read_text(encoding="utf-8", errors="replace")
        self.assertIn("launch:", log)
        self.assertIn("child ran", log)            # stdio captured, not inherited

    def test_single_flight_refuses_a_second_run(self):
        synthrun.write_status(self.dir, state="running", pid=os.getpid(),
                              started=datetime.now().isoformat(timespec="seconds"))
        started, msg = synthrun.spawn(self.dir, self.dir, wait=True)
        self.assertFalse(started)
        self.assertIn("already in progress", msg)

    def test_a_dead_run_does_not_wedge_the_button(self):
        # No lockfile to clean up: the status file IS the lock, and a corpse frees it.
        synthrun.write_status(self.dir, state="running", pid=999999999,
                              started=datetime.now().isoformat(timespec="seconds"))
        started, _ = synthrun.spawn(self.dir, self.dir, wait=True)
        self.assertTrue(started)

    def test_a_failed_spawn_is_recorded_not_swallowed(self):
        synthrun.build_argv = lambda extra=None: ["\0definitely-not-a-program"]
        started, msg = synthrun.spawn(self.dir, self.dir, wait=True)
        self.assertFalse(started)
        self.assertIn("could not start", msg)
        st = synthrun.read_status(self.dir)
        self.assertEqual(st["state"], "error")
        self.assertTrue(st["last_error"])
        self.assertIn("FAILED", synthrun.log_path(self.dir).read_text(encoding="utf-8"))

    def test_a_nonzero_exit_lands_as_an_error_not_a_permanent_running(self):
        synthrun.build_argv = lambda extra=None: [sys.executable, "-c",
                                                  "import sys; sys.exit(3)"]
        started, _ = synthrun.spawn(self.dir, self.dir, wait=True)
        self.assertTrue(started)
        st = synthrun.read_status(self.dir)
        self.assertEqual(st["state"], "error")
        self.assertIn("3", str(st["last_error"]))

    def test_extra_args_reach_the_child_and_the_status_window(self):
        started, _ = synthrun.spawn(self.dir, self.dir,
                                    extra_args=["--date", "20260808"], wait=True)
        self.assertTrue(started)
        self.assertIn("20260808", synthrun.read_status(self.dir)["window"])


if __name__ == "__main__":
    unittest.main()
