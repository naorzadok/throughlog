"""Importing the old day files: complete, repeatable, private, and with a way back."""

from __future__ import annotations

import contextlib
import io
import json
import shutil
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

from tests.test_database import DAY, REPO, at, focus, save
from tests.test_store_reading import Reading, plain

from throughlog import cli, forget, importer, oldtime, purged, store, synthesize
from throughlog.bus import EventBus
from throughlog.importer import Refused, Setup
from throughlog.llm import client as llm_client
from throughlog.privacy.allowlist import Allowlist
from throughlog.privacy.app_policy import AppPolicy
from throughlog.privacy.titles import TITLE_NOT_KEPT
from throughlog.schema import NormalizedEvent
from throughlog.timeline import save_count

PROJECTS = [{"id": "throughlog", "name": "throughlog", "status": "active", 
             "signals": {"paths": [REPO], "keywords": ["throughlog"]}},
            {"id": "bracket", "name": "bracket", "status": "active",
             "signals": {"keywords": ["bracket"]}}]
KEY = "sk-ant-api03-" + "Ab3dEf6hIj9kLm2nOp5q" * 3
CAD = "~/Desktop/cad/bracket"           # as the gate wrote it


def captured(events: list[dict]) -> list[dict]:
    """As the gate wrote them: the home folder is ``~`` and the windows are a project's."""
    out = json.loads(json.dumps(events).replace("C:/Users/dev", "~"))
    for ev in out:
        if str(ev["payload"].get("anchor", "")).startswith("window "):
            ev["payload"]["anchor"] = "throughlog " + ev["payload"]["anchor"]
    return out


def no_id(ev: dict) -> dict:
    return {**ev, "event_id": ""}


def window(n: int, seconds: float, title: str, **payload) -> dict:
    return focus(n, seconds, payload={"anchor": title, "process": "editor.exe",
                                      "duration_sec": 5, **payload})


class Importing(Reading):
    def setUp(self) -> None:
        super().setUp()
        self.journal = self.dir / "journal"
        self.journal.mkdir()
        # No import may reach a model; the client is the only way to one.
        for name in ("urlopen",):
            patch = mock.patch(f"urllib.request.{name}", side_effect=AssertionError("network"))
            patch.start()
            self.addCleanup(patch.stop)

    def day_file(self, events: list[dict], extra: str = "") -> None:
        super().day_file(captured(events), extra)

    def stored(self, events: list[dict]) -> None:
        super().stored(captured(events))

    def setup(self, **kw) -> Setup:
        return Setup(self.dir, self.journal, kw.pop("projects", PROJECTS), **kw)

    def run_import(self, **kw) -> importer.Result:
        return importer.run(self.setup(**kw))

    def one(self, result: importer.Result, day: str = DAY) -> importer.DayResult:
        return next(d for d in result.days if d.day == day)

    def dump(self) -> list:
        with self.db() as db:
            return [db.day_rows(d) for d in db.days()]

    def raw_text(self) -> str:
        return "".join(p.read_bytes().decode("utf-8", "replace")
                       for p in self.dir.glob(store.DB_NAME + "*"))

    def held(self) -> list[dict]:
        with self.db() as db:
            return list(db.events(DAY))


