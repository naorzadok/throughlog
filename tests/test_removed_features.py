"""Features taken out of the product must stay out, without breaking an upgrade.

Covers the clipboard, stored diff text and the network paths: an old settings
file with all of them switched on still starts, names them once, and none of
them runs.
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from throughlog import capture, cli, config as cfgmod
from throughlog.bus import EventBus
from throughlog.privacy.allowlist import Allowlist
from throughlog.privacy.gate import gate, Dropped
from throughlog.privacy.diff_policy import DiffPolicy
from throughlog.schema import make_event, NormalizedEvent, CLIPBOARD, FILE_CHANGE
from throughlog.sources import agent_ingest

OLD_SETTINGS = {
    "privacy": {"capture_diffs": True, "clipboard_preview": True,
                "clipboard_preview_chars": 500, "diff_digest": True},
    "capture": {"enable_clipboard": True, "clipboard_check_interval_sec": 1},
    "relay": {"tokens": {"made-up-token": "account"}},
    "sync": {"endpoint": "https://relay.example.invalid", "token": "made-up"},
}
NAMES = ("relay", "sync", "privacy.capture_diffs", "privacy.clipboard_preview",
         "privacy.clipboard_preview_chars", "capture.enable_clipboard",
         "capture.clipboard_check_interval_sec")
DIFF = ("diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n"
        "@@ -1 +1,2 @@\n x = 1\n+def added_name():\n")


class OldSettings(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.cfg = json.loads(json.dumps(OLD_SETTINGS))
        self.cfg["paths"] = {"data_dir": str(self.tmp / "data"),
                             "journal_dir": str(self.tmp / "journal")}

    def test_every_removed_setting_is_named_in_one_message(self):
        notice = cfgmod.removed_settings_notice(self.cfg)
        for name in NAMES:
            self.assertIn(name, notice)
        self.assertEqual(len(notice.splitlines()), 1)

    def test_current_settings_say_nothing(self):
        example = json.loads((cfgmod.BASE_DIR / "config.example.json")
                             .read_text(encoding="utf-8"))
        self.assertEqual(cfgmod.removed_settings_notice(example), "")
        self.assertEqual(cfgmod.removed_settings_notice({}), "")

    def test_odd_shapes_are_not_errors(self):
        self.assertEqual(cfgmod.removed_settings_notice(
            {"privacy": None, "capture": "yes"}), "")

    def test_capture_starts_and_says_so_once_without_rewriting(self):
        path = self.tmp / "config.json"
        path.write_text(json.dumps(self.cfg), encoding="utf-8")
        before = path.read_bytes()
        err = io.StringIO()
        with mock.patch.object(cfgmod, "CONFIG_PATH", path), \
                mock.patch.object(capture, "run_capture") as run, \
                contextlib.redirect_stderr(err):
            self.assertEqual(cli.main(["capture", "--no-clipboard"]), 0)
        run.assert_called_once()
        self.assertNotIn("enable_clipboard", run.call_args.kwargs)
        self.assertEqual(err.getvalue().count("privacy.capture_diffs"), 1)
        self.assertEqual(path.read_bytes(), before)

    def test_unreadable_settings_do_not_stop_the_notice_step(self):
        path = self.tmp / "config.json"
        path.write_text("{not json", encoding="utf-8")
        with mock.patch.object(cfgmod, "CONFIG_PATH", path), \
                mock.patch.object(capture, "run_capture"), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(cli.main(["capture"]), 0)

    def test_none_of_the_removed_features_runs(self):
        rt = capture.build_runtime(cfg=self.cfg, projects=[])
        self.addCleanup(rt.bus.close)
        self.assertNotIn("clipboard", [s.name for s in rt.sup.sources])
        self.assertFalse(rt.bus.emit(make_event(
            CLIPBOARD, kind="intent", adapter="intent_bridge",
            payload={"content": "made up words"})))
        self.assertEqual(list((self.tmp / "data" / "events").glob("*")), [])


class ClipboardIsGone(unittest.TestCase):
    def test_gate_refuses_a_clipboard_event(self):
        ev = make_event(CLIPBOARD, kind="intent", adapter="intent_bridge",
                        payload={"content": "made up words"})
        result = gate(ev, Allowlist([]))
        self.assertIsInstance(result, Dropped)
        self.assertEqual(result.reason, "clipboard_removed")

    def test_a_stored_one_still_loads(self):
        old = make_event(CLIPBOARD, kind="intent", adapter="intent_bridge",
                         payload={"kind": "url", "length": 9, "host": "example.com",
                                  "preview": "made up"}).to_dict()
        self.assertEqual(NormalizedEvent.from_dict(old).type, CLIPBOARD)


class NoStoredDiffText(unittest.TestCase):
    def test_digest_is_kept_and_the_text_is_not(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proj = root / "proj"
            proj.mkdir()
            cfg = {"privacy": {"capture_diffs": True, "diff_digest": True}}
            policy = cfgmod.diff_policy_from(cfg, [])
            with EventBus(root / "events", Allowlist([proj]),
                          diff_policy=policy) as bus:
                self.assertTrue(bus.emit(make_event(
                    FILE_CHANGE, kind="os", adapter="fs_git",
                    payload={"path": str(proj / "a.py"), "action": "modified",
                             "diff": DIFF})))
            self.assertFalse((root / "diffs").exists())
            stored = next((root / "events").glob("*.jsonl")).read_text(encoding="utf-8")
            self.assertIn("added_name", stored)          # the digest's symbol name
            self.assertNotIn("def added_name", stored)   # never the line itself
            self.assertNotIn("diff_ref", stored)

    def test_policy_has_no_way_to_ask_for_text(self):
        self.assertFalse(hasattr(DiffPolicy(), "capture_diffs"))


class NoNetworkPath(unittest.TestCase):
    def test_no_relay_or_sync_command(self):
        for name in ("relay", "sync"):
            with contextlib.redirect_stderr(io.StringIO()), \
                    self.assertRaises(SystemExit):
                cli.build_parser().parse_args([name])

    def test_agent_reports_have_no_listener(self):
        self.assertFalse(hasattr(agent_ingest, "serve_http"))
        source = Path(agent_ingest.__file__).read_text(encoding="utf-8")
        self.assertNotIn("http.server", source)


if __name__ == "__main__":
    unittest.main()
