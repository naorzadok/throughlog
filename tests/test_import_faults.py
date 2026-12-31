"""When something goes wrong around an import: the database breaks, a line is odd, files are
copied back, work is still owed. Nothing captured or written may be lost or miscounted."""

from __future__ import annotations

import contextlib
import json
import shutil
import sqlite3
import time
import unittest
from datetime import date, datetime
from unittest import mock

from tests.test_database import DAY, REPO, at, focus, save
from tests.test_import import KEY, PROJECTS, Importing, captured, no_id, window
from tests.test_store_reading import plain

from throughlog import (cli, daystatus, forget, importer, purged, retention, store, synthesize,
                        titles)
from throughlog.privacy import gate
from throughlog.privacy.app_policy import AppPolicy
from throughlog.timeline import save_count

LABEL = "2026-06-24"
OTHER = "20260620"


class Faults(Importing):
    def sql(self, text: str, *args: object) -> None:
        with contextlib.closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute(text, args)

    def damage_event(self, eid: str) -> None:
        self.sql("UPDATE events SET body = '{' WHERE event_id = ?", eid)

    def damage_file(self) -> None:
        self.sql("UPDATE file_days SET spans = '['")

    def unreadable(self):
        return mock.patch.object(store.Database, "snapshot",
                                 side_effect=store.DamagedStore("the database is damaged"))

    def append(self, *events: dict) -> None:
        with open(self.file, "ab") as f:
            f.write(b"".join(json.dumps(e).encode() + b"\n" for e in events))

    def ids(self) -> list[str]:
        return sorted(e["event_id"] for e in self.read()[0])

    def synth(self) -> synthesize.SynthesisRun:
        partial: set[str] = set()
        events = cli.gather_events([self.file], partial)
        return cli.run_pipeline(events, PROJECTS, journal_dir=self.journal, client=None,
                                today="2026-06-25", incomplete=partial)

    def written(self) -> dict[str, str]:
        """The day as the journal has it."""
        return {str(p.relative_to(self.journal)): p.read_text("utf-8")
                for p in self.journal.rglob("*")
                if p.name in ("archive.md", f"{LABEL}.json")}


