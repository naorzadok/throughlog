"""Features taken out of the product must stay out, without breaking an upgrade.

Covers the clipboard, stored diff text, the network paths and the GitHub download:
an old settings file with all of them switched on still starts, names them once, and none of
them runs.
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import types
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from throughlog import capture, cli, config as cfgmod, gitlog
from throughlog.bus import EventBus
from throughlog.privacy.allowlist import Allowlist
from throughlog.privacy.gate import gate, Dropped
from throughlog.privacy.diff_policy import DiffPolicy
from throughlog.schema import make_event, NormalizedEvent, CLIPBOARD, FILE_CHANGE
from throughlog.sources import agent_ingest, fs_git
from throughlog.store import DB_NAME, Database, captured_days, read_captured

OLD_SETTINGS = {
    "privacy": {"capture_diffs": True, "clipboard_preview": True,
                "clipboard_preview_chars": 500, "diff_digest": True},
    "capture": {"enable_clipboard": True, "clipboard_check_interval_sec": 1},
    "relay": {"tokens": {"made-up-token": "account"}},
    "sync": {"endpoint": "https://relay.example.invalid", "token": "made-up"},
    "integrations": {"github": {"token": "made-up"}},
}
NAMES = ("relay", "sync", "privacy.capture_diffs", "privacy.clipboard_preview",
         "privacy.clipboard_preview_chars", "capture.enable_clipboard",
         "capture.clipboard_check_interval_sec", "integrations.github")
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
                          diff_policy=policy, store=Database(root / DB_NAME)) as bus:
                self.assertTrue(bus.emit(make_event(
                    FILE_CHANGE, kind="os", adapter="fs_git",
                    payload={"path": str(proj / "a.py"), "action": "modified",
                             "diff": DIFF})))
            self.assertFalse((root / "diffs").exists())
            stored = "".join(p.read_bytes().decode("latin-1")
                             for p in root.rglob("*") if p.is_file() and p.parent != proj)
            self.assertIn("added_name", stored)          # the digest's symbol name
            self.assertNotIn("def added_name", stored)   # never the line itself
            self.assertNotIn("diff_ref", stored)

    def test_policy_has_no_way_to_ask_for_text(self):
        self.assertFalse(hasattr(DiffPolicy(), "capture_diffs"))


def _watchdog_saving(path: str, stop: threading.Event) -> dict:
    """A stand-in ``watchdog`` that reports one save of `path`, then ends the watch,
    so the live driver runs without the optional package."""
    class Observer:
        def schedule(self, handler, root, recursive=False):
            self.handler = handler

        def start(self):
            self.handler.on_any_event(types.SimpleNamespace(
                src_path=path, dest_path="", is_directory=False,
                event_type="modified"))
            stop.set()

        def stop(self):
            pass

        def join(self):
            pass

    events = types.SimpleNamespace(FileSystemEventHandler=object)
    observers = types.SimpleNamespace(Observer=Observer)
    return {"watchdog": types.ModuleType("watchdog"),
            "watchdog.observers": observers, "watchdog.events": events}


class NoDiffOnSave(unittest.TestCase):
    """A file save is recorded by name; only commits are read for a digest."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.proj = self.root / "proj"
        (self.proj / ".git").mkdir(parents=True)
        (self.proj / "a.py").write_text("x = 1\n", encoding="utf-8")
        self.policy = DiffPolicy(diff_digest=True)
        self.bus = EventBus(self.root / "events", Allowlist([str(self.proj)]),
                            diff_policy=self.policy,
                            store=Database(self.root / DB_NAME))
        self.addCleanup(self.bus.close)

    def _stored(self) -> list[dict]:
        self.bus.close()
        return [e for day in captured_days(self.root / "events")
                for e in read_captured(day)[0]]

    def test_a_save_starts_no_git_diff_and_has_no_digest(self):
        started = []

        class FakeProc:
            def __init__(self, argv, **_kw):
                started.append(argv)
                self.stdout = io.BytesIO(DIFF.encode())

            def kill(self):
                pass

            def wait(self, timeout=None):
                return 0

        stop = threading.Event()
        spec = next(s for s in capture.build_sources(
            {}, [str(self.proj)], idle_fn=lambda: 0.0, diff_policy=self.policy)
            if s.name == "fs_git")
        # Windows keeps temp folders under AppData, which the watcher skips.
        with mock.patch.object(fs_git, "_NOISE_DIR_PARTS",
                               fs_git._NOISE_DIR_PARTS - {"appdata"}), \
                mock.patch.dict(sys.modules,
                             _watchdog_saving(str(self.proj / "a.py"), stop)), \
                mock.patch("throughlog.generated.GitIgnoreOracle",
                           lambda: lambda _p: False), \
                mock.patch.object(subprocess, "Popen", FakeProc):
            spec.run(self.bus, stop)
        [event] = self._stored()
        self.assertEqual(started, [])
        self.assertNotIn("diff_digest", event["payload"])

    def test_a_commit_still_gets_its_digest(self):
        repo = str(self.proj)
        log = (gitlog._REC + gitlog._FLD.join(
            ["ab" * 20, "Someone", "s@example.com", "2026-08-08T11:00:00+03:00",
             "add a name"]) + "\na.py")
        tracker = fs_git.CommitTracker()
        tracker.bootstrap(repo, "2026-08-08T12:00:00+03:00")
        fs_git.poll_commits_once(
            self.bus, [repo], tracker, policy=self.policy,
            runner=lambda argv: log if "log" in argv else DIFF,
            now="2026-08-08T12:00:00+03:00")
        [event] = self._stored()
        self.assertEqual(event["payload"]["diff_digest"]["files"][0]["path"], "a.py")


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


class NoGitHubDownload(unittest.TestCase):
    def test_no_pull_command(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            cli.build_parser().parse_args(["pull"])

    def test_a_downloaded_commit_still_loads(self):
        old = make_event("AGENT_REPORT", kind="remote", adapter="github_pull",
                         identity="github:someone",
                         payload={"repo": "github.com/example/demo",
                                  "summary": "commit abc1234: made up"}).to_dict()
        self.assertEqual(NormalizedEvent.from_dict(old).source.adapter, "github_pull")


if __name__ == "__main__":
    unittest.main()