class Complete(Importing):
    def test_an_imported_day_reads_as_before_from_the_database_alone(self) -> None:
        self.day_file(self.sample())
        before = plain(self.read()[0])
        day = self.one(self.run_import())
        self.assertEqual((day.problem, day.new, day.differences["saves"], day.files,
                          day.folders), ("", 8, 6, 2, 1))
        self.assertEqual(day.types, {"FOCUS_SESSION": 2, "FILE_CHANGE": 6})
        self.assertEqual(plain(self.read()[0]), before)
        self.file.unlink()
        self.assertEqual(plain(self.read()[0]), before)

    def test_a_second_import_adds_nothing(self) -> None:
        twin = no_id(focus(9, 5))
        self.day_file([*self.sample(), twin, twin, no_id(save(9, 70))])
        self.run_import()
        first, before = self.dump(), plain(self.read()[0])
        self.assertEqual(self.one(self.run_import()).skipped, "done")
        # Also when the record is lost and every line is read again.
        (self.dir / store.IMPORT_RECORD).unlink()
        again = self.one(self.run_import())
        self.assertEqual((again.new, again.problem), (0, ""))
        self.assertEqual((self.dump(), plain(self.read()[0])), (first, before))

    def test_every_type_is_kept_known_or_not(self) -> None:
        events = [focus(1), focus(2, 5, type="IDLE"), focus(3, 6, type="DEEP_WORK_SESSION"),
                  focus(4, 7, type="FROM_THE_FUTURE")]
        self.day_file(events)
        self.assertEqual(self.one(self.run_import()).new, 4)
        self.assertEqual([e["type"] for e in self.held()], [e["type"] for e in events])

    def test_events_without_an_id_get_one_and_are_not_doubled(self) -> None:
        twin = no_id(focus(1, 5))
        self.stored([twin])                                 # captured into both places
        self.day_file([twin, twin, no_id(focus(2, 6))])
        day = self.one(self.run_import())
        self.assertEqual((day.new, day.known, day.differences["named"]), (2, 1, 3))
        ids = [e["event_id"] for e in self.held()]
        self.assertEqual((len(ids), len(set(ids)), all(ids)), (3, 3, True))
        self.assertEqual(len(self.read()[0]), 3)

    def test_a_day_partly_in_the_database_is_completed(self) -> None:
        events = self.sample()
        self.stored([*events[:4], focus(50, 500)])
        self.day_file(events)
        before = plain(self.read()[0])
        day = self.one(self.run_import())
        self.assertEqual((day.new, day.known, day.problem), (4, 4, ""))
        self.assertEqual(plain(self.read()[0]), before)

    def test_damaged_lines_are_named_by_number_and_cost_only_themselves(self) -> None:
        self.day_file([focus(1)], extra='{"broken": \n' + json.dumps(focus(2, 3)) + "\n[1]\n")
        result = self.run_import()
        day = self.one(result)
        self.assertEqual((day.new, day.damaged_lines), (2, [2, 4]))
        text = "\n".join(importer.sentences(result, done=True))
        self.assertIn(f"{DAY}: unreadable line 2, 4", text)
        self.assertNotIn("broken", text)

    def test_files_of_projects_without_git_are_imported(self) -> None:
        paths = [f"{CAD}/bracket.sldprt", f"{CAD}/loads.csv", f"{CAD}/מידות.xlsx"]
        self.day_file([save(n, n, p) for n, p in enumerate(paths)])
        self.run_import()
        self.file.unlink()
        self.assertEqual(sorted(e["payload"]["path"] for e in self.read()[0]), sorted(paths))

    def test_an_event_held_under_another_day_stays_there(self) -> None:
        self.stored([focus(1)])
        other = self.events_dir / "20260620.jsonl"
        other.write_text(json.dumps(captured([focus(1)])[0]) + "\n", "utf-8")
        day = self.one(self.run_import(), "20260620")
        self.assertEqual((day.differences["elsewhere"], day.problem), (1, ""))
        with self.db() as db:
            self.assertEqual(db.days(), [DAY])

    def test_other_files_in_the_folder_are_left_alone(self) -> None:
        (self.events_dir / "notes.jsonl").write_text(json.dumps(focus(1)), "utf-8")
        result = self.run_import()
        self.assertEqual((result.days, result.other_files), ([], ["notes.jsonl"]))

    def test_the_old_file_is_not_touched(self) -> None:
        self.day_file([window(1, 0, "Holiday plans"), *self.sample()])
        before = self.file.read_bytes()
        self.run_import()
        self.assertEqual(self.file.read_bytes(), before)

    def test_the_preview_says_the_same_and_writes_nothing(self) -> None:
        twin = no_id(focus(1, 5))
        self.stored([twin, focus(2)])
        self.day_file([twin, twin, focus(2), focus(3), focus(3), window(4, 9, "Holiday plans"),
                       *self.sample()[1:]])
        before = {p: p.read_bytes() for p in self.dir.rglob("*") if p.is_file()}
        seen = self.one(importer.preview(self.setup()))
        after = {p: p.read_bytes() for p in self.dir.rglob("*") if p.is_file()}
        self.assertEqual({p: b for p, b in after.items() if not p.name.endswith(("-shm", "-wal"))},
                         {p: b for p, b in before.items() if not p.name.endswith(("-shm", "-wal"))})
        self.assertEqual(seen, self.one(self.run_import()))

    def test_a_preview_needs_no_database(self) -> None:
        self.day_file(self.sample())
        self.assertEqual(self.one(importer.preview(self.setup())).new, 8)
        self.assertFalse(self.path.exists())


