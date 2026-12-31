"""The database: what is kept, what a crash can cost, and what is refused."""

from __future__ import annotations

import ast
import json
import os
import random
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from throughlog import ownerfile, server, store, tray  # noqa: E402
from throughlog.bus import EventBus  # noqa: E402
from throughlog.capture import Supervisor  # noqa: E402
from throughlog.privacy.allowlist import Allowlist  # noqa: E402
from throughlog.schema import (  # noqa: E402
    FILE_CHANGE, FOCUS_SESSION, SHELL_COMMAND, make_event, now_iso)

REPO = "C:/Users/dev/Desktop/projects/throughlog"
T0 = datetime(2026, 6, 24, 10, 0, tzinfo=timezone(timedelta(hours=3)))
DAY = "20260624"


def at(seconds: float) -> str:
    return (T0 + timedelta(seconds=seconds)).isoformat()


def focus(n: int, seconds: float = 0, **kw) -> dict:
    ev = make_event(FOCUS_SESSION, kind="os", adapter="os_focus",
                    payload={"anchor": f"window {n}", "duration_sec": 5},
                    ts_wall=at(seconds)).to_dict()
    return {**ev, "event_id": f"focus-{n}", **kw}


def save(n: int, seconds: float = 0, path: str = f"{REPO}/app.py",
         action: str = "modified", **payload) -> dict:
    ev = make_event(FILE_CHANGE, kind="fs", adapter="fs_git",
                    payload={"path": path, "action": action, "actor": "human", **payload},
                    ts_wall=at(seconds)).to_dict()
    return {**ev, "event_id": f"save-{n}"}