class DatabaseFails(Faults):
    def test_the_whole_day_file_is_read_and_the_problem_is_reported(self) -> None:
        self.day_file([focus(1), focus(2, 5)])
        self.run_import()
        self.append(focus(3, 9))
        with self.unreadable(), store.Captured(self.events_dir) as captured:
            events, _ = captured.read(self.file)
            self.assertEqual(sorted(e["event_id"] for e in events),
                             ["focus-1", "focus-2", "focus-3"])
            self.assertIn("could not be read", captured.problem)

    def test_a_written_day_is_not_replaced_by_the_part_that_can_be_read(self) -> None:
        self.day_file(self.sample())
        self.run_import()
        self.synth()
        before = self.written()
        self.assertEqual(len(before), 2)
        status = daystatus.load(self.journal)[DAY]["status"]
        importer.delete_old(self.setup(), importer.old_files(self.setup()).days)
        self.append(window(3, 9, "throughlog late"))
        with self.unreadable():
            result = self.synth()
        self.assertEqual(self.written(), before)
        self.assertIn(LABEL, "\n".join(result.problems))
        self.assertEqual(result.partial, [DAY])
        # What was written is still there; ``test_partly_read`` has the day staying owed.
        self.assertEqual(daystatus.load(self.journal)[DAY]["status"], status)
        self.synth()                                    # readable again: caught up
        self.assertIn("throughlog late", "".join(self.written().values()))
        self.assertNotEqual(daystatus.load(self.journal)[DAY]["status"], daystatus.FAILED)

    def test_a_damaged_record_without_its_old_file_does_not_shrink_the_journal(self) -> None:
        self.day_file([window(1, 0, "throughlog one"), window(2, 5, "throughlog two")])
        self.run_import()
        self.synth()
        before = self.written()
        self.file.unlink()
        self.damage_event("focus-1")
        self.assertIn(LABEL, "\n".join(self.synth().problems))
        self.assertEqual(self.written(), before)

    def test_redo_does_not_shrink_it_either(self) -> None:
        self.day_file([window(1, 0, "throughlog one"), window(2, 5, "throughlog two")])
        self.run_import()
        self.synth()
        before = self.written()
        self.file.unlink()
        self.damage_event("focus-1")
        partial: set[str] = set()
        events = cli.gather_events([self.file], partial)
        cli.run_pipeline(events, PROJECTS, journal_dir=self.journal, client=None,
                         today="2026-06-25", incomplete=partial,
                         options=synthesize.SynthesisOptions(redo=True))
        self.assertEqual(self.written(), before)

    def test_a_day_with_nothing_written_yet_is_written_from_what_there_is(self) -> None:
        self.day_file([window(1, 0, "throughlog one"), window(2, 5, "throughlog two")])
        self.run_import()
        self.file.unlink()
        self.damage_event("focus-1")
        self.synth()
        self.assertIn("throughlog two", "".join(self.written().values()))

    def test_a_damaged_record_is_made_up_for_from_the_old_file(self) -> None:
        self.day_file([window(1, 0, "Holiday plans"), no_id(window(2, 5, "throughlog two")),
                       save(3, 9), save(4, 12), focus(5, 20)])
        self.run_import()
        before = self.read()[0]
        named = next(e["event_id"] for e in self.held() if e["event_id"].startswith("line-"))
        self.damage_event(named)
        self.damage_file()
        late = save(6, 15)
        late["payload"]["path"] = next(
            e["payload"]["path"] for e in before if e["type"] == "FILE_CHANGE")
        self.append(late)
        events, damaged = self.read()
        self.assertEqual((len(events), damaged), (len(before), 0))
        self.assertIn(named, [e["event_id"] for e in events])
        self.assertNotIn("Holiday", json.dumps(events))
        self.assertEqual([e["payload"]["saves"] for e in events if e["type"] == "FILE_CHANGE"],
                         [3])

    def test_later_lines_count_after_the_old_file_was_deleted(self) -> None:
        self.day_file([focus(1)])
        self.run_import()
        importer.delete_old(self.setup(), [self.file])
        self.append(*[focus(n, n) for n in range(2, 9)])
        self.assertEqual(len(self.read()[0]), 8)

    def test_retention_and_forget_do_not_act_on_a_part(self) -> None:
        self.day_file([window(1, 0, "throughlog one"), focus(2, 5)])
        self.run_import()
        self.synth()
        self.append(focus(3, 9))
        with self.unreadable():
            plan = retention.plan_retention(
                self.dir, self.journal, retention.RetentionPolicy(raw_days=1),
                today=date(2026, 9, 1), projects=PROJECTS)
            self.assertEqual([c.date for c in plan.days], [])
            self.assertTrue(forget.plan_forget(
                self.events_dir, forget.Criteria(texts=("one",))).problem)


