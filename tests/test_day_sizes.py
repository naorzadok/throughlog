"""How big a day is decides whether the journal still owes it something. Moving its events
from an old file into the database must not make it look changed, and a day that did change
must not look finished."""

from __future__ import annotations

import os
import shutil
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.test_catch_up import LAST, OLD, PROJECTS as TRACKED, _Home, _Model, _work
from tests.test_database import DAY, focus
from tests.test_import import Importing
from tests.test_retention_store import Aged

from throughlog import daystatus, importer, purged, safejson, store
from throughlog.retention import apply_retention
from throughlog.schema import FILE_CHANGE, make_event


class Sizes(Importing):
    def size(self) -> int | None:
        return daystatus.day_sizes([self.file]).get(DAY)

    def recorded(self, size: int | None = None) -> int:
        if size is not None:
            daystatus.save(self.journal, {DAY: {"status": "written", "size": size}})
        return daystatus.load(self.journal)[DAY]["size"]

    def status(self) -> str:
        return daystatus.current_status(daystatus.load(self.journal)[DAY], self.size())


class OneMeasure(Sizes):
    def test_an_old_day_nobody_imported_keeps_the_size_it_was_recorded_with(self) -> None:
        self.day_file(self.sample())
        self.db().write_events([focus(9, 86400)])       # recording goes on, another day
        self.assertEqual(self.size(), self.file.stat().st_size)

    def test_what_only_the_database_has_makes_an_old_day_bigger(self) -> None:
        self.day_file(self.sample())
        self.recorded(self.size())
        self.stored([focus(60, 600)])
        self.assertEqual(self.status(), daystatus.OUTDATED)

    def test_an_imported_day_is_measured_in_the_database(self) -> None:
        self.day_file(self.sample())
        self.run_import()
        with self.db() as db:
            held = db.day_size(DAY)
        self.assertEqual(self.size(), held)
        with open(self.file, "a", encoding="utf-8") as f:
            f.write("{}\n")                             # and what came to its file later
        self.assertEqual(self.size(), held + self.file.stat().st_size
                         - safejson.read_object(self.dir / "import_record.json")
                         ["days"][DAY]["read"])

    def test_no_answer_is_not_a_size(self) -> None:
        self.day_file(self.sample())
        self.stored([focus(60, 600)])
        with mock.patch.object(store.Database, "day_size", side_effect=store.StoreError("no")):
            self.assertIsNone(self.size())