class Case(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.path = self.dir / store.DB_NAME
        self.log: list[str] = []

    def db(self, **kw) -> store.Database:
        db = store.Database(self.path, log=self.log.append, **kw)
        self.addCleanup(db.close)
        return db

    def reader(self) -> store.Database:
        db = store.open_reader(self.path)
        self.addCleanup(db.close)
        return db


class Events(Case):
    def test_an_event_is_on_disk_when_add_returns(self) -> None:
        self.db().add_event(focus(1))
        self.assertEqual([e["event_id"] for e in self.reader().events(DAY)], ["focus-1"])

    def test_an_event_comes_back_exactly_as_it_went_in(self) -> None:
        ev = focus(1)
        ev["payload"]["anchor"] = "caf\u00e9 \u05e9\u05dc\u05d5\u05dd\u2028next"
        self.db().add_event(ev)
        self.assertEqual(list(self.reader().events()), [ev])

    def test_text_that_is_not_valid_unicode_is_still_stored(self) -> None:
        ev = focus(1)
        ev["payload"]["anchor"] = "broken \ud800 name"
        db = self.db()
        db.write_events([ev, save(1, path=f"{REPO}/bad\ud800.txt")])
        self.assertEqual(db.day_counts(), {DAY: {FOCUS_SESSION: 1, FILE_CHANGE: 1}})

    def test_the_day_is_the_one_the_day_files_use(self) -> None:
        db = self.db()
        late = {**focus(1), "ts_wall": "2026-06-24T00:30:00+03:00"}    # 23 June in UTC
        db.write_events([late, {**save(1), "ts_wall": "2026-06-24T00:30:00+03:00"}])
        self.assertEqual(db.days(), ["20260624"])

    def test_the_same_event_twice_is_one_row(self) -> None:
        db = self.db()
        db.add_event(focus(1))
        db.add_event(focus(1))
        self.assertEqual(db.day_counts(), {DAY: {FOCUS_SESSION: 1}})

    def test_the_more_trusted_copy_wins_in_either_order(self) -> None:
        good, weak = focus(1, trust="validated"), focus(1, trust="low_trust")
        for i, order in enumerate(([good, weak], [weak, good])):
            db = store.Database(self.dir / f"{i}.db")
            self.addCleanup(db.close)
            for ev in order:
                db.add_event(ev)
            self.assertEqual([e["trust"] for e in db.events()], ["validated"])

    def test_a_command_saved_while_running_keeps_its_longest_copy(self) -> None:
        def command(sec: float) -> dict:
            ev = make_event(SHELL_COMMAND, kind="os", adapter="shell",
                            payload={"command": "make", "duration_sec": sec},
                            ts_wall=at(0)).to_dict()
            return {**ev, "event_id": "cmd-1"}
        db = self.db()
        db.write_events([command(60), command(500), command(120)])
        self.assertEqual([e["payload"]["duration_sec"] for e in db.events()], [500])

    def test_events_without_an_id_do_not_replace_each_other(self) -> None:
        db = self.db()
        db.write_events([focus(1, event_id=""), focus(2, event_id="")])
        self.assertEqual(db.day_counts(), {DAY: {FOCUS_SESSION: 2}})


class FileSaves(Case):
    def test_one_row_per_file_per_day_with_count_and_spans(self) -> None:
        db = self.db()
        db.write_events([save(1, 0, action="created"), save(2, 60), save(3, 960),
                         save(4, 1861), save(5, 0, path=f"{REPO}/part.dwg")])
        rows = {r["path"]: r for r in db.file_days(DAY)}
        self.assertEqual(len(rows), 2)
        row = rows[f"{REPO}/app.py"]
        self.assertEqual(row["saves"], 4)
        # 900 quiet seconds is still the same span; 901 is not (blocks.GAP_SEC).
        self.assertEqual(row["spans"], [
            {"start": at(0), "end": at(960), "actions": {"created": 1, "modified": 2}},
            {"start": at(1861), "end": at(1861), "actions": {"modified": 1}}])
        self.assertEqual(list(db.events()), [])

    def test_the_quiet_time_is_the_timelines(self) -> None:
        from throughlog import blocks
        self.assertEqual(store.SPAN_GAP_SEC, blocks.GAP_SEC)

    def test_arrival_order_and_batching_do_not_change_the_result(self) -> None:
        saves = [save(n, n * 400 % 7000) for n in range(40)]
        want = None
        for seed in range(4):
            order = saves[:]
            random.Random(seed).shuffle(order)
            db = store.Database(self.dir / f"{seed}.db")
            self.addCleanup(db.close)
            for i in range(0, 40, 7 + seed):
                db.write_events(order[i:i + 7 + seed])
            got = db.file_days(DAY)
            want = want or got
            self.assertEqual(got, want)

    def test_a_save_delivered_twice_is_counted_once(self) -> None:
        db = self.db()
        db.write_events([save(1), save(2, 5), save(1)])
        db.write_events([save(2, 5)])
        db.write_events([save(9, generated=True), save(9, generated=True)])
        self.assertEqual(db.day_counts(), {DAY: {FILE_CHANGE: 3}})

    def test_build_output_is_a_count_per_folder(self) -> None:
        db = self.db()
        db.write_events([save(n, n, path=f"{REPO}/out/x{n}.o", generated=True)
                         for n in range(5)]
                        + [save(9, path=f"{REPO}/node_modules/a/i.js")])
        self.assertEqual(db.file_days(DAY), [])
        rows = {r["folder"]: (r["saves"], r["first"], r["last"])
                for r in db.folder_counts(DAY)}
        self.assertEqual(rows, {f"{REPO}/out": (5, at(0), at(4)),
                                f"{REPO}/node_modules/a": (1, at(0), at(0))})

    def test_the_latest_save_is_kept_whole(self) -> None:
        db = self.db()
        newest = save(2, 50, diff_digest={"adds": 3})
        db.write_events([newest, save(1, 0)])
        self.assertEqual(db.file_days(DAY)[0]["last_event"], newest)

    def test_a_save_that_cannot_be_placed_is_kept_as_an_event(self) -> None:
        odd = [{**save(1), "ts_wall": "not a time"}, {**save(2), "trust": "rejected"},
               save(3, path="")]
        db = self.db()
        db.write_events(odd)
        self.assertCountEqual(list(db.events()), odd)
        self.assertEqual(sum(d.get(FILE_CHANGE, 0) for d in db.day_counts().values()), 3)

    def test_saves_reach_disk_on_their_own_after_a_short_wait(self) -> None:
        db = self.db(group_sec=0.05)
        db.add_event(save(1))
        reader = None
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if self.path.exists():
                try:
                    reader = reader or self.reader()
                    if reader.file_days(DAY):
                        return
                except store.StoreError:
                    pass
            time.sleep(0.01)
        self.fail("a grouped save was never written")

    def test_saves_are_grouped_and_closing_writes_them(self) -> None:
        self.assertEqual(store.GROUP_SEC, 2.0)
        db = self.db(group_sec=60)
        for n in range(3):
            db.add_event(save(n, n))
        self.assertEqual(db.health()["pending"], 3)
        db.close()
        self.assertEqual(self.reader().file_days(DAY)[0]["saves"], 3)


    def test_a_burst_larger_than_the_waiting_room_loses_nothing(self) -> None:
        db = self.db(group_sec=60)              # the timer never gets a turn
        with mock.patch.object(store, "MAX_PENDING", 50), \
                mock.patch.object(store, "GROUP_MAX", 20, create=True):
            for n in range(500):
                db.add_event(save(n, n / 100))
        db.close()
        self.assertEqual(db.health()["lost"], 0)
        self.assertEqual(sum(f["saves"] for d in db.days() for f in db.file_days(d)), 500)


class BadEvent(Case):
    def test_one_event_that_cannot_be_written_does_not_hold_up_the_rest(self) -> None:
        db = self.db()
        real = store.Database._put_event

        def put(conn, ev, day, at):
            if ev["event_id"] == "focus-2":
                raise RuntimeError("nobody foresaw this")
            real(conn, ev, day, at)

        with mock.patch.object(store.Database, "_put_event", staticmethod(put)):
            for n in (1, 2, 3):
                db.add_event(focus(n))
        self.assertEqual([e["event_id"] for e in db.events()], ["focus-1", "focus-3"])
        health = db.health()
        self.assertEqual((health["pending"], health["lost"]), (0, 0))
        self.assertGreater(health["waiting"], 0)


class OtherRecords(Case):
    def test_day_results_round_trip(self) -> None:
        rec = {"status": "written", "reason": "", "attempts": 1,
               "projects": {"shop": {"status": "written", "reason": ""}}, "size": 12}
        db = self.db()
        db.save_day_results({DAY: {**rec, "status": "failed"}})
        db.save_day_results({DAY: rec})
        self.assertEqual(db.day_results(), {DAY: rec})

    def test_source_health_says_since_when(self) -> None:
        db = self.db()
        db.save_source_health({"fs_git": ("ok", "")}, now=at(0))
        db.flush()
        db.save_source_health({"fs_git": ("ok", "")}, now=at(30))
        db.flush()
        row = db.source_health()["fs_git"]
        self.assertEqual((row["since"], row["updated"]), (at(0), at(30)))
        db.save_source_health({"fs_git": ("failed", "OSError")}, now=at(60))
        db.flush()
        row = db.source_health()["fs_git"]
        self.assertEqual((row["status"], row["detail"], row["since"]),
                         ("failed", "OSError", at(60)))

    def test_a_send_is_on_record_before_the_reply(self) -> None:
        log = store.SendLog(self.path)
        send = {"label": "entry", "model": "m", "host": "example.com", "bytes": 10}
        rid = log.record_send(send)
        self.assertEqual(self.reader().model_sends()[0]["result"], store.NO_REPLY)
        log.record_send({**send, "result": "ok", "attempts": 2, "prompt_tokens": 7,
                         "completion_tokens": 3}, rid)
        rows = self.reader().model_sends()
        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0].pop("time"))
        self.assertEqual(rows[0], {**send, "result": "ok", "attempts": 2,
                                   "prompt_tokens": 7, "completion_tokens": 3})

    def test_a_send_that_cannot_be_recorded_does_not_raise(self) -> None:
        self.path.write_bytes(b"not a database" * 100)
        lines: list[str] = []
        self.assertIsNone(store.SendLog(self.path, log=lines.append).record_send(
            {"label": "x", "model": "m", "host": "h", "bytes": 1}))
        self.assertEqual(len(lines), 1)


