"""A day that cannot be read completely: it is named, keeps what the journal has of it and
stays owed. Only the owner, for one named day, may have it written again from a part."""

from __future__ import annotations

import contextlib
import io
import json
from datetime import date, datetime
from unittest import mock

from tests.test_database import DAY, focus
from tests.test_import import PROJECTS, window
from tests.test_import_faults import LABEL, OTHER, Faults

from throughlog import cli, daystatus, importer, oldtime, purged, retention, store, synthesize


class PartlyRead(Faults):
    def go(self, *, catch_up: bool = False, **options) -> synthesize.SynthesisRun:
        """One run over the day, as the command does it."""
        partial: set[str] = set()
        sizes = daystatus.day_sizes([self.file])
        events = cli.gather_events([self.file], partial)
        return cli.run_pipeline(events, PROJECTS, journal_dir=self.journal, client=None,
                                today="2026-06-25", incomplete=partial, day_sizes=sizes,
                                catch_up=catch_up, options=synthesize.SynthesisOptions(**options))

    def record(self) -> dict:
        return daystatus.load(self.journal).get(DAY) or {}

    def imported(self, *events: dict) -> dict[str, str]:
        """An imported and written day whose old file is gone."""
        self.day_file(list(events) or [window(1, 0, "throughlog one"),
                                       window(2, 5, "throughlog two")])
        self.run_import()
        self.go()
        self.file.unlink()
        return self.written()

    def command(self, *flags: str, answer: str | None = None) -> tuple[int, str]:
        """``tl`` with everything it says."""
        (self.dir / "config.json").write_text("{}", encoding="utf-8")
        cfg = {"paths": {"data_dir": str(self.dir), "journal_dir": str(self.journal)}}
        out = io.StringIO()
        reply = mock.Mock(side_effect=EOFError if answer is None else [answer])
        with mock.patch.object(cli, "BASE_DIR", self.dir), \
                mock.patch.object(cli, "load_config", return_value=cfg), \
                mock.patch("throughlog.config.load_config", return_value=cfg), \
                mock.patch.object(cli, "load_projects", return_value=PROJECTS), \
                mock.patch.object(cli, "build_client", return_value=None), \
                mock.patch("builtins.input", reply), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            try:
                code = cli.main(list(flags))
            except SystemExit as exc:
                code = int(exc.code or 0)
        self.asked = reply.called
        return code, out.getvalue()


