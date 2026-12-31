"""tl forget across the day files, the database and the copies beside them."""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import sqlite3
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

from tests.test_database import DAY, REPO, at, focus, save
from tests.test_store_reading import Reading, plain

from throughlog import cli, forget, store
from throughlog.bus import EventBus
from throughlog.forget import (
    Criteria, apply_forget, format_outcome, format_plan, plan_forget,
)
from throughlog.privacy.allowlist import Allowlist
from throughlog.schema import NormalizedEvent

PHRASE = "zebra-lantern-4417"


def titled(n: int, title: str) -> dict:
    ev = focus(n)
    return {**ev, "payload": {**ev["payload"], "anchor": title}}


def between(start: float, end: float) -> Criteria:
    return Criteria(since=datetime.fromisoformat(at(start)),
                    until=datetime.fromisoformat(at(end)))


class Forgetting(Reading):
    def forget(self, criteria: Criteria):
        plan = plan_forget(self.events_dir, criteria)
        out = apply_forget(self.events_dir, criteria)
        self.assertEqual((out.errors, out.removed), ([], plan.matched))
        return out

    def both(self, events: list[dict]) -> None:
        self.day_file(events)
        self.stored(events)

    def ids(self) -> list[str]:
        return sorted(e["event_id"] for e in self.read()[0] if e["type"] != "FILE_CHANGE")

    def files(self) -> dict[str, tuple]:
        with self.reader() as db:
            return {f["path"].rsplit("/", 1)[1]: (f["saves"], len(f["spans"]))
                    for f in db.file_days(DAY)}

    def raw(self) -> bytes:
        files = [p for p in self.dir.rglob("*") if p.is_file()]
        self.assertIn(self.path, files)
        return b"".join(p.read_bytes() for p in files)


class AnotherFolder(unittest.TestCase):
    """A folder of day files that is not a data folder has no database and no other files."""

    def test_a_whole_day_goes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            file = Path(tmp) / f"{DAY}.jsonl"
            file.write_text(json.dumps(titled(1, PHRASE)) + "\n", "utf-8")
            out = apply_forget(Path(tmp), Criteria(dates=[DAY]))
            self.assertEqual((out.errors, out.removed), ([], 1))
            self.assertNotIn(PHRASE, "".join(p.read_text("utf-8")
                                             for p in Path(tmp).rglob("*") if p.is_file()))


class TwoPlaces(Forgetting):
    def test_an_event_goes_from_both(self) -> None:
        self.both([titled(1, "Client Z"), focus(2)])
        self.assertEqual(self.forget(Criteria(texts=("client z",))).removed, 1)
        self.assertEqual(self.ids(), ["focus-2"])
        with self.reader() as db:
            self.assertEqual([e["event_id"] for e in db.events()], ["focus-2"])
        self.assertNotIn("Client Z", self.file.read_text("utf-8"))

    def test_a_match_in_one_copy_removes_the_other(self) -> None:
        self.stored([titled(1, "Client Z")])
        self.day_file([focus(1)])
        apply_forget(self.events_dir, Criteria(texts=("client z",)))
        self.assertFalse(self.file.exists())

    def test_a_day_only_in_the_database(self) -> None:
        self.stored([titled(1, "Client Z"), save(1), focus(2)])
        self.forget(Criteria(dates=(DAY,)))
        with self.reader() as db:
            self.assertEqual(db.days(), [])

    def test_a_day_only_in_a_day_file_stays_forgotten_when_imported(self) -> None:
        events = self.sample()
        self.day_file(events)
        self.forget(Criteria(texts=("app.py",)))
        self.stored(events)                 # what an import of a saved copy would do
        with self.reader() as db:
            self.assertEqual([f["path"] for f in db.file_days(DAY)], [f"{REPO}/part.sldprt"])

    def test_the_same_delivery_again_changes_nothing(self) -> None:
        events = self.sample()
        self.both(events)
        self.forget(between(0, 3000))
        after = plain(self.read()[0])
        with self.db() as db, EventBus(Allowlist([REPO]), store=db) as bus:
            for ev in events:
                bus.emit(NormalizedEvent.from_dict(ev))
        self.assertEqual(plain(self.read()[0]), after)

    def test_preview_changes_nothing(self) -> None:
        self.both(self.sample())
        before = plain(self.read()[0]), self.file.read_bytes()
        plan = plan_forget(self.events_dir, Criteria(texts=("app",)))
        self.assertEqual(plan.days[0].types, {"FILE_CHANGE": 3})
        self.assertEqual((plain(self.read()[0]), self.file.read_bytes()), before)

    def test_empty_criteria_touch_neither(self) -> None:
        self.both(self.sample())
        self.assertEqual(plan_forget(self.events_dir, Criteria()).matched, 0)
        self.assertEqual(apply_forget(self.events_dir, Criteria()).removed, 0)
        self.assertEqual(self.files()["app.py"], (3, 2))

    def test_a_time_that_cannot_be_read_is_not_in_a_window(self) -> None:
        self.stored([{**focus(1), "ts_wall": "2026-06-24 sometime"}])
        self.assertEqual(plan_forget(self.events_dir, between(-9e6, 9e6)).matched, 0)

    def test_a_locked_database_still_cleans_the_day_file_and_a_second_run_finishes(self) -> None:
        self.both(self.sample())
        other = sqlite3.connect(self.path, isolation_level=None)
        self.addCleanup(other.close)
        other.execute("BEGIN IMMEDIATE")
        out = apply_forget(self.events_dir, between(0, 3000))
        self.assertIn("Run the same command again", " ".join(out.errors))
        self.assertNotIn("window 1", self.file.read_text("utf-8"))
        other.execute("ROLLBACK")
        self.forget(between(0, 3000))
        with self.reader() as db:
            self.assertEqual(list(db.events()), [])