class StillOwed(Faults):
    """An import may finish nothing and start nothing."""

    def state(self, **days: str) -> None:
        (self.journal / synthesize.SYNTH_STATE_FILE).write_text(json.dumps(
            {"throughlog": {"fingerprint": "f", "entered_days": days}}), "utf-8")

    def prior(self) -> dict:
        return json.loads((self.journal / synthesize.SYNTH_STATE_FILE).read_text(
            "utf-8"))["throughlog"]

    def hash_now(self) -> str:
        events = cli.gather_events([self.file])
        cli.attribute(events, PROJECTS, client=None)
        return synthesize._day_fingerprints(
            synthesize.group_by_project(events)["throughlog"])[DAY]

    def due(self) -> bool:
        return DAY in synthesize._days_to_enter({DAY: self.hash_now()}, self.prior())

    def test_a_finished_day_stays_finished(self) -> None:
        self.day_file([no_id(window(1, 0, "throughlog one"))])
        self.state(**{DAY: self.hash_now(), OTHER: "x"})
        self.run_import()
        self.assertFalse(self.due())
        self.assertEqual(self.prior()["entered_days"][OTHER], "x")

    def test_a_day_that_got_events_after_its_entry_stays_owed(self) -> None:
        self.day_file([no_id(window(1, 0, "throughlog one"))])
        self.state(**{DAY: self.hash_now()})
        self.append(no_id(window(2, 9, "throughlog two")))
        self.assertTrue(self.due())
        self.run_import()
        self.assertTrue(self.due())

    def test_a_day_that_fails_its_check_is_left_as_it_was(self) -> None:
        self.day_file([no_id(window(1, 0, "throughlog one"))])
        was = self.hash_now()
        self.state(**{DAY: was})
        with mock.patch.object(store.Database, "_put_event", lambda *a, **kw: False):
            self.assertTrue(self.one(self.run_import()).problem)
        self.assertEqual(self.prior()["entered_days"], {DAY: was})

    def test_a_day_that_cannot_be_stored_is_left_as_it_was(self) -> None:
        self.day_file([no_id(window(1, 0, "throughlog one"))])
        was = self.hash_now()
        self.state(**{DAY: was})
        with mock.patch.object(store.Database, "day_size",
                               side_effect=store.StoreError("the disk is full")):
            self.assertTrue(self.one(self.run_import()).problem)
        self.assertEqual(self.prior()["entered_days"], {DAY: was})

    def test_a_day_a_model_attributed_is_judged_by_its_size(self) -> None:
        self.day_file([no_id(window(1, 0, "throughlog one")),
                       no_id(window(2, 9, "a window no rule can place"))])
        for size, due in ((self.file.stat().st_size, False), (3, True)):
            with self.subTest(due=due):
                self.state(**{DAY: "only a model gives this hash"})
                (self.journal / daystatus.STATUS_FILE).write_text(json.dumps({DAY: {
                    "status": "written", "size": size, "projects": {
                        "throughlog": {"status": "written", "reason": ""}}}}), "utf-8")
                self.run_import()
                self.assertEqual(self.due(), due)
                for p in [*self.dir.glob("throughlog.db*"),
                          *self.dir.rglob("import_record.json")]:
                    p.unlink()


class OnlyGoodCopy(Faults):
    def imported(self) -> None:
        self.day_file([window(1, 0, "throughlog one"), save(2, 5), save(3, 8), focus(4, 20)])
        self.run_import()
        self.assertEqual(importer.old_files(self.setup()).days, [self.file])

    def assertKept(self) -> None:
        found = importer.old_files(self.setup())
        self.assertEqual(found.days, [])
        self.assertIn("database", found.kept[self.file.name])
        gone, problems = importer.delete_old(self.setup(), [self.file])
        self.assertEqual((gone, len(problems)), ([], 1))
        self.assertTrue(self.file.exists())

    def test_a_damaged_or_missing_record_blocks_deletion(self) -> None:
        for text in ("UPDATE events SET body = '{' WHERE event_id = 'focus-1'",
                     "UPDATE file_days SET spans = '['",
                     "UPDATE file_days SET saves = 1",
                     "DELETE FROM events WHERE event_id = 'focus-4'",
                     "DELETE FROM file_days"):
            with self.subTest(text):
                self.imported()
                self.sql(text)
                self.assertKept()
                for p in [*self.dir.glob("throughlog.db*"),
                          *self.dir.rglob("import_record.json")]:
                    p.unlink()

    def test_it_is_checked_again_right_before_each_deletion(self) -> None:
        self.imported()
        real = importer._save_record

        def then_damage(*a: object) -> None:
            real(*a)
            self.damage_event("focus-1")
        other = self.events_dir / f"{OTHER}.jsonl"
        other.write_text(json.dumps(focus(77, -4 * 86400)) + "\n", "utf-8")
        self.run_import()
        with mock.patch.object(importer, "_save_record", then_damage):
            gone, problems = importer.delete_old(self.setup(), [other, self.file])
        self.assertEqual((gone, len(problems)), ([other], 1))
        self.assertTrue(self.file.exists())

    def test_a_second_import_repairs_an_event_or_names_the_day(self) -> None:
        self.imported()
        before = self.dump()
        self.damage_event("focus-1")
        self.assertEqual(self.one(self.run_import()).problem, "")
        self.assertEqual(self.dump(), before)
        self.damage_file()
        self.assertIn("damaged", self.one(self.run_import()).problem)
        self.assertEqual(len(self.read()[0]), 3)

    def test_forgotten_and_left_out_lines_do_not_block_it(self) -> None:
        self.day_file([window(1, 0, "Holiday plans"), no_id(window(2, 5, "Holiday plans")),
                       focus(3, 9, type="CLIPBOARD", payload={"snippet": "x"}),
                       focus(4, 12), focus(4, 12), save(5, 30), save(5, 30)])
        with self.db() as db, db.editing():
            db.remember_forgotten([store.fingerprint({"event_id": "focus-4"})])
        self.run_import()
        self.assertEqual(importer.old_files(self.setup()).days, [self.file])