class Private(Importing):
    def recent(self) -> datetime:
        return datetime.fromisoformat(at(0)) + timedelta(days=2)

    def test_old_titles_outside_projects_are_left_out(self) -> None:
        self.day_file([window(1, 0, "Holiday plans - Browser"),
                       window(2, 5, "app.py - throughlog - Editor")])
        self.assertEqual(self.one(self.run_import()).differences["titles"], 1)
        out, inside = self.held()
        self.assertNotIn("anchor", out["payload"])
        self.assertEqual((out["payload"]["process"], out["payload"]["duration_sec"]),
                         ("editor.exe", 5))
        self.assertIn(TITLE_NOT_KEPT, out["privacy"]["redactions"])
        self.assertIn("throughlog", inside["payload"]["anchor"])
        self.assertNotIn("Holiday", self.raw_text())
        self.assertNotIn("Holiday", json.dumps(self.read()[0]))

    def test_recent_titles_stay_unless_privacy_mode_is_on(self) -> None:
        self.day_file([window(1, 0, "Holiday plans")])
        self.run_import(now=self.recent())
        self.assertEqual(self.held()[0]["payload"]["anchor"], "Holiday plans")
        for p in self.dir.glob(store.DB_NAME + "*"):
            p.unlink()
        self.run_import(now=self.recent(), privacy_mode=True)
        self.assertNotIn("anchor", self.held()[0]["payload"])

    def test_secrets_content_and_the_clipboard_do_not_come_along(self) -> None:
        clip = focus(3, 2, type="CLIPBOARD", payload={"snippet": "a private sentence"})
        self.day_file([window(1, 0, f"throughlog {KEY}"),
                       focus(2, 1, type="AGENT_REPORT",
                             payload={"summary": "done", "diff": "+ private line"}), clip])
        day = self.one(self.run_import())
        self.assertEqual((day.differences["scrubbed"], day.differences["clipboard"]), (2, 1))
        for text in (KEY, "private line", "private sentence"):
            self.assertNotIn(text, self.raw_text())

    def test_a_program_the_user_denies_keeps_only_its_time(self) -> None:
        self.day_file([window(1, 0, "throughlog statement", process="mybank.exe")])
        policy = AppPolicy(enabled=True, processes=frozenset({"mybank"}))
        self.run_import(app_policy=policy)
        self.assertEqual(self.held()[0]["payload"], {"duration_sec": 5, "private": True})

    def test_a_folder_no_longer_tracked_keeps_its_past(self) -> None:
        self.day_file([save(1, 0, "D:/gone/plan.txt")])
        self.assertEqual(self.one(self.run_import()).new, 1)

    def test_a_kept_commit_message_stays(self) -> None:
        def commit(n: int, *noted: str) -> dict:
            return focus(n, n, type="GIT_COMMIT", payload={"repo": REPO, "body": f"why {n}"},
                         privacy={"redactions": list(noted)})
        self.day_file([commit(1, "commit_body_captured"), commit(2)])
        self.run_import()
        self.assertEqual(["body" in e["payload"] for e in self.held()], [True, False])

    def test_forgotten_events_stay_forgotten(self) -> None:
        events = [focus(1), no_id(focus(2, 5)), save(3, 9), focus(4, 12)]
        self.day_file(events)
        with self.db() as db, db.editing():
            db.remember_forgotten(store.fingerprint(e) for e in captured(events)[:3])
        self.assertEqual(self.one(self.run_import()).differences["forgotten"], 3)
        self.assertEqual([e["event_id"] for e in self.read()[0]], ["focus-4"])

    def test_forget_removes_from_an_imported_day_and_a_new_import_keeps_it_so(self) -> None:
        self.day_file([window(1, 0, "throughlog zebra"), no_id(window(2, 5, "throughlog zebra")),
                       focus(3, 9)])
        self.run_import()
        forget.apply_forget(self.events_dir, forget.Criteria(texts=("zebra",)))
        self.assertNotIn("zebra", self.raw_text() + self.file.read_text("utf-8"))
        self.assertEqual([e["event_id"] for e in self.read()[0]], ["focus-3"])
        self.assertEqual(self.one(self.run_import()).new, 0)
        self.assertEqual([e["event_id"] for e in self.read()[0]], ["focus-3"])


