"""Text a model wrote is replaced only by newer text a model wrote."""

from __future__ import annotations

import io
import json
import re
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from throughlog import cli, synthesize
from throughlog.llm.client import LLMError
from throughlog.llm.prompts import DAILY_SEP
from tests.test_catch_up import LAST, PROJECTS, _Home, _Model
from tests.test_synthesize import focus

WEEK = "2026-W25"


class Fixed:
    """A model with one answer, or one failure."""

    leaves_computer = False

    def __init__(self, reply):
        self.reply = reply

    def chat(self, *_a, **_kw):
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply


class PeriodSummary(_Home):
    def setUp(self):
        super().setUp()
        self.settings["summary_cadence"] = "weekly"
        self.file = self.journal / "summaries" / f"{WEEK}.md"
        self.capture(LAST)

    @property
    def text(self) -> str:
        return self.file.read_text(encoding="utf-8")

    def owed(self) -> dict:
        path = self.journal / ".catch_up.json"
        return json.loads(path.read_text(encoding="utf-8"))["periods"] if path.exists() else {}

    def test_a_failed_run_keeps_it_and_a_later_run_writes_it_again(self):
        self.synthesize(_Model())
        written = self.text
        self.assertNotIn("### Sessions", written)
        self.capture(LAST, n=2)
        self.synthesize(_Model("*"))
        self.assertEqual(self.text, written)
        self.assertEqual(self.owed(), {WEEK: "week"})
        # No other day waits, so only the summary brings the run back.
        self.file.write_text("Older text.", encoding="utf-8")
        self.synthesize(_Model())
        self.assertNotEqual(self.text, "Older text.")
        self.assertEqual(self.owed(), {})

    def test_an_owed_summary_is_written_when_nothing_else_is_new(self):
        self.synthesize(_Model())
        self.file.write_text("Older text.", encoding="utf-8")
        (self.journal / ".catch_up.json").write_text(
            json.dumps({"periods": {WEEK: "week"}}), encoding="utf-8")
        self.synthesize(_Model())
        self.assertNotEqual(self.text, "Older text.")
        self.assertEqual(self.owed(), {})

    def test_a_run_without_a_model_keeps_it(self):
        self.synthesize(_Model())
        written = self.text
        self.capture(LAST, n=2)
        self.synthesize(None)
        self.assertEqual(self.text, written)
        self.assertEqual(self.owed(), {WEEK: "week"})

    def test_without_a_model_the_list_of_an_earlier_run_is_brought_up_to_date(self):
        self.synthesize(None)
        self.assertNotIn(f"parser work {LAST} 1", self.text)
        self.capture(LAST, n=2)
        self.synthesize(None)
        self.assertIn(f"parser work {LAST} 1", self.text)
        self.assertEqual(self.owed(), {})

    def test_a_week_of_untracked_projects_only_is_not_owed(self):
        self.synthesize(_Model())
        written = self.text

        class Cloud(Fixed):
            leaves_computer = True
        got = synthesize.refresh_period_summary(self.journal, WEEK, "week",
                                                client=Cloud("Never asked."), projects=[])
        self.assertEqual((got.kept, got.owed, got.error), (True, False, None))
        self.assertEqual(self.text, written)
        # The project list could not be read: that may be over tomorrow.
        got = synthesize.refresh_period_summary(self.journal, WEEK, "week",
                                                client=Cloud("Never asked."), projects=None)
        self.assertTrue(got.owed)

    def _summarize(self, client) -> str:
        out = io.StringIO()
        with mock.patch.object(cli, "build_client", return_value=client), \
                mock.patch.object(cli, "load_config", return_value={}), \
                mock.patch("throughlog.config.registered_projects", return_value=PROJECTS), \
                redirect_stdout(out):
            self.assertEqual(cli.main(["summarize", "--week", "--date", LAST, "--journal-dir",
                                       str(self.journal)]), 0)
        return out.getvalue()

    def test_the_command_keeps_it_and_says_so(self):
        self.synthesize(_Model())
        written = self.text
        for client in (Fixed(LLMError("HTTP 500")), None):
            said = self._summarize(client)
            self.assertEqual(self.text, written)
            self.assertIn("kept", said)
            self.assertNotIn("wrote", said)
            self.assertEqual(self.owed(), {WEEK: "week"})
        self.assertIn("wrote", self._summarize(Fixed("New text.")))
        self.assertIn("New text.", self.text)
        self.assertEqual(self.owed(), {})


class OneRun(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def _run(self, reply, *events):
        return synthesize.run(list(events), PROJECTS, journal_dir=self.dir,
                              client=Fixed(reply), today="2026-06-21")

    def _overview(self) -> str:
        return (self.dir / "project_logger" / "overview.md").read_text(encoding="utf-8")

    def test_a_reply_without_an_overview_keeps_the_old_one(self):
        self._run(f"# Logger\n\nWhat it is.\n{DAILY_SEP}\nDay one.", focus("parser a", pid="logger"))
        for reply in (f"\n{DAILY_SEP}\nDay two.", "  \n"):
            res = self._run(reply, focus("parser a", pid="logger"), focus("parser b", pid="logger"))
            self.assertIn("What it is.", self._overview())
            self.assertIn("no overview", " ".join(res.problems))
        self.assertIn("Day two.", (self.dir / "daily.md").read_text(encoding="utf-8"))

    def test_a_run_over_an_older_day_leaves_todays_paragraph(self):
        old = focus("parser old", pid="logger", ts="2026-06-10T09:00:00")
        new = focus("parser new", pid="logger", ts="2026-06-21T09:00:00")
        self._run(f"# L\n{DAILY_SEP}\nToday.", new)
        self._run(f"# L\n{DAILY_SEP}\nLong ago.", old)
        text = (self.dir / "daily.md").read_text(encoding="utf-8")
        self.assertIn("Today.", text)
        self.assertNotIn("Long ago.", text)

    def test_the_daily_feed_has_a_day_once(self):
        (self.dir / "daily.md").write_text(
            "## 2026-06-20\n\n**logger** — Yesterday.\n\n---\n", encoding="utf-8")
        a, b, c = (focus(f"parser {n}", pid="logger") for n in "abc")
        self._run(f"# L\n{DAILY_SEP}\nMorning.", a, focus("review", pid="shoes"))
        self._run(f"# L\n{DAILY_SEP}\nEvening.\n\nSecond part.", a, b)
        self._run(f"# L\n{DAILY_SEP}\nNight.", a, b, c)
        text = (self.dir / "daily.md").read_text(encoding="utf-8")
        self.assertEqual(re.findall(r"(?m)^## .*", text), ["## 2026-06-21", "## 2026-06-20"])
        self.assertIn("**logger** — Night.", text)
        self.assertIn("**shoes** — Morning.", text)          # not in the later runs
        self.assertNotIn("Second part.", text)
        self.assertIn("Yesterday.", text)
        self.assertEqual(text.count("---"), 2)


if __name__ == "__main__":
    unittest.main()
