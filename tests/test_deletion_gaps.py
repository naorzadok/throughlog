"""What a deletion or an import must say, or refuse, when something is damaged or missing."""

from __future__ import annotations

import unittest
from datetime import timedelta
from unittest import mock

from tests.test_database import focus
from tests.test_import import Command, Importing
from tests.test_retention_store import Aged
from tests.test_titles import NOW, SECRET, Folder

from throughlog import cli, daystatus, forget, importer, store, titles
from throughlog.retention import RetentionPolicy, retention_notice


class TornLines(Folder):
    """A line cut short while it waited for the database may hold a title."""

    def torn(self, name: str, line: str) -> bytes:
        path = self.data / (store.DB_NAME + name)
        path.write_text(line + "\n", encoding="utf-8")
        titles.clean(self.data, self.journal, now=NOW + timedelta(days=6))
        self.assertIn(SECRET.encode(), path.read_bytes())
        titles.clean(self.data, self.journal, now=NOW + timedelta(days=9))
        return path.read_bytes()

    def test_its_text_goes_after_seven_days(self) -> None:
        for name, line in (
                (".waiting", f'{{"ts_wall":"2026-06-24T10:00:00","anchor":"{SECRET}'),
                (".waiting.damaged",
                 f'20260625 {{"ts_wall":"2026-06-24T10:00:00","anchor":"{SECRET}'),
                (".waiting.damaged", f'20260624 "anchor":"{SECRET}')):
            with self.subTest(name=name, line=line[:12]):
                left = self.torn(name, line)
                self.assertNotIn(SECRET.encode(), left)
                self.assertIn(b"2026", left)            # the loss stays known

    def test_one_of_no_known_day_is_kept(self) -> None:
        self.assertIn(SECRET.encode(), self.torn(".waiting", f'"anchor":"{SECRET}'))


class HeldBack(Aged):
    def test_the_nightly_line_says_so_when_every_old_day_is_held(self) -> None:
        self.both()
        self.journaled("app", "gear")
        policy = RetentionPolicy()
        self.assertEqual(len(self.plan().days), 1)
        (self.dir / (store.DB_NAME + ".waiting.damaged")).write_bytes(b'20270101 {"torn\n')
        plan = self.plan()
        self.assertEqual((plan.days, len(plan.held)), ([], 1))
        said = retention_notice(plan, policy)
        self.assertIn("waiting.damaged", said)
        self.assertEqual(len(said.splitlines()), 1)


class DeletedDays(Importing):
    def setUp(self) -> None:
        super().setUp()
        page = self.journal / "project_throughlog" / "archive.md"
        page.parent.mkdir()
        page.write_text("## 2026-06-24\ny\n", "utf-8")

    def test_a_missing_database_does_not_make_every_day_deleted(self) -> None:
        with self.assertRaisesRegex(importer.Refused, "no database"):
            importer.unrecorded_deleted_days(self.setup())

    def test_nor_does_one_that_lost_days_the_journal_was_written_from(self) -> None:
        self.stored([focus(1)])
        self.assertEqual(importer.unrecorded_deleted_days(self.setup()), [])
        daystatus.save(self.journal, {"20260501": {"size": 1, "database": "another"}})
        with self.assertRaisesRegex(importer.Refused, "2026-05-01"):
            importer.unrecorded_deleted_days(self.setup())

    def test_nor_an_unreadable_record_of_what_was_written(self) -> None:
        self.stored([focus(1)])
        (self.journal / daystatus.STATUS_FILE).write_text("{", "utf-8")
        with self.assertRaises(importer.Refused):
            importer.unrecorded_deleted_days(self.setup())


class OldCopies(Importing):
    def test_forget_names_the_copies_it_does_not_search(self) -> None:
        self.stored([focus(1)])
        beside = self.dir / "events" / "20260624.jsonl.bak"
        beside.parent.mkdir(exist_ok=True)
        beside.write_text("{}", "utf-8")
        copy = self.dir / "events_backup" / "20260101.jsonl"
        copy.parent.mkdir()
        copy.write_text("{}", "utf-8")
        plan = forget.plan_forget(self.dir / "events", forget.Criteria(texts=("no such text",)))
        said = forget.format_plan(plan, forget.Criteria(texts=("no such text",)))
        self.assertIn(str(beside), said)
        self.assertIn(str(copy), said)


class Question(Command):
    def test_deleting_old_copies_says_they_were_not_compared(self) -> None:
        copy = self.dir / "events_backup" / "20260101.jsonl"
        copy.parent.mkdir()
        copy.write_text("{}", "utf-8")
        asked: list[str] = []
        with mock.patch.object(cli, "_agreed", lambda text, yes: asked.append(text)):
            self.tl("--delete-old-files")
        self.assertIn("not compared with the database", asked[0])


del Command, Importing, Aged, Folder       # or their own tests run here again


if __name__ == "__main__":
    unittest.main()
