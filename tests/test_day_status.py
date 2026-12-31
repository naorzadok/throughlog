"""Every day has a true, visible result.

For two months every model call failed while the status said "done" with no error. These
tests hold the two promises that fix it: a run whose model failed never reads as done,
and one bad day counts as one bad day."""

from __future__ import annotations

import functools
import shutil
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from throughlog import cli, daystatus, importer, store, synthrun, tray
from throughlog import synthesize as syn
from throughlog.llm.client import LLMError
from throughlog.synthesize import SynthesisOptions
from throughlog.llm.prompts import ENTRY_SYSTEM
from tests.test_synthesize import PROJECTS, TieredFake, focus

DAYS = ("20260619", "20260620", "20260621")
ENTRY = "Reworked the parser so malformed rows are reported instead of dropped."


def _ts(day):
    return f"{day[:4]}-{day[4:6]}-{day[6:]}T10:00:00+03:00"


@functools.cache                # one identity per day: a new event id is a changed day
def _work(day):
    return focus(f"parser work {day}", pid="logger", ts=_ts(day))


class _FailsOn(TieredFake):
    """Refuses to write the days named, and answers everything else."""

    def __init__(self, *bad):
        super().__init__(ENTRY)
        self.bad = [_ts(d)[:10] for d in bad]

    def chat(self, system, user, **kw):
        if system == ENTRY_SYSTEM and any(b in user for b in self.bad):
            raise LLMError("HTTP 429: rate limited")
        return super().chat(system, user, **kw)


class _Metered:
    """The metering `tl synthesize` prints. It reports no failed calls, so a run that is
    marked incomplete was marked by the writer's own record of what went wrong."""

    calls: list = []

    def metrics_summary(self):
        return {"calls": 0, "ok": 0, "degraded": 0, "fallbacks": 0, "prompt_tokens": 0,
                "completion_tokens": 0, "total_tokens": 0, "latency_sec": 0,
                "hosts": [], "egressed": False}


class _Down(_Metered):
    def chat(self, system, user, **kw):
        raise LLMError("HTTP 429: rate limited")


class _Up(_Metered, TieredFake):
    pass


