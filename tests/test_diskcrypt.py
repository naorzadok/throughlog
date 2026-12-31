"""Whether the drive holding the journal is encrypted: on, off, or honestly unknown."""
from __future__ import annotations

import contextlib
import io
import sys
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from throughlog import cli, diskcrypt, server  # noqa: E402
from throughlog import setup_flow as sf  # noqa: E402


class Protection(unittest.TestCase):
    def ask(self, answer):
        return diskcrypt.protection("data", probe=lambda path: answer)

    def test_only_the_two_plain_answers_are_believed(self):
        self.assertEqual(self.ask(1), "on")
        self.assertEqual(self.ask(2), "off")
        for other in (None, 0, 3, 4, 5, 6, 7, 8, 99, "1"):
            self.assertEqual(self.ask(other), "unknown", other)

    def test_a_probe_that_fails_is_unknown(self):
        def boom(path):
            raise OSError("no shell")
        self.assertEqual(diskcrypt.protection("data", probe=boom), "unknown")

    def test_a_probe_that_hangs_does_not_hold_the_page(self):
        release = threading.Event()
        self.addCleanup(release.set)
        started = time.monotonic()
        got = diskcrypt.protection("data", probe=lambda p: release.wait(30), wait_sec=0.05)
        self.assertEqual(got, "unknown")
        self.assertLess(time.monotonic() - started, 10)


class Shown(unittest.TestCase):
    def plan(self, disk):
        state = sf.SetupState(
            platform="windows", agent_tools=(), hooks_installed={}, project_count=0,
            key_set=False, nightly_at=None, autostart_on=False, capture_live=False,
            disk_encryption=disk)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cli._setup_print_plan(state, [])
        return out.getvalue()

    def test_setup_plan(self):
        self.assertIn("disk encryption: off", self.plan("off"))
        self.assertIn("Device encryption", self.plan("off"))
        self.assertIn("disk encryption: unknown", self.plan("unknown"))
        self.assertNotIn("Device encryption", self.plan("on"))

    def test_settings_page(self):
        page = lambda disk: server.settings_html({}, [], token="t", disk_encryption=disk)
        self.assertIn("Disk encryption is off", page("off"))
        self.assertIn("could not tell", page("unknown"))
        self.assertIn("Disk encryption is on", page("on"))
        self.assertNotIn("Disk encryption", page(""))


if __name__ == "__main__":
    unittest.main()