class Forgetting(Faults):
    def test_a_left_out_title_still_finds_the_event_in_the_database(self) -> None:
        self.day_file([no_id(window(1, 0, "zebra plans")), focus(3, 9)])
        self.run_import()
        criteria = forget.Criteria(texts=("zebra",))
        self.assertEqual(forget.plan_forget(self.events_dir, criteria).matched, 1)
        forget.apply_forget(self.events_dir, criteria)
        self.assertEqual([e["event_id"] for e in self.held()], ["focus-3"])
        self.assertEqual(self.ids(), ["focus-3"])
        self.run_import()
        self.assertEqual(self.ids(), ["focus-3"])

    def test_the_old_file_can_still_go_afterwards(self) -> None:
        self.day_file([window(1, 0, "zebra plans"), focus(2, 5), focus(3, 9)], extra="{broken\n")
        self.run_import()
        forget.apply_forget(self.events_dir, forget.Criteria(texts=("zebra",)))
        self.assertIn("changed since", importer.old_files(self.setup()).kept[self.file.name])
        self.run_import()
        found = importer.old_files(self.setup())
        self.assertEqual((found.days, found.damaged), ([self.file], {self.file.stem: 1}))
        self.assertEqual(importer.delete_old(self.setup(), found.days), ([self.file], []))
        self.assertEqual(self.ids(), ["focus-2", "focus-3"])


class CopiedBack(Faults):
    """The way back and forth: export, use an older version, import again."""

    def go_back(self, *, lose: bool = False) -> list[dict]:
        self.day_file(self.sample())
        self.run_import(now=datetime.fromisoformat(at(0)))
        before = plain(self.read()[0])
        out = self.dir / "back"
        importer.export(self.setup(), out)
        shutil.copyfile(out / self.file.name, self.file)
        if lose:
            for p in [*self.dir.glob("throughlog.db*"), *self.dir.rglob("import_record.json")]:
                p.unlink()
        return before

    def same_after_import(self, before: list[dict]) -> None:
        self.assertEqual(plain(self.read()[0]), before)
        seen = self.one(importer.preview(self.setup()))
        day = self.one(self.run_import())
        self.assertEqual((day.problem, seen), ("", day))
        self.assertEqual(plain(self.read()[0]), before)
        (self.dir / store.IMPORT_RECORD).unlink()
        self.assertEqual(plain(self.read()[0]), before)
        self.assertEqual(self.one(self.run_import()).new, 0)
        self.assertEqual(plain(self.read()[0]), before)
        self.assertEqual(importer.old_files(self.setup()).days, [self.file])
        self.file.unlink()
        self.assertEqual(plain(self.read()[0]), before)

    def test_with_the_database_kept(self) -> None:
        self.same_after_import(self.go_back())

    def test_with_the_database_lost(self) -> None:
        self.same_after_import(self.go_back(lose=True))

    def test_saves_made_since_are_added_once(self) -> None:
        for lose in (False, True):
            with self.subTest(lose=lose):
                self.go_back(lose=lose)
                total = lambda: sum(save_count(e["payload"]) for e in self.read()[0]
                                    if e["type"] == "FILE_CHANGE")
                was = total()
                self.append(save(90, 40_000), save(91, 40_010))
                self.assertEqual(total(), was + 2)
                self.assertEqual(self.one(self.run_import()).problem, "")
                self.assertEqual(total(), was + 2)
                (self.dir / store.IMPORT_RECORD).unlink()
                self.assertEqual(self.one(self.run_import()).new, 0)
                self.assertEqual(total(), was + 2)
                for p in [*self.dir.glob("throughlog.db*"),
                          *self.dir.rglob("import_record.json"), *self.dir.glob("back/*")]:
                    p.unlink()

    def test_counts_that_cannot_be_settled_are_refused_and_reported(self) -> None:
        self.go_back()
        lines = [json.loads(x) for x in self.file.read_text("utf-8").splitlines()]
        line = next(e for e in lines if e["payload"].get("saves") and
                    not e["payload"].get("folder"))
        line["payload"].update(saves=9, actions={"modified": 9}, until=line["ts_wall"])
        self.file.write_text("".join(json.dumps(e) + "\n" for e in lines), "utf-8")
        seen = self.one(importer.preview(self.setup()))
        day = self.one(self.run_import())
        self.assertIn("counts", day.problem)
        self.assertEqual(seen.problem, day.problem)
        with store.Captured(self.events_dir) as captured:
            captured.read(self.file)
            self.assertIn("counts", captured.problem)


