import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from throughlog import sysproc
from throughlog.schema import NormalizedEvent, LONG_RUN, FOCUS_SESSION
from throughlog.synthesize import build_archive_section, summarize_event


class Recognizes(unittest.TestCase):
    def test_the_two_processes_that_dominated_the_real_store(self):
        # 151.6h and 9.7h respectively, against 20.9h of genuine unattended compute.
        self.assertTrue(sysproc.is_system_process("System Idle Process"))
        self.assertTrue(sysproc.is_system_process("MsMpEng.exe"))

    def test_case_and_extension_do_not_matter(self):
        for name in ("msmpeng.exe", "MSMPENG.EXE", "MsMpEng",
                     r"C:\Program Files\Defender\MsMpEng.exe"):
            self.assertTrue(sysproc.is_system_process(name), name)

    def test_a_posix_path_resolves_on_windows_too(self):
        # The store outlives the machine that wrote it; a replayed corpus can carry
        # either separator regardless of where it is being read.
        self.assertTrue(sysproc.is_system_process("/usr/lib/systemd/systemd"))
        self.assertTrue(sysproc.is_system_process("/System/Library/kernel_task"))

    def test_numbered_kernel_thread_families_match_by_prefix(self):
        self.assertTrue(sysproc.is_system_process("kworker/3:1H"))
        self.assertTrue(sysproc.is_system_process("ksoftirqd/0"))


class RefusesToGuess(unittest.TestCase):
    def test_real_unattended_compute_survives(self):
        # Every python.exe LONG_RUN in the real store was a training run or one of
        # its multiprocessing workers. Catching those is the whole point of the type.
        for name in ("python.exe", "pythonw.exe", "node.exe", "ffmpeg.exe",
                     "blender", "cargo", "docker", "java"):
            self.assertFalse(sysproc.is_system_process(name), name)

    def test_a_users_own_program_is_not_caught_by_a_substring(self):
        # Exact on the stem, the same discipline as the app denylist: a false
        # positive here silently deletes hours of real unattended work.
        for name in ("system-monitor.py", "systemd-analyzer-gui.exe",
                     "my-registry-tool.exe", "onedrive-cleaner.exe",
                     "dropbox_uploader.sh", "idle-game.exe"):
            self.assertFalse(sysproc.is_system_process(name), name)

    def test_empty_is_not_a_system_process(self):
        for name in ("", "   ", None):
            self.assertFalse(sysproc.is_system_process(name))

    def test_explorer_and_the_browser_are_deliberately_absent(self):
        # Precision over recall: these are things a person can plausibly be using.
        self.assertFalse(sysproc.is_system_process("explorer.exe"))
        self.assertFalse(sysproc.is_system_process("chrome.exe"))


class MachineSession(unittest.TestCase):
    def test_process_wins_over_anchor(self):
        self.assertTrue(sysproc.is_machine_session(
            {"process": "MsMpEng.exe", "anchor": ""}))
        self.assertFalse(sysproc.is_machine_session(
            {"process": "Code.exe", "anchor": "System Idle Process"}))

    def test_anchor_is_the_fallback_a_long_run_needs(self):
        # A LONG_RUN carries no anchor, so build_archive_section writes the process
        # name where the anchor goes; reading that line back has only the anchor.
        self.assertTrue(sysproc.is_machine_session({"anchor": "System Idle Process"}))

    def test_an_empty_payload_is_not_machine(self):
        self.assertFalse(sysproc.is_machine_session({}))
        self.assertFalse(sysproc.is_machine_session(None))


def _session(kind, process, secs, ts="2026-08-08T03:12:00+03:00", anchor=None):
    payload = {"process": process, "duration_sec": secs}
    if anchor is not None:
        payload["anchor"] = anchor
    return NormalizedEvent.from_dict({
        "event_id": f"e-{process}-{secs}", "type": kind, "ts_wall": ts,
        "source": {"kind": "os", "adapter": "proc_monitor"},
        "payload": payload,
    })


class ArchiveSplit(unittest.TestCase):
    def setUp(self):
        self.events = [
            _session(LONG_RUN, "System Idle Process", 26430),
            _session(LONG_RUN, "MsMpEng.exe", 3810),
            _session(LONG_RUN, "python.exe", 5400),
            _session(FOCUS_SESSION, "Code.exe", 1800, anchor="gate.py - Cursor"),
        ]

    def test_machine_runs_leave_the_sessions_heading(self):
        md = build_archive_section("2026-08-08", self.events)
        sessions = md.split("### Sessions")[1].split("###")[0]
        self.assertIn("python.exe", sessions)
        self.assertIn("gate.py - Cursor", sessions)
        self.assertNotIn("System Idle Process", sessions)
        self.assertNotIn("MsMpEng", sessions)

    def test_but_they_are_still_in_the_permanent_record(self):
        # The archive is what survives retention. "The scanner ran all night" is a
        # real thing to be able to look up — it just is not your hours.
        md = build_archive_section("2026-08-08", self.events)
        self.assertIn("### Machine activity", md)
        machine = md.split("### Machine activity")[1]
        self.assertIn("System Idle Process", machine)
        self.assertIn("26430s", machine)
        self.assertIn("MsMpEng.exe", machine)

    def test_a_day_with_no_machine_runs_grows_no_heading(self):
        md = build_archive_section("2026-08-08", [self.events[3]])
        self.assertNotIn("Machine activity", md)

    def test_a_day_that_was_only_the_scanner_records_no_sessions(self):
        md = build_archive_section("2026-08-08", self.events[:2])
        self.assertNotIn("### Sessions", md)
        self.assertIn("### Machine activity", md)

    def test_the_llm_never_sees_them(self):
        # An eight-hour block is the largest number in the prompt, so the prose
        # reaches for it. It narrates as poorly as idle does.
        self.assertEqual(summarize_event(self.events[0]), "")
        self.assertEqual(summarize_event(self.events[1]), "")
        self.assertIn("python.exe", summarize_event(self.events[2]))


if __name__ == "__main__":
    unittest.main()