class Refusals(Case):
    def refused(self, kind: type[store.StoreError]) -> None:
        """Writing and reading are refused and not one byte of the file changes."""
        before = self.path.read_bytes()
        db = self.db()
        db.add_event(focus(1))
        self.assertFalse(db.health()["ok"])
        self.assertEqual(len(self.log), 1, self.log)
        with self.assertRaises(kind):
            db.write_events([focus(2)])
        with self.assertRaises(kind):
            list(self.reader().events())
        db.close()
        self.assertEqual(self.path.read_bytes(), before)

    def test_a_newer_format_is_refused(self) -> None:
        with store.Database(self.path) as db:
            db.write_events([focus(1)])
        raw = sqlite3.connect(self.path)
        raw.execute(f"PRAGMA user_version = {store.FORMAT_VERSION + 1}")
        raw.close()
        self.refused(store.NewerFormat)

    def test_a_file_that_is_not_a_database_is_refused(self) -> None:
        self.path.write_bytes(b"something else entirely\n" * 400)
        self.refused(store.DamagedStore)

    def test_another_programs_database_is_refused(self) -> None:
        raw = sqlite3.connect(self.path)
        raw.execute("CREATE TABLE theirs (a)")
        raw.commit()
        raw.close()
        self.refused(store.StoreError)

    def test_an_emptied_file_with_writes_still_waiting_is_refused(self) -> None:
        """SQLite would delete the side file, and the events in it, without a word."""
        self.path.write_bytes(b"")
        wal = Path(f"{self.path}-wal")
        wal.write_bytes(b"x" * 5000)
        with self.assertRaises(store.DamagedStore):
            self.db().write_events([focus(1)])
        self.assertEqual(wal.stat().st_size, 5000)

    def test_damage_inside_the_file_is_reported_not_replaced(self) -> None:
        with store.Database(self.path) as db:
            db.write_events([focus(n) for n in range(2000)])
        raw = bytearray(self.path.read_bytes())
        raw[8192:-4096] = b"\xff" * (len(raw) - 12288)
        self.path.write_bytes(raw)
        with self.assertRaises(store.DamagedStore):
            list(self.reader().events())
        db = self.db()
        with self.assertRaises(store.DamagedStore):
            db.write_events([focus(n) for n in range(3000, 5000)])
        db.close()
        self.assertGreaterEqual(self.path.stat().st_size, len(raw))

    def test_reading_never_creates_a_database(self) -> None:
        with self.assertRaises(store.StoreError):
            list(self.reader().events())
        self.assertEqual(list(self.dir.iterdir()), [])

    def test_a_reader_cannot_write(self) -> None:
        self.db().write_events([focus(1)])
        with self.assertRaises(store.StoreError):
            self.reader().write_events([focus(2)])


