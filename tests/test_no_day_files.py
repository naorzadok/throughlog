"""A machine with no day files: the database holds every day and ``events/`` never existed."""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import unittest
from datetime import date, datetime
from unittest import mock

from tests.test_database import DAY, REPO, focus, save
from tests.test_import import PROJECTS, Importing
from tests.test_store_reading import plain

from throughlog import adopt, cli, daystatus, forget, importer, server, store, titles
from throughlog.privacy import inventory
from throughlog.retention import RetentionPolicy, apply_retention, plan_retention

DATE = f"{DAY[:4]}-{DAY[4:6]}-{DAY[6:]}"
HASH = "ab" * 32


class NoFolder(Importing):
    def setUp(self) -> None:
        super().setUp()
        self.events_dir.rmdir()

    def tearDown(self) -> None:
        self.assertFalse(self.events_dir.exists())      # and nothing made one


class Reads(NoFolder):
    def test_every_reader_finds_the_day(self) -> None:
        self.stored(self.sample())
        self.assertEqual([p.stem for p in store.captured_days(self.events_dir)], [DAY])
        self.assertEqual((len(self.read()[0]), self.read()[1]), (6, 0))    # saves together
        self.assertEqual(inventory.scan_events_dir(self.events_dir).days, {DATE})
        self.assertEqual(set(daystatus.day_sizes(store.captured_days(self.events_dir))), {DAY})
        self.assertTrue(server.timeline_events(self.dir, DATE))

    def test_a_fresh_install_has_nothing_and_says_so(self) -> None:
        self.assertEqual(store.captured_days(self.events_dir), [])
        self.assertEqual(inventory.scan_events_dir(self.events_dir).events, 0)
        self.assertEqual(daystatus.day_sizes(store.captured_days(self.events_dir)), {})
        self.assertEqual(self.suggest(), f"[tl] no captured events under {self.dir} — "
                                         "run `tl up` first.\n")
        self.assertEqual(importer.preview(self.setup()).days, [])

    def suggest(self) -> str:
        with mock.patch.object(cli, "load_config", return_value={}), \
                mock.patch.object(cli, "load_projects", return_value=PROJECTS), \
                mock.patch("throughlog.config.data_dir", return_value=self.dir), \
                contextlib.redirect_stdout(io.StringIO()) as said:
            self.assertEqual(cli.cmd_suggest(argparse.Namespace(min_minutes=0, limit=5)), 0)
        return said.getvalue()

    def test_an_untracked_folder_is_suggested(self) -> None:
        self.stored([focus(1)])
        with mock.patch.object(adopt, "suggest_untracked", return_value=[]) as looked, \
                mock.patch.object(titles, "suggestion_days",
                                  side_effect=lambda d, _: store.captured_days(d)):
            self.assertNotIn("no captured events", self.suggest())
        self.assertEqual([e["event_id"] for e in looked.call_args.args[0]], ["focus-1"])


class Removes(NoFolder):
    def diff(self, name: str) -> None:
        (self.dir / "diffs").mkdir(exist_ok=True)
        (self.dir / "diffs" / f"{name}.patch").write_text("x", "utf-8")

    def plan(self, today: date):
        return plan_retention(self.dir, self.journal, RetentionPolicy(), today=today,
                              projects=PROJECTS)

    def test_a_diff_no_event_names_is_found(self) -> None:
        self.stored([save(1, diff_ref=HASH)])
        self.diff(HASH)
        self.diff("cd" * 32)
        self.assertEqual([p.stem for p in self.plan(date(2026, 6, 25)).sidecars], ["cd" * 32])

    def test_with_no_events_anywhere_no_diff_is_called_an_orphan(self) -> None:
        """A database that went missing must not make every diff look unused."""
        self.diff(HASH)
        self.assertEqual(self.plan(date(2026, 6, 25)).sidecars, [])
        forget.apply_forget(self.events_dir, forget.Criteria(texts=("x",)))
        self.assertTrue((self.dir / "diffs" / f"{HASH}.patch").exists())

    def test_an_old_day_ages_out(self) -> None:
        self.stored([save(1)])
        archive = self.journal / "project_throughlog" / "archive.md"
        archive.parent.mkdir()
        archive.write_text(f"# throughlog\n\n## {DATE}\n\nfacts\n", "utf-8")
        plan = self.plan(date(2027, 6, 1))
        self.assertEqual([d.date for d in plan.days], [DAY], [d.reason for d in plan.held])
        apply_retention(plan)
        self.assertEqual(store.captured_days(self.events_dir), [])

    def test_forget_removes_what_it_was_asked_to(self) -> None:
        self.stored([focus(1), focus(2, 9)])
        out = forget.apply_forget(self.events_dir, forget.Criteria(texts=("window 1",)))
        self.assertEqual((out.removed, out.errors), (1, []))
        self.assertEqual([e["event_id"] for e in self.read()[0]], ["focus-2"])

    def test_an_old_window_title_goes(self) -> None:
        self.stored([focus(1, payload={"anchor": "a private page", "process": "x.exe",
                                       "duration_sec": 5})])
        out = titles.clean(self.dir, self.journal, now=datetime.now().astimezone())
        self.assertEqual(out.problems, [])
        self.assertNotIn("a private page", json.dumps(self.read()[0]))


class GoesBack(NoFolder):
    def test_there_is_nothing_to_import(self) -> None:
        self.stored(self.sample())
        before = plain(self.read()[0])
        self.assertEqual((importer.preview(self.setup()).days, self.run_import().days), ([], []))
        self.assertEqual(plain(self.read()[0]), before)
        self.assertEqual(importer.old_files(self.setup()).days, [])

    def test_the_export_holds_the_day(self) -> None:
        self.stored([focus(1), focus(2, 9)])
        out = self.dir / "back"
        importer.export(self.setup(), out)
        events, bad = store.read_captured(out / f"{DAY}.jsonl")
        self.assertEqual((sorted(e["event_id"] for e in events), bad),
                         (["focus-1", "focus-2"], 0))


if __name__ == "__main__":
    unittest.main()