class Refusals(Importing):
    def refused(self, **kw) -> str:
        with self.assertRaises(Refused) as caught:
            self.run_import(**kw)
        self.assertFalse(self.path.exists())
        self.assertFalse((self.dir / store.IMPORT_RECORD).exists())
        return str(caught.exception)

    def test_an_empty_project_list_refuses(self) -> None:
        self.day_file([focus(1)])
        self.assertIn("project list is empty", self.refused(projects=[]))

    def test_deleted_days_do_not_return(self) -> None:
        self.day_file([focus(1)])
        purged.mark(self.journal, DAY, projects=[], unassigned={}, sizes=(1, 0))
        self.assertEqual(self.one(self.run_import()).skipped, "deleted")
        self.assertEqual(self.dump(), [])

    def test_an_unknown_list_of_deleted_days_refuses(self) -> None:
        self.day_file([focus(1)])
        with mock.patch.object(purged, "days", side_effect=purged.Unknown("unreadable")):
            self.assertIn("nothing", self.refused())

    def test_a_day_deleted_while_it_is_imported_is_rolled_back(self) -> None:
        self.day_file([focus(1)])
        answers = iter([{}, {}, {DAY: {}}])
        with mock.patch.object(purged, "days", side_effect=lambda j: next(answers)):
            self.assertIn("deleted", self.one(self.run_import()).problem)
        self.assertEqual(self.dump(), [])

    def test_a_running_synthesis_refuses(self) -> None:
        self.day_file([focus(1)])
        with mock.patch.object(importer.synthrun, "is_running", return_value=True):
            self.refused()

    def test_two_imports_do_not_run_at_once(self) -> None:
        lock = importer.CaptureLock(self.dir, importer.LOCK_NAME)
        lock.acquire()
        self.addCleanup(lock.release)
        self.assertIn("already running", self.refused())


class Interrupted(Importing):
    class Stop(BaseException):
        """Like a killed process: nothing may catch it."""

    def test_a_stop_at_any_stage_loses_and_doubles_nothing(self) -> None:
        events = [*self.sample(), no_id(focus(9, 100)), no_id(save(9, 101))]
        other = self.events_dir / "20260620.jsonl"
        other.write_text(json.dumps(focus(77, -4 * 86400)) + "\n", "utf-8")
        self.day_file(events)
        expected = sorted(e["type"] for e in self.read()[0])
        stages = [(importer, "_save_record"), (importer, "_prepare"),
                  (importer, "_settle_entries"), (importer, "verify"),
                  (store.Database, "_put_file"), (store.Database, "_put_folder"),
                  (importer, "_entry"), (store.Database, "day_size")]
        for owner, name in stages:
            for nth in (1, 2, 3):
                with self.subTest(stage=name, call=nth):
                    calls = iter(range(1, 1000))
                    real = getattr(owner, name)

                    def stop(*a, **kw):
                        if next(calls) == nth:
                            raise self.Stop
                        return real(*a, **kw)
                    try:
                        static = isinstance(vars(owner)[name], staticmethod)
                        with mock.patch.object(owner, name,
                                               staticmethod(stop) if static else stop):
                            self.run_import()
                    except self.Stop:
                        pass
                    self.assertEqual(sorted(e["type"] for e in self.read()[0]), expected)
                    self.assertEqual(len(store.read_captured(other)[0]), 1)
                    result = self.run_import()
                    self.assertEqual(result.failed, [])
                    self.assertEqual(sorted(e["type"] for e in self.read()[0]), expected)
                    with self.db() as db:
                        self.assertEqual(sum(1 for _ in db.events()), 4)
                for p in [*self.dir.glob("throughlog.db*"), *self.dir.rglob("import_record.json")]:
                    p.unlink()

    def test_a_day_that_fails_its_check_keeps_its_file(self) -> None:
        self.day_file([window(1, 0, "Holiday plans"), save(1, 5)])
        for wrong in ("_put_event", "_put_file"):
            with self.subTest(wrong), mock.patch.object(store.Database, wrong,
                                                        lambda *a, **kw: False):
                result = self.run_import()
            self.assertIn("missing", self.one(result).problem)
            self.assertIn(f"{DAY} was NOT imported", "\n".join(
                importer.sentences(result, done=True)))
            self.assertIn(DAY, importer.read_record(self.dir)["unverified"])
            self.assertEqual((self.dump(), len(self.read()[0])), ([], 2))
            self.assertEqual(importer.old_files(self.setup()).days, [])

    def test_the_recorder_may_run_during_the_import(self) -> None:
        self.day_file([focus(1)])
        bus = EventBus(Allowlist([REPO]), store=self.db())
        self.addCleanup(bus.close)

        def emit(n: int) -> None:
            bus.emit(NormalizedEvent.from_dict(captured([focus(n, n)])[0]))
        before = self.file.read_bytes()
        emit(2)
        self.assertEqual(self.file.read_bytes(), before)        # nothing is added to it
        self.assertEqual(sorted(e["event_id"] for e in self.read()[0]), ["focus-1", "focus-2"])
        real = importer._prepare

        def meanwhile(*a):
            ready = real(*a)
            emit(3)
            return ready
        with mock.patch.object(importer, "_prepare", meanwhile):
            self.assertEqual(self.run_import().failed, [])
        emit(4)
        self.assertEqual(sorted(e["event_id"] for e in self.read()[0]),
                         ["focus-1", "focus-2", "focus-3", "focus-4"])