class OddLines(Faults):
    def test_a_strange_privacy_note_costs_nothing(self) -> None:
        odd = [{**window(n, n, "Holiday plans"), "privacy": {"redactions": what}}
               for n, what in enumerate((5, True, {"a": 1}, "text"))]
        self.day_file([*odd, focus(9, 50)])
        day = self.one(self.run_import())
        self.assertEqual((day.problem, day.new, day.differences["titles"]), ("", 5, 4))

    def test_a_line_that_cannot_be_handled_is_named_and_the_others_go_on(self) -> None:
        real = gate.rescrub

        def odd(ev: dict, *a: object) -> dict | None:
            if ev["event_id"] == "focus-2":
                raise TypeError("a secret title")
            return real(ev, *a)
        self.day_file([focus(1), focus(2, 5), focus(3, 9)])
        other = self.events_dir / "20260625.jsonl"
        other.write_text(json.dumps(focus(5, 86400)) + "\n", "utf-8")
        with mock.patch.object(gate, "rescrub", odd):
            seen = importer.preview(self.setup())
            result = self.run_import()
            damaged = importer.old_files(self.setup()).damaged
        self.assertEqual(self.one(seen), self.one(result))
        self.assertEqual((self.one(result).new, self.one(result).damaged_lines), (2, [2]))
        self.assertEqual(self.one(result, "20260625").new, 1)
        self.assertEqual(damaged, {DAY: 1})
        text = "\n".join(importer.sentences(result, done=True))
        self.assertIn(f"{DAY}: unreadable line 2", text)
        self.assertNotIn("secret", text)

    def test_a_day_that_goes_wrong_does_not_stop_the_others(self) -> None:
        self.day_file([focus(1)])
        other = self.events_dir / "20260625.jsonl"
        other.write_text(json.dumps(focus(5, 86400)) + "\n", "utf-8")
        real = importer._prepare

        def odd(path, *a):
            if path == self.file:
                raise KeyError("a secret title")
            return real(path, *a)
        with mock.patch.object(importer, "_prepare", odd):
            for result in (importer.preview(self.setup()), self.run_import()):
                self.assertEqual([d.day for d in result.failed], [DAY])
                self.assertNotIn("secret", self.one(result).problem)
                self.assertEqual(self.one(result, "20260625").new, 1)


