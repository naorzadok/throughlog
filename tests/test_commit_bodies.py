"""The reason behind a commit is usually in its body, not its subject line."""

from __future__ import annotations

import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from throughlog import cli
from throughlog import journal_view as jv
from throughlog import synthesize as syn
from throughlog.privacy.diff_policy import DiffPolicy
from throughlog.privacy.allowlist import Allowlist
from throughlog.privacy.gate import gate
from throughlog.privacy.redactors import normalize_home_paths
from throughlog.schema import GIT_COMMIT, make_event
from throughlog.synthesize import SynthesisOptions, build_archive_section, summarize_event
from tests.test_synthesize import TS, TieredFake, attributed

REASON = "The old limit dropped the last hour of every day."


def commit(body, pid="logger"):
    return attributed(make_event(
        GIT_COMMIT, kind="os", adapter="fs_git", ts_wall=TS,
        payload={"message": "Raise the limit", "repo": "logger", "body": body}), pid)


class CommitBodies(unittest.TestCase):
    def setUp(self):
        self.out = Path(tempfile.mkdtemp(prefix="tl_bodies_"))
        self.addCleanup(shutil.rmtree, self.out, ignore_errors=True)

    def _run(self, ev, **kw):
        fake = TieredFake("Raised the limit because the last hour was being lost.")
        # The pipeline attributes from the registry, so the repo has to be a known path.
        ev.payload["repo"] = normalize_home_paths(str(self.out))
        projects = [{"id": "logger", "name": "Logger", "signals": {"paths": [str(self.out)]}}]
        cli.run_pipeline([ev], projects, journal_dir=self.out, client=fake,
                         today="2026-06-21", options=SynthesisOptions(write_entries=True), **kw)
        archive = (self.out / "project_logger" / "archive.md").read_text(encoding="utf-8")
        return "\n".join(user for _, user in fake.sent), archive

    def test_the_body_reaches_the_prompt_and_the_archive(self):
        prompt, archive = self._run(commit(REASON))
        self.assertIn(REASON, prompt)
        self.assertIn(REASON, archive)

    def test_switched_off_it_reaches_neither(self):
        prompt, archive = self._run(commit(REASON), use_commit_bodies=False)
        self.assertIn("Raise the limit", prompt)
        self.assertNotIn(REASON, prompt)
        self.assertNotIn(REASON, archive)

    def test_a_secret_in_the_body_reaches_neither(self):
        secret = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
        ev = commit(f"{REASON}\nUsed {secret} to test.")
        ev.payload["repo"] = str(self.out)
        gated = gate(ev, Allowlist([str(self.out)]), DiffPolicy(commit_body=True))
        gated = getattr(gated, "event", gated)
        self.assertIn(REASON, gated.payload["body"])
        prompt, archive = self._run(gated)
        self.assertIn(REASON, prompt)
        self.assertNotIn(secret, prompt)
        self.assertNotIn(secret, archive)

    def test_a_heading_or_list_in_the_body_stays_part_of_the_commit(self):
        ev = commit("## 2020-01-01\n### Commits\n- one\n- two")
        section = build_archive_section("2026-06-21", [ev])
        days = [d for d in jv.parse_document(section).sections]
        self.assertEqual(len(days), 1)
        self.assertNotIn("\n## 2020-01-01", section)
        plain = build_archive_section("2026-06-21", [commit("")])
        self.assertEqual(section.count("\n- "), plain.count("\n- "))

    def test_trailers_and_blank_lines_are_left_out(self):
        text = summarize_event(commit(f"{REASON}\n\nCo-Authored-By: Someone <x@example.com>"))
        self.assertIn(REASON, text)
        self.assertNotIn("Co-Authored", text)

    def test_a_long_body_is_cut_for_the_prompt_only(self):
        body = "\n".join(f"reason number {i}" for i in range(300))
        ev = commit(body)
        self.assertLess(len(summarize_event(ev)), syn._PROMPT_BODY_CHARS * 2)
        self.assertIn("…", summarize_event(ev))
        self.assertIn("reason number 299", build_archive_section("2026-06-21", [ev]))

    def test_no_body_leaves_one_line(self):
        self.assertNotIn("\n", summarize_event(commit("")))


if __name__ == "__main__":
    unittest.main()