class Access(Case):
    def test_the_file_and_its_side_files_are_the_owners_alone(self) -> None:
        db = self.db()
        db.add_event(focus(1))
        files = sorted(self.dir.iterdir())
        self.assertEqual([f.name for f in files],
                         [store.DB_NAME, f"{store.DB_NAME}-shm", f"{store.DB_NAME}-wal"])
        for f in files:
            self.assertTrue(ownerfile.is_restricted(f), f.name)

    def test_side_files_made_again_by_a_reader_are_restricted_too(self) -> None:
        with store.Database(self.path) as db:
            db.add_event(focus(1))
        self.assertEqual(len(list(self.dir.iterdir())), 1)
        reader = self.reader()
        list(reader.events())
        for f in self.dir.iterdir():
            self.assertTrue(ownerfile.is_restricted(f), f.name)

    def test_a_file_that_was_open_to_others_is_closed_to_them(self) -> None:
        f = self.dir / "loose.txt"
        f.write_text("x")
        if sys.platform != "win32":
            os.chmod(f, 0o644)
        self.assertFalse(ownerfile.is_restricted(f))
        self.assertEqual(ownerfile.restrict(f), "")
        self.assertTrue(ownerfile.is_restricted(f))
        self.assertEqual(f.read_text(), "x")

    def test_failing_to_restrict_warns_once_and_records_anyway(self) -> None:
        with mock.patch.object(ownerfile, "restrict", return_value="no permissions here"):
            db = self.db()
            db.add_event(focus(1))
            db.add_event(focus(2))
            self.assertEqual(db.day_counts(), {DAY: {FOCUS_SESSION: 2}})
        self.assertEqual(len(self.log), 1)
        self.assertIn("no permissions here", self.log[0])
        self.assertTrue(db.health()["ok"])
        self.assertIn("no permissions here", db.health()["warning"])