class RecordNotSaved(Faults):
    def test_a_day_whose_record_failed_is_not_noted_by_a_later_one(self) -> None:
        self.day_file([focus(1)])
        other = self.events_dir / "20260625.jsonl"
        other.write_text(json.dumps(focus(5, 86400)) + "\n", "utf-8")
        real, calls = importer._save_record, iter(range(1, 100))

        def second_fails(*a: object) -> None:
            if next(calls) == 2:
                raise OSError(28, "no space left")
            real(*a)
        with mock.patch.object(importer, "_save_record", second_fails):
            result = self.run_import()
        self.assertEqual([d.day for d in result.failed], [DAY])
        record = importer.read_record(self.dir)
        self.assertEqual((sorted(record["days"]), sorted(record["unverified"])),
                         (["20260625"], [DAY]))
        self.assertEqual(self.ids(), ["focus-1"])
        self.assertEqual(self.run_import().failed, [])

    def test_a_record_that_can_never_be_saved_is_reported(self) -> None:
        self.day_file([focus(1)])
        real, calls = importer._save_record, iter(range(1, 100))

        def only_first(*a: object) -> None:
            if next(calls) > 1:
                raise OSError(28, "no space left")
            real(*a)
        with mock.patch.object(importer, "_save_record", only_first):
            result = self.run_import()
        self.assertEqual([d.day for d in result.failed], [DAY])
        self.assertIn("import record", "\n".join(importer.sentences(result, done=True)))


