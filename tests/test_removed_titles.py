"""A day that was written keeps its section when all that changed is that window titles were
deleted after their 7 days, and a day the model could not sort stays owed."""

from __future__ import annotations

import json
import re
import sys
import unittest
from datetime import date, datetime
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tests import test_partly_read
from tests.test_database import DAY
from tests.test_import import PROJECTS, window
from tests.test_import_faults import LABEL
from tests.test_partly_read import PartlyRead

from throughlog import (catchup, cli, daystatus, purged, retention, store, synthesize,
                        titles)
from throughlog.llm.client import LLMError
from throughlog.llm.prompts import CATEGORIZE_SYSTEM, ENTRY_SYSTEM, DAILY_SEP

ENTRIES = {"write_entries": True}
OWN = window(1, 0, "throughlog parser")
SKETCH = window(2, 60, "girder sketch", duration_sec=1800)
OTHER_SKETCH = window(3, 4000, "girder plan", duration_sec=1200)
LATE = window(4, 9000, "throughlog late work")
OUTSIDE = window(5, 6000, "holiday photos")


class Local:
    """A model on this machine: it knows that girders belong to the project."""

    leaves_computer = False

    def __init__(self, *, sorts: bool = True) -> None:
        self.sorts, self.entries = sorts, 0

    def chat(self, system, user, **_kw):
        if system == CATEGORIZE_SYSTEM:
            if not self.sorts:
                raise LLMError("no answer")
            found = re.findall(r"\[(\d+)\] [^\n]*\n  app=[^\n]*girder", user)
            return json.dumps({"assignments": [
                {"index": int(i), "project_id": "throughlog", "confidence": 0.9, "reason": ""}
                for i in found]})
        if system == ENTRY_SYSTEM:
            self.entries += 1
            return f"Prose number {self.entries}, " + (
                "with the girder." if "girder" in user else "without it.")
        return f"# Overview\n\nAll of it.\n{DAILY_SEP}\nIn brief."


class Removed(PartlyRead):
    def setUp(self) -> None:
        super().setUp()
        patch = mock.patch.object(titles.cfgmod, "registered_projects", return_value=PROJECTS)
        patch.start()
        self.addCleanup(patch.stop)

    def journal_text(self) -> dict[str, str]:
        return {**self.written(), **{p.name: p.read_text("utf-8")
                                     for p in self.journal.rglob("entries/*.md")}}

    def a_week_passes(self) -> None:
        out = titles.clean(self.dir, self.journal, everything=False,
                           now=datetime.fromisoformat("2026-07-10T12:00:00+03:00"))
        self.assertEqual((out.problem, out.cleaned > 0), ("", True))

    def write(self, *events: dict, **how) -> dict[str, str]:
        self.stored([*events])
        self.go(client=Local(), **ENTRIES, **how)
        text = self.journal_text()
        self.assertIn("girder", "".join(text.values()))
        self.a_week_passes()
        return text

    def archive(self) -> str:
        return "".join(p.read_text("utf-8") for p in self.journal.rglob("archive.md"))


