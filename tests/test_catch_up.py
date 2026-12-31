"""A day the run missed is written later, once, and never as if it were today.

An automatic run covers the last few captured days. Whatever failed or was skipped
before that used to stay unwritten for good."""

from __future__ import annotations

import functools
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from throughlog import catchup, cli, daystatus, synthesize, synthrun
from throughlog.llm.client import LLMError
from throughlog.llm.prompts import DAILY_SEP, ENTRY_SYSTEM
from tests.test_synthesize import PROJECTS as BASE_PROJECTS, TieredFake, focus

OLD = ("20260601", "20260602", "20260603", "20260604", "20260605")
LAST = "20260621"
ENTRY = "Reworked the parser so malformed rows are reported instead of dropped."
OVERVIEW = "# Logger\n\n## Current State\nWritten from the latest day.\n"


# The titles match a project, as attributed ones do: any other leaves the journal.
PROJECTS = [{**p, "signals": {"keywords": ["parser"]}} if p["id"] == "logger" else p
            for p in BASE_PROJECTS]


@functools.cache                # one identity per day: a new event id is a changed day
def _work(day, pid="logger", n=0):
    ts = f"{day[:4]}-{day[4:6]}-{day[6:]}T10:0{n}:00+03:00"
    return focus(f"parser work {day} {n}", pid=pid, ts=ts)


class _Model(TieredFake):
    """Writes prose, except for the days named (``*`` = always down)."""

    def __init__(self, *bad):
        super().__init__(ENTRY, OVERVIEW + DAILY_SEP + "\nThe day in brief.")
        self.bad, self.asked, self.failed, self.calls = bad, [], 0, 0

    def chat(self, system, user, **kw):
        self.calls += 1
        day = ""
        if system == ENTRY_SYSTEM:
            # the day's own events are the last thing in the prompt; background is before
            day = max((*OLD, LAST), key=lambda d: user.rfind(f"parser work {d}"))
            self.asked.append(day)
        if "*" in self.bad or day in self.bad:
            self.failed += 1
            raise LLMError("HTTP 429: rate limited")
        return super().chat(system, user, **kw)

    def metrics_summary(self):
        return {"calls": self.calls, "degraded": self.failed, "fallbacks": 0,
                "total_tokens": 0, "prompt_tokens": 0, "completion_tokens": 0,
                "latency_sec": 0.0, "retries": 0, "hosts": {}, "egressed": False}