class WholeEvent(OnlyGoodCopy):
    """Not only the ids: everything an old line says must be in the database."""

    def change(self, eid: str, **fields: object) -> None:
        with self.db() as db, db.editing():
            row, _, ev = next(r for r in db.day_rows(DAY).events if r[1] == eid)
            db.replace_events([(row, ev, {**ev, **fields})])

    def assertGone(self, **kw) -> None:
        found = importer.old_files(self.setup(**kw))
        self.assertEqual((found.days, found.kept), ([self.file], {}))
        self.assertEqual(importer.delete_old(self.setup(**kw), found.days), ([self.file], []))

    def test_a_record_that_says_something_else_blocks_deletion(self) -> None:
        for what in ({"payload": {}},
                     {"payload": {"anchor": "throughlog 1", "process": "editor.exe",
                                  "duration_sec": 5}},
                     {"payload": {"anchor": "throughlog one", "process": "editor.exe",
                                  "duration_sec": 4}},
                     {"payload": {"process": "editor.exe"}},
                     {"ts_wall": at(1)}, {"trust": "low"}, {"recv_ts": "2099-01-01T00:00:00+00:00"},
                     {"source": {}}, {"privacy": {"redactions": ["secret"]}}):
            with self.subTest(what):
                self.imported()
                self.change("focus-1", **what)
                self.assertKept()
                for p in [*self.dir.glob("throughlog.db*"),
                          *self.dir.rglob("import_record.json")]:
                    p.unlink()

    def test_a_file_record_with_other_actions_or_another_last_save_blocks_it(self) -> None:
        for text in ("UPDATE file_days SET spans = replace(spans, 'modified', 'deleted')",
                     "UPDATE file_days SET last_event = replace(last_event, 'modified', 'x')"):
            with self.subTest(text):
                self.imported()
                self.sql(text)
                self.assertKept()
                for p in [*self.dir.glob("throughlog.db*"),
                          *self.dir.rglob("import_record.json")]:
                    p.unlink()

    def test_what_was_left_out_on_purpose_does_not_block_it(self) -> None:
        denied = window(6, 25, "throughlog vault", process="vault.exe")
        behind = window(7, 26, "throughlog front", satellites=[
            {"title": "Holiday plans", "process": "browser.exe"},
            {"title": "throughlog docs", "process": "browser.exe"}])
        self.day_file([window(1, 0, "Holiday plans"), no_id(window(2, 5, "Holiday plans")),
                       window(3, 9, f"throughlog {KEY}"), save(4, 12), save(5, 14), denied,
                       behind, no_id(focus(8, 30))])
        policy = AppPolicy(enabled=True, processes=frozenset({"vault"}))
        self.assertEqual(self.one(self.run_import(app_policy=policy)).problem, "")
        time.sleep(0.01)                                # another moment of removing secrets
        self.assertGone(app_policy=policy)

    def test_rules_that_became_stricter_since_do_not_block_it(self) -> None:
        self.day_file([window(1, 0, "Holiday plans"),
                       window(2, 5, "throughlog vault", process="vault.exe")])
        self.run_import(now=datetime.fromisoformat(at(60)))     # recent: the title came along
        self.assertIn("Holiday", self.raw_text())
        self.assertGone(app_policy=AppPolicy(enabled=True, processes=frozenset({"vault"})))

    def test_titles_cleaned_later_do_not_block_it(self) -> None:
        self.day_file([window(1, 0, "Holiday plans")])
        self.run_import(now=datetime.fromisoformat(at(60)))
        with self.db() as db, db.editing():
            row, _, ev = db.day_rows(DAY).events[0]
            new = titles._Cleaner(PROJECTS, None).cleaned(ev, None)
            db.replace_events([(row, ev, new)])
        self.assertNotIn("Holiday", json.dumps(self.held()))
        self.assertGone()

    def test_copies_of_one_event_do_not_block_it(self) -> None:
        shell = focus(1, 0, type="SHELL_COMMAND", payload={"cmdline": "make", "duration_sec": 60})
        done = {**shell, "recv_ts": at(200),
                "payload": {"cmdline": "make", "duration_sec": 180, "ended": True}}
        again = {**focus(2, 5), "recv_ts": at(400), "clock_offset_sec": 1.5}
        self.day_file([shell, done, focus(2, 5), again])
        day = self.one(self.run_import())
        self.assertEqual((day.problem, day.differences["repeats"], day.differences["clashes"]),
                         ("", 2, 0))
        self.assertGone()

    def test_an_earlier_delivery_in_the_database_does_not_block_it(self) -> None:
        late = {**window(1, 0, "throughlog one"), "recv_ts": at(900)}
        self.day_file([late, focus(2, 5)])
        self.stored([{**late, "recv_ts": at(1), "clock_offset_sec": 2.0}])
        self.assertEqual(self.one(self.run_import()).problem, "")
        self.assertGone()

    def test_a_title_of_a_project_missing_from_the_database_blocks_deletion(self) -> None:
        plans = window(1, 0, "Holiday plans", satellites=[
            {"title": "Holiday map", "process": "browser.exe"}])
        self.day_file([plans])
        self.run_import()
        listed = [*PROJECTS, {"id": "trip", "name": "trip", "status": "active",
                              "signals": {"keywords": ["holiday"]}}]
        found = importer.old_files(self.setup(projects=listed))
        self.assertIn("database", found.kept[self.file.name])   # only the file has it now
        self.assertGone()

    def test_exported_lines_are_compared_by_action_too(self) -> None:
        self.day_file([save(2, 5), save(3, 8)])
        self.run_import(now=datetime.fromisoformat(at(0)))
        out = self.dir / "back"
        importer.export(self.setup(), out)
        shutil.copyfile(out / self.file.name, self.file)
        self.run_import()
        self.assertEqual(importer.old_files(self.setup()).days, [self.file])
        self.sql("UPDATE file_days SET spans = replace(spans, 'modified', 'deleted')")
        self.assertKept()

    def test_two_events_under_one_id_are_named_and_their_file_stays(self) -> None:
        for first, second in ((window(1, 0, "throughlog one"), window(1, 5, "throughlog two")),
                              (save(1, 0), save(1, 9, "~/work/throughlog/other.py"))):
            with self.subTest(first["type"]):
                self.day_file([first, second, focus(3, 20)])
                seen = self.one(importer.preview(self.setup()))
                result = self.run_import()
                day = self.one(result)
                self.assertEqual(seen, day)
                self.assertEqual((day.problem, day.differences["clashes"],
                                  day.differences["repeats"], day.clash_lines), ("", 1, 0, [2]))
                text = "\n".join(importer.sentences(result, done=True))
                self.assertIn(f"{DAY}: line 2 ", text)
                self.assertNotIn("throughlog two", text)
                found = importer.old_files(self.setup())
                self.assertEqual(found.days, [])
                self.assertIn("one id", found.kept[self.file.name])
                self.assertEqual(importer.delete_old(self.setup(), [self.file])[0], [])
                for p in [*self.dir.glob("throughlog.db*"),
                          *self.dir.rglob("import_record.json")]:
                    p.unlink()

    def test_the_same_goes_for_two_day_files(self) -> None:
        self.day_file([focus(1)])
        other = self.events_dir / "20260625.jsonl"
        for ev, clashes in ((focus(1), 0), (window(1, 0, "throughlog two"), 1)):
            other.write_text(json.dumps(captured([ev])[0]) + "\n", "utf-8")
            result = self.run_import()
            self.assertEqual(self.one(result, "20260625").differences["clashes"], clashes)
            self.assertEqual(other in importer.old_files(self.setup()).days, not clashes)

    def test_a_save_counted_for_another_one_is_named(self) -> None:
        there = save(1, 0)
        for case, ev in (("path", save(1, 0, "~/work/throughlog/other.py")),
                         ("time", save(1, 3000)),
                         ("near", save(1, 3)),
                         ("action", {**there, "payload": {**there["payload"],
                                                          "action": "deleted"}}),
                         ("folder", save(1, 0, REPO + "/build/a.o", generated=True))):
            with self.subTest(case):
                self.stored([there])
                self.day_file([ev, focus(3, 20)])
                seen = self.one(importer.preview(self.setup()))
                result = self.run_import()
                day = self.one(result)
                self.assertEqual(seen, day)
                self.assertEqual((day.problem, day.new, day.known, day.differences["clashes"],
                                  day.differences["saves"], day.clash_lines),
                                 ("", 1, 0, 1, 0, [1]))
                self.assertIn(f"{DAY}: line 1 ",
                              "\n".join(importer.sentences(result, done=True)))
                self.assertIn("one id", importer.old_files(self.setup()).kept[self.file.name])
                self.start_again()

    def test_a_save_in_two_day_files_is_named_unless_it_is_the_same(self) -> None:
        other = self.events_dir / "20260625.jsonl"
        for ev, clashes in ((save(1, 0), 0), (save(1, 86400), 1)):
            with self.subTest(clashes):
                self.day_file([save(1, 0), save(2, 5)])
                other.write_text(json.dumps(captured([ev])[0]) + "\n", "utf-8")
                result = self.run_import()
                self.assertEqual(self.one(result).clash_lines, [])
                self.assertEqual(self.one(result, "20260625").clash_lines, [1] * clashes)
                self.assertEqual(self.one(result, "20260625").known, 1 - clashes)
                self.start_again()

    def test_a_save_that_is_counted_is_no_clash(self) -> None:
        events = [save(1, 0), save(2, 5), save(3, 3000), save(4, 9, "~/work/throughlog/b.py"),
                  save(5, 7, REPO + "/build/a.o", generated=True), save(6, 9000)]
        self.stored(events[:4])
        self.day_file(events)
        day = self.one(self.run_import())
        self.assertEqual((day.problem, day.known, day.new, day.clash_lines), ("", 4, 2, []))
        (self.dir / store.IMPORT_RECORD).unlink()
        self.assertEqual(self.one(self.run_import()).known, 6)
        self.assertEqual(importer.old_files(self.setup()).days, [self.file])

    def start_again(self) -> None:
        for p in [*self.dir.glob("throughlog.db*"), *self.dir.rglob("import_record.json")]:
            p.unlink()

    def test_a_wrong_record_fails_the_day_at_the_import(self) -> None:
        one = window(1, 0, "throughlog one")        # one receipt time: an earlier one would win
        self.day_file([one, focus(2, 5)])
        self.stored([{**one, "payload": {}}])
        self.assertIn("different", self.one(self.run_import()).problem)
        with store.Captured(self.events_dir) as captured_days:
            self.assertIsNone(captured_days.imported(DAY))

    def test_a_wrong_file_record_does_too(self) -> None:
        self.day_file([save(1, 0), save(2, 5)])
        real = store._merge_file
        with mock.patch.object(store.Database, "_put_file", staticmethod(
                lambda conn, day, path, saves: conn.execute(
                    "INSERT OR REPLACE INTO file_days VALUES (?, ?, ?, ?, ?)",
                    (day, path, (row := real(None, saves)).saves, store._dump(row.spans),
                     store._dump({**row.last, "payload": {}}))))):
            self.assertIn("file", self.one(self.run_import()).problem)


if __name__ == "__main__":
    unittest.main()
