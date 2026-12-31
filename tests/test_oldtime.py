"""Hours the old recorder counted are left out of every total, and the page says so."""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

import sys
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from throughlog import ask, blocks, cli, journal_view, oldtime, server, synthesize
from throughlog.llm.client import LLMError
from throughlog.schema import make_event

DAY = "20260624"
PROJECTS = [{"id": "throughlog", "name": "throughlog", "status": "active",
             "signals": {"keywords": ["throughlog"]}}]


def clock(hour: int) -> str:
    """That hour as the recorder of this machine writes it: in local time."""
    return datetime(2026, 6, 24, hour).astimezone().isoformat()


def session(hour: int, anchor: str = "throughlog main.py - Editor", n: int = 0) -> dict:
    ev = make_event("FOCUS_SESSION", kind="os", adapter="os_focus",
                    ts_wall=clock(hour),
                    payload={"anchor": anchor, "process": "C:/Apps/Code.exe", "mode": "active",
                             "duration_sec": 1200, "ended": "focus_change",
                             "intent": {"label": "writing", "confidence": 1}}).to_dict()
    ev["event_id"] = f"{hour:02d}{n:02d}".ljust(32, "0")
    return ev


class OldHours(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.journal = self.dir / "journal"
        self.journal.mkdir()
        self.path = self.dir / "events" / f"{DAY}.jsonl"
        self.path.parent.mkdir()
        self.path.write_text("".join(json.dumps(session(h)) + "\n" for h in (8, 12)), "utf-8")

    def switch(self, when: str) -> None:
        for folder in (self.dir, self.journal):
            (folder / oldtime.IMPORT_RECORD).write_text(
                json.dumps({"version": 1, "switched": when, "days": {}}), "utf-8")

    def totals(self) -> set[int]:
        """The day's active seconds, by every road that adds hours up."""
        events = server.day_events(self.dir, DAY, PROJECTS)
        shape = server.week_shapes(self.dir, self.journal, ["2026-06-24"], PROJECTS)[0]
        rows = dict(server.project_durations(events, PROJECTS))
        archive = synthesize.build_archive_section("2026-06-24", cli.gather_events([self.path]))
        day = journal_view.recent_days(oldtime.without_hours(archive, self.journal))[0]
        return {shape.active_sec, rows.get("throughlog", 0), day.active_sec}

    def test_without_an_import_all_hours_count(self) -> None:
        self.assertEqual(self.totals(), {2400})

    def test_hours_before_the_switch_are_left_out_and_later_ones_count(self) -> None:
        self.switch(clock(10))
        self.assertEqual(self.totals(), {1200})
        self.switch("2026-06-25T10:00:00+00:00")
        self.assertEqual(self.totals(), {0})

    def test_the_day_keeps_its_hash_so_no_entry_is_written_again(self) -> None:
        before = synthesize._day_fingerprints(cli.gather_events([self.path]))
        self.switch("2026-06-25T10:00:00+00:00")
        self.assertEqual(synthesize._day_fingerprints(cli.gather_events([self.path])), before)

    def test_no_text_claims_zero_seconds_and_the_intent_is_still_read(self) -> None:
        self.switch("2026-06-25T10:00:00+00:00")
        events = cli.gather_events([self.path])
        section = synthesize.build_archive_section("2026-06-24", events, for_model=True)
        self.assertNotIn("0s", section)
        self.assertNotIn("Time by activity", section)
        line = next(x for x in section.splitlines() if "main.py" in x)
        self.assertEqual(journal_view.session_parts(line),
                         ("throughlog main.py - Editor", 0, "writing"))
        self.assertNotIn("0s", synthesize.summarize_event(events[0]))

    def test_a_shape_saved_before_the_switch_gives_no_hours(self) -> None:
        events = server.day_events(self.dir, DAY, PROJECTS)
        shape = blocks.DayShape("2026-06-24", tuple(blocks.day_fold(DAY, events).blocks), 50)
        saved = self.journal / synthesize.SHAPES_DIR / "2026-06-24.json"
        saved.parent.mkdir()
        saved.write_text(json.dumps(shape.to_dict()), "utf-8")
        text = saved.read_text("utf-8")
        self.assertEqual(self.totals(), {2400})
        self.switch("2026-06-25T10:00:00+00:00")
        got = synthesize.load_day_shape(self.journal, DAY)
        self.assertEqual((got.active_sec, got.machine_sec, len(got.blocks)),
                         (0, 0, len(shape.blocks)))
        self.assertEqual(saved.read_text("utf-8"), text)
        self.switch("2026-06-23T10:00:00+00:00")
        self.assertEqual(synthesize.load_day_shape(self.journal, DAY).active_sec, 2400)

    def test_an_old_archive_is_shown_without_its_hours_and_not_changed(self) -> None:
        with self.path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(session(14, "Weekly plan - Zoom Meeting")) + "\n")
        section = synthesize.build_archive_section("2026-06-24", cli.gather_events([self.path]))
        self.assertIn("Time by activity", section)
        folder = self.journal / "project_throughlog"
        folder.mkdir()
        text = (section + "\n" + section.replace("2026-06-24", "2026-06-26")
                + "\n### Commits\n- 09:00 — wait (30s, max)\n")
        (folder / "archive.md").write_text(text, "utf-8")
        self.switch("2026-06-25T10:00:00+00:00")
        shown = oldtime.without_hours(text, self.journal)
        old, new = shown.split("## 2026-06-26")
        self.assertNotIn("1200s", old)
        self.assertNotIn("Time by activity", old)
        self.assertIn("writing", old)
        self.assertEqual(new, text.split("## 2026-06-26")[1])
        page = server.archive_html(self.journal, "throughlog", expand=True)
        self.assertEqual(page.count("1200s"), 3)
        self.assertIn("Hours before 2026-06-25 are not counted", page)
        self.assertEqual((folder / "archive.md").read_text("utf-8"), text)

    def test_the_pages_say_which_hours_are_missing(self) -> None:
        page = lambda: server.day_shape_html(self.dir, DAY, [DAY], projects=PROJECTS,
                                             journal_dir_path=self.journal)
        board = lambda: server.board_html(self.journal, [("throughlog", "throughlog")],
                                          data_dir_path=self.dir, today="2026-06-24")
        self.assertNotIn("not counted", page() + board())
        self.switch("2026-06-25T10:00:00+00:00")
        for html in (page(), board()):
            self.assertIn("Hours before 2026-06-25 are not counted", html)

    def synth(self, client=None, **options) -> synthesize.SynthesisRun:
        return cli.run_pipeline(
            cli.gather_events([self.path]), PROJECTS, journal_dir=self.journal, client=client,
            today="2026-06-24", options=synthesize.SynthesisOptions(redo=True, **options))

    def add_a_call(self) -> None:
        with self.path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(session(9, "throughlog plan - Zoom Meeting")) + "\n")

    def test_writing_a_day_again_keeps_the_durations_it_had(self) -> None:
        self.add_a_call()
        for when in (clock(10), "2026-06-25T10:00:00+00:00"):
            with self.subTest(when):
                (self.journal / oldtime.IMPORT_RECORD).unlink(missing_ok=True)
                (self.dir / oldtime.IMPORT_RECORD).unlink(missing_ok=True)
                self.synth()
                files = [self.journal / "project_throughlog" / "archive.md",
                         self.journal / synthesize.SHAPES_DIR / "2026-06-24.json"]
                before = [p.read_text("utf-8") for p in files]
                self.assertIn("1200s", before[0])
                self.assertIn("Time by activity", before[0])
                self.switch(when)
                self.synth()
                self.assertEqual([p.read_text("utf-8") for p in files], before)

    def test_old_lines_of_the_day_of_the_switch_are_hidden_too(self) -> None:
        archive = synthesize.build_archive_section("2026-06-24", cli.gather_events([self.path]))
        self.switch(clock(10))
        shown = oldtime.without_hours(archive, self.journal)
        self.assertEqual((shown.count("1200s"), shown.count(oldtime.NOT_TIMED)), (1, 1))
        self.assertNotIn("Time by activity", shown)

    def test_no_prompt_gets_old_hours_from_the_journal(self) -> None:
        prompts: list[str] = []

        class Client:
            """Fails every entry, so the day falls back to its archive text."""
            def chat(self, system: str, user: str, *, label: str = "", **kw) -> str:
                prompts.append(system + user)
                raise LLMError("no answer")
        self.add_a_call()
        self.switch("2026-06-25T10:00:00+00:00")
        for batch in ("day", "week"):
            self.synth(Client(), write_entries=True, entry_batch=batch,
                       summary_cadence="month")
        entries = next((self.journal / "project_throughlog" / "entries").glob("*.md"))
        self.assertIn("1200s", entries.read_text("utf-8"))
        prior = synthesize.read_prior_entries(
            entries.parent.parent, "20260625", synthesize.SynthesisOptions(write_entries=True))
        synthesize.summarize_period(self.journal, "2026-06", "month", client=Client())
        asked = "".join(p.text for p in ask.load_corpus(self.journal))
        self.assertEqual((bool(prompts), bool(asked)), (True, True))
        for text in (*prompts, *(body for _, body in prior), asked):
            self.assertNotIn("1200s", text)
            self.assertNotIn("Time by activity", text)
        page = server.entries_html(self.journal, "throughlog", expand=True)
        self.assertNotIn("1200s", page)

    def test_a_damaged_record_shows_hours_as_before(self) -> None:
        (self.dir / oldtime.IMPORT_RECORD).write_text("{", "utf-8")
        self.assertIsNone(oldtime.until(self.dir))


if __name__ == "__main__":
    unittest.main()