class Reading_(Importing):
    def test_lines_added_later_are_read_and_old_ones_are_not(self) -> None:
        self.day_file([window(1, 0, "Holiday plans")])
        self.run_import()
        with open(self.file, "ab") as f:
            f.write(json.dumps(focus(2, 5)).encode() + b"\n")
        events = self.read()[0]
        self.assertEqual(sorted(e["event_id"] for e in events), ["focus-1", "focus-2"])
        self.assertNotIn("Holiday", json.dumps(events))
        self.assertEqual(self.one(self.run_import()).new, 1)

    def test_what_the_import_refused_is_not_read_from_the_old_file(self) -> None:
        self.day_file([focus(1), focus(3, 2, type="CLIPBOARD", payload={"snippet": "private"})])
        self.run_import()
        self.assertEqual([e["event_id"] for e in self.read()[0]], ["focus-1"])

    def test_a_line_still_being_written_is_read_later(self) -> None:
        line = json.dumps(focus(2, 5))
        self.day_file([focus(1)], extra=line[:40])
        self.run_import()
        with open(self.file, "ab") as f:
            f.write(line[40:].encode() + b"\n")
        self.assertEqual(self.read()[1], 0)
        self.assertEqual(len(self.read()[0]), 2)

    def test_without_the_database_the_whole_file_is_read(self) -> None:
        self.day_file([focus(1), focus(2, 5)])
        self.run_import()
        for p in self.dir.glob(store.DB_NAME + "*"):
            p.unlink()
        self.assertEqual(len(self.read()[0]), 2)

    def test_a_day_keeps_its_size_when_its_old_file_goes(self) -> None:
        self.day_file(self.sample())
        self.run_import()
        with store.Captured(self.events_dir) as captured:
            before = captured.size(self.file)
        found = importer.old_files(self.setup())
        self.assertEqual(found.days, [self.file])
        importer.delete_old(self.setup(), found.days)
        self.assertFalse(self.file.exists())
        with store.Captured(self.events_dir) as captured:
            self.assertEqual(captured.size(self.file), before)
        self.stored([focus(60, 600)])
        with store.Captured(self.events_dir) as captured:
            self.assertGreater(captured.size(self.file), before)


class Journal(Importing):
    def test_no_old_day_is_written_again(self) -> None:
        self.assertEqual(importer._SYNTH_STATE, synthesize.SYNTH_STATE_FILE)
        self.day_file([no_id(window(1, 0, "Holiday plans")), no_id(focus(5, 20))])
        path = self.journal / synthesize.SYNTH_STATE_FILE
        events, _ = cli.read_days([self.file])
        cli.attribute(events, PROJECTS, client=None)
        (pid, group), = synthesize.group_by_project(events).items()
        written = synthesize._day_fingerprints(group)[DAY]
        path.write_text(json.dumps({pid: {
            "fingerprint": "f", "entered_days": {DAY: written, "20260623": "def"}}}), "utf-8")
        page = self.journal / "project_throughlog" / "archive.md"
        page.parent.mkdir()
        page.write_text("## 2026-06-24\nprose\n", "utf-8")
        with mock.patch.object(llm_client.LLMClient, "__init__",
                               side_effect=AssertionError("a model was used")):
            self.run_import()
        prior = json.loads(path.read_text("utf-8"))[pid]
        self.assertEqual(prior["entered_days"], {DAY: "", "20260623": "def"})
        self.assertEqual(synthesize._days_to_enter({DAY: "other"}, prior), set())
        self.assertEqual(page.read_text("utf-8"), "## 2026-06-24\nprose\n")

    def test_the_record_is_in_both_places_and_keeps_its_first_time(self) -> None:
        self.day_file([focus(1)])
        self.run_import(now=datetime.fromisoformat(at(0)))
        first = oldtime.until(self.journal)
        self.assertEqual(first, datetime.fromisoformat(at(0)))
        self.run_import()
        self.assertEqual((oldtime.until(self.dir), oldtime.until(self.journal)),
                         (first, first))