class TheDayDecides(PartlyRead):
    def failed_before(self) -> None:
        rec = self.record()
        rec.update(status=daystatus.FAILED, reason="no answer", attempts=1, projects={
            "throughlog": {"status": daystatus.FAILED, "reason": "no answer"}})
        daystatus.save(self.journal, {DAY: rec})

    def assertHeldBack(self, result: synthesize.SynthesisRun, before: dict[str, str]) -> None:
        self.assertIn(LABEL, "\n".join(result.problems))
        self.assertEqual(result.partial, [DAY])
        self.assertEqual(self.written(), before)
        rec = self.record()
        self.assertEqual(rec["status"], daystatus.FAILED)
        size = daystatus.day_sizes([self.file]).get(DAY, 1)
        self.assertIn(DAY, self.owed({DAY: size}))

    def owed(self, sizes: dict[str, int], has_model: bool = True) -> list[str]:
        from throughlog import catchup
        return catchup.owed(daystatus.load(self.journal), sizes, has_model=has_model,
                            writes_entries=True)

    def test_when_the_only_record_is_damaged(self) -> None:
        for how in ({}, {"catch_up": True}, {"redo": True}):
            with self.subTest(how):
                before = self.imported(window(1, 0, "throughlog one"))
                self.failed_before()
                self.damage_event("focus-1")
                self.assertHeldBack(self.go(**how), before)
                for p in [*self.dir.glob("throughlog.db*"),
                          *self.dir.rglob("import_record.json")]:
                    p.unlink()

    def test_when_the_database_cannot_be_read_and_the_file_is_gone(self) -> None:
        before = self.imported()
        self.failed_before()
        with self.unreadable():
            self.assertHeldBack(self.go(catch_up=True), before)

    def test_a_good_record_is_kept_and_the_day_is_read_again_later(self) -> None:
        before = self.imported()
        was = self.record()
        self.append(window(3, 9, "throughlog late"))
        with self.unreadable():
            result = self.go()
        self.assertEqual((result.partial, result.days_failed), ([DAY], 0))
        rec = self.record()
        self.assertEqual((rec["status"], rec["size"]), (was["status"], was["size"]))
        self.assertEqual(self.written(), before)
        self.assertEqual(self.owed(daystatus.day_sizes([self.file]), has_model=False), [DAY])
        self.go()
        self.assertIn("throughlog late", "".join(self.written().values()))

    def test_a_project_with_nothing_readable_left_is_held_back_too(self) -> None:
        self.imported(window(1, 0, "throughlog one"), window(2, 5, "bracket drawing"))
        archive = self.journal / "project_bracket" / "archive.md"
        before = archive.read_text("utf-8")
        self.damage_event("focus-2")
        result = self.go(redo=True)
        self.assertEqual(result.partial, [DAY])
        self.assertEqual(archive.read_text("utf-8"), before)
        self.assertNotEqual(self.record()["reason"], daystatus.NO_ACTIVITY)

    def test_a_day_without_a_record_is_owed_even_without_a_model(self) -> None:
        self.day_file([window(1, 0, "throughlog one"), window(2, 5, "throughlog two")])
        self.run_import()
        self.file.unlink()
        self.damage_event("focus-1")
        result = self.go()
        self.assertIn("throughlog two", "".join(self.written().values()))
        self.assertIn(LABEL, "\n".join(result.problems))
        self.assertEqual((self.record()["status"], self.record()["reason"]),
                         (daystatus.FAILED, daystatus.PARTLY_READ))
        self.assertEqual(self.owed(daystatus.day_sizes([self.file]), has_model=False), [DAY])

    def test_a_part_with_nothing_of_a_project_is_not_a_day_without_activity(self) -> None:
        self.day_file([window(1, 0, "throughlog one")])
        self.run_import()
        self.file.unlink()
        self.damage_event("focus-1")
        self.go(catch_up=True)
        self.assertEqual(self.record()["reason"], daystatus.PARTLY_READ)

    def test_it_is_not_taken_for_a_model_that_does_not_answer(self) -> None:
        from throughlog import synthrun
        self.imported()
        self.damage_event("focus-1")
        result = self.go()
        client = mock.Mock(calls=[], metrics_summary=lambda: {"degraded": 0})
        self.assertEqual(synthrun.model_problems(result, client), (0, None))

    def test_the_command_says_so_when_nothing_at_all_can_be_read(self) -> None:
        before = self.imported(window(1, 0, "throughlog one"))
        self.damage_event("focus-1")
        code, said = self.command("synthesize", "--date", DAY)
        self.assertEqual(code, 0, said)
        self.assertIn(f"{LABEL}: its captured events could not be read completely", said)
        self.assertEqual(self.written(), before)

    def test_todays_summary_is_not_written_from_nothing(self) -> None:
        self.imported()
        state = self.journal / synthesize.SYNTH_STATE_FILE
        state.write_text(json.dumps({"throughlog": {"daily": "words"}}), encoding="utf-8")
        for name in ("daily.md", "executive_summary.md"):
            (self.journal / name).write_text("before", encoding="utf-8")
        self.damage_event("focus-1")
        self.go(redo=True)
        for name in ("daily.md", "executive_summary.md"):
            self.assertEqual((self.journal / name).read_text("utf-8"), "before")