class _Temp(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def run_days(self, client, days=DAYS, *, entries=True, batch="day", **kw):
        opts = SynthesisOptions(write_entries=entries, entry_batch=batch)
        return syn.run([_work(d) for d in days], PROJECTS, journal_dir=self.tmp,
                       client=client, today="2026-06-21", options=opts, **kw)

    def statuses(self):
        return {d: r["status"] for d, r in daystatus.load(self.tmp).items()}


class DayResults(_Temp):
    def test_one_failed_day_of_three_is_one_failure(self):
        res = self.run_days(_FailsOn("20260620"))
        self.assertEqual((res.days_written, res.days_failed, res.days_facts_only), (2, 1, 0))
        self.assertEqual(self.statuses(), {"20260619": "written", "20260620": "failed",
                                           "20260621": "written"})
        self.assertIn("429", daystatus.load(self.tmp)["20260620"]["reason"])

    def test_no_model_is_facts_only_and_not_a_failure(self):
        res = self.run_days(None)
        self.assertEqual((res.days_written, res.days_failed, res.days_facts_only), (0, 0, 3))
        self.assertEqual(set(self.statuses().values()), {"facts only"})
        self.assertEqual(synthrun.model_problems(res, None), (0, None))

    def test_a_failed_day_is_retried_and_then_settles(self):
        self.run_days(_Down())
        self.run_days(_Down())
        self.assertEqual(daystatus.load(self.tmp)["20260620"]["attempts"], 2)
        res = self.run_days(TieredFake(ENTRY))
        self.assertEqual(res.days_written, 3)
        self.assertEqual(set(self.statuses().values()), {"written"})

    def test_a_current_day_keeps_its_result(self):
        self.run_days(TieredFake(ENTRY))
        before = daystatus.load(self.tmp)
        res = self.run_days(TieredFake(ENTRY))
        self.assertEqual((res.days_written, res.days_skipped), (0, 3))
        self.assertEqual(daystatus.load(self.tmp), before)

    def test_switching_entries_on_later_writes_the_days_left_as_facts(self):
        self.run_days(TieredFake(ENTRY), entries=False)
        self.assertEqual(set(self.statuses().values()), {"facts only"})
        client = TieredFake(ENTRY)
        self.run_days(client)
        self.assertEqual(client.entry_calls, 3)
        self.assertEqual(set(self.statuses().values()), {"written"})

    def test_a_stray_event_does_not_make_another_day_look_handled(self):
        self.run_days(None, ("20260620", "20260621"), day_sizes={"20260621": 10})
        self.assertEqual(self.statuses(), {"20260621": "facts only"})

    def test_a_damaged_status_file_is_set_aside_not_fatal(self):
        path = self.tmp / daystatus.STATUS_FILE
        path.write_text("{not json", encoding="utf-8")
        daystatus.before_writing(self.tmp, [self.tmp / "events" / "20260620.jsonl"])
        self.run_days(None)
        self.assertEqual(len(self.statuses()), 3)
        self.assertEqual((self.tmp / (daystatus.STATUS_FILE + ".damaged"))
                         .read_text(encoding="utf-8"), "{not json")


class TwoWriters(unittest.TestCase):
    """A journal run and an import change the same file. Neither undoes the other."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        daystatus.save(self.tmp, {"20260620": {"status": "written", "size": 5}})

    def import_settles(self):
        importer._settle_size(SimpleNamespace(journal=self.tmp, data=self.tmp), "20260620",
                              {"was": 5, "db_size": 9, "size": 5, "imported": 5})

    def a_run_marks(self):
        self.assertTrue(daystatus.change(
            self.tmp, lambda there: daystatus.begin(there, {"20260620": "a1"})))

    def test_whichever_comes_first_the_other_waits(self):
        for first, second in ((self.a_run_marks, self.import_settles),
                              (self.import_settles, self.a_run_marks)):
            with self.subTest(first.__name__):
                daystatus.save(self.tmp, {"20260620": {"status": "written", "size": 5}})
                read, go_on = threading.Event(), threading.Event()
                real = daystatus.safejson.write_atomic

                def slow(*args):
                    if threading.current_thread() is one:
                        read.set()
                        go_on.wait(10)
                    real(*args)
                with mock.patch.object(daystatus.safejson, "write_atomic", side_effect=slow), \
                        mock.patch.object(store, "not_imported", return_value=0):
                    one = threading.Thread(target=first)
                    two = threading.Thread(target=second)
                    one.start()
                    self.assertTrue(read.wait(10))
                    two.start()
                    two.join(0.3)
                    self.assertTrue(two.is_alive())
                    go_on.set()
                    one.join(10)
                    two.join(10)
                self.assertEqual(daystatus.load(self.tmp)["20260620"],
                                 {"status": "written", "size": 9, "database": "a1"})


class CurrentStatus(unittest.TestCase):
    def test_unknown_day_is_pending(self):
        self.assertEqual(daystatus.current_status(None), "pending")
        self.assertEqual(daystatus.current_status({"status": "nonsense"}), "pending")

    def test_a_day_that_grew_is_outdated_but_a_failure_stays_failed(self):
        self.assertEqual(daystatus.current_status({"status": "written", "size": 5}, 5), "written")
        self.assertEqual(daystatus.current_status({"status": "written", "size": 5}, 9), "outdated")
        self.assertEqual(daystatus.current_status({"status": "failed", "size": 5}, 9), "failed")

    def test_the_worst_project_decides_the_day(self):
        rec = daystatus.updated(None, {"a": ("written", ""), "b": ("failed", "x" * 900)},
                                tried=True)
        self.assertEqual(rec["status"], "failed")
        self.assertLessEqual(len(rec["reason"]), daystatus.MAX_REASON_CHARS)


class TheWholeCommand(_Temp):
    """Through `tl synthesize` to the sentence the dashboard and tray show."""

    def synthesize(self, client, *flags):
        events = self.tmp / "data" / "events"
        events.mkdir(parents=True, exist_ok=True)
        for d in DAYS:
            ev = _work(d)
            (events / f"{d}.jsonl").write_text(ev.to_json() + "\n", encoding="utf-8")
        (self.tmp / "config.json").write_text("{}", encoding="utf-8")
        cfg = {"paths": {"data_dir": str(self.tmp / "data"),
                         "journal_dir": str(self.tmp / "journal")},
               "synthesis": {"write_entries": True, "entry_batch": "day"}}
        with mock.patch.object(cli, "BASE_DIR", self.tmp), \
                mock.patch.object(cli, "load_config", return_value=cfg), \
                mock.patch.object(cli, "load_projects", return_value=PROJECTS), \
                mock.patch.object(cli, "build_client", return_value=client), \
                mock.patch.object(cli, "categorize_events", side_effect=lambda ev, *a, **k: ev), \
                mock.patch("builtins.print"):
            code = cli.main(["synthesize", *flags])
        return code, synthrun.read_status(self.tmp / "data")

    def test_a_model_that_always_fails_never_reports_done(self):
        code, st = self.synthesize(_Down())
        self.assertEqual((code, st["state"], st["days_failed"]), (0, "incomplete", 3))
        line = synthrun.status_line(st)
        self.assertIn("incomplete", line)
        self.assertIn("3 days failed", line)
        self.assertIn("429", line)
        self.assertNotIn("done", (self.tmp / "data" / "synthesize.log")
                         .read_text(encoding="utf-8").lower())
        self.assertIn("incomplete", tray.journal_line(self.tmp / "data"))

    def test_the_database_holds_the_same_results(self):
        self.synthesize(_Down())
        with store.open_reader(self.tmp / "data" / store.DB_NAME) as db:
            kept = db.day_results()
        self.assertEqual(kept, {day.replace("-", ""): rec for day, rec in
                                daystatus.load(self.tmp / "journal").items()})
        self.assertEqual({r["status"] for r in kept.values()}, {"failed"})

    def test_a_database_that_cannot_be_used_does_not_fail_the_run(self):
        (self.tmp / "data").mkdir(parents=True, exist_ok=True)
        (self.tmp / "data" / store.DB_NAME).write_bytes(b"not a database" * 100)
        code, st = self.synthesize(None)
        self.assertEqual((code, st["state"]), (0, "done"))
        self.assertIn("the database", (self.tmp / "data" / "synthesize.log")
                      .read_text(encoding="utf-8"))

    def test_no_model_finishes_as_facts_only(self):
        _, st = self.synthesize(None)
        self.assertEqual((st["state"], st["days_facts_only"], st["days_failed"]), ("done", 3, 0))
        self.assertIn("3 saved as facts only", synthrun.status_line(st))

    def test_a_later_clean_run_clears_the_failure(self):
        self.synthesize(_Down())
        _, st = self.synthesize(_Up(ENTRY))
        self.assertEqual((st["state"], st["days_failed"], st["days_written"]), ("done", 0, 3))
        self.assertNotIn("incomplete", synthrun.status_line(st))

    def test_replay_without_a_corpus_still_uses_the_demo_day(self):
        code, st = self.synthesize(None, "--replay")
        self.assertEqual((code, st["state"]), (0, "done"))


class ModelProblems(unittest.TestCase):
    def test_overlapping_counts_are_not_added_together(self):
        client = SimpleNamespace(metrics_summary=lambda: {"degraded": 2}, calls=[])
        run = SimpleNamespace(problems=["empty reply"])
        self.assertEqual(synthrun.model_problems(run, client), (2, "empty reply"))

    def test_tray_line_before_any_run(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(tray.journal_line(d), "Journal: never written yet")


if __name__ == "__main__":
    unittest.main()