class FullDisk(Case):
    def test_nothing_waiting_is_lost_when_the_disk_fills_and_is_freed(self) -> None:
        db = self.db(retry_sec=3600)
        db.add_event(focus(0))
        pages = db._conn.execute("PRAGMA page_count").fetchone()[0]
        db._conn.execute(f"PRAGMA max_page_count = {pages + 3}")
        for n in range(1, 400):
            db.add_event(focus(n, n))
            db.add_event(save(n, n, path=f"{REPO}/f{n % 50}.py"))
        db.flush()
        health = db.health()
        self.assertFalse(health["ok"])
        self.assertIn("full", health["error"])
        self.assertGreater(health["waiting"], 0)
        self.assertEqual(len(self.log), 1, self.log)
        kept = sum(1 for _ in self.reader().events())     # still readable meanwhile
        self.assertGreater(kept, 0)

        db._conn.execute("PRAGMA max_page_count = 1000000")
        self.assertTrue(db.flush())
        self.assertEqual(db.day_counts(), {DAY: {FOCUS_SESSION: 400, FILE_CHANGE: 399}})
        self.assertEqual((db.health()["ok"], db.health()["pending"]), (True, 0))

    def test_waiting_events_are_bounded_and_the_loss_is_counted(self) -> None:
        self.path.write_bytes(b"not a database" * 100)
        Path(f"{self.path}.waiting").mkdir()        # nor can they be set aside
        db = self.db()
        with mock.patch.object(store, "MAX_PENDING", 10):
            for n in range(25):
                db.add_event(focus(n))
        self.assertEqual((db.health()["pending"], db.health()["lost"]), (10, 15))


_WRITER = """
import sys
sys.path.insert(0, sys.argv[1])
from tests.test_database import focus, save
from throughlog import store
db = store.Database(sys.argv[2])
n = 0
while True:
    db.add_event(save(n, n / 100))
    db.add_event(focus(n, n / 100))
    print(n, flush=True)
    n += 1
"""


class Processes(Case):
    def spawn(self, script: str, *args: str) -> subprocess.Popen:
        p = subprocess.Popen([sys.executable, "-c", script, str(ROOT), str(self.path), *args],
                             stdout=subprocess.PIPE, text=True)
        self.addCleanup(p.stdout.close)
        self.addCleanup(p.wait)
        self.addCleanup(p.kill)
        return p

    def test_a_killed_writer_loses_nothing_it_confirmed(self) -> None:
        p = self.spawn(_WRITER)
        for line in p.stdout:
            if int(line) >= 1500:
                break
        p.kill()
        confirmed = max([1500, *(int(x) for x in p.stdout.read().split("\n")[:-1])])
        p.wait()
        with store.Database(self.path) as db:
            self.assertEqual(
                db._conn_for_read().execute("PRAGMA integrity_check").fetchone()[0], "ok")
            ids = {e["event_id"] for e in db.events()}
            self.assertLessEqual({f"focus-{n}" for n in range(confirmed + 1)}, ids)
            # A save shares the transaction of the event after it, so here none is lost.
            self.assertGreaterEqual(db.file_days(DAY)[0]["saves"], confirmed + 1)
            db.add_event(focus(10 ** 6))            # and it can be written again

    def test_several_programs_write_and_one_reads(self) -> None:
        """No writer fails, nothing is counted twice, no reader sees half a batch."""
        script = """
import sys
sys.path.insert(0, sys.argv[1])
from tests.test_database import focus, save
from throughlog import store
with store.Database(sys.argv[2], busy_sec=60) as db:
    for b in range(40):
        db.write_events([focus(b * 10 + i, b) for i in range(10)]
                        + [save(b * 10 + i, b) for i in range(10)])
"""
        writers = [self.spawn(script) for _ in range(3)]
        reads = 0
        while any(w.poll() is None for w in writers):
            if not self.path.exists():
                continue
            try:
                with store.open_reader(self.path) as db:
                    seen = sum(1 for _ in db.events())
                    self.assertEqual(seen % 10, 0)
                    reads += 1
            except store.StoreError as exc:
                self.assertIsInstance(exc, store.NotReady)
        self.assertEqual([w.wait() for w in writers], [0, 0, 0])
        self.assertGreater(reads, 0)
        self.assertEqual(self.reader().day_counts(),
                         {DAY: {FOCUS_SESSION: 400, FILE_CHANGE: 400}})

    def test_a_side_file_may_go_while_the_database_is_being_opened(self) -> None:
        """The last program to close removes it, between two looks of the next."""
        with self.db() as db:
            db.add_event(focus(1))
        there = Path.exists
        with mock.patch.object(Path, "exists", lambda p: p.name.endswith("-wal") or there(p)):
            self.assertEqual(len(list(self.reader().events())), 1)

    def test_waiting_for_another_writer_is_bounded_and_nothing_is_lost(self) -> None:
        db = self.db(busy_sec=0.05, retry_sec=3600)
        db.add_event(focus(1))
        other = sqlite3.connect(self.path, isolation_level=None)
        self.addCleanup(other.close)
        other.execute("BEGIN IMMEDIATE")
        t0 = time.monotonic()
        db.add_event(focus(2))
        self.assertLess(time.monotonic() - t0, 5)
        self.assertGreater(db.health()["waiting"], 0)
        other.execute("ROLLBACK")
        self.assertTrue(db.flush())
        self.assertEqual(db.day_counts(), {DAY: {FOCUS_SESSION: 2}})


