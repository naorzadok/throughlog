"""The copy of an agent report that is kept after reading: what it holds, how long it
stays, and what one bad or locked file may cost the others.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.test_report_projects import bytes_holding, report
from tests.test_retention_store import APP, PHRASE, Aged

from throughlog import config as cfgmod, forget, purged, store, titles
from throughlog.agent_sdk import AgentReporter
from throughlog.bus import EventBus
from throughlog.privacy.allowlist import Allowlist
from throughlog.retention import RetentionPolicy, apply_retention, format_plan
from throughlog.sources import agent_ingest
from throughlog.sources.agent_ingest import ingest_drop_folder

TOKEN = "ghp_" + "a1B2c3D4e5" * 4


class Folder(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.data = Path(tmp.name) / "data"
        self.tracked = Path(tmp.name) / "tracked"
        self.drop = self.data / "agent_drop"
        self.done = self.drop / "_processed"
        self.done.mkdir(parents=True)
        self.bus = EventBus(Allowlist([self.tracked]),
                            store=store.Database(self.data / store.DB_NAME))
        self.addCleanup(self.bus.close)

    def raw(self, summary: str = "fine", **more) -> dict:
        made = report(repo=str(self.tracked), summary=summary)
        return {**made, **more}

    def leave(self, content, name: str = "r.json") -> Path:
        path = self.drop / name
        path.write_text(content if isinstance(content, str) else json.dumps(content), "utf-8")
        return path

    def read(self) -> None:
        ingest_drop_folder(self.bus, self.drop, archive=self.done)

    def events(self) -> list[dict]:
        self.bus.store.flush()
        return list(self.bus.store.events())

    def kept(self, name: str = "r.json"):
        return json.loads((self.done / name).read_text("utf-8"))


class WhatIsKept(Folder):
    def test_a_secret_is_in_no_file(self) -> None:
        self.leave(self.raw(f"deployed with {TOKEN}"))
        self.read()
        self.assertEqual(self.bus.written, 1)
        self.bus.close()
        self.assertEqual(bytes_holding(self.data, TOKEN), [])
        self.assertIn("deployed with", self.kept()["payload"]["summary"])

    def test_the_copy_names_its_event(self) -> None:
        self.leave([self.raw("one"), self.raw("two")])
        self.read()
        self.assertEqual({r["event_id"] for r in self.kept()},
                         {e["event_id"] for e in self.events()})

    def test_a_secret_in_the_source_or_in_a_key(self) -> None:
        made = self.raw()
        made["source"].update(identity=f"agent:{TOKEN}", session_id=f"s-{TOKEN}",
                              adapter=TOKEN)
        made["payload"][TOKEN] = "x"
        made["payload"]["deep"] = [{TOKEN: 1}]
        self.leave(made)
        self.read()
        self.assertEqual(self.bus.written, 1)
        self.bus.close()
        self.assertEqual(bytes_holding(self.data, TOKEN), [])

    def test_sessions_stay_apart(self) -> None:
        # A session id is random by design, so only a known kind of secret is removed.
        ids = ["3f2b8c1e-9d47-4a6b-8e15-c70d2f9a4b63", "a81d0c55-17e2-4f9b-b3c6-5e4d7f802a19"]
        self.leave([{**self.raw(), "source": {**self.raw()["source"], "session_id": i}}
                    for i in ids])
        self.read()
        self.assertEqual({e["source"]["session_id"] for e in self.events()}, set(ids))


class CopiesAlreadyThere(Folder):
    def setUp(self) -> None:
        super().setUp()
        self.projects = self.data.parent / "projects.json"
        self.projects.write_text('{"projects": []}', "utf-8")
        for name, value in (("CONFIG_PATH", self.data.parent / "config.json"),
                            ("PROJECTS_PATH", self.projects)):
            patch = mock.patch.object(cfgmod, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def old(self, content, name: str = "old.json") -> Path:
        path = self.done / name
        path.write_text(content if isinstance(content, str) else json.dumps(content), "utf-8")
        return path

    def clean(self) -> titles.Outcome:
        return titles.clean(self.data, self.data.parent / "journal", everything=False)

    def test_they_lose_their_secrets_and_nothing_else(self) -> None:
        clean = report(repo="C:/work/app", summary="clean one")
        secret = self.raw(f"used {TOKEN}", notes=f"also {TOKEN}")
        secret["payload"]["diff"] = "+ a line of code"
        path = self.old([secret, clean])
        os.utime(path, (1_700_000_000,) * 2)
        out = self.clean()
        self.assertEqual((out.problem, out.cleaned), ("", 0))
        kept = self.kept("old.json")
        self.assertEqual(kept[1], clean)
        self.assertIn("used ", kept[0]["payload"]["summary"])
        self.assertNotIn("diff", kept[0]["payload"])
        self.assertEqual(bytes_holding(self.data, TOKEN), [])
        self.assertEqual(int(path.stat().st_mtime), 1_700_000_000)
        before = path.read_bytes()
        self.clean()
        self.assertEqual(path.read_bytes(), before)

    def test_a_secret_anywhere_else_in_them(self) -> None:
        shapes = {
            "id": {**self.raw(), "event_id": f"r-{TOKEN}"},
            "long": {**self.raw(), "event_id": [TOKEN]},
            "privacy": {**self.raw(), "privacy": {"note": TOKEN, TOKEN: 1}},
            "text": {**self.raw(), "payload": f"used {TOKEN}", "source": f"by {TOKEN}"},
            "source": {**self.raw(), "payload": None, "source": {"identity": TOKEN}}}
        for name, made in shapes.items():
            self.old(made, f"{name}.json")
        self.clean()
        self.assertEqual(bytes_holding(self.data, TOKEN), [])
        before = {p.name: p.read_bytes() for p in self.done.iterdir()}
        self.assertTrue(json.loads(before["id.json"])["event_id"])
        self.clean()
        self.assertEqual({p.name: p.read_bytes() for p in self.done.iterdir()}, before)

    def test_also_when_the_project_list_is_unreadable(self) -> None:
        self.old(self.raw(f"used {TOKEN}"))
        self.projects.write_text("{broken", "utf-8")
        self.assertIn("projects.json", self.clean().problem)
        self.assertEqual(bytes_holding(self.data, TOKEN), [])

    def test_an_unreadable_one_is_named_and_left(self) -> None:
        self.old("{broken", "bad.json")
        self.old(self.raw(f"used {TOKEN}"), "good.json")
        self.assertIn("bad.json", self.clean().problem)
        self.assertEqual((self.done / "bad.json").read_text("utf-8"), "{broken")
        self.assertEqual(bytes_holding(self.data, TOKEN), [])

    def test_forget_finds_a_cleaned_copy(self) -> None:
        for name, words in (("by-text.json", PHRASE), ("by-id.json", "nothing")):
            self.leave(self.raw(f"{words} {TOKEN}"), name)
        self.read()
        ids = [self.kept("by-id.json")["event_id"]]
        self.bus.close()
        events = self.data / "events"
        forget.apply_forget(events, forget.Criteria(texts=(PHRASE,)))
        self.assertEqual([p.name for p in self.done.iterdir()], ["by-id.json"])
        test = forget._report_test(self.done, forget.Criteria(texts=("zz",)), set(ids), None)
        self.assertTrue(test(self.kept("by-id.json")))


class BadAndLocked(Folder):
    def setUp(self) -> None:
        super().setUp()
        self.now = 1000.0
        patch = mock.patch.object(agent_ingest, "_clock", lambda: self.now)
        patch.start()
        self.addCleanup(patch.stop)

    def test_a_byte_order_mark_is_no_mistake(self) -> None:
        (self.drop / "r.json").write_text(json.dumps(self.raw()), "utf-8-sig")
        self.read()
        self.assertEqual([e["trust"] for e in self.events()], ["validated"])

    def test_other_encodings_of_json_are_no_mistake(self) -> None:
        for n, encoding in enumerate(("utf-16", "utf-8-sig")):      # `>` in PowerShell 5.1
            (self.drop / f"r{n}.json").write_text(json.dumps(self.raw(f"n{n}")), encoding)
        self.read()
        self.assertEqual([e["trust"] for e in self.events()], ["validated"] * 2)
        self.assertEqual({self.kept(f"r{n}.json")["event_id"] for n in range(2)},
                         {e["event_id"] for e in self.events()})

    def test_a_missing_folder_for_the_copies_is_made(self) -> None:
        self.done.rmdir()
        self.leave(self.raw(f"used {TOKEN}"))
        self.read()
        self.assertIn("used ", self.kept()["payload"]["summary"])

    def test_a_copy_that_cannot_be_kept_waits_and_is_not_called_unreadable(self) -> None:
        self.leave(self.raw(f"used {TOKEN}"), "a.json")
        with mock.patch.object(agent_ingest, "_keep", side_effect=OSError("full")):
            for _ in range(3):
                self.now += agent_ingest.GIVE_UP_SEC
                self.read()
        self.assertFalse((self.drop / agent_ingest.ASIDE).exists())
        self.assertEqual([p.name for p in self.drop.iterdir() if p.is_file()],
                         ["a.json" + agent_ingest.CLAIMED])
        self.read()
        self.assertEqual([e["trust"] for e in self.events()], ["validated"])
        self.assertEqual(self.kept("a.json")["event_id"], self.events()[0]["event_id"])

    def test_a_bad_file_is_recorded_once_and_moved_aside(self) -> None:
        self.leave("{broken", "a.json")
        self.leave(self.raw(), "b.json")
        self.read()
        self.assertEqual([e["trust"] for e in self.events()], ["validated"])
        for _ in range(4):
            self.now += agent_ingest.GIVE_UP_SEC
            self.read()
        self.assertEqual(sorted(e["trust"] for e in self.events()), ["rejected", "validated"])
        self.assertEqual(self.bus.written, 2)
        [stub] = [e for e in self.events() if e["trust"] == "rejected"]
        self.assertEqual(stub["source"]["identity"], "a.json")
        aside = self.drop / agent_ingest.ASIDE / "a.json"
        self.assertEqual(aside.read_text("utf-8"), "{broken")

    def test_a_file_finished_late_is_read(self) -> None:
        self.leave("{", "a.json")
        self.read()
        [half] = [p for p in self.drop.iterdir() if p.is_file()]
        half.write_text(json.dumps(self.raw()), "utf-8")
        self.now += 5
        self.read()
        self.assertEqual([e["trust"] for e in self.events()], ["validated"])

    def test_a_locked_file_is_not_read_and_stops_nobody(self) -> None:
        self.leave(self.raw("locked"), "a.json")
        self.leave(self.raw("free"), "b.json")
        real = Path.rename

        def rename(path, target):
            if path.name == "a.json":
                raise PermissionError("in use")
            return real(path, target)

        with mock.patch.object(Path, "rename", rename):
            for _ in range(3):
                self.now += agent_ingest.GIVE_UP_SEC
                self.read()
        self.assertEqual([e["payload"]["summary"] for e in self.events()], ["free"])
        self.read()
        self.assertEqual(self.bus.written, 2)

    def test_stopped_while_reading_loses_nothing_and_stores_once(self) -> None:
        class Stopped(BaseException):
            pass

        self.leave([self.raw("one"), self.raw("two"), {"type": "junk"}])
        for wrong, name in (("before", "_ingest_file"), ("after", "_keep")):
            with mock.patch.object(agent_ingest, name, side_effect=Stopped), \
                    self.assertRaises(Stopped):
                self.read()
            with self.subTest(wrong):
                self.assertEqual(len(self.events()), 0 if wrong == "before" else 3)
        self.read()
        self.assertEqual(len(self.events()), 3)
        self.assertEqual(len(self.kept()), 2)
        self.assertEqual([p.name for p in self.drop.iterdir()], ["_processed"])

    def test_forget_names_what_was_set_aside(self) -> None:
        aside = self.drop / agent_ingest.ASIDE
        aside.mkdir()
        (aside / "a.json").write_text(f"{{{PHRASE}", "utf-8")
        wanted = forget.Criteria(texts=(PHRASE,))
        said = forget.format_plan(forget.plan_forget(self.data / "events", wanted), wanted)
        self.assertIn("not searched", said)
        self.assertIn(str(aside / "a.json"), said)

    def test_forget_names_a_report_that_was_never_finished(self) -> None:
        left = self.drop / ("b.json" + agent_ingest.CLAIMED)
        left.write_text(json.dumps(self.raw(PHRASE)), "utf-8")
        wanted = forget.Criteria(texts=(PHRASE,))
        said = forget.format_plan(forget.plan_forget(self.data / "events", wanted), wanted)
        self.assertIn("not searched", said)
        self.assertIn(str(left), said)


class Retention(Aged):
    """Reports as our own reporter writes them, without an id."""

    def setUp(self) -> None:
        super().setUp()
        self.drop = self.dir / "agent_drop"
        self.done = self.drop / "_processed"
        self.done.mkdir(parents=True)
        self.both()
        self.journaled("app", "gear")

    def reported(self, ts_wall: str = "2026-06-24T10:00:00") -> None:
        AgentReporter(identity="agent:x", drop_dir=self.drop).report(
            f"did {PHRASE}", repo=APP, ts_wall=ts_wall)
        with self.db() as db:
            ingest_drop_folder(EventBus(Allowlist([APP]), store=db), self.drop,
                               archive=self.done)

    def left(self) -> list[str]:
        return [p.name for p in self.done.iterdir()]

    def test_they_go_with_their_day(self) -> None:
        self.reported()
        self.assertEqual(len(self.left()), 1)
        out = apply_retention(self.plan())
        self.assertEqual((out.errors, out.days_removed, out.reports_removed), ([], 1, 1))
        self.assertNotIn(PHRASE.encode(), self.raw())

    def raw_copy(self, name: str, ts_wall: str) -> None:
        (self.done / name).write_text(json.dumps(
            {"type": "AGENT_REPORT", "ts_wall": ts_wall, "payload": {"summary": PHRASE}}),
            "utf-8")

    def test_files_nobody_could_read_are_named(self) -> None:
        aside = self.drop / "_unreadable"
        self.assertNotIn(str(aside), format_plan(self.plan(), RetentionPolicy()))
        aside.mkdir()
        self.assertNotIn(str(aside), format_plan(self.plan(), RetentionPolicy()))
        (aside / "a.json").write_text("{broken", "utf-8")
        said = format_plan(self.plan(), RetentionPolicy())
        self.assertIn(str(aside), said)
        self.assertIn("as they were delivered", said)

    def test_so_is_a_report_that_was_never_finished(self) -> None:
        left = self.drop / ("b.json" + agent_ingest.CLAIMED)
        left.write_text("{}", "utf-8")
        said = format_plan(self.plan(), RetentionPolicy())
        self.assertIn(str(left), said)
        self.assertNotIn("_unreadable", said)

    def test_a_copy_left_behind_goes_on_the_next_run(self) -> None:
        apply_retention(self.plan())
        for name, when in (("old.json", "2026-06-24T10:00:00"), ("new.json", "2027-05-30T10:00:00"),
                           ("when.json", "no time at all")):
            self.raw_copy(name, when)
        plan = self.plan()
        self.assertEqual((plan.days, plan.is_empty), ([], False))
        self.assertIn("1 agent report", format_plan(plan, RetentionPolicy()))
        self.assertEqual(sorted(self.left()), ["new.json", "old.json", "when.json"])
        self.assertEqual(apply_retention(plan).reports_removed, 1)
        self.assertEqual(sorted(self.left()), ["new.json", "when.json"])
        self.assertTrue(self.plan().is_empty)

    def test_an_unknown_list_of_deleted_days_removes_nothing(self) -> None:
        apply_retention(self.plan())
        self.raw_copy("old.json", "2026-06-24T10:00:00")
        plan = self.plan()
        with mock.patch.object(purged, "days", side_effect=purged.Unknown("no")):
            self.assertTrue(self.plan().is_empty)
            self.assertEqual(apply_retention(plan).reports_removed, 0)
        self.assertEqual(self.left(), ["old.json"])


if __name__ == "__main__":
    unittest.main()