class DatabaseAlone(PartlyRead):
    """What is recorded now is in the database only, so an old file that is whole says
    nothing about the rest of its day."""

    def reading(self) -> tuple[list[str], set[str], str]:
        with store.Captured(self.events_dir) as captured:
            events, _ = captured.read(self.file)
            return sorted(e["event_id"] for e in events), captured.incomplete, captured.problem

    def test_a_day_nobody_imported_is_not_whole_without_an_answer(self) -> None:
        self.day_file([window(1, 0, "throughlog one")])
        self.stored([window(2, 5, "throughlog two")])
        self.assertEqual(self.reading()[1:], (set(), ""))
        self.go()
        before = self.written()
        self.append(window(3, 9, "throughlog three"))
        with self.unreadable():
            ids, incomplete, problem = self.reading()
            self.assertEqual((ids, incomplete), (["focus-1", "focus-3"], {DAY}))
            self.assertIn("database", problem)
            self.go()
        self.assertEqual(self.written(), before)

    def test_neither_is_an_imported_one(self) -> None:
        self.day_file([window(1, 0, "throughlog one")])
        self.run_import()
        self.stored([window(2, 5, "throughlog two")])
        with self.unreadable():
            self.assertEqual(self.reading()[1], {DAY})

    def test_the_day_of_the_import_keeps_its_entry_when_the_database_is_lost(self) -> None:
        self.day_file([window(1, 0, "throughlog one")])
        self.run_import(now=datetime.fromisoformat(f"{LABEL}T12:00:00+03:00"))
        self.stored([window(2, 5, "throughlog two")])
        self.go()
        before = self.written()
        for p in self.dir.glob("throughlog.db*"):
            p.unlink()
        self.assertEqual(self.reading()[1], {DAY})
        self.db().close()                       # capture starts a new one
        self.assertEqual(self.reading()[1], {DAY})
        self.go()
        self.assertEqual(self.written(), before)


class RecordDamaged(PartlyRead):
    """The import record says which days it is about; without it no other day may suffer."""

    def spoil(self, *folders) -> None:
        for folder in folders:
            (folder / store.IMPORT_RECORD).write_text("{", encoding="utf-8")

    def reading(self) -> tuple[list[str], set[str], str]:
        with store.Captured(self.events_dir) as captured:
            events, _ = captured.read(self.file)
            return (sorted(e["event_id"] for e in events), captured.incomplete,
                    captured.problem)

    def test_a_day_that_was_never_imported_goes_on_as_usual(self) -> None:
        for lost in ((self.dir,), (self.dir, self.journal)):
            with self.subTest(len(lost)):
                self.spoil(self.dir, self.journal)
                self.day_file([window(1, 0, "throughlog one")])
                self.stored([window(1, 0, "throughlog one")])
                self.go()
                self.append(window(2, 5, "throughlog two"))
                self.assertEqual(self.go().problems, [])
                self.assertIn("throughlog two", "".join(self.written().values()))
                self.assertEqual(self.reading()[1:], (set(), ""))
                plan = retention.plan_retention(
                    self.dir, self.journal, retention.RetentionPolicy(raw_days=1),
                    today=date(2026, 9, 1), projects=PROJECTS)
                self.assertEqual([c.date for c in plan.days], [DAY])

    def test_the_copy_in_the_journal_is_used(self) -> None:
        self.imported()
        self.append(focus(3, 9))
        size = daystatus.day_sizes([self.file])
        since = oldtime.until(self.dir)
        self.spoil(self.dir)
        self.assertEqual(self.reading(), (["focus-1", "focus-2", "focus-3"], set(), ""))
        self.assertEqual(daystatus.day_sizes([self.file]), size)
        self.assertEqual(oldtime.until(self.dir), since)
        with self.unreadable():
            self.assertEqual(self.reading()[1], {DAY})

    def test_the_copy_in_data_is_used_for_the_journal(self) -> None:
        self.imported()
        since = oldtime.until(self.dir)
        self.assertIsNotNone(since)
        self.spoil(self.journal)
        self.assertEqual(oldtime.until(self.journal), since)

    def test_without_record_and_database_the_message_says_what_is_wrong(self) -> None:
        self.imported()
        self.append(focus(3, 9))
        self.spoil(self.dir, self.journal)
        with self.unreadable():
            _, incomplete, problem = self.reading()
        self.assertEqual(incomplete, {DAY})
        self.assertIn(store.IMPORT_RECORD, problem)
        self.assertNotIn("missing", problem)

    def test_an_import_says_how_to_repair_it(self) -> None:
        self.imported()
        self.spoil(self.dir)
        with self.assertRaises(importer.Refused) as caught:
            self.run_import()
        self.assertIn(str(self.journal), str(caught.exception))