class Bus(Case):
    def bus(self, db: store.Database) -> EventBus:
        bus = EventBus(Allowlist([REPO]), store=db)
        self.addCleanup(bus.close)
        return bus

    def aside(self) -> list[dict]:
        """What waits in the overflow file."""
        return [json.loads(line) for line in store.waiting_beside(self.path).lines()]

    def test_an_event_goes_through_the_gate_to_the_database_only(self) -> None:
        bus = self.bus(self.db())
        key = "sk-or-v1-" + "abcdefgh1234567890" * 3
        self.assertTrue(bus.emit(make_event(
            FOCUS_SESSION, kind="os", adapter="os_focus",
            payload={"anchor": f"notes {key}", "duration_sec": 5}, ts_wall=at(0))))
        outside = make_event(FILE_CHANGE, kind="fs", adapter="fs_git",
                             payload={"path": "C:/Users/dev/private/x.txt",
                                      "action": "modified"}, ts_wall=at(0))
        self.assertFalse(bus.emit(outside))
        got = list(self.reader().events())
        self.assertEqual(len(got), 1)
        self.assertEqual({p.name.split("-")[0] for p in self.dir.iterdir()}, {store.DB_NAME})
        self.assertNotIn(key, json.dumps(got))
        self.assertEqual(self.reader().file_days(DAY), [])

    def test_a_broken_database_costs_no_event_and_is_visible(self) -> None:
        self.path.write_bytes(b"not a database" * 100)
        bus = self.bus(self.db())
        for n in range(5):
            self.assertTrue(bus.emit(store_event(n)))
        self.assertEqual(len(self.aside()), 5)
        self.assertEqual(len(self.log), 1)
        sup = Supervisor(bus, [], status_path=self.dir / "daemon_status.json")
        sup.write_status()
        status = json.loads((self.dir / "daemon_status.json").read_text("utf-8"))
        self.assertIn("database", status["errors"])
        self.assertEqual(status["stats"]["database"]["pending"], 0)
        self.assertGreater(status["stats"]["database"]["waiting"], 0)
        page = server.render_page("Home", "<p>body</p>", projects=[], status=status)
        self.assertIn("Database problem: ", page)
        self.assertIn("Database problem: ", tray.problem_line(status))

    def test_a_database_warning_is_shown_and_escaped(self) -> None:
        status = {"alive": True, "heartbeat": now_iso(),
                  "stats": {"database": {"warning": "others can read <it>"}}}
        self.assertIn("Database warning: others can read &lt;it&gt;",
                      server.render_page("Home", "", projects=[], status=status))
        self.assertIn("others can read", tray.problem_line(status))
        self.assertEqual(tray.problem_line({"stats": {}}), "")

    def test_an_unexpected_failure_in_the_database_code_stops_nothing(self) -> None:
        db = self.db()
        bus = self.bus(db)
        with mock.patch.object(db, "add_event", side_effect=RuntimeError("boom")):
            self.assertTrue(bus.emit(store_event(1)))
        self.assertEqual(len(self.aside()), 1)
        self.assertIn("RuntimeError", Supervisor(bus, []).status()["errors"]["database"])
        self.assertEqual(db.health()["lost"], 0)
        bus.emit(store_event(2))
        self.assertEqual((len(list(self.reader().events())), self.aside()), (2, []))

    def test_a_failure_after_the_event_was_queued_does_not_double_it(self) -> None:
        db = self.db()
        bus = self.bus(db)
        saved = make_event(FILE_CHANGE, kind="fs", adapter="fs_git", ts_wall=at(0),
                           payload={"path": f"{REPO}/app.py", "action": "modified"})
        with mock.patch.object(db, "_start_timer", side_effect=RuntimeError("no thread")):
            self.assertTrue(bus.emit(store_event(1)))
            self.assertTrue(bus.emit(saved))
        self.assertTrue(db.flush())
        self.assertEqual(db.day_counts(), {DAY: {FOCUS_SESSION: 1, FILE_CHANGE: 1}})

    def test_an_event_that_can_be_kept_nowhere_is_counted_and_stops_nothing(self) -> None:
        db = self.db()
        bus = self.bus(db)
        odd = store_event(1)
        odd.payload["odd"] = object()
        self.assertTrue(bus.emit(odd))
        self.assertEqual(db.health()["lost"], 1)
        self.assertIn("database", Supervisor(bus, []).status()["errors"])
        self.assertTrue(bus.emit(store_event(2)))
        self.assertEqual(len(list(self.reader().events())), 1)

    def test_a_bus_needs_a_database(self) -> None:
        with self.assertRaises(TypeError):
            EventBus(Allowlist([REPO]))

    def test_the_supervisor_records_source_health(self) -> None:
        db = self.db()
        sup = Supervisor(self.bus(db), [], status_path=self.dir / "daemon_status.json")
        sup.errors["shell"] = "OSError: C:/Users/dev/private is gone"
        sup.write_status()
        db.flush()
        row = db.source_health()["shell"]
        # The kind of failure only: the message can hold a path the gate never saw.
        self.assertEqual((row["status"], row["detail"]), ("failed", "OSError"))

    def test_capture_uses_the_database_in_the_data_folder(self) -> None:
        from throughlog import capture
        rt = capture.build_runtime(cfg={"paths": {"data_dir": str(self.dir)}}, projects=[])
        self.addCleanup(rt.bus.close)
        rt.bus.emit(store_event(1))
        rt.sup.beat()
        self.assertEqual(len(list(self.reader().events())), 1)
        self.assertFalse((self.dir / "events").exists())


