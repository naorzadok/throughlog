"""Events the database could not take: kept in one small file, moved over once, and
reached by everything that shows or removes captured data."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import time
import unittest
from datetime import date, datetime
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from tests.test_database import DAY, REPO, Case, at, focus, save, store_event  # noqa: E402
from tests.test_report_projects import bytes_holding  # noqa: E402
from throughlog import forget, importer, ownerfile, retention, server, store, titles, tray  # noqa: E402
from throughlog import waiting  # noqa: E402
from throughlog.bus import EventBus  # noqa: E402
from throughlog.capture import Supervisor  # noqa: E402
from throughlog.privacy.allowlist import Allowlist  # noqa: E402
from throughlog.schema import FILE_CHANGE, FOCUS_SESSION, make_event  # noqa: E402
from throughlog.store import Captured  # noqa: E402

BAD = b"not a database" * 100


class Waits(Case):
    def setUp(self) -> None:
        super().setUp()
        self.events = self.dir / "events"
        self.file = self.dir / (store.DB_NAME + ".waiting")
        self.opts = {"busy_sec": 0.05, "retry_sec": 0.0}

    def held(self) -> list[dict]:
        return [json.loads(x) for x in self.file.read_bytes().splitlines() if x.strip()] \
            if self.file.exists() else []

    def ids(self) -> list[str]:
        return [ev["event_id"] for ev in self.held()]

    def set_aside(self, *events: dict) -> None:
        """Deliver events while the database cannot be written; afterwards it can."""
        other = None
        if self.path.exists():
            other = sqlite3.connect(self.path, isolation_level=None)
            other.execute("BEGIN IMMEDIATE")
        else:
            self.path.write_bytes(BAD)
        with self.db(**self.opts) as db:
            for ev in events:
                db.add_event(ev)
        if other is not None:
            other.close()
        else:
            self.path.unlink()
        self.assertEqual(len(self.held()), len(events))


class NothingIsDropped(Waits):
    def test_a_locked_database(self) -> None:
        db = self.db(busy_sec=0.05, retry_sec=3600)
        db.add_event(focus(1))
        other = sqlite3.connect(self.path, isolation_level=None)
        self.addCleanup(other.close)
        other.execute("BEGIN IMMEDIATE")
        db.add_event(focus(2))
        db.add_event(focus(3))              # while it rests: not kept in memory either
        self.assertEqual(self.ids(), ["focus-2", "focus-3"])
        self.assertEqual(db.health()["pending"], 0)
        other.execute("ROLLBACK")
        self.assertTrue(db.flush())
        self.assertEqual([e["event_id"] for e in db.events()], ["focus-1", "focus-2", "focus-3"])
        self.assertEqual(self.held(), [])
        self.assertTrue(db.health()["ok"])

    def test_a_full_disk_for_the_database(self) -> None:
        db = self.db(**self.opts)
        db.add_event(focus(0))
        pages = db._conn.execute("PRAGMA page_count").fetchone()[0]
        db._conn.execute(f"PRAGMA max_page_count = {pages}")
        for n in range(1, 60):
            db.add_event(focus(n, n))
        self.assertIn("full", db.health()["error"])
        self.assertGreater(len(self.held()), 0)
        db._conn.execute("PRAGMA max_page_count = 1000000")
        self.assertTrue(db.flush())
        self.assertEqual(db.day_counts(), {DAY: {FOCUS_SESSION: 60}})

    def test_a_damaged_database(self) -> None:
        self.path.write_bytes(BAD)
        with self.db(**self.opts) as db:
            db.add_event(focus(1))
            db.add_event(save(1))           # a grouped save, written when it closes
        self.assertEqual(self.ids(), ["focus-1", "save-1"])
        self.assertEqual(self.path.read_bytes(), BAD)

    def test_a_missing_database_whose_side_file_still_holds_data(self) -> None:
        side = Path(f"{self.path}-wal")
        side.write_bytes(b"something")
        with self.db(**self.opts) as db:
            db.add_event(focus(1))
        self.assertEqual(self.ids(), ["focus-1"])
        self.assertEqual((self.path.exists(), side.read_bytes()), (False, b"something"))

    def test_a_group_of_saves_is_set_aside_by_the_timer(self) -> None:
        self.path.write_bytes(BAD)
        db = self.db(group_sec=0.01, retry_sec=3600)
        db.add_event(save(1))
        deadline = time.monotonic() + 10
        while not self.held() and time.monotonic() < deadline:
            time.sleep(0.01)
        db.add_event(save(2, 1))
        while len(self.held()) < 2 and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(self.ids(), ["save-1", "save-2"])

    def test_the_next_program_moves_them_over(self) -> None:
        self.set_aside(focus(1), save(1), save(2, 5))
        with self.db() as db:
            db.add_event(focus(2))
            self.assertEqual(db.day_counts(), {DAY: {FOCUS_SESSION: 2, FILE_CHANGE: 2}})
        self.assertEqual(self.file.read_bytes(), b"")

    def test_when_the_file_cannot_be_written_they_wait_in_memory(self) -> None:
        self.path.write_bytes(BAD)
        self.file.mkdir()                   # opening it fails
        db = self.db(**self.opts)
        with mock.patch.object(store, "MAX_PENDING", 3):
            for n in range(5):
                db.add_event(focus(n))
        health = db.health()
        self.assertEqual((health["pending"], health["lost"]), (3, 2))
        self.assertIn("memory", health["error"])
        self.file.rmdir()
        self.path.unlink()
        self.assertTrue(db.flush())
        self.assertEqual(db.day_counts(), {DAY: {FOCUS_SESSION: 3}})

    def test_an_append_that_does_not_fit_leaves_no_half_line(self) -> None:
        self.set_aside(focus(1))
        before = self.file.read_bytes()
        real = os.write

        def full(fd, data):
            real(fd, bytes(data)[:5])
            raise OSError(28, "No space left on device")

        with mock.patch.object(waiting.os, "write", full), self.assertRaises(OSError):
            waiting.Waiting(self.file).append([b'{"event_id":"x"}'])
        self.assertEqual(self.file.read_bytes(), before)

    def test_an_event_the_database_cannot_store_is_kept_and_stops_no_other(self) -> None:
        db = self.db(**self.opts)
        real = store.Database._put_event

        def put(conn, ev, day, when):
            if ev["event_id"] == "focus-2":
                raise RuntimeError("nobody foresaw this")
            return real(conn, ev, day, when)

        with mock.patch.object(store.Database, "_put_event", staticmethod(put)):
            for n in (1, 2, 3):
                db.add_event(focus(n))
            self.assertEqual([e["event_id"] for e in db.events()], ["focus-1", "focus-3"])
            self.assertEqual(self.ids(), ["focus-2"])
            self.assertIn("RuntimeError", db.health()["error"])
            self.assertEqual(len(self.log), 1, self.log)
        self.assertTrue(db.flush())
        self.assertEqual(len(list(db.events())), 3)

    def test_the_file_is_the_owners_only(self) -> None:
        self.set_aside(focus(1))
        self.assertTrue(ownerfile.is_restricted(self.file))

    def test_reading_never_moves_or_adds(self) -> None:
        self.set_aside(focus(1))
        self.db().write_events([focus(2)])
        with store.open_reader(self.path) as db:
            list(db.events())
        self.assertEqual(self.ids(), ["focus-1"])


_KILLED = """
import os, sys
sys.path.insert(0, sys.argv[1])
from throughlog import store, waiting
waiting.os = type("Os", (), {**vars(os), "ftruncate": staticmethod(lambda *a: os._exit(9))})
store.Database(sys.argv[2]).flush()
"""

_WRITER = """
import sys
sys.path.insert(0, sys.argv[1])
from tests.test_database import focus
from throughlog import store
db = store.Database(sys.argv[2], retry_sec=0, busy_sec=0.05, log=lambda text: None)
for n in range(40):
    db.add_event(focus(int(sys.argv[3]) + n, n))
