import json
import os
import sys
import tempfile
import unittest
from unittest import mock
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from throughlog import capture
from throughlog import config as cfgmod
from throughlog.agent_sdk import AgentReporter, build_report
from throughlog.schema import validate, AGENT_REPORT
from throughlog.sources.agent_ingest import ingest_report, ingest_drop_folder
from throughlog.categorize import categorize_events


# --------------------------------------------------------------------------- #
# build_report — pure, always schema-valid
# --------------------------------------------------------------------------- #
class BuildReport(unittest.TestCase):
    def test_report_is_schema_valid(self):
        rep = build_report(summary="did a thing", identity="agent:ci",
                           tool="ci", repo="github.com/me/repo",
                           files=["a.py"], project="repo")
        # validate() expects a trust field default; ingest sets it, but the raw
        # report omits it (defaults to "validated"), which validate accepts.
        self.assertEqual(validate({**rep, "trust": "validated"}), [])
        self.assertEqual(rep["type"], AGENT_REPORT)
        self.assertEqual(rep["source"]["kind"], "agent")
        self.assertEqual(rep["source"]["adapter"], "ci")
        self.assertEqual(rep["payload"]["summary"], "did a thing")
        self.assertEqual(rep["payload"]["files"], ["a.py"])
        self.assertEqual(rep["payload"]["repo"], "github.com/me/repo")
        self.assertEqual(rep["payload"]["project_hint"], "repo")

    def test_minimal_report_valid(self):
        rep = build_report(summary="s", identity="agent:x")
        self.assertEqual(validate({**rep, "trust": "validated"}), [])
        self.assertEqual(rep["source"]["adapter"], "agent_sdk")   # default


# --------------------------------------------------------------------------- #
# The wedge end-to-end: build -> ingest -> categorize -> a project
# --------------------------------------------------------------------------- #
class WedgeRoundTrip(unittest.TestCase):
    def test_built_report_ingests_validated_and_attributes(self):
        rep = build_report(summary="opened a PR refactoring the parser",
                           identity="agent:claude-code", tool="claude-code",
                           repo="github.com/acme/acme-api")
        ev = ingest_report(rep)
        self.assertEqual(ev.trust, "validated")
        self.assertEqual(ev.type, AGENT_REPORT)

        projects = [{"id": "acme-api", "status": "active",
                     "signals": {"git_remotes": ["github.com/acme/acme-api"]}}]
        categorize_events([ev], projects)
        self.assertEqual(ev.attribution.project_id, "acme-api")
        self.assertEqual(ev.attribution.method, "signal_git")


# --------------------------------------------------------------------------- #
# Transport
# --------------------------------------------------------------------------- #
class Transport(unittest.TestCase):
    """The only way out of the SDK is a file in the local report folder."""

    def test_a_report_lands_in_the_folder_and_is_ingestable(self):
        with tempfile.TemporaryDirectory() as d:
            drop = Path(d) / "agent_drop"
            res = AgentReporter(identity="agent:x", drop_dir=drop).report(
                "dropped work", repo="github.com/me/r")
            self.assertTrue(res.ok)
            self.assertEqual(list(drop.iterdir()), [Path(res.path)])   # no temp left

            collected = []
            ingest_drop_folder(type("E", (), {"emit": lambda s, e: collected.append(e)})(),
                               drop)
            [ev] = collected
            self.assertEqual(ev.trust, "validated")
            self.assertEqual(ev.payload["summary"], "dropped work")

    def test_an_unwritable_folder_is_reported_not_raised(self):
        with tempfile.TemporaryDirectory() as d:
            blocker = Path(d) / "a_file"
            blocker.write_text("x", encoding="utf-8")
            res = AgentReporter(identity="agent:x", drop_dir=blocker).report("hi")
            self.assertFalse(res.ok)
            self.assertIsNone(res.path)
            self.assertTrue(res.error)

    def test_the_default_folder_is_the_one_capture_watches(self):
        # An environment variable must not move the reports: capture would not
        # follow it, and they would be written but never read.
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            config_path = root / "config.json"
            config_path.write_text(
                json.dumps({"paths": {"data_dir": str(root / "store")}}), encoding="utf-8")
            with mock.patch.object(cfgmod, "CONFIG_PATH", config_path), \
                    mock.patch.object(cfgmod, "PROJECTS_PATH", root / "projects.json"), \
                    mock.patch.dict(os.environ, {"TL_DROP_DIR": str(root / "elsewhere")}), \
                    mock.patch.object(capture, "build_sources",
                                      wraps=capture.build_sources) as build:
                capture.build_runtime()
                res = AgentReporter(identity="agent:x").report("hi")
            self.assertTrue(res.ok, res.error)
            watched = Path(build.call_args.kwargs["agent_drop_dir"])
            self.assertEqual(Path(res.path).parent, watched)
            self.assertEqual(watched, root / "store" / "agent_drop")

class DefaultFolder(unittest.TestCase):
    def test_a_report_without_a_folder_names_the_current_one(self):
        with tempfile.TemporaryDirectory() as d:
            AgentReporter(identity="agent:x", drop_dir=d).report("did it")
            f, = Path(d).glob("*.json")
            self.assertEqual(json.loads(f.read_text("utf-8"))["payload"]["repo"], os.getcwd())


if __name__ == "__main__":
    unittest.main()