class RebuiltOnRequest(PartlyRead):
    """Writing a day again from a part of it loses the rest, so only the owner asks for it."""

    ASK = ("synthesize", "--date", DAY, "--rebuild-partial")

    def forgotten(self) -> tuple[int, str]:
        self.imported(window(1, 0, "throughlog one"), window(2, 5, "throughlog zebra"),
                      window(3, 9, "throughlog three"))
        self.damage_event("focus-1")
        return self.command("forget", "--title", "zebra", "--yes")

    def text(self) -> str:
        return "".join(p.read_text("utf-8") for p in self.journal.rglob("archive.md"))

    def test_forget_names_the_day_and_the_command(self) -> None:
        code, said = self.forgotten()
        self.assertEqual(code, 1)
        self.assertIn(f"synthesize --date {DAY} --rebuild-partial", said)
        self.assertIn("still", said)
        self.assertNotIn(f"synthesize --date {DAY}\n", said + "\n")

    def test_no_ordinary_run_does_it(self) -> None:
        self.forgotten()
        self.go(catch_up=True)
        self.go(redo=True)
        self.command("synthesize", "--date", DAY, "--redo")
        self.assertIn("zebra", self.text())

    def test_it_says_what_is_lost_and_asks(self) -> None:
        self.forgotten()
        for answer in (None, "n", ""):
            code, said = self.command(*self.ASK, answer=answer)
            self.assertTrue(self.asked)
            self.assertEqual(code, 1)
            self.assertIn("throughlog", said)
            self.assertIn("lost", said)
            self.assertIn("zebra", self.text())

    def test_after_a_yes_the_forgotten_text_is_gone(self) -> None:
        self.forgotten()
        overview = (self.journal / "project_throughlog" / "overview.md").read_text("utf-8")
        code, said = self.command(*self.ASK, answer="y")
        self.assertEqual(code, 0, said)
        self.assertNotIn("zebra", self.text())
        self.assertIn(f"## {LABEL}", self.text())
        self.assertIn("throughlog three", self.text())
        self.assertEqual((self.record()["status"], self.record()["reason"]),
                         (daystatus.FAILED, daystatus.PARTLY_READ))
        self.assertEqual((self.journal / "project_throughlog" / "overview.md")
                         .read_text("utf-8"), overview)

    def test_a_section_with_nothing_readable_left_becomes_a_note(self) -> None:
        self.imported(window(1, 0, "throughlog one"), window(2, 5, "bracket zebra"),
                      window(3, 9, "bracket two"))
        self.damage_event("focus-3")
        self.command("forget", "--title", "zebra", "--yes")
        self.assertEqual(self.command(*self.ASK, answer="y")[0], 0)
        bracket = (self.journal / "project_bracket" / "archive.md").read_text("utf-8")
        self.assertIn(f"## {LABEL}", bracket)
        self.assertNotIn("zebra", bracket)
        self.assertIn("throughlog one", self.text())
        # Clean-up may only delete a day whose section is there.
        self.assertIn(DAY, retention.archived_days(self.journal))

    def test_other_days_are_not_touched(self) -> None:
        other = self.events_dir / f"{OTHER}.jsonl"
        self.forgotten()
        path = self.journal / "project_throughlog" / "archive.md"
        path.write_text(path.read_text("utf-8") + "---\n## 2026-06-20\n\nolder\n\n---\n",
                        encoding="utf-8")
        self.command(*self.ASK, answer="y")
        self.assertIn("older", self.text())
        self.assertFalse(other.exists())

    def test_a_whole_day_needs_no_question(self) -> None:
        self.imported()
        code, _ = self.command(*self.ASK)
        self.assertEqual((code, self.asked), (0, False))

    def test_it_is_refused_without_one_day_or_for_a_deleted_day(self) -> None:
        self.forgotten()
        self.assertEqual(self.command("synthesize", "--rebuild-partial")[0], 2)
        purged.mark(self.journal, DAY, unassigned={}, sizes=(0, 0), projects=["throughlog"])
        purged.finish(self.journal, DAY)
        code, _ = self.command(*self.ASK, answer="y")
        self.assertEqual((code, self.asked), (2, False))
        self.assertIn("zebra", self.text())
        for name in purged.FILES:
            (self.journal / name).write_text("{", encoding="utf-8")
        self.assertEqual(self.command(*self.ASK, answer="y")[0], 2)
        self.assertIn("zebra", self.text())