class _Home(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.events = self.tmp / "data" / "events"
        self.events.mkdir(parents=True)
        self.journal = self.tmp / "journal"
        self.project = self.journal / "project_logger"
        self.settings = {"write_entries": True, "entry_batch": "day", "run_window_days": 1}
        self.said: list[str] = []

    def capture(self, *days, pid="logger", n=1):
        for d in days:
            (self.events / f"{d}.jsonl").write_text(
                "".join(_work(d, pid, i).to_json() + "\n" for i in range(n)), encoding="utf-8")

    def synthesize(self, client, *flags):
        (self.tmp / "config.json").write_text("{}", encoding="utf-8")
        cfg = {"paths": {"data_dir": str(self.tmp / "data"),
                         "journal_dir": str(self.journal)}, "synthesis": self.settings}
        self.said = []
        with mock.patch.object(cli, "BASE_DIR", self.tmp), \
                mock.patch.object(cli, "load_config", return_value=cfg), \
                mock.patch.object(cli, "load_projects", return_value=PROJECTS), \
                mock.patch.object(cli, "build_client", return_value=client), \
                mock.patch.object(cli, "categorize_events", side_effect=lambda ev, *a, **k: ev), \
                mock.patch("builtins.print",
                           side_effect=lambda *a, **k: self.said.append(" ".join(map(str, a)))):
            code = cli.main(["synthesize", *flags])
        self.assertEqual(code, 0, self.said)
        return synthrun.read_status(self.tmp / "data")

    def statuses(self):
        return {d: r["status"] for d, r in daystatus.load(self.journal).items()}

    def entries(self):
        return "".join(p.read_text(encoding="utf-8")
                       for p in sorted((self.project / "entries").glob("*.md")))

    def on_disk(self, day, body):
        path = self.project / "entries" / f"{day[:4]}-{day[4:6]}.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as f:
            f.write(f"\n---\n## {day[:4]}-{day[4:6]}-{day[6:]}\n\n{body}\n")


class CutOff(_Home):
    """A run that ends early leaves the day's mark behind, and asks for nothing twice."""

    def database(self, *days):
        from throughlog import store
        with store.Database(self.tmp / "data" / store.DB_NAME) as db:
            db.write_events([_work(d).to_dict() for d in days])

    def test_a_finished_day_is_not_asked_for_again(self):
        self.database(OLD[0], LAST)
        self.synthesize(_Model())
        with mock.patch.object(synthesize, "_project_archive", side_effect=KeyboardInterrupt), \
                self.assertRaises(KeyboardInterrupt):
            self.synthesize(_Model())
        again = _Model()
        self.synthesize(again)
        self.assertEqual(again.asked, [])
        self.assertEqual(set(self.statuses().values()), {"written"})

    def test_a_day_cut_off_before_its_entry_is_asked_for_once(self):
        self.database(LAST)
        with mock.patch.object(synthesize, "synthesize_project", side_effect=KeyboardInterrupt), \
                self.assertRaises(KeyboardInterrupt):
            self.synthesize(_Model())
        first, second = _Model(), _Model()
        self.synthesize(first)
        self.synthesize(second)
        self.assertEqual((first.asked, second.asked), ([LAST], []))

    def test_an_older_day_that_fails_keeps_the_mark_of_what_was_written(self):
        self.database(OLD[0], LAST)
        real = synthesize.synthesize_project

        def fails(project, events, *args, **kw):
            if kw.get("entries_only"):
                raise RuntimeError("no luck")
            return real(project, events, *args, **kw)
        with mock.patch.object(synthesize, "synthesize_project", side_effect=fails):
            self.synthesize(_Model())
        record = daystatus.load(self.journal)[OLD[0]]
        self.assertEqual(record["status"], "failed")
        self.assertTrue(record.get("database"))

    def test_an_entry_from_before_records_is_still_recognised(self):
        self.database(OLD[0], LAST)
        self.on_disk(OLD[0], "Prose that is there already.")
        daystatus.save(self.journal, {OLD[0]: {"database": "a1"}})
        catchup.adopt_existing(self.journal, {OLD[0]})
        record = daystatus.load(self.journal)[OLD[0]]
        self.assertEqual((record.get("status"), record["database"]), ("written", "a1"))


class AMissedDay(_Home):
    def test_is_written_once_and_the_overview_stays_about_now(self):
        self.capture(OLD[0], LAST)
        model = _Model()
        self.synthesize(model)
        self.assertEqual(self.statuses(), {OLD[0]: "written", LAST: "written"})
        self.assertEqual(sorted(model.asked), [OLD[0], LAST])
        self.assertIn("## 2026-06-01", self.entries())
        self.assertIn("## 2026-06-01", (self.project / "archive.md").read_text(encoding="utf-8"))
        self.assertEqual(model.overview_calls, 2)       # the overview and the daily summary
        self.assertEqual((self.project / "overview.md").read_text(encoding="utf-8").strip(),
                         OVERVIEW.strip())
        daily = (self.journal / "daily.md").read_text(encoding="utf-8")
        self.assertEqual(daily.count("The day in brief."), 1)

        again = _Model()
        self.synthesize(again)
        self.assertEqual(again.asked, [])

    def test_a_few_at_a_time_newest_first(self):
        self.capture(*OLD, LAST)
        model = _Model()
        self.synthesize(model)
        self.assertEqual(model.asked, [LAST, OLD[4], OLD[3], OLD[2]])
        self.assertTrue(any("2 still waiting" in s for s in self.said), self.said)
        self.synthesize(_Model())
        self.assertEqual(set(self.statuses().values()), {"written"})

    def test_a_day_without_tracked_work_uses_no_place(self):
        self.settings["catch_up_days"] = 1
        self.capture(OLD[4], pid=None)
        self.capture(OLD[0], LAST)
        self.synthesize(_Model())
        self.assertEqual(self.statuses()[OLD[4]], "facts only")
        self.assertEqual(self.statuses()[OLD[0]], "written")

    def test_a_failed_day_is_tried_again_and_does_not_block_others(self):
        self.settings["catch_up_days"] = 1
        self.capture(OLD[0], OLD[1], LAST)
        self.synthesize(_Model(OLD[1]))
        self.assertEqual(self.statuses()[OLD[1]], "failed")
        self.synthesize(_Model(OLD[1]))
        self.assertEqual(self.statuses()[OLD[0]], "written")
        self.synthesize(_Model())
        self.assertEqual(self.statuses()[OLD[1]], "written")

    def test_events_added_later_reopen_the_day(self):
        self.capture(OLD[0], LAST)
        self.synthesize(_Model())
        self.capture(OLD[0], n=2)
        model = _Model()
        self.synthesize(model)
        self.assertEqual(model.asked, [OLD[0]])

    def test_a_failed_retry_keeps_the_prose_already_there(self):
        self.capture(OLD[0], LAST)
        self.synthesize(_Model())
        self.capture(OLD[0], n=2)
        self.synthesize(_Model(OLD[0]))
        self.assertEqual(self.entries().count(ENTRY), 2)
        self.assertEqual(self.statuses()[OLD[0]], "failed")


class WhenTheModelIsNotThere(_Home):
    def test_it_stops_asking_after_two_failures_and_still_saves_the_rest(self):
        self.settings["catch_up_days"] = 5
        self.capture(*OLD, LAST)
        model = _Model(*OLD)
        status = self.synthesize(model)
        self.assertEqual(model.asked, [LAST, OLD[4], OLD[3]])
        self.assertEqual(status["state"], "incomplete")
        archive = (self.project / "archive.md").read_text(encoding="utf-8")
        for d in OLD:
            self.assertIn(f"## 2026-06-{d[6:]}", archive)
        self.assertEqual(daystatus.load(self.journal)[OLD[0]]["reason"], catchup.MODEL_DOWN)

    def test_a_main_run_that_failed_is_not_followed_by_more_requests(self):
        self.capture(*OLD, LAST)
        model = _Model("*")
        self.synthesize(model)
        self.assertEqual(set(model.asked), {LAST})
        self.synthesize(_Model())
        self.assertEqual(list(self.statuses().values()).count("written"), 4)

    def test_without_a_model_days_are_saved_once_then_written_when_there_is_one(self):
        self.capture(OLD[0], LAST)
        self.synthesize(None)
        self.assertEqual(self.statuses()[OLD[0]], "facts only")
        self.synthesize(None)
        self.assertFalse(any("missed days" in s for s in self.said), self.said)
        self.synthesize(_Model())
        self.assertEqual(self.statuses()[OLD[0]], "written")

    def test_one_broken_day_does_not_fail_the_run(self):
        self.capture(OLD[0], OLD[1], LAST)
        real = cli.gather_events

        def gather(paths, *rest):
            if [p.stem for p in paths] == [OLD[1]]:
                raise RuntimeError("cannot read")
            return real(paths, *rest)
        with mock.patch.object(cli, "gather_events", side_effect=gather):
            self.synthesize(_Model())
        self.assertEqual(self.statuses(),
                         {OLD[0]: "written", OLD[1]: "failed", LAST: "written"})


class WhatIsLeftAlone(_Home):
    def test_runs_that_name_their_days_do_not_go_back(self):
        for flags in (("--days", "1"), ("--date", LAST), ("--days", "1", "--redo")):
            with self.subTest(flags=flags):
                self.capture(OLD[0], LAST)
                self.synthesize(_Model(), *flags)
                self.assertNotIn(OLD[0], self.statuses())

    def test_a_result_that_cannot_be_saved_is_said_once(self):
        self.capture(*OLD[:3], LAST)
        with mock.patch.object(daystatus, "change", return_value=False):
            self.synthesize(_Model())
        self.assertIn(OLD[0], self.entries().replace("-", ""))
        self.assertEqual(sum(daystatus.NOT_SAVED in line for line in self.said), 1)

    def test_it_can_be_switched_off(self):
        self.settings["catch_up_days"] = 0
        self.capture(OLD[0], LAST)
        self.synthesize(_Model())
        self.assertNotIn(OLD[0], self.statuses())

    def test_a_journal_older_than_the_status_file_is_not_paid_for_again(self):
        self.capture(*OLD[:3], LAST)
        self.on_disk(OLD[0], "### Parser\nFinished the reader.")
        self.on_disk(OLD[1], "### Files changed: 2\n- a.py\n- b.py")
        before = self.entries()
        model = _Model()
        self.synthesize(model)
        self.assertEqual(sorted(model.asked), [OLD[2], LAST])
        self.assertEqual(self.statuses()[OLD[0]], "written")
        self.assertEqual(daystatus.load(self.journal)[OLD[1]]["reason"], catchup.OLD_RAW)
        for line in before.splitlines():
            self.assertIn(line, self.entries())

    def test_settings_that_make_no_sense_take_the_default(self):
        for value, want in ((0, 0), (5, 5), ("2", 2), (-1, 3), ("x", 3), (None, 3)):
            self.assertEqual(synthrun.catch_up_days({"synthesis": {"catch_up_days": value}}), want)
        self.assertEqual(synthrun.catch_up_days({}), 3)


class SummariesThatIncludeTheDay(_Home):
    PERIOD = "2026-06"

    def setUp(self):
        super().setUp()
        self.settings["summary_cadence"] = "monthly"
        self.summary = self.journal / "summaries" / f"{self.PERIOD}.md"
        self.calls = []

    def rebuild(self, client, reply=("Rebuilt by the model.", None)):
        def fake(journal_dir, pk, gran, *, client, projects):
            self.calls.append((pk, client is not None))
            return reply if client is not None else ("raw list", None)
        with mock.patch.object(catchup.synthesize, "summarize_period", side_effect=fake):
            return catchup.run(
                {OLD[0]: self.events / f"{OLD[0]}.jsonl"}, journal_dir=self.journal,
                client=client, options=SimpleNamespace(
                    summary_cadence="monthly", write_entries=True),
                limit=3, model_ok=True, run_day=self.one_day,
                total=SimpleNamespace(days_written=0, days_skipped=0, days_failed=0,
                                      days_facts_only=0, problems=[], partial=[],
                                      summaries=[]))

    def one_day(self, path, sizes, client):
        status = ("written", "") if client else ("facts only", daystatus.NO_MODEL)
        catchup._record(self.journal, path.stem, daystatus.updated(
            None, {"logger": status}, tried=bool(client), size=sizes[path.stem]))
        return SimpleNamespace(days_written=1, days_skipped=0, days_failed=0,
                               days_facts_only=0, problems=[], partial=[],
                               projects=["logger"], changed=True)

    def existing(self):
        self.capture(OLD[0])
        self.summary.parent.mkdir(parents=True)
        self.summary.write_text("Written by the model.", encoding="utf-8")

    def owed(self):
        path = self.journal / catchup.STATE_FILE
        return json.loads(path.read_text(encoding="utf-8"))["periods"]

    def test_are_rebuilt_once(self):
        self.existing()
        self.rebuild(_Model())
        self.assertIn("Rebuilt by the model.", self.summary.read_text(encoding="utf-8"))
        self.rebuild(_Model())
        self.assertEqual(self.calls, [(self.PERIOD, True)])

    def test_are_left_alone_when_the_visit_wrote_nothing(self):
        self.capture(OLD[0], LAST)
        real = synthesize.run

        def unsorted(events, *a, **how):        # one window the model never sorts
            return real(events, *a, **{**how, "unsorted": {
                e.event_id for e in events if e.ts_wall.startswith("2026-06-01")}})
        built = []
        with mock.patch.object(synthesize, "run", side_effect=unsorted), \
                mock.patch.object(synthesize, "summarize_period", side_effect=lambda *a, **k:
                                  built.append(a[1]) or ("Written by the model.", None)):
            self.synthesize(_Model())
            self.assertEqual(self.statuses()[OLD[0]], "failed")
            first, text = len(built), self.entries()
            self.synthesize(_Model())
            self.assertEqual(daystatus.load(self.journal)[OLD[0]]["attempts"], 2)
            self.assertEqual((self.entries(), self.owed()), (text, {}))
            quiet = len(built) - first
            self.capture(OLD[0], n=2)
            self.synthesize(_Model())
        self.assertEqual((first > 1, quiet), (True, 0))
        self.assertGreater(len(built), first)

    def test_keep_their_text_until_a_model_can_rewrite_them(self):
        self.existing()
        self.rebuild(None)
        self.assertEqual(self.summary.read_text(encoding="utf-8"), "Written by the model.")
        self.rebuild(_Model(), ("raw list", "HTTP 429"))
        self.assertEqual(self.summary.read_text(encoding="utf-8"), "Written by the model.")
        self.assertEqual(self.owed(), {self.PERIOD: "month"})
        self.rebuild(_Model())
        self.assertIn("Rebuilt", self.summary.read_text(encoding="utf-8"))
        self.assertEqual(self.owed(), {})


if __name__ == "__main__":
    unittest.main()
