"""A day that cannot be read completely: it is named, keeps what the journal has of it and
stays owed. Only the owner, for one named day, may have it written again from a part."""

from __future__ import annotations

import contextlib
import io
import json
import sqlite3
from datetime import date, datetime
from pathlib import Path
from unittest import mock

from tests.test_database import DAY, focus
from tests.test_import import PROJECTS, window
from tests.test_import_faults import LABEL, OTHER, Faults

from throughlog import cli, daystatus, importer, oldtime, purged, retention, store, synthesize


class PartlyRead(Faults):
    def go(self, *, catch_up: bool = False, client=None, rebuild: set[str] | None = None,
           today: str = "2026-06-25", **options) -> synthesize.SynthesisRun:
        """One run over the day, as the command does it."""
        partial: set[str] = set()
        sizes = daystatus.day_sizes([self.file])
        events = cli.gather_events([self.file], partial)
        return cli.run_pipeline(events, PROJECTS, journal_dir=self.journal, client=client,
                                sources=[self.file], rebuild=rebuild,
                                today=today, incomplete=partial, day_sizes=sizes,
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


class LostDatabase(PartlyRead):
    """The journal has more of a day than the database that is there now: it is missing, was
    started again, or is an older copy. Nothing in the day itself shows that."""
    MORNING, NOON, EVENING = (window(1, 0, "throughlog morning"), window(2, 5, "throughlog noon"),
                              window(3, 9, "throughlog evening"))

    def lose(self) -> None:
        for p in self.dir.glob("throughlog.db*"):
            p.unlink()

    def start_again(self) -> None:
        self.lose()
        for path in [*self.journal.rglob("*.*")]:
            if path.is_file():
                path.unlink()

    def text(self) -> str:
        return "".join(self.written().values())

    def owed(self) -> list[str]:
        from throughlog import catchup
        return catchup.owed(daystatus.load(self.journal), daystatus.day_sizes([self.file]),
                            has_model=False, writes_entries=True)

    def assertKept(self, **how) -> None:
        """An ordinary run leaves the day as it was, twice, and names it."""
        before = self.written()
        for _ in range(2):
            result = self.go(**how)
            self.assertEqual(self.written(), before)
            self.assertEqual(result.partial, [DAY])
            self.assertIn(f"{LABEL}: {daystatus.LOST}", "\n".join(result.problems))
            self.assertNotIn(daystatus.PARTLY_READ, "\n".join(result.problems))
            self.assertIn("--rebuild-partial", "\n".join(result.problems))

    def assertWritten(self, words: str) -> None:
        self.assertEqual(self.go().partial, [])
        self.assertIn(words, self.text())

    def plan(self) -> retention.RetentionPlan:
        return retention.plan_retention(
            self.dir, self.journal, retention.RetentionPolicy(raw_days=1),
            today=date(2026, 9, 1), projects=PROJECTS)


class DatabaseLost(LostDatabase):
    def test_a_day_never_imported(self) -> None:
        self.day_file([self.MORNING])
        self.stored([self.NOON])
        self.go()
        self.lose()
        self.assertKept()
        self.assertKept(catch_up=True)
        self.assertKept(redo=True)
        self.db().close()                       # capture starts a new one
        self.assertKept()
        self.assertIn("throughlog noon", self.text())

    def test_a_day_imported_some_days_after_the_upgrade(self) -> None:
        self.day_file([self.MORNING])
        self.stored([self.NOON])
        self.go()
        self.run_import(now=datetime.fromisoformat("2026-06-28T12:00:00+03:00"))
        self.go()
        self.lose()
        self.assertKept()
        self.db().close()
        self.assertKept()
        self.assertIn("throughlog noon", self.text())

    def test_a_day_without_an_old_file(self) -> None:
        self.stored([self.MORNING])
        self.go()
        self.lose()
        self.stored([self.NOON])                # just as long, so no size tells
        self.assertKept()
        self.stored([self.EVENING])
        self.assertKept(catch_up=True)
        self.assertIn("throughlog morning", self.text())

    def test_an_older_copy_of_the_same_database(self) -> None:
        self.stored([self.MORNING])
        self.go()
        copy = self.path.read_bytes()
        self.stored([self.NOON])
        self.go()
        self.lose()
        self.path.write_bytes(copy)
        self.assertKept()
        self.assertIn("throughlog noon", self.text())

    def test_the_same_database_back_again_is_enough(self) -> None:
        self.stored([self.MORNING])
        self.go()
        copy = self.path.read_bytes()
        self.lose()
        self.stored([self.NOON])
        self.assertKept()
        self.lose()
        self.path.write_bytes(copy)
        self.stored([self.EVENING])
        self.assertWritten("throughlog evening")

    def test_a_copy_from_before_databases_were_marked(self) -> None:
        self.stored([self.MORNING])
        copy = self.path.read_bytes()
        self.stored([self.NOON])
        self.go()
        self.lose()
        self.path.write_bytes(copy)
        self.sql("DROP TABLE IF EXISTS journal_marks")
        self.assertKept()

    def test_a_day_that_was_whole_in_its_old_file_goes_on(self) -> None:
        self.day_file([self.MORNING])
        self.stored([{**focus(9), "ts_wall": f"{OTHER[:4]}-{OTHER[4:6]}-{OTHER[6:]}T10:00:00+00:00"}])
        self.go()
        self.lose()
        self.append(self.NOON)
        self.assertWritten("throughlog noon")

    def test_a_day_written_before_this_was_recorded_goes_on(self) -> None:
        self.stored([self.MORNING])
        self.go()
        records = daystatus.load(self.journal)
        self.assertTrue(records[DAY].pop("database"))
        daystatus.save(self.journal, records)
        self.stored([self.NOON])
        self.assertWritten("throughlog noon")
        self.assertTrue(self.record()["database"])

    def test_a_database_from_before_this_gets_its_mark(self) -> None:
        self.stored([self.MORNING])
        self.sql("DROP TABLE journal_marks")
        self.go()
        self.lose()
        self.stored([self.NOON])
        self.assertKept()

    def test_forgetting_and_importing_shrink_a_day_as_before(self) -> None:
        self.day_file([self.MORNING])
        self.stored([self.MORNING, self.NOON, self.EVENING])
        self.go()
        self.run_import()
        self.assertEqual(self.go().partial, [])
        self.command("forget", "--title", "noon", "--yes")
        self.assertEqual(self.go().partial, [])
        self.assertNotIn("throughlog noon", self.text())
        self.assertIn("throughlog evening", self.text())

    def test_a_database_that_is_busy_does_not_stop_the_run(self) -> None:
        self.stored([self.MORNING])
        with mock.patch.object(store.Database, "add_journal_mark",
                               side_effect=store.NotReady("busy")):
            self.assertWritten("throughlog morning")

    def test_a_quiet_run_adds_no_mark(self) -> None:
        self.stored([self.MORNING])
        self.go()
        was = self.record()["database"]
        self.go()
        self.assertEqual(self.record()["database"], was)
        with self.db() as db:
            self.assertEqual(db.journal_marks(), [was])

    def test_retention_keeps_what_is_left_of_such_a_day(self) -> None:
        self.stored([self.MORNING])
        self.go()
        self.lose()
        self.stored([self.NOON])
        [day] = self.plan().held
        self.assertFalse(day.archived)
        self.assertIn("database", day.reason)

    def test_a_day_deleted_after_its_time_is_not_held_for_ever(self) -> None:
        self.stored([self.MORNING])
        self.go()
        self.assertEqual(retention.apply_retention(self.plan()).errors, [])
        self.assertNotIn("database", self.record())
        self.stored([self.NOON])
        self.go()
        self.lose()
        self.stored([self.EVENING])
        self.go()
        self.assertIn("throughlog morning", self.text())
        self.assertIn("throughlog evening", self.text())
        self.assertEqual([d.reason for d in self.plan().held], [])

    def test_going_back_for_missed_days_keeps_it_too(self) -> None:
        self.stored([self.MORNING])
        self.go()
        self.lose()
        self.stored([self.NOON, self.EVENING])
        later = [{**focus(20 + n), "ts_wall": f"2026-07-{n:02d}T10:00:00+00:00"}
                 for n in range(1, 9)]
        self.stored(later)
        code, said = self.command("synthesize")
        self.assertEqual(code, 0, said)
        self.assertIn("missed days: went back for", said)
        self.assertIn(f"--date {DAY} --rebuild-partial", said)
        archive = (self.journal / "project_throughlog" / "archive.md").read_text("utf-8")
        self.assertIn("throughlog morning", archive)
        self.assertNotIn("throughlog noon", archive)

    def test_forget_says_that_the_journal_still_has_the_day(self) -> None:
        self.stored([self.MORNING])
        self.go()
        self.lose()
        self.stored([self.NOON])
        code, said = self.command("forget", "--title", "noon", "--yes")
        self.assertEqual(code, 1, said)
        self.assertIn(f"--date {DAY} --rebuild-partial", said)

    def test_the_owner_may_have_it_written_again(self) -> None:
        self.stored([self.MORNING])
        self.go()
        self.lose()
        self.stored([self.NOON])
        ask = ("synthesize", "--date", DAY)
        code, said = self.command(*ask)
        self.assertEqual(code, 0, said)
        self.assertIn(f"--date {DAY} --rebuild-partial", said)
        self.assertIn("throughlog morning", self.text())
        code, said = self.command(*ask, "--rebuild-partial", answer="y")
        self.assertEqual((code, self.asked), (0, True), said)
        self.assertNotIn("throughlog morning", self.text())
        self.assertIn("throughlog noon", self.text())
        self.stored([self.EVENING])             # and from then on it is a day like any other
        self.assertWritten("throughlog evening")

    def test_also_when_nothing_of_a_project_is_left(self) -> None:
        self.stored([self.MORNING])
        self.go()
        self.lose()
        self.stored([focus(7)])
        self.assertEqual(self.command("synthesize", "--date", DAY, "--rebuild-partial",
                                      answer="y")[0], 0)
        self.assertNotIn("throughlog morning", self.text())
        self.stored([self.EVENING])
        self.assertWritten("throughlog evening")


class Killed(BaseException):
    """The program ends here: no handler for ordinary errors sees it."""


class CutOff(LostDatabase):
    """A run that is killed before its end, which is when it records what became of a day."""

    def cut(self, when: str = "after", **how) -> None:
        """Killed when the archive has been written, or right before that."""
        point = "synthesize_project" if when == "after" else "_project_archive"
        with mock.patch.object(synthesize, point, side_effect=Killed), \
                self.assertRaises(Killed):
            self.go(**how)

    def test_a_first_run_then_the_database_is_lost(self) -> None:
        for how in ({}, {"catch_up": True}, {"redo": True}):
            with self.subTest(how):
                self.stored([self.MORNING])
                self.cut(**how)
                self.lose()
                self.stored([self.NOON])
                archive = self.archive()
                self.assertEqual(self.go().partial, [DAY])
                self.assertKept()               # its shape is of what could be read
                self.assertEqual(self.archive(), archive)
                self.assertIn("throughlog morning", archive)
                self.start_again()

    def archive(self) -> str:
        return "".join(p.read_text("utf-8") for p in self.journal.rglob("archive.md"))

    def test_a_day_that_grew_then_an_older_copy_is_put_back(self) -> None:
        self.stored([self.MORNING])
        self.go()
        copy = self.path.read_bytes()
        self.stored([self.NOON])
        self.cut()
        self.lose()
        self.path.write_bytes(copy)
        self.assertKept()
        self.assertIn("throughlog noon", self.text())

    def test_with_its_database_the_day_is_written_as_usual(self) -> None:
        for when in ("before", "after"):
            for grown in (False, True):
                with self.subTest(when, grown=grown):
                    self.stored([self.MORNING])
                    if grown:
                        self.go()
                        self.stored([self.NOON])
                    was = self.record()
                    self.cut(when)
                    now = self.record()
                    self.assertTrue(now.pop("database"))
                    was.pop("database", None)
                    self.assertEqual(now, was)          # nothing else is said of the day
                    self.assertEqual(self.owed(), [DAY])
                    self.assertWritten("throughlog noon" if grown else "throughlog morning")
                    self.assertEqual(self.record()["reason"], daystatus.NO_MODEL)
                    self.assertEqual(self.owed(), [])
                    self.start_again()

    def test_what_is_said_of_a_day_that_waits(self) -> None:
        self.stored([self.MORNING])
        self.go()
        self.lose()
        self.stored([self.MORNING])             # it came back complete
        code, said = self.command("synthesize", "--date", DAY)
        self.assertIn(daystatus.LOST, said)
        asked = self.command("synthesize", "--date", DAY, "--rebuild-partial", answer="n")[1]
        self.assertIn(daystatus.LOST, asked)
        for text in (said, asked):
            for claim in ("not read completely", "cannot be read completely",
                          "could not be read completely", "unreadable records",
                          "written from more"):
                self.assertNotIn(claim, text)

    def test_a_day_that_never_reached_the_journal_has_nothing_to_keep(self) -> None:
        self.stored([self.MORNING])
        self.cut("before")
        self.lose()
        self.stored([self.NOON])
        self.assertWritten("throughlog noon")
        self.stored([self.EVENING])
        self.assertWritten("throughlog evening")

    def test_a_mark_that_cannot_be_saved_does_not_cost_the_archive(self) -> None:
        self.stored([self.MORNING])
        with mock.patch.object(daystatus.safejson, "write_atomic", side_effect=OSError("full")):
            result = self.go()
        self.assertIn("throughlog morning", self.text())
        self.assertIn(daystatus.NOT_SAVED, result.problems)
        self.assertEqual(self.go().problems, [])
        self.assertTrue(self.record()["database"])

    def test_the_owner_s_rebuild(self) -> None:
        self.stored([self.MORNING])
        self.go()
        self.lose()
        self.stored([self.NOON])
        with mock.patch.object(synthesize, "synthesize_project", side_effect=Killed), \
                self.assertRaises(Killed):
            self.command("synthesize", "--date", DAY, "--rebuild-partial", answer="y")
        self.assertNotIn("throughlog morning", self.text())
        self.assertKept()                       # only the owner may finish it
        self.command("synthesize", "--date", DAY, "--rebuild-partial", answer="y")
        self.assertEqual(self.go().partial, [])
        self.assertIn("throughlog noon", self.text())
        self.cut(redo=True)
        self.lose()
        self.stored([self.EVENING])
        self.assertKept()

    def test_retention_does_not_take_a_day_that_was_cut_off(self) -> None:
        self.stored([focus(7)])                 # work in no project has no section
        self.cut_off_record()
        self.assertEqual([d.date for d in self.plan().days], [])
        self.stored([self.MORNING])
        self.cut()
        self.assertEqual([d.date for d in self.plan().days], [])
        self.go()
        self.assertEqual([d.date for d in self.plan().days], [DAY])

    def cut_off_record(self) -> None:
        with self.db() as db:
            daystatus.save(self.journal, {DAY: {"database": db.add_journal_mark()}})

    def test_saving_a_day_does_not_undo_what_an_import_saved_of_another(self) -> None:
        self.stored([self.MORNING])
        daystatus.save(self.journal, {OTHER: {"status": "written", "size": 1}})
        real = synthesize.synthesize_project

        def meanwhile(*args, **kw):
            path = self.journal / daystatus.STATUS_FILE
            records = json.loads(path.read_text("utf-8"))
            records[OTHER]["size"] = 2
            path.write_text(json.dumps(records), "utf-8")
            return real(*args, **kw)
        with mock.patch.object(synthesize, "synthesize_project", side_effect=meanwhile):
            self.go()
        self.assertEqual(daystatus.load(self.journal)[OTHER]["size"], 2)
        self.assertEqual(self.record()["status"], daystatus.FACTS_ONLY)


class RebuildCutOff(LostDatabase):
    """The owner had a day written again from a part and the run was killed. What it did not
    reach is still the only copy, so no later run may finish it without being asked."""
    BEFORE = [LostDatabase.MORNING, window(4, 1, "bracket morning")]
    LATER = [LostDatabase.NOON, window(5, 6, "bracket noon")]
    WHOLE = {"bracket": "bracket morning", "throughlog": "throughlog morning"}
    POINTS = ("before the first archive", "between the projects", "after both")

    def archives(self) -> dict[str, str]:
        return {pid: (self.journal / f"project_{pid}" / "archive.md").read_text("utf-8")
                for pid in self.WHOLE}

    def killed(self, point: str, run) -> None:
        real = synthesize._project_archive
        done = []

        def second(*args, **kw):
            if done:
                raise Killed
            done.append(1)
            return real(*args, **kw)
        where, how = {
            "before the first archive": ("_empty_sections", Killed),
            "between the projects": ("_project_archive", second),
            "after both": ("_record_day_statuses", Killed)}[point]
        with mock.patch.object(synthesize, where, side_effect=how), \
                self.assertRaises(Killed):
            run()

    def rebuild(self) -> tuple[int, str]:
        return self.command("synthesize", "--date", DAY, "--rebuild-partial", answer="y")

    def lost_and_cut(self, point: str) -> bytes:
        """The original database, after a rebuild without it was killed at ``point``."""
        self.stored(self.BEFORE)
        self.go()
        original = self.path.read_bytes()
        self.lose()
        self.stored(self.LATER)
        self.killed(point, self.rebuild)
        noon = [pid for pid, text in self.archives().items() if "noon" in text]
        self.assertEqual(noon, list(self.WHOLE)[:self.POINTS.index(point)])
        return original

    def assertWhole(self) -> None:
        for pid, text in self.archives().items():
            self.assertIn(self.WHOLE[pid], text)
            self.assertNotIn("noon", text)

    def test_the_day_stays_held(self) -> None:
        for point in self.POINTS:
            with self.subTest(point):
                self.lost_and_cut(point)
                for how in ({}, {"catch_up": True}, {"redo": True}):
                    self.assertKept(**how)
                self.lose()
                self.assertKept()
                self.stored([self.EVENING])
                self.assertKept()
                self.assertNotIn("throughlog evening", self.text())
                self.start_again()

    def test_the_original_database_makes_it_whole_again(self) -> None:
        for point in self.POINTS:
            for held in (False, True):
                with self.subTest(point, held=held):
                    original = self.lost_and_cut(point)
                    if held:
                        self.assertKept()
                    self.lose()
                    self.path.write_bytes(original)
                    self.assertEqual(self.owed(), [DAY])        # its size is as it was
                    self.assertEqual([d.date for d in self.plan().days], [])
                    result = self.go()
                    self.assertEqual((result.partial, result.problems), ([], []))
                    self.assertWhole()
                    self.assertEqual(self.owed(), [])
                    self.start_again()

    def test_a_second_rebuild_finishes_it(self) -> None:
        for point in self.POINTS:
            with self.subTest(point):
                self.lost_and_cut(point)
                self.stored([self.EVENING])
                self.assertEqual(self.rebuild()[0], 0)
                self.assertTrue(self.asked)
                self.assertNotIn("morning", "".join(self.archives().values()))
                self.assertWritten("throughlog evening")
                self.start_again()

    def test_a_day_with_damaged_records(self) -> None:
        for point in self.POINTS:
            with self.subTest(point):
                self.stored([*self.BEFORE, *self.LATER])
                self.go()
                with contextlib.closing(sqlite3.connect(self.path)) as db:
                    (good,), = db.execute("SELECT body FROM events WHERE event_id = 'focus-1'")
                self.damage_event("focus-1")
                self.killed(point, self.rebuild)
                files = self.written()
                for how in ({}, {"catch_up": True}, {"redo": True}):
                    result = self.go(**how)
                    self.assertEqual(result.partial, [DAY])
                    self.assertIn(f"{LABEL}: {daystatus.PARTLY_READ}",
                                  "\n".join(result.problems))
                    self.assertEqual(self.written(), files)
                self.sql("UPDATE events SET body = ? WHERE event_id = 'focus-1'", good)
                self.assertEqual(self.owed(), [DAY])
                self.assertEqual(self.go().partial, [])
                for pid, text in self.archives().items():
                    self.assertIn(self.WHOLE[pid], text)
                self.start_again()

    def test_a_known_mark_is_still_replaced_before_the_archive(self) -> None:
        self.stored([*self.BEFORE, *self.LATER])
        self.go()
        self.stored([self.EVENING])
        older = self.path.read_bytes()
        self.damage_event("focus-1")
        was = self.record()["database"]
        self.killed("before the first archive", self.rebuild)
        self.assertNotEqual(self.record()["database"], was)
        self.lose()
        self.path.write_bytes(older)
        self.assertKept()

    def test_an_entry_written_from_a_part_is_written_again(self) -> None:
        from tests.test_synthesize import TieredFake
        self.stored(self.BEFORE)
        self.go(client=TieredFake("All of the morning."), write_entries=True)
        original = self.path.read_bytes()
        self.lose()
        self.stored(self.LATER)
        self.killed("between the projects", lambda: self.go(
            client=TieredFake("Only noon."), write_entries=True, rebuild={DAY},
            catch_up=True))
        self.lose()
        self.path.write_bytes(original)
        again = TieredFake("All of the morning.")
        self.assertEqual(self.go(client=again, write_entries=True).partial, [])
        self.assertEqual(again.entry_calls, 1)          # the other one was never replaced
        entries = "".join(p.read_text("utf-8") for p in self.journal.rglob("entries/*.md"))
        self.assertEqual(entries.count("All of the morning."), 2)
        self.assertNotIn("Only noon.", entries)


class StatusDamaged(LostDatabase):
    """The record of the journaled days cannot be read, so neither can what they drew on."""

    def spoil(self) -> None:
        (self.journal / daystatus.STATUS_FILE).write_text("{", encoding="utf-8")

    def test_the_database_has_a_copy(self) -> None:
        self.stored([self.MORNING])
        self.assertEqual(self.command("synthesize", "--date", DAY)[0], 0)
        self.stored([self.NOON])
        self.spoil()
        self.assertWritten("throughlog noon")

    def test_a_copy_is_no_proof_for_another_database(self) -> None:
        self.stored([self.MORNING])
        self.command("synthesize", "--date", DAY)
        self.lose()
        self.stored([self.NOON])
        self.assertKept()
        self.command("synthesize", "--date", DAY)   # the new one gets a copy as well
        self.spoil()
        self.assertKept()

    def test_with_the_database_lost_too_every_written_day_is_kept(self) -> None:
        self.stored([self.MORNING])
        self.go()
        self.lose()
        self.spoil()
        self.stored([self.NOON])
        self.assertKept()
        self.assertEqual(self.command("synthesize", "--date", DAY, "--rebuild-partial",
                                      answer="y")[0], 0)
        self.stored([self.EVENING])
        self.assertWritten("throughlog evening")

    def test_one_failed_read_of_the_database_settles_nothing(self) -> None:
        self.stored([self.MORNING])
        self.command("synthesize", "--date", DAY)
        for with_copy in (True, False):
            with self.subTest(with_copy):
                if not with_copy:
                    with contextlib.closing(sqlite3.connect(self.path)) as db, db:
                        db.execute("DELETE FROM day_results")
                self.spoil()
                files = self.kept_files()
                with mock.patch.object(daystatus, "open_reader",
                                       side_effect=store.StoreError("busy")):
                    self.assertKept()
                self.assertEqual(self.kept_files(), files)
        with self.db() as db:                   # it can be read again, and has its copy
            db.save_day_results({DAY: {"status": "facts only", "size": 1,
                                       "database": db.journal_marks()[-1]}})
        self.stored([self.NOON])
        self.assertWritten("throughlog noon")

    def test_one_failed_read_of_the_record_itself_settles_nothing(self) -> None:
        self.stored([self.MORNING])
        self.command("synthesize", "--date", DAY)
        self.stored([self.NOON])
        files, real = self.kept_files(), Path.read_text

        def busy(path, *args, **kw):
            if path.name == daystatus.STATUS_FILE:
                raise PermissionError(13, "in use")
            return real(path, *args, **kw)
        with mock.patch.object(Path, "read_text", busy):
            self.assertIn(daystatus.NOT_SAVED, self.go().problems)
        self.assertEqual(self.kept_files(), files)
        self.stored([self.EVENING])
        self.assertWritten("throughlog evening")

    def kept_files(self) -> dict[str, bytes]:
        return {p.name: p.read_bytes() for p in self.journal.glob("day_status.json*")}

    def test_a_missing_one_holds_nothing_back(self) -> None:
        self.stored([self.MORNING])
        self.go()
        (self.journal / daystatus.STATUS_FILE).unlink()
        self.stored([self.NOON])
        self.assertWritten("throughlog noon")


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