class WayBack(Importing):
    def test_days_since_the_switch_are_written_as_day_files(self) -> None:
        early = self.events_dir / "20260620.jsonl"
        early.write_text(json.dumps(focus(77, -4 * 86400)) + "\n", "utf-8")
        self.day_file(self.sample())
        expected = plain(self.read()[0])
        self.run_import(now=datetime.fromisoformat(at(0)))
        self.file.unlink()
        out = self.dir / "back"
        done = importer.export(self.setup(), out)
        self.assertEqual((done.written, done.problems), ([out / f"{DAY}.jsonl"], []))
        self.assertEqual(plain(store.read_day(out / f"{DAY}.jsonl")[0]), expected)
        with self.assertRaises(Refused):                    # never over a file
            importer.export(self.setup(), out)
        with self.assertRaises(Refused):
            importer.export(self.setup(), self.events_dir)

    OLD = "20260620"

    def two_days(self, now: str = "2026-07-20T12:00:00+03:00") -> Path:
        """Two imported days from before the switch. The path of the older one."""
        early = self.events_dir / f"{self.OLD}.jsonl"
        back = -4 * 86400
        early.write_text("".join(json.dumps(e) + "\n" for e in captured(
            [window(77, back, "throughlog early"), no_id(window(78, back + 5, "throughlog x")),
             save(79, back + 9), save(80, back + 4000), save(81, back + 12, REPO + "/other.py"),
             save(82, back + 20, REPO + "/build/a.o", generated=True)])), "utf-8")
        self.day_file(self.sample())
        self.assertEqual(self.run_import(now=datetime.fromisoformat(now)).failed, [])
        return early

    def delete_old(self) -> None:
        found = importer.old_files(self.setup()).days
        self.assertEqual(len(found), 2)
        self.assertEqual(importer.delete_old(self.setup(), found), (found, []))

    def test_days_whose_old_file_was_deleted_come_back_in_full(self) -> None:
        self.two_days()
        with self.db() as db:
            counts = db.day_counts()
            rows = {d: (db.file_days(d), db.folder_counts(d)) for d in db.days()}
        self.delete_old()
        out = self.dir / "back"
        done = importer.export(self.setup(), out)
        self.assertEqual([p.stem for p in done.written], [self.OLD, DAY])
        self.assertEqual(done.problems, [])
        with tempfile.TemporaryDirectory() as tmp:          # an empty store
            new = Setup(Path(tmp) / "data", Path(tmp) / "journal", PROJECTS)
            new.events.mkdir(parents=True)
            new.journal.mkdir()
            for p in done.written:
                shutil.copy(p, new.events)
            self.assertEqual(importer.run(new).failed, [])
            with contextlib.closing(store.open_reader(new.database)) as db:
                self.assertEqual(db.day_counts(), counts)
                for day, (files, folders) in rows.items():
                    self.assertEqual([(f["path"], f["saves"], f["spans"]) for f in files],
                                     [(f["path"], f["saves"], f["spans"])
                                      for f in db.file_days(day)])
                    self.assertEqual(folders, db.folder_counts(day))

    def test_a_file_deleted_by_hand_counts_too_and_a_whole_one_is_not_written(self) -> None:
        early = self.two_days()
        early.unlink()
        done = importer.export(self.setup(), self.dir / "back")
        self.assertEqual([p.stem for p in done.written], [self.OLD])

    def test_an_old_file_that_lost_lines_is_written_in_full(self) -> None:
        early = self.two_days()
        with self.db() as db:
            events, saves = len(db.day_rows(self.OLD).events), db.file_days(self.OLD)
        for n, keep in enumerate((lambda x: x[1:], lambda x: x[:1] + x[2:], lambda x: x[:2] + x[3:],
                                  lambda x: x[:5])):
            with self.subTest(n):
                whole = early.read_bytes()
                early.write_bytes(b"".join(keep(whole.splitlines(True))))
                done = importer.export(self.setup(), self.dir / f"back{n}")
                self.assertEqual([p.stem for p in done.written], [self.OLD])
                self.assertEqual(done.problems, [])
                lines = store.read_day(done.written[0])[0]
                self.assertEqual(len([e for e in lines if e["type"] != "FILE_CHANGE"]), events)
                self.assertEqual(sum(save_count(e["payload"]) for e in lines
                                     if e["type"] == "FILE_CHANGE"),
                                 sum(f["saves"] for f in saves) + 1)    # and one in build/
                early.write_bytes(whole)

    def test_a_deleted_day_does_not_come_back(self) -> None:
        self.two_days()
        self.delete_old()
        purged.mark(self.journal, self.OLD, unassigned={}, sizes=(0, 0), projects=[])
        done = importer.export(self.setup(), self.dir / "back")     # its events are still there
        self.assertEqual([p.stem for p in done.written], [DAY])
        self.assertEqual((done.left_out, done.problems), ([self.OLD], []))
        for name in purged.FILES:
            (self.journal / name).write_text("{broken", "utf-8")
        with self.assertRaises(Refused):
            importer.export(self.setup(), self.dir / "again")
        self.assertFalse((self.dir / "again").exists())

    def test_a_forgotten_event_does_not_come_back(self) -> None:
        self.two_days()
        self.delete_old()
        forget.apply_forget(self.events_dir, forget.Criteria(texts=("early",)))
        done = importer.export(self.setup(), self.dir / "back")
        text = "".join(p.read_text("utf-8") for p in done.written)
        self.assertNotIn("throughlog early", text)
        self.assertIn("throughlog x", text)

    def test_a_day_that_cannot_be_written_in_full_is_named(self) -> None:
        def damage(text: str) -> None:
            with contextlib.closing(sqlite3.connect(self.path)) as conn, conn:
                conn.execute(text, (self.OLD,))
        self.two_days()
        self.delete_old()
        for n, text in enumerate((
                "UPDATE events SET body = '{' WHERE day = ?",
                "UPDATE file_days SET spans = '[' WHERE day = ?",
                "UPDATE file_days SET spans = '[]' WHERE day = ?",
                "DELETE FROM save_ids WHERE day = ?",           # a new database, some of it
                "DELETE FROM events WHERE day = ?")):
            with self.subTest(text):
                damage(text)
                if n == 4:
                    damage("DELETE FROM file_days WHERE day = ?")
                    damage("DELETE FROM folder_counts WHERE day = ?")
                done = importer.export(self.setup(), self.dir / f"back{n}")
                self.assertEqual([p.stem for p in done.written], [self.OLD, DAY][n == 4:])
                self.assertEqual(len(done.problems), 1)
                self.assertIn("2026-06-20", done.problems[0])

    def test_all_days_are_written_when_nobody_knows_what_was_imported(self) -> None:
        self.two_days()
        self.delete_old()
        for p in self.dir.rglob(store.IMPORT_RECORD):
            p.write_text("{broken", "utf-8")
        self.assertEqual(len(importer.export(self.setup(), self.dir / "back").written), 2)