class Stretches(Forgetting):
    def test_a_period_takes_every_stretch_it_touches(self) -> None:
        self.both([save(1, 0), save(2, 600), save(3, 5000), save(4, 5100), focus(9, 9000)])
        plan = plan_forget(self.events_dir, between(500, 700))
        self.assertEqual((plan.matched, plan.days[0].alongside), (2, 1))
        self.assertIn("same stretch", format_plan(plan, between(500, 700)))
        self.forget(between(500, 700))
        self.assertEqual(self.files(), {"app.py": (2, 1)})
        self.assertNotIn('"save-1"', self.file.read_text("utf-8"))

    def test_the_latest_save_is_replaced_by_the_latest_that_is_left(self) -> None:
        self.both([save(1, 0), save(2, 60, diff_digest={"add": 1}), save(3, 5000)])
        self.forget(between(4000, 6000))
        with self.reader() as db:
            last = db.file_days(DAY)[0]["last_event"]
        self.assertEqual((last["event_id"], last["ts_wall"]), ("save-2", at(60)))

    def test_without_the_day_file_what_is_left_names_no_forgotten_detail(self) -> None:
        self.stored([save(1, 0, action="created"),
                     save(3, 5000, body=PHRASE)])
        self.forget(between(4000, 6000))
        with self.reader() as db:
            row = db.file_days(DAY)[0]
        self.assertEqual((row["saves"], len(row["spans"])), (1, 1))
        self.assertEqual(row["last_event"]["payload"],
                         {"path": f"{REPO}/app.py", "action": "created"})
        self.assertEqual(row["last_event"]["ts_wall"], at(0))

    def test_build_output_goes_as_a_whole_folder(self) -> None:
        self.both(self.sample())
        self.forget(Criteria(texts=("a.o",)))
        with self.reader() as db:
            self.assertEqual(db.folder_counts(DAY), [])
        self.assertNotIn("b.o", self.file.read_text("utf-8"))