class Converted(Sizes):
    def test_a_finished_day_stays_finished_through_the_import_and_after(self) -> None:
        self.day_file(self.sample())
        self.recorded(self.size())
        self.run_import()
        with self.db() as db:
            self.assertEqual(self.recorded(), db.day_size(DAY))
        self.assertEqual(self.status(), daystatus.WRITTEN)
        importer.delete_old(self.setup(), [self.file])
        self.assertFalse(self.file.exists())
        self.assertEqual(self.status(), daystatus.WRITTEN)
        self.stored([focus(60, 600)])
        self.assertEqual(self.status(), daystatus.OUTDATED)

    def test_a_day_with_a_half_line_at_its_end(self) -> None:
        self.day_file(self.sample(), extra='{"half": ')
        self.recorded(self.size())
        self.run_import()
        self.assertEqual(self.status(), daystatus.WRITTEN)

    def test_a_day_that_differs_is_still_owed(self) -> None:
        self.day_file(self.sample())
        self.recorded(self.size() - 1)
        before = self.recorded()
        self.run_import()
        self.assertEqual((self.recorded(), self.status()), (before, daystatus.OUTDATED))

    def test_an_event_only_the_database_has_is_still_owed(self) -> None:
        self.day_file(self.sample())
        self.recorded(self.size())
        self.stored([focus(60, 600)])
        self.run_import()
        self.assertEqual(self.status(), daystatus.OUTDATED)

    def test_a_day_that_fails_its_check_keeps_its_record(self) -> None:
        self.day_file(self.sample())
        self.recorded(self.size())
        with mock.patch.object(importer, "verify", side_effect=importer.CheckFailed("no")):
            self.assertTrue(self.one(self.run_import()).problem)
        self.assertEqual((self.recorded(), self.status()),
                         (self.file.stat().st_size, daystatus.WRITTEN))

    def test_the_next_import_makes_up_for_one_that_was_cut_off(self) -> None:
        self.day_file(self.sample())
        self.recorded(self.size())
        with mock.patch.object(importer, "_settle_size", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.run_import()
        self.assertEqual(self.status(), daystatus.OUTDATED)
        self.assertEqual(self.one(self.run_import()).skipped, "done")
        self.assertEqual(self.status(), daystatus.WRITTEN)

    def test_a_journal_run_that_starts_meanwhile_is_not_written_over(self) -> None:
        self.day_file(self.sample())
        self.recorded(self.size())
        path = self.journal / daystatus.STATUS_FILE
        before = path.read_bytes()
        with mock.patch.object(importer.synthrun, "is_running", side_effect=[False, True]):
            self.assertEqual(self.one(self.run_import()).problem, "")
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(self.one(self.run_import()).skipped, "done")
        self.assertEqual(self.status(), daystatus.WRITTEN)

    def test_a_record_that_cannot_be_read_or_saved_costs_only_a_look(self) -> None:
        self.day_file(self.sample())
        path = self.journal / daystatus.STATUS_FILE
        path.write_text("{broken", "utf-8")
        self.assertEqual(self.one(self.run_import()).problem, "")
        self.assertEqual(path.read_text("utf-8"), "{broken")


class NotPaidForAgain(_Home):
    def days(self) -> None:
        for day in (OLD[0], LAST):
            label = f"{day[:4]}-{day[4:6]}-{day[6:]}"
            saves = [make_event(FILE_CHANGE, kind="fs", adapter="fs_git",
                                payload={"path": "C:/dev/logger/parser.py", "action": "modified",
                                         "actor": "human"},
                                ts_wall=f"{label}T1{n}:00:00+03:00") for n in (1, 2, 3)]
            for ev in saves:
                ev.attribution = _work(day).attribution
            text = "".join(ev.to_json() + "\n" for ev in (_work(day), _work(day, n=1), *saves))
            (self.events / f"{day}.jsonl").write_text(text, "utf-8")

    def written(self) -> dict[str, str]:
        first = _Model()
        self.synthesize(first)
        self.assertEqual(sorted(first.asked), [OLD[0], LAST])
        return {str(p): p.read_text("utf-8") for p in self.project.rglob("*.md")}

    def assertNothingAsked(self, before: dict[str, str]) -> None:
        again = _Model()
        self.synthesize(again)
        self.assertEqual(again.asked, [])
        self.assertEqual({str(p): p.read_text("utf-8") for p in self.project.rglob("*.md")},
                         before)
        self.assertEqual(set(self.statuses().values()), {"written"})

    def test_an_imported_day(self) -> None:
        self.days()
        before = self.written()
        setup = importer.Setup(self.tmp / "data", self.journal, TRACKED)
        self.assertEqual([d.problem for d in importer.run(setup).days], ["", ""])
        sizes = daystatus.day_sizes([self.events / f"{d}.jsonl" for d in (OLD[0], LAST)])
        for day, size in sizes.items():
            self.assertEqual(daystatus.current_status(
                daystatus.load(self.journal)[day], size), daystatus.WRITTEN)
        self.assertNothingAsked(before)
        shutil.rmtree(self.events)
        self.assertNothingAsked(before)

    def test_a_day_whose_events_waited_for_the_database(self) -> None:
        self.days()
        paths = sorted(self.events.glob("*.jsonl"))
        lines = [line for path in paths for line in path.read_bytes().splitlines()]
        shutil.rmtree(self.events)
        database = self.tmp / "data" / store.DB_NAME
        store.waiting_beside(database).path.write_bytes(b"".join(x + b"\n" for x in lines))
        before = self.written()
        with store.Database(database) as db:
            self.assertEqual(db.drain(), "")
        self.assertEqual(store.waiting_beside(database).lines(), [])
        self.assertNothingAsked(before)

    def test_a_day_held_in_both_places_before_the_import(self) -> None:
        self.days()
        before = self.written()
        with store.Database(self.tmp / "data" / store.DB_NAME) as db:
            for path in self.events.glob("*.jsonl"):
                db.write_events(store.read_day(path)[0])
        self.assertNothingAsked(before)


class UnfinishedDeletions(Aged):
    """The database goes first, so a day that is half deleted has another size."""

    def setUp(self) -> None:
        super().setUp()
        self.journaled("app", "gear")

    def assertFinishedOnce(self) -> None:
        daystatus.save(self.journal, {DAY: {
            "status": "facts only", "size": daystatus.day_sizes([self.file])[DAY]}})
        with mock.patch.object(Path, "unlink", side_effect=OSError("in use")):
            self.assertTrue(apply_retention(self.plan()).errors)
        self.assertTrue(purged.days(self.journal)[DAY]["open"])
        self.assertEqual(apply_retention(self.plan()).errors, [])
        record = purged.days(self.journal)[DAY]
        self.assertEqual((record["times"], record["open"]), (1, False))
        self.assertFalse(self.file.exists())

    def test_a_day_in_both_places(self) -> None:
        self.both()
        self.assertFinishedOnce()

    def test_an_imported_day(self) -> None:
        self.day_file(self.events)
        importer.run(importer.Setup(self.dir, self.journal, [
            {"id": "app", "signals": {"paths": ["C:/dev/app"]}}]))
        self.assertFinishedOnce()


if __name__ == "__main__":
    unittest.main()
