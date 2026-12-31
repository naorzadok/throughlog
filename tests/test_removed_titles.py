"""A day that was written keeps its section when all that changed is that window titles were
deleted after their 7 days, and a day the model could not sort stays owed."""

from __future__ import annotations

import json
import re
import sys
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tests.test_database import DAY
from tests.test_import import PROJECTS, window
from tests.test_import_faults import LABEL
from tests.test_partly_read import PartlyRead

from throughlog import catchup, daystatus, purged, store, synthesize, titles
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


class NotSorted(Removed):
    def owed(self) -> list[str]:
        return catchup.owed(daystatus.load(self.journal), daystatus.day_sizes([self.file]),
                            has_model=True, writes_entries=True)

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