class NothingLeftBehind(Forgetting):
    def planted(self) -> list[dict]:
        long = f"{PHRASE} " * 400                   # spills over several pages
        return [titled(1, long), save(1, 5, f"{REPO}/{PHRASE}.py"),
                save(2, 9, f"{REPO}/build/{PHRASE}/x.o", generated=True),
                *(focus(n, n) for n in range(10, 60))]

    def test_the_phrase_is_in_no_file(self) -> None:
        self.both(self.planted())
        self.assertIn(PHRASE.encode(), self.path.read_bytes())
        self.forget(Criteria(texts=(PHRASE,)))
        self.assertNotIn(PHRASE.encode(), self.raw())
        self.assertEqual(len(self.ids()), 50)

    def test_nor_while_capture_has_both_open(self) -> None:
        db = self.db()
        bus = EventBus(Allowlist([REPO]), store=db)
        self.addCleanup(bus.close)
        for ev in self.planted():
            bus.emit(NormalizedEvent.from_dict(ev))
        db.flush()
        self.assertIn(PHRASE.encode(), self.raw())
        self.forget(Criteria(texts=(PHRASE,)))
        self.assertNotIn(PHRASE.encode(), self.raw())
        bus.emit(NormalizedEvent.from_dict(focus(99, 99)))
        self.assertEqual(len(self.ids()), 51)

    def test_nor_in_a_processed_agent_report(self) -> None:
        done = self.dir / "agent_drop" / "_processed"
        done.mkdir(parents=True)
        report = {**focus(7), "type": "AGENT_REPORT", "payload": {"summary": PHRASE}}
        (done / "one.json").write_text(json.dumps(report), "utf-8")
        (done / "two.json").write_text(json.dumps([report, focus(8)]), "utf-8")
        self.both([report, focus(8)])
        self.assertEqual(self.forget(Criteria(texts=(PHRASE,))).reports_removed, 2)
        self.assertNotIn(PHRASE.encode(), self.raw())
        self.assertEqual([p.name for p in done.iterdir()], ["two.json"])

    def test_the_outcome_says_the_journal_is_not_rewritten(self) -> None:
        self.both(self.planted())
        criteria = Criteria(texts=(PHRASE,))
        plan = plan_forget(self.events_dir, criteria)
        self.assertIn("journal/ is not rewritten",
                      format_outcome(apply_forget(self.events_dir, criteria), plan))


class Stopped(BaseException):
    """The process was killed."""