class OldCopies(Importing):
    def test_only_checked_files_and_backups_are_offered(self) -> None:
        self.day_file([focus(1)], extra="{broken\n")
        self.run_import()
        late = self.events_dir / "20260625.jsonl"
        late.write_text(json.dumps(focus(5, 86400)) + "\n", "utf-8")
        backup = self.dir / "events_backup" / "20260101.jsonl"
        backup.parent.mkdir()
        backup.write_text("{}", "utf-8")
        found = importer.old_files(self.setup())
        self.assertEqual((found.days, found.backups, found.damaged),
                         ([self.file], [backup], {DAY: 1}))
        self.assertIn(late.name, found.kept)
        gone, problems = importer.delete_old(self.setup(), [late, self.path, backup])
        self.assertEqual((gone, len(problems)), ([backup], 2))
        self.assertTrue(late.exists() and self.path.exists())

    def test_days_deleted_by_an_older_version_are_noted_only_when_asked(self) -> None:
        page = self.journal / "project_throughlog" / "archive.md"
        page.parent.mkdir()
        page.write_text("## 2026-05-01\nx\n\n## 2026-06-24\ny\n", "utf-8")
        self.day_file([focus(1)])
        self.run_import()
        self.assertEqual(importer.unrecorded_deleted_days(self.setup()), ["20260501"])
        self.assertEqual(purged.days(self.journal), {})
        importer.record_deleted_days(self.setup(), ["20260501"])
        self.assertEqual(purged.days(self.journal)["20260501"]["projects"], ["throughlog"])
        self.assertEqual(importer.unrecorded_deleted_days(self.setup()), [])