class OnlyTitlesWereRemoved(Removed):
    def test_the_day_stays_as_it_was_and_is_named(self) -> None:
        before = self.write(OWN, SKETCH, OUTSIDE)
        record = self.record()
        for how in ({}, {"redo": True}, {"catch_up": True}):
            with self.subTest(how):
                model = Local()
                result = self.go(client=model, **ENTRIES, **how)
                self.assertEqual(self.journal_text(), before)
                self.assertEqual(model.entries, 0)
                said = [p for p in result.problems if p.startswith(LABEL)]
                self.assertEqual(len(said), 1, result.problems)
                self.assertIn("titles", said[0])
                self.assertIn("kept", said[0])
                self.assertEqual(self.record(), record)

    def test_also_when_the_project_has_nothing_else_that_day(self) -> None:
        before = self.write(SKETCH, OUTSIDE)
        record = self.record()
        result = self.go(client=Local(), **ENTRIES)
        self.assertEqual(self.journal_text(), before)
        self.assertIn("kept", "".join(result.problems))
        self.assertEqual(self.record(), record)

    def test_the_command_says_it(self) -> None:
        before = self.write(OWN, SKETCH)
        code, said = self.command("synthesize", "--date", DAY)
        self.assertEqual(code, 0, said)
        self.assertIn(daystatus.TITLES_GONE, said)
        self.assertEqual(self.journal_text(), before)

    def test_an_entry_still_owed_is_written_and_the_archive_stays(self) -> None:
        self.stored([OWN, SKETCH])

        class NoEntry(Local):
            def chat(self, system, user, **kw):
                if system == ENTRY_SYSTEM:
                    raise LLMError("no answer")
                return super().chat(system, user, **kw)
        self.go(client=NoEntry(), **ENTRIES)
        archive = self.archive()
        self.a_week_passes()
        result = self.go(client=Local(), **ENTRIES)
        self.assertEqual(self.archive(), archive)
        self.assertIn("Prose number 1", self.journal_text()["2026-06.md"])
        self.assertIn(daystatus.TITLES_GONE, "".join(result.problems))
        self.assertEqual(self.record()["status"], daystatus.WRITTEN)


class SomethingElseChanged(Removed):
    def test_a_day_that_gained_events_is_written_and_said(self) -> None:
        self.write(OWN, SKETCH)
        self.stored([LATE])
        result = self.go(client=Local(), **ENTRIES)
        self.assertIn("throughlog late work", self.archive())
        said = "".join(p for p in result.problems if p.startswith(LABEL))
        self.assertIn("written again", said)
        self.assertIn(daystatus.TITLES_GONE, said)
        self.assertEqual(self.go(client=Local(), **ENTRIES).problems, [])   # once

    def test_forget_is_followed(self) -> None:
        for name in ("girder plan", "throughlog parser"):
            with self.subTest(name):
                for path in [*self.dir.glob("throughlog.db*")]:
                    path.unlink()
                for path in self.journal.rglob("*.*"):
                    if path.is_file():
                        path.unlink()
                self.stored([OWN, SKETCH, OTHER_SKETCH, LATE])
                self.go(client=Local(), **ENTRIES)
                self.assertIn(name, self.archive())
                code, said = self.command("forget", "--title", name, "--yes")
                self.assertEqual(code, 0, said)
                self.a_week_passes()
                self.go(client=Local(), **ENTRIES)
                self.assertNotIn(name, self.archive())

    def test_forget_of_a_window_that_lost_its_title(self) -> None:
        self.write(OWN, SKETCH, OTHER_SKETCH)
        with store.Database(self.path) as db, db.editing():
            db.remove_events([], ["focus-3"])
        self.go(client=Local(), **ENTRIES)
        self.assertNotIn("girder plan", self.archive())