class RunAgain(Forgetting):
    """A forget that was stopped is finished by the same command."""

    def setUp(self) -> None:
        super().setUp()
        self.done = self.dir / "agent_drop" / "_processed"
        self.done.mkdir(parents=True)
        self.diffs = self.dir / "diffs"
        self.diffs.mkdir()

    def command(self, *title: str, yes: bool = True) -> tuple[int, str]:
        args = argparse.Namespace(last=None, since=None, until=None, date=None, app=None,
                                  title=list(title), project=None, yes=yes)
        said = io.StringIO()
        with mock.patch.object(cli, "load_config", return_value={}), \
                mock.patch("throughlog.config.data_dir", return_value=self.dir), \
                mock.patch("builtins.input", side_effect=EOFError), \
                contextlib.redirect_stdout(said):
            return cli.cmd_forget(args), said.getvalue()

    def report(self, name: str, *reports: dict) -> Path:
        path = self.done / name
        path.write_text(json.dumps(list(reports)), "utf-8")
        return path

    def test_stopped_between_the_days_and_the_clean_up(self) -> None:
        # The delivered copy names the event but not the phrase, so only its id leads to it.
        self.both([titled(1, PHRASE), focus(2)])
        report = self.report("one.json", {"event_id": "focus-1", "payload": {}})
        (self.events_dir / f"{DAY}.jsonl.tmp").write_text(PHRASE, "utf-8")
        (self.diffs / f"{'a' * 64}.patch").write_text(PHRASE, "utf-8")
        with mock.patch.object(forget, "remove_reports", side_effect=Stopped), \
                self.assertRaises(Stopped):
            forget.apply_forget(self.events_dir, Criteria(texts=(PHRASE,)))
        self.assertIn(PHRASE.encode(), self.raw())
        self.assertTrue(report.exists())

        with mock.patch.object(store.Database, "clean_up", autospec=True,
                               side_effect=store.Database.clean_up) as cleaned:
            code, _ = self.command(PHRASE)
        self.assertEqual((code, cleaned.called, report.exists()), (0, True, False))
        self.assertNotIn(PHRASE.encode(), self.raw())
        self.assertEqual(self.ids(), ["focus-2"])

    def test_nothing_left_to_match_still_cleans_up(self) -> None:
        self.both([focus(1)])
        (self.events_dir / f"{DAY}.jsonl.tmp").write_text(PHRASE, "utf-8")
        orphan = self.diffs / f"{'a' * 64}.patch"
        orphan.write_text(PHRASE, "utf-8")
        with mock.patch.object(store.Database, "clean_up", autospec=True,
                               side_effect=store.Database.clean_up) as cleaned:
            code, said = self.command(PHRASE)
        self.assertEqual((code, cleaned.called, orphan.exists()), (0, True, False))
        self.assertIn("nothing matches", said)
        self.assertNotIn(PHRASE.encode(), self.raw())
        self.assertEqual(self.ids(), ["focus-1"])

    def test_stopped_before_the_day_file_was_changed(self) -> None:
        # Only the database's copy named the phrase, so the line is found by its mark.
        self.stored([titled(1, PHRASE), save(1, 5), focus(2)])
        self.day_file([focus(1), save(1, 5), focus(2)])
        with mock.patch.object(forget, "_remove_lines", side_effect=Stopped), \
                self.assertRaises(Stopped):
            forget.apply_forget(self.events_dir, Criteria(texts=(PHRASE,)))
        self.assertEqual(self.command(PHRASE)[0], 0)
        self.assertNotIn("focus-1", self.file.read_text("utf-8"))

    def test_a_processed_report_alone_is_shown_and_then_removed(self) -> None:
        self.both([focus(1)])
        report = self.report("one.json", {
            **focus(7), "type": "AGENT_REPORT", "payload": {"summary": PHRASE}})
        code, said = self.command(PHRASE, yes=False)
        self.assertEqual((code, report.exists()), (1, True))
        self.assertIn("would remove 1 processed agent report(s)", said)
        self.assertIn(PHRASE, said)
        self.assertEqual(self.command(PHRASE)[0], 0)
        self.assertFalse(report.exists())

    def test_a_report_whose_event_is_only_in_the_database(self) -> None:
        self.stored([titled(1, PHRASE)])
        report = self.report("one.json", {"event_id": "focus-1", "payload": {}})
        self.assertEqual(self.command(PHRASE)[0], 0)
        self.assertFalse(report.exists())

    def test_empty_criteria_do_nothing_at_all(self) -> None:
        self.both([focus(1)])
        left = self.events_dir / f"{DAY}.jsonl.tmp"
        left.write_text(PHRASE, "utf-8")
        before = self.raw()
        self.assertEqual(self.command()[0], 2)
        forget.finish_forget(self.events_dir, Criteria())
        apply_forget(self.events_dir, Criteria())
        self.assertEqual(self.raw(), before)


class WhileCapturing(Forgetting):
    def capture_during(self, times: int) -> forget.ForgetOutcome:
        """Capture files one more matching event each time a day has just been cleaned."""
        db = self.db()
        bus = EventBus(Allowlist([REPO]), store=db)
        self.addCleanup(bus.close)
        bus.emit(NormalizedEvent.from_dict(titled(1, PHRASE)))
        bus.emit(NormalizedEvent.from_dict(focus(2)))
        real, sent = forget._remove_lines, []

        def clean_then_capture(*args) -> None:
            real(*args)
            if len(sent) < times:
                sent.append(1)
                bus.emit(NormalizedEvent.from_dict(titled(100 + len(sent), PHRASE)))

        with mock.patch.object(forget, "_remove_lines", clean_then_capture):
            return apply_forget(self.events_dir, Criteria(texts=(PHRASE,)))

    def test_an_event_captured_in_between_goes_as_well(self) -> None:
        out = self.capture_during(1)
        self.assertEqual((out.errors, out.removed, out.kept), ([], 2, 1))
        self.assertNotIn(PHRASE.encode(), self.raw())
        self.assertEqual(self.ids(), ["focus-2"])

    def test_when_they_never_stop_it_says_so(self) -> None:
        out = self.capture_during(10_000)
        self.assertIn("matching events kept arriving", "".join(out.errors))


if __name__ == "__main__":
    unittest.main()