class Command(Importing):
    def setUp(self) -> None:
        super().setUp()
        self.listed = self.dir / "list.json"
        self.listed.write_text(json.dumps({"projects": PROJECTS}), "utf-8")

    def tl(self, *args: str, answer: str = "") -> tuple[int, str]:
        out = io.StringIO()
        live = mock.Mock(side_effect=AssertionError("the live settings were read"))
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out), \
                mock.patch("builtins.input", lambda text: answer), \
                mock.patch.object(cli, "load_config", live), \
                mock.patch.object(cli, "_name_new_defaults", live):
            code = cli.main(["import", "--data", str(self.dir), "--journal",
                             str(self.journal), "--projects", str(self.listed), *args])
        return code, out.getvalue()

    def test_it_shows_asks_and_imports_only_what_was_named(self) -> None:
        self.day_file(self.sample())
        self.assertIn("8 events", self.tl("--preview")[1])
        self.assertIn("Nothing was imported", self.tl(answer="")[1])
        self.assertFalse(self.path.exists())
        code, text = self.tl(answer="y")
        self.assertEqual((code, "Imported: 1 days, 8 events" in text), (0, True), text)
        self.assertIn("Nothing to import", self.tl("--yes")[1])

    def test_a_damaged_project_list_refuses(self) -> None:
        self.day_file([focus(1)])
        self.listed.write_text("{", "utf-8")
        self.assertEqual(self.tl("--yes")[0], 2)
        self.assertFalse(self.path.exists())

    def test_old_files_are_deleted_only_after_a_yes(self) -> None:
        self.day_file([focus(1)])
        self.tl("--yes")
        self.tl("--delete-old-files", "--yes", answer="n")
        self.assertTrue(self.file.exists())
        self.tl("--delete-old-files", answer="y")
        self.assertFalse(self.file.exists())
        self.assertEqual(len(self.read()[0]), 1)

    def test_going_back_says_which_day_is_not_complete(self) -> None:
        self.day_file([focus(1), focus(2, 5)])
        self.tl("--yes")
        self.tl("--delete-old-files", answer="y")
        code, text = self.tl("--export", str(self.dir / "back"))
        self.assertEqual((code, "1 day written" in text), (0, True), text)
        self.assertIn("in place of the ones with the same name. Keep the old ones aside", text)
        with contextlib.closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute("UPDATE events SET body = '{' WHERE event_id = 'focus-1'")
        code, text = self.tl("--export", str(self.dir / "again"))
        self.assertEqual((code, "2026-06-24" in text), (1, True), text)

    def test_going_back_does_not_call_a_day_of_the_database_alone_incomplete(self) -> None:
        self.stored([focus(3, 9)])
        code, text = self.tl("--export", str(self.dir / "back"))
        self.assertEqual((code, "1 day written" in text), (0, True), text)
        self.assertIn("There is no old file for 2026-06-24.", text)
        self.assertNotIn("not complete", text)

    def test_going_back_names_what_was_forgotten_or_deleted_and_exits_1(self) -> None:
        self.day_file([save(1), save(2, 5)])
        self.tl("--yes")
        whole = self.file.read_bytes()
        self.file.unlink()
        forget.apply_forget(self.events_dir, forget.Criteria(texts=("app.py",)))
        self.file.write_bytes(whole)
        code, text = self.tl("--export", str(self.dir / "back"))
        self.assertEqual((code, "forgotten or lost" in text), (1, True), text)
        self.assertNotIn("different event", text)
        purged.mark(self.journal, DAY, unassigned={}, sizes=(0, 0), projects=[])
        code, text = self.tl("--export", str(self.dir / "again"))
        self.assertEqual((code, "2026-06-24 was deleted" in text), (1, True), text)
        self.assertEqual(self.file.read_bytes(), whole)


if __name__ == "__main__":
    unittest.main()