class Forgotten(Removed):
    """No event of the day belongs to the project any more, and ``forget`` took some or all."""

    def said(self, result) -> str:
        return "".join(p for p in result.problems if p.startswith(LABEL))

    def sections(self) -> dict[str, str]:
        return {k: v for k, v in self.journal_text().items() if k.endswith(".md")}

    def forget(self, title: str) -> None:
        code, said = self.command("forget", "--title", title, "--yes")
        self.assertEqual(code, 0, said)

    def assert_replaced(self, said: str, *names: str) -> None:
        text = "".join(self.journal_text().values())
        for name in names:
            self.assertNotIn(name, text)
        self.assertIn(daystatus.FORGOTTEN, said)
        self.assertNotIn("written again", said)
        self.assertIn(f"## {LABEL}", self.archive())

    def assert_stands(self, before: dict[str, str], said: str) -> None:
        self.assertEqual(self.sections(), before)
        self.assertIn(daystatus.STANDS, said)
        self.assertIn("by hand", said)
        self.assertNotIn(daystatus.FORGOTTEN, said)
        self.assertNotIn("written again", said)

    def test_nothing_of_it_stays_in_the_section_or_the_entry(self) -> None:
        self.stored([OWN, SKETCH, OUTSIDE])
        self.go(client=Local(), **ENTRIES)
        self.assertIn("with the girder", "".join(self.sections().values()))
        self.forget("throughlog parser")
        self.forget("girder sketch")
        self.assert_replaced(self.said(self.go(client=Local(), **ENTRIES)),
                             "throughlog parser", "girder sketch", "with the girder")
        self.assertEqual(self.said(self.go(client=Local(), **ENTRIES)), "")      # once
        plan = retention.plan_retention(
            self.dir, self.journal, retention.RetentionPolicy(raw_days=30),
            today=date(2026, 12, 1), projects=PROJECTS, automatic=True, writes_entries=True,
            has_model=True)
        self.assertEqual(([d.date for d in plan.days], plan.held), ([DAY], []))

    def test_a_window_that_only_lost_its_title_is_still_there(self) -> None:
        self.write(OWN, SKETCH, OUTSIDE)
        before = self.sections()
        self.forget("throughlog parser")
        self.assert_stands(before, self.said(self.go(client=Local(), **ENTRIES)))
        self.assertEqual(self.record()["status"], daystatus.WRITTEN)

    def test_a_project_that_was_paused_removed_or_changed_keeps_its_day(self) -> None:
        self.stored([OWN, SKETCH, OTHER_SKETCH, LATE])
        self.go(client=Local(), **ENTRIES)
        before = self.sections()
        self.forget("girder plan")
        rest = PROJECTS[1:]
        for name, projects in (
                ("paused", [{**PROJECTS[0], "status": "paused"}, *rest]), ("removed", rest),
                ("other keywords", [{**PROJECTS[0], "signals": {"keywords": ["x-other"]}},
                                    *rest])):
            for how in ({}, {"catch_up": True}):
                with self.subTest(name, **how), \
                        mock.patch.object(test_partly_read, "PROJECTS", projects):
                    model = NoAnswer() if name == "other keywords" else Local()
                    self.assert_stands(before, self.said(self.go(client=model, **ENTRIES,
                                                                 **how)))
        self.go(client=Local(), **ENTRIES)          # the project is back: forget is followed
        self.assertNotIn("girder plan", self.archive())
        self.assertIn("girder sketch", self.archive())

    def test_an_outage_after_forget_removes_nothing(self) -> None:
        self.stored([OWN, SKETCH])
        self.go(client=Local(), **ENTRIES)
        before = self.sections()
        self.forget("throughlog parser")
        self.assert_stands(before, self.said(self.go(client=Local(sorts=False), **ENTRIES)))
        self.go(client=Local(), **ENTRIES)
        self.assertNotIn("throughlog parser", self.archive())
        self.assertIn("girder sketch", self.archive())

    def test_titles_that_only_aged_out_take_nothing_away(self) -> None:
        self.write(OWN, SKETCH, OUTSIDE)
        before = self.sections()
        # The project's own window belongs to nobody now, and nothing was deleted.
        with mock.patch.dict(PROJECTS[0]["signals"], {"keywords": ["other"]}):
            said = self.said(self.go(client=Local(), **ENTRIES))
        self.assertEqual(self.sections(), before)
        self.assertIn("kept as it is", said)
        self.assertNotIn("written again", said)

    def test_the_command_says_it_without_a_model(self) -> None:
        self.stored([OWN, SKETCH, OUTSIDE])
        self.go(client=Local(), **ENTRIES)
        self.forget("throughlog parser")
        self.forget("girder sketch")
        code, said = self.command("synthesize", "--date", DAY)
        self.assertEqual(code, 0, said)
        self.assert_replaced(said, "throughlog parser", "girder sketch")

    def test_the_window_a_model_placed_was_forgotten(self) -> None:
        self.stored([SKETCH, OUTSIDE])
        self.go(client=Local(), **ENTRIES)
        self.forget("girder sketch")
        self.assert_replaced(self.said(self.go(client=Local(), **ENTRIES)), "girder sketch")

    def test_a_window_no_model_placed_this_time_is_still_owed(self) -> None:
        self.stored([OWN, SKETCH])
        self.go(client=Local(), **ENTRIES)
        before = self.sections()
        self.forget("throughlog parser")
        self.assert_stands(before, self.said(self.go(**ENTRIES)))
        self.assertEqual(catchup.owed(daystatus.load(self.journal), daystatus.day_sizes(
            [self.file]), has_model=True, writes_entries=True), [DAY])
        self.go(client=Local(), **ENTRIES)
        self.assertIn("girder sketch", self.archive())
        self.assertNotIn("throughlog parser", self.archive())

    def test_events_without_an_id_are_not_called_forgotten(self) -> None:
        self.day_file([{k: v for k, v in ev.items() if k != "event_id"}
                       for ev in (SKETCH, SKETCH, OTHER_SKETCH)])
        self.go(client=Local(), **ENTRIES)
        before = self.sections()
        self.assertEqual(self.archive().count("girder sketch"), 2, self.archive())
        said = self.said(self.go(client=None, **ENTRIES))
        self.assertEqual(self.sections(), before)
        self.assertNotIn(daystatus.FORGOTTEN, said)
        self.assertNotIn(daystatus.STANDS, said)
        ids = [[e.event_id for e in cli.gather_events([self.file])] for _ in range(2)]
        self.assertEqual((ids[0], len(set(ids[0]))), (ids[1], 3))

    def test_an_older_record_cannot_tell_so_the_section_stays_and_that_is_said(self) -> None:
        self.write(OWN, SKETCH, OUTSIDE)
        before = self.sections()
        path = self.journal / synthesize.SYNTH_STATE_FILE
        state = json.loads(path.read_text("utf-8"))
        state["throughlog"]["placed"][DAY]["others"] = "0" * 64
        path.write_text(json.dumps(state), "utf-8")
        self.forget("throughlog parser")
        said = self.said(self.go(client=Local(), **ENTRIES))
        self.assertEqual(self.sections(), before)
        self.assertIn(daystatus.STANDS, said)
        self.assertIn("by hand", said)
        self.assertNotIn("written again", said)

    def test_so_does_a_day_no_model_placed_anything_in(self) -> None:
        self.stored([OWN, OUTSIDE])
        self.go(client=Local(), **ENTRIES)
        before = self.sections()
        self.forget("throughlog parser")
        said = self.said(self.go(client=Local(), **ENTRIES))
        self.assertEqual(self.sections(), before)
        self.assertIn(daystatus.STANDS, said)
        self.assertEqual(self.said(self.go(client=Local(), **ENTRIES)), "")      # once

    def test_a_batch_with_a_part_of_the_day_replaces_nothing(self) -> None:
        self.write(OWN, SKETCH)
        before = self.sections()
        [bare] = [e for e in cli.gather_events([self.file], set()) if e.event_id == "focus-2"]
        cli.run_pipeline([bare], PROJECTS, journal_dir=self.journal, client=Local(),
                         today="2026-06-25", options=synthesize.SynthesisOptions(**ENTRIES))
        self.assertEqual(self.sections(), before)

    def test_an_entry_that_was_not_written_again_is_not_said_to_be(self) -> None:
        self.write(OWN, SKETCH, LATE)
        self.forget("throughlog parser")
        said = self.said(self.go(client=None, **ENTRIES))
        self.assertNotIn("girder sketch", self.archive())
        self.assertIn("with the girder", self.journal_text()["2026-06.md"])
        self.assertIn("its entry is still the earlier one", said)


