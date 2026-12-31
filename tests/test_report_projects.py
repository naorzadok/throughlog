"""Agent reports obey the project list like every other source.

A report used to be stored whatever folder it came from, so an agent working in a
private folder wrote its prompt summary into the journal's data. These tests plant a
word in such a report and search every file ThroughLog keeps for it.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from throughlog import config as cfgmod, store
from throughlog.bus import EventBus
from throughlog.capture import ThreadSafeEmitter
from throughlog.privacy.allowlist import Allowlist
from throughlog.privacy.gate import Dropped, gate
from throughlog.schema import FOCUS_SESSION, NARRATION
from throughlog.sources.agent_ingest import ingest_drop_folder, ingest_report

NOW = "2026-06-24T10:00:00"
SECRET = "zebrafish-merger"


def report(**payload) -> dict:
    return {"schema_version": 2, "type": "AGENT_REPORT", "ts_wall": NOW,
            "source": {"kind": "agent", "adapter": "claude-code",
                       "identity": "agent:claude-code"},
            "payload": {"summary": f"worked on {SECRET}", **payload}}


def bytes_holding(root: Path, text: str) -> list[str]:
    """Every file under ``root`` with ``text`` anywhere in its raw bytes."""
    needles = (text.encode("utf-8"), text.encode("utf-16-le"))
    return [str(p) for p in root.rglob("*") if p.is_file()
            and any(n in p.read_bytes() for n in needles)]


class GateRule(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.tracked = self.root / "tracked"
        self.other = self.root / "other"
        self.allow = Allowlist([self.tracked], remotes=["github.com/me/app"])

    def gated(self, raw):
        return gate(ingest_report(raw, now=NOW), self.allow)

    def test_folders(self):
        t, o = str(self.tracked), str(self.other)
        cases = [
            ({"repo": t}, None),
            ({"repo": os.path.join(t, "sub")}, None),
            ({"repo": "github.com/me/app"}, None),
            ({"repo": "https://github.com/Me/app.git"}, None),
            ({"repo": "git@github.com:me/app.git"}, None),
            ({"files": [os.path.join(t, "a.m")]}, None),
            ({"cwd": t}, None),
            ({"repo": o}, "not_in_allowlist"),
            ({"repo": t, "cwd": o}, "not_in_allowlist"),
            ({"repo": "github.com/me/other"}, "not_in_allowlist"),
            ({"repo": "tracked"}, "not_in_allowlist"),
            ({"files": [os.path.join(o, "a.m")]}, "not_in_allowlist"),
            ({"files": ["a.m"]}, "missing_path"),
            ({}, "missing_path"),
            ({"repo": 7}, "not_in_allowlist"),
        ]
        for payload, reason in cases:
            with self.subTest(payload):
                out = self.gated(report(**payload))
                self.assertEqual(getattr(out, "reason", None)
                                 if isinstance(out, Dropped) else None, reason)

    def test_files_outside_the_project_are_left_out(self):
        out = self.gated(report(repo=str(self.tracked), files=[
            "src/a.py", os.path.join(str(self.other), "x.py"), "../other/y.py",
            os.path.join(str(self.tracked), "b.py")]))
        self.assertEqual(len(out.payload["files"]), 2)
        self.assertNotIn("other", json.dumps(out.payload["files"]))

    def test_no_report_marker_is_stored(self):
        out = self.gated(report(repo=str(self.tracked)))
        self.assertFalse([k for k in out.payload if k.startswith("_")])

    def test_a_report_claiming_another_type_is_held_to_the_same_rule(self):
        for etype in (NARRATION, FOCUS_SESSION):
            raw = report(repo=str(self.other))
            raw["type"] = etype
            self.assertIsInstance(self.gated(raw), Dropped)

    def test_a_malformed_report_from_elsewhere_leaves_no_stub(self):
        raw = report(repo=str(self.other))
        del raw["ts_wall"]
        self.assertIsInstance(self.gated(raw), Dropped)
        raw["payload"]["repo"] = str(self.tracked)
        self.assertEqual(self.gated(raw).trust, "rejected")


class NothingLeft(unittest.TestCase):
    def setUp(self):
        self.data = Path(tempfile.mkdtemp())
        self.tracked = self.data.parent / "tracked-project"
        self.drop = self.data / "agent_drop"
        self.done = self.drop / "_processed"
        self.done.mkdir(parents=True)
        self.bus = EventBus(Allowlist([self.tracked]),
                            store=store.Database(self.data / store.DB_NAME))
        self.addCleanup(self.bus.close)

    def drop_file(self, content, name="r.json"):
        (self.drop / name).write_text(json.dumps(content), encoding="utf-8")

    def test_an_untracked_folder_leaves_nothing_anywhere(self):
        self.drop_file(report(repo=str(self.data.parent / "private")))
        ingest_drop_folder(self.bus, self.drop, archive=self.done)
        self.bus.close()
        self.assertEqual(bytes_holding(self.data, SECRET), [])
        self.assertEqual(list(self.drop.rglob("*.json")), [])
        self.assertEqual(self.bus.dropped["not_in_allowlist"], 1)

    def test_a_tracked_folder_is_stored_and_its_file_kept(self):
        self.drop_file(report(repo=str(self.tracked)))
        ingest_drop_folder(self.bus, self.drop, archive=self.done)
        self.assertEqual(self.bus.written, 1)
        self.assertTrue((self.done / "r.json").exists())

    def test_an_unknown_project_list_leaves_nothing(self):
        path = self.data / "projects.json"
        path.write_text("{}", encoding="utf-8")
        with mock.patch.object(cfgmod, "PROJECTS_PATH", path):
            self.bus.allowlist = cfgmod.build_allowlist({}, cfgmod.registered_projects() or [])
        self.drop_file(report(repo=str(self.tracked)))
        ingest_drop_folder(self.bus, self.drop, archive=self.done)
        self.bus.close()
        self.assertEqual(bytes_holding(self.data, SECRET), [])

    def test_a_mixed_file_keeps_only_the_tracked_report(self):
        good = report(repo=str(self.tracked))
        good["payload"]["summary"] = "fine"
        self.drop_file([report(repo=str(self.data.parent / "private")), good])
        ingest_drop_folder(self.bus, self.drop, archive=self.done)
        self.bus.close()
        self.assertEqual(bytes_holding(self.data, SECRET), [])
        [kept] = json.loads((self.done / "r.json").read_text("utf-8"))   # as the gate left it
        self.assertEqual((kept["payload"]["summary"], kept["ts_wall"], kept["source"]["identity"]),
                         ("fine", good["ts_wall"], "agent:claude-code"))

    def test_text_that_names_no_folder_leaves_only_a_stub(self):
        self.drop_file(f"loose text about {SECRET}")
        ingest_drop_folder(self.bus, self.drop, archive=self.done)
        self.bus.close()
        self.assertEqual(self.bus.written, 1)
        self.assertEqual(bytes_holding(self.data, SECRET), [])

    def test_a_report_that_arrives_while_paused_leaves_nothing(self):
        import threading
        paused = threading.Event()
        paused.set()
        self.drop_file(report(repo=str(self.tracked)))
        ingest_drop_folder(ThreadSafeEmitter(self.bus, paused=paused), self.drop,
                           archive=self.done)
        self.assertEqual(bytes_holding(self.data, SECRET), [])


if __name__ == "__main__":
    unittest.main()