def store_event(n: int):
    return make_event(FOCUS_SESSION, kind="os", adapter="os_focus",
                      payload={"anchor": f"window {n}", "duration_sec": 5}, ts_wall=at(n))


class OneWayIn(unittest.TestCase):
    """The checkpoint is only a guarantee while nothing can go around it."""

    WRITE_CALLS = {"add_event", "write_events"}

    def trees(self):
        for folder in ("throughlog", "integrations", "sim", "scripts"):
            for p in sorted((ROOT / folder).rglob("*.py")):
                yield p.relative_to(ROOT).as_posix(), ast.parse(p.read_text("utf-8"))

    def test_only_the_store_can_open_the_database(self) -> None:
        users = set()
        for name, tree in self.trees():
            for node in ast.walk(tree):
                names = ([a.name for a in node.names] if isinstance(node, ast.Import)
                         else [node.module or ""] if isinstance(node, ast.ImportFrom)
                         else [node.value] if isinstance(node, ast.Constant)
                         and node.value in ("sqlite3", "_sqlite3") else [])
                if any(n.split(".")[0] in ("sqlite3", "_sqlite3") for n in names):
                    users.add(name)
        self.assertEqual(users, {"throughlog/store.py"})

    def test_only_the_bus_hands_captured_events_to_it(self) -> None:
        users = {name for name, tree in self.trees() for node in ast.walk(tree)
                 if isinstance(node, ast.Attribute) and node.attr in self.WRITE_CALLS}
        self.assertEqual(users - {"throughlog/store.py"}, {"throughlog/bus.py"})

    def test_only_the_importer_hands_old_days_to_it(self) -> None:
        users = {name for name, tree in self.trees() for node in ast.walk(tree)
                 if isinstance(node, ast.Attribute) and node.attr == "import_day"}
        self.assertEqual(users, {"throughlog/importer.py"})


if __name__ == "__main__":
    unittest.main()