class NoAnswer(Local):
    """It replies, and never with what was asked for."""

    asked = 0

    def chat(self, system, user, **kw):
        if system == CATEGORIZE_SYSTEM:
            self.asked += 1
            return "I would rather not."
        return super().chat(system, user, **kw)


class Nights(Removed):
    def owed(self) -> list[str]:
        return catchup.owed(daystatus.load(self.journal), daystatus.day_sizes([self.file]),
                            has_model=True, writes_entries=True)

    def night(self, n: int, model, **how) -> str:
        return "".join(self.go(client=model, today=f"2026-06-{24 + n}", **ENTRIES,
                               **how).problems)


class NotSorted(Nights):
    def test_a_day_the_model_could_not_sort_is_owed_until_it_can(self) -> None:
        self.stored([OWN, SKETCH])
        result = self.go(client=Local(sorts=False), **ENTRIES)
        self.assertEqual(self.record()["status"], daystatus.FAILED)
        self.assertEqual(self.owed(), [DAY])
        self.assertIn(LABEL, "".join(result.problems))
        self.go(client=Local(sorts=False), **ENTRIES)
        self.assertEqual((self.owed(), self.record()["attempts"]), ([DAY], 2))
        self.go(client=Local(), **ENTRIES)
        self.assertIn("girder sketch", self.archive())
        self.assertEqual((self.owed(), self.record()["status"]), ([], daystatus.WRITTEN))

    def test_a_model_that_never_answers_is_left_alone_after_three_nights(self) -> None:
        self.stored([OWN, SKETCH])
        self.night(1, NoAnswer())
        self.night(1, NoAnswer())                       # the same night counts once
        self.night(2, Local(sorts=False))               # an outage says nothing about the day
        self.night(3, NoAnswer())
        self.assertEqual(self.owed(), [DAY])
        said = self.night(4, NoAnswer())
        self.assertIn(daystatus.NEEDS_REVIEW, said)
        self.assertEqual(self.owed(), [])
        plan = retention.plan_retention(
            self.dir, self.journal, retention.RetentionPolicy(raw_days=30),
            today=date(2026, 12, 1), projects=PROJECTS, automatic=True, writes_entries=True,
            has_model=True)
        self.assertEqual(([d.date for d in plan.days], plan.held), ([DAY], []))
        for how in ({}, {"catch_up": True}):
            model = NoAnswer()
            self.assertNotIn(daystatus.NEEDS_REVIEW, self.night(5, model, **how))
            self.assertEqual((model.asked, self.owed()), (0, []))
        self.go(client=None, **ENTRIES)
        self.assertEqual(self.owed(), [])
        self.night(6, Local(), redo=True)
        self.assertIn("girder sketch", self.archive())
        self.assertNotIn(daystatus.NEEDS_REVIEW, json.dumps(self.record()))

    def test_what_arrives_after_that_is_asked_about(self) -> None:
        self.stored([OWN, SKETCH])
        for n in (1, 2, 3):
            self.night(n, NoAnswer())
        self.assertEqual(self.owed(), [])
        self.stored([OTHER_SKETCH])
        self.assertEqual(self.owed(), [DAY])
        self.night(4, Local())
        self.assertIn("girder plan", self.archive())
        self.assertEqual(self.owed(), [])

    def test_an_empty_or_cut_off_reply_counts_as_one(self) -> None:
        self.stored([OWN, SKETCH])

        class Cut(Local):
            def chat(self, system, user, **kw):
                if system == CATEGORIZE_SYSTEM:
                    raise LLMError("exhausted 3 retries: empty completion")
                return super().chat(system, user, **kw)
        for n in (1, 2, 3):
            self.night(n, Cut())
        self.assertEqual(self.owed(), [])

    def test_an_answer_that_names_no_project_is_an_answer(self) -> None:
        self.stored([OWN, OUTSIDE])
        self.go(client=Local(), **ENTRIES)
        self.assertEqual(self.owed(), [])

    def test_without_a_title_there_is_nothing_left_to_sort(self) -> None:
        self.stored([OWN, SKETCH])
        self.go(client=Local(sorts=False), **ENTRIES)
        self.a_week_passes()
        self.go(client=Local(sorts=False), **ENTRIES)
        self.assertEqual(self.owed(), [])