db.close()
"""


class OnlyOnce(Waits):
    def run_script(self, script: str, *args: str) -> subprocess.Popen:
        p = subprocess.Popen([sys.executable, "-c", script, str(ROOT), str(self.path), *args])
        self.addCleanup(p.wait)
        self.addCleanup(p.kill)
        return p

    def test_killed_between_storing_and_emptying(self) -> None:
        nameless = {**focus(9, 9), "event_id": ""}
        self.set_aside(focus(1), save(1), save(2, 5), nameless)
        self.assertEqual(self.run_script(_KILLED).wait(60), 9)
        self.assertEqual(len(self.held()), 4)       # both places have them now
        want = {DAY: {FOCUS_SESSION: 2, FILE_CHANGE: 2}}
        self.assertEqual(self.reader().day_counts(), want)
        with Captured(self.events) as captured:
            events, damaged = captured.read(self.events / f"{DAY}.jsonl")
        self.assertEqual((len(events), damaged), (3, 0))
        with self.db() as db:
            self.assertTrue(db.flush())
            self.assertEqual(db.day_counts(), want)
        self.assertEqual(self.held(), [])

    def test_several_programs_at_once(self) -> None:
        self.path.write_bytes(BAD)
        writers = [self.run_script(_WRITER, str(k * 1000)) for k in range(3)]
        self.assertEqual([w.wait(60) for w in writers], [0, 0, 0])
        self.assertEqual(len(set(self.ids())), 120)
        self.path.unlink()
        both = [self.run_script(_WRITER, str(k * 1000)) for k in range(2, 5)]
        self.assertEqual([w.wait(60) for w in both], [0, 0, 0])
        with self.db() as db:
            db.flush()
            self.assertEqual(db.day_counts(), {DAY: {FOCUS_SESSION: 200}})

    def test_a_cut_off_line_costs_only_itself(self) -> None:
        self.set_aside(focus(1))
        with open(self.file, "ab") as f:
            f.write(b'{"event_id":"half')
        self.path.write_bytes(BAD)
        with self.db(**self.opts) as db:
            db.add_event(focus(2))
        self.path.unlink()
        with self.db() as db:
            db.flush()
            self.assertEqual(db.day_counts(), {DAY: {FOCUS_SESSION: 2}})
            self.assertEqual(db.health()["lost"], 1)

    def test_a_file_that_cannot_be_read_is_not_taken_for_empty(self) -> None:
        self.set_aside(focus(1))
        before = self.file.read_bytes()
        db = self.db(**self.opts)
        with mock.patch.object(waiting, "_read_all", side_effect=OSError("bad sector")):
            db.add_event(focus(2))
            self.assertFalse(db.flush())
        self.assertEqual([e["event_id"] for e in db.events()], ["focus-2"])
        self.assertFalse(db.health()["ok"])
        self.assertEqual(self.file.read_bytes(), before)
        with Captured(self.events) as captured, mock.patch.object(
                waiting.Path, "read_bytes", side_effect=PermissionError("no")):
            captured.read(self.events / f"{DAY}.jsonl")
            self.assertTrue(captured.problem)
            self.assertIn(DAY, captured.incomplete)


class Reading(Waits):
    def test_a_day_that_only_waits_is_a_day(self) -> None:
        self.set_aside(focus(1), save(1))
        path = self.events / f"{DAY}.jsonl"
        with Captured(self.events) as captured:
            self.assertEqual(captured.paths(), [path])
            events, damaged = captured.read(path)
            self.assertEqual(sorted(e["type"] for e in events), [FILE_CHANGE, FOCUS_SESSION])
            self.assertEqual((damaged, captured.problem), (0, ""))
            self.assertGreater(captured.size(path), 0)
            self.assertIn("window 1", "".join(text for text, _ in captured.texts(path)))

    def test_a_day_reads_the_same_before_and_after_it_is_moved(self) -> None:
        self.db().write_events([focus(1), save(1)])
        self.set_aside(focus(2, 5), save(2, 5), save(1))
        path = self.events / f"{DAY}.jsonl"

        def read():
            with Captured(self.events) as captured:
                return sorted(json.dumps(e, sort_keys=True) for e in captured.read(path)[0])
        before = read()
        with self.db() as db:
            self.assertTrue(db.flush())
        self.assertEqual(read(), before)

    def test_an_old_diff_named_only_there_is_still_named(self) -> None:
        self.set_aside(save(1, diff_ref="a" * 64))
        self.assertEqual(store.referenced_diffs(self.events), {"a" * 64})


class Removing(Waits):
    def test_forget_with_a_working_database(self) -> None:
        self.db().write_events([focus(1)])
        self.set_aside(focus(2), focus(3))
        wanted = forget.Criteria(texts=("window 2",))
        self.assertEqual(forget.plan_forget(self.events, wanted).matched, 1)
        out = forget.apply_forget(self.events, wanted)
        self.assertEqual((out.removed, out.errors), (1, []))
        self.assertEqual(bytes_holding(self.dir, "window 2"), [])
        with self.db() as db:
            self.assertEqual({e["event_id"] for e in db.events()}, {"focus-1", "focus-3"})
            db.add_event(focus(2))          # delivered again
            self.assertEqual(len(list(db.events())), 2)

    def test_forget_while_the_database_fails(self) -> None:
        self.path.write_bytes(BAD)
        with self.db(**self.opts) as db:
            db.add_event(focus(2))
            db.add_event(focus(3))
        wanted = forget.Criteria(texts=("window 2",))
        self.assertEqual(forget.plan_forget(self.events, wanted).matched, 1)
        out = forget.apply_forget(self.events, wanted)
        self.assertEqual(out.removed, 1)
        self.assertTrue(out.errors)         # and it says the database was not reached
        self.assertEqual(bytes_holding(self.dir, "window 2"), [])
        self.assertEqual(self.ids(), ["focus-3"])

    def test_forget_a_stretch_of_saves_that_is_only_partly_stored(self) -> None:
        self.db().write_events([save(1, 0), save(2, 60)])
        self.set_aside(save(3, 120), save(4, 9000))
        wanted = forget.Criteria(since=datetime.fromisoformat(at(-5)),
                                 until=datetime.fromisoformat(at(30)))
        planned = forget.plan_forget(self.events, wanted)
        out = forget.apply_forget(self.events, wanted)
        self.assertEqual((planned.matched, out.removed, out.errors), (3, 3, []))
        with self.db() as db:
            for n, sec in ((1, 0), (2, 60), (3, 120)):
                db.add_event(save(n, sec))      # delivered again
            db.flush()
            self.assertEqual(db.day_counts(), {DAY: {FILE_CHANGE: 1}})

    def test_forget_a_whole_day(self) -> None:
        self.set_aside(focus(2), focus(3, 86400))
        forget.apply_forget(self.events, forget.Criteria(dates=(DAY,)))
        self.assertEqual(bytes_holding(self.dir, "window 2"), [])
        with self.db() as db:
            db.flush()
            self.assertEqual({e["event_id"] for e in db.events()}, {"focus-3"})

    def purge(self) -> retention.PurgeOutcome:
        journal = self.dir / "journal"
        shown = retention.plan_retention(
            self.dir, journal, retention.RetentionPolicy(raw_days=30),
            today=date(2026, 12, 1), projects=[])
        self.assertEqual([d.date for d in shown.days], [DAY], [d.reason for d in shown.held])
        return retention.apply_retention(shown)

    def archived(self) -> None:
        folder = self.dir / "journal" / "project_shop"
        folder.mkdir(parents=True)
        (folder / "archive.md").write_text("## 2026-06-24\n", encoding="utf-8")

    def test_retention_deletes_what_waits_with_its_day(self) -> None:
        self.archived()
        self.db().write_events([focus(1)])
        self.set_aside(focus(2))
        out = self.purge()
        self.assertEqual((out.days_removed, out.errors), (1, []))
        self.assertEqual(bytes_holding(self.dir, "window 2"), [])
        with self.db() as db:
            db.flush()
            self.assertEqual(db.days(), [])

    def test_retention_keeps_a_day_it_cannot_empty(self) -> None:
        self.archived()
        self.set_aside(focus(2))
        with mock.patch.object(waiting, "_read_all", side_effect=OSError("bad sector")):
            out = self.purge()
        self.assertEqual(out.days_removed, 0)
        self.assertTrue(out.errors)
        self.assertEqual(self.ids(), ["focus-2"])


class GoingBack(Waits):
    def setUp(self) -> None:
        super().setUp()
        self.setup = importer.Setup(self.dir, self.dir / "journal", [
            {"id": "shop", "name": "Shop", "paths": [f"{REPO}/shop"]}])
        self.db().write_events([focus(1)])
        self.set_aside(focus(2))

    def test_an_export_has_them(self) -> None:
        out = importer.export(self.setup, self.dir / "back")
        self.assertNotIn(self.file.name, " ".join(out.problems))
        self.assertEqual({ev["event_id"] for ev in store.read_day(out.written[0])[0]},
                         {"focus-1", "focus-2"})

    def test_an_export_without_them_says_so(self) -> None:
        with mock.patch.object(waiting, "_read_all", side_effect=OSError("bad sector")):
            out = importer.export(self.setup, self.dir / "back")
        self.assertIn(self.file.name, " ".join(out.problems))
        self.assertEqual(self.ids(), ["focus-2"])


class Titles(Waits):
    def setUp(self) -> None:
        super().setUp()
        self.projects = self.dir / "projects.json"
        self.projects.write_text(json.dumps({"projects": [
            {"id": "shop", "name": "Shop", "paths": [f"{REPO}/shop"], "keywords": ["shopcart"]}
        ]}), encoding="utf-8")
        for name, path in (("PROJECTS_PATH", self.projects),
                           ("CONFIG_PATH", self.dir / "config.json")):
            patch = mock.patch.object(titles.cfgmod, name, path)
            patch.start()
            self.addCleanup(patch.stop)
        self.path.write_bytes(BAD)          # and stays so
        with self.db(**self.opts) as db:
            db.add_event(focus(1))
            db.add_event(focus(2, 9 * 86400))

    def clean(self, **kw) -> None:
        titles.clean(self.dir, self.dir / "journal",
                     now=datetime.fromisoformat(at(9 * 86400 + 60)), **kw)

    def test_a_title_is_gone_after_a_week_while_the_database_fails(self) -> None:
        size = self.file.stat().st_size
        self.clean(everything=False)
        self.assertEqual(bytes_holding(self.dir, "window 1"), [])
        self.assertEqual(self.ids(), ["focus-1", "focus-2"])    # the time spent stays
        self.assertIn("window 2", self.file.read_text("utf-8"))
        self.assertEqual(self.file.stat().st_size, size)

    def test_privacy_mode_takes_them_all(self) -> None:
        self.clean(everything=True)
        self.assertEqual(bytes_holding(self.dir, "window "), [])
        self.assertEqual(self.ids(), ["focus-1", "focus-2"])

    def test_a_file_that_cannot_be_cleaned_is_named(self) -> None:
        with mock.patch.object(waiting, "_read_all", side_effect=OSError("bad sector")):
            self.clean(everything=True)
        self.assertIn(self.file.name, titles.problem_line(self.dir))


class Seen(Waits):
    def test_only_gated_text_is_set_aside_and_the_failure_is_shown(self) -> None:
        self.path.write_bytes(BAD)
        with EventBus(self.events, Allowlist([REPO]), store=self.db(**self.opts)) as bus:
            key = "sk-or-v1-" + "abcdefgh1234567890" * 3
            self.assertTrue(bus.emit(make_event(
                FOCUS_SESSION, kind="os", adapter="os_focus",
                payload={"anchor": f"notes {key}", "duration_sec": 5}, ts_wall=at(0))))
            self.assertFalse(bus.emit(make_event(
                FILE_CHANGE, kind="fs", adapter="fs_git", ts_wall=at(0),
                payload={"path": "C:/Users/dev/private/x.txt", "action": "modified"})))
            status = Supervisor(bus, []).status()
        text = self.file.read_text("utf-8")
        self.assertIn("notes", text)
        self.assertNotIn(key, text)
        self.assertNotIn("private", text)
        self.assertGreater(status["stats"]["database"]["waiting"], 0)
        self.assertIn("Database problem: ", tray.problem_line(status))
        self.assertIn("Database problem: ",
                      server.render_page("Home", "", projects=[], status=status))
        self.assertIn(self.file.name, self.log[0])

    def test_a_database_that_works_again_is_no_problem(self) -> None:
        self.path.write_bytes(BAD)
        with EventBus(self.events, Allowlist([REPO]), store=self.db(**self.opts)) as bus:
            bus.emit(store_event(1))
            self.path.unlink()
            bus.emit(store_event(2))
            self.assertEqual(tray.problem_line(Supervisor(bus, []).status()), "")


if __name__ == "__main__":
    unittest.main()