class PlacedBefore(Nights):
    """The day was written with a window a model placed, and now no model sorts it."""

    def setUp(self) -> None:
        super().setUp()
        self.stored([OWN, SKETCH])
        self.go(client=Local(), **ENTRIES)
        self.before = self.sections()

    def sections(self) -> dict[str, str]:
        return {k: v for k, v in self.journal_text().items()
                if k.endswith("archive.md") or k == "2026-06.md"}

    def assert_kept(self, said: str) -> None:
        self.assertEqual(self.sections(), self.before)
        self.assertIn(daystatus.KEPT_UNSORTED, said)
        self.assertIn("kept as written", said)

    def plan(self) -> retention.RetentionPlan:
        return retention.plan_retention(
            self.dir, self.journal, retention.RetentionPolicy(raw_days=30),
            today=date(2026, 12, 1), projects=PROJECTS, automatic=True, writes_entries=True,
            has_model=True)

    def test_three_bad_nights_and_then_a_good_one(self) -> None:
        for n in (1, 2):
            self.assert_kept(self.night(n, NoAnswer()))
            self.assertEqual(self.owed(), [DAY])
        self.assert_kept(self.night(3, Local(sorts=False)))
        self.assertEqual(self.owed(), [DAY])
        self.night(4, Local())
        self.assertEqual(self.sections(), self.before)
        self.assertEqual((self.owed(), self.record()["status"]), ([], daystatus.WRITTEN))

    def test_giving_up_loses_nothing(self) -> None:
        for n in (1, 2, 3):
            said = self.night(n, NoAnswer())
            self.assert_kept(said)
        self.assertIn(daystatus.NEEDS_REVIEW, said)
        self.assertEqual(self.owed(), [])
        for how in ({}, {"catch_up": True}):
            model = NoAnswer()
            self.assert_kept(self.night(4, model, **how))
            self.assertEqual((model.asked, self.owed()), (0, []))
        self.assert_kept(self.night(5, None))
        self.assert_kept(self.night(6, NoAnswer(), redo=True))
        plan = self.plan()
        self.assertEqual(([d.date for d in plan.days], len(plan.held)), ([], 1))
        self.night(7, Local(), redo=True)
        self.assertEqual({k: v for k, v in self.sections().items() if "archive" in k},
                         {k: v for k, v in self.before.items() if "archive" in k})

    def test_and_the_events_may_go_after_that(self) -> None:
        for n in (1, 2, 3):
            self.night(n, NoAnswer())
        plan = self.plan()
        self.assertEqual(([d.date for d in plan.days], plan.held), ([DAY], []))
        self.assertEqual(retention.apply_retention(plan).errors, [])
        self.night(4, Local())
        self.assertEqual(self.sections(), self.before)

    def test_what_came_since_is_named_and_keeps_the_day_owed(self) -> None:
        self.stored([LATE])
        for n in (1, 2, 3, 4):
            said = self.night(n, NoAnswer())
            self.assert_kept(said)
            self.assertIn("came since", said)
            self.assertEqual(self.owed(), [DAY])
        model = NoAnswer()
        self.night(5, model, catch_up=True)
        self.assertEqual((model.asked, self.owed()), (0, [DAY]))    # given up, not lost
        self.assertEqual(self.plan().days, [])
        self.night(6, Local(), redo=True)
        self.assertIn("throughlog late work", self.archive())
        self.assertIn("girder sketch", self.archive())
        self.assertEqual(self.owed(), [])

    def test_what_was_forgotten_since_is_said(self) -> None:
        self.stored([LATE])
        self.go(client=Local(), **ENTRIES)
        self.before = self.sections()
        self.command("forget", "--title", "throughlog late work", "--yes")
        said = self.night(1, NoAnswer())
        self.assert_kept(said)
        self.assertIn("may name what was deleted", said)
        self.night(2, Local())
        self.assertNotIn("throughlog late work", self.archive())

    def test_a_model_that_is_not_asked_about_it_changes_nothing(self) -> None:
        cloud = Local()
        cloud.leaves_computer = True
        for model in (None, cloud):
            self.assert_kept(self.night(1, model))
            self.assertEqual(self.owed(), [])
        code, said = self.command("synthesize", "--date", DAY)
        self.assertEqual(code, 0, said)
        self.assert_kept(said)

    def test_an_answer_that_names_no_project_is_followed(self) -> None:
        class Nobody(Local):
            def chat(self, system, user, **kw):
                return '{"assignments": []}' if system == CATEGORIZE_SYSTEM \
                    else super().chat(system, user, **kw)
        self.night(1, Nobody())
        self.assertNotIn("girder sketch", self.archive())

    def test_an_entry_still_owed_is_written_and_the_archive_stays(self) -> None:
        class NoEntry(Local):
            def chat(self, system, user, **kw):
                if system == ENTRY_SYSTEM:
                    raise LLMError("no answer")
                return super().chat(system, user, **kw)
        self.stored([OTHER_SKETCH])
        self.go(client=NoEntry(), **ENTRIES)
        archive = self.archive()
        self.assertIn("girder plan", archive)
        self.assertIn(daystatus.KEPT_UNSORTED, self.night(1, NoAnswer()))
        self.assertEqual(self.archive(), archive)
        self.night(2, Local())
        self.assertEqual(self.archive(), archive)
        self.assertEqual(self.owed(), [])


class Rebuild(PartlyRead):
    MORNING, NOON = window(1, 0, "throughlog morning"), window(2, 5, "throughlog noon")

    def partly(self) -> dict[str, str]:
        self.stored([self.MORNING])
        self.go()
        for p in self.dir.glob("throughlog.db*"):
            p.unlink()
        self.stored([self.NOON])
        return self.written()

    def test_it_does_not_start_when_the_day_cannot_be_recorded(self) -> None:
        before = self.partly()
        with mock.patch.object(daystatus, "change", return_value=False):
            code, said = self.command("synthesize", "--date", DAY, "--rebuild-partial",
                                      answer="y")
        self.assertEqual(code, 1, said)
        self.assertIn("day_status.json", said)
        self.assertIn("not changed", said)
        self.assertEqual(self.written(), before)
        code, said = self.command("synthesize", "--date", DAY, "--rebuild-partial", answer="y")
        self.assertEqual(code, 0, said)
        self.assertIn("throughlog noon", "".join(self.written().values()))

    def test_an_old_state_file_does_not_call_the_day_done(self) -> None:
        self.partly()
        path = self.journal / synthesize.SYNTH_STATE_FILE
        path.write_text(json.dumps({"throughlog": {"synth_days": ["20260601", DAY]}}), "utf-8")
        seen = {}

        def stop(_dir, state):
            seen.update(json.loads(json.dumps(state)))
            raise KeyboardInterrupt
        with mock.patch.object(synthesize, "_save_synth_state", side_effect=stop), \
                self.assertRaises(KeyboardInterrupt):
            self.go(client=Local(), rebuild={DAY}, catch_up=True, **ENTRIES)
        self.assertEqual(set(synthesize._entered(seen["throughlog"])), {"20260601"})

    def test_nor_when_its_new_entry_could_not_be_written(self) -> None:
        self.partly()
        path = self.journal / synthesize.SYNTH_STATE_FILE
        path.write_text(json.dumps({"throughlog": {"synth_days": ["20260601", DAY]}}), "utf-8")

        class Down(Local):
            def chat(self, system, user, **_kw):
                raise LLMError("no answer")
        self.go(client=Down(), rebuild={DAY}, catch_up=True, **ENTRIES)
        state = json.loads(path.read_text("utf-8"))
        self.assertEqual(set(synthesize._entered(state["throughlog"])), {"20260601"})


if __name__ == "__main__":
    unittest.main()
