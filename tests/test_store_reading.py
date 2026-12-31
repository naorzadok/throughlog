"""Reading a day from the day files and the database together, and removing from it."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
import unittest
from unittest import mock

from tests.test_database import DAY, REPO, Case, at, focus, save

from throughlog import store
from throughlog.bus import EventBus
from throughlog.privacy.allowlist import Allowlist
from throughlog.schema import NormalizedEvent


def plain(events: list[dict]) -> list[str]:
    return sorted(json.dumps(e, sort_keys=True) for e in events)


class Reading(Case):
    def setUp(self) -> None:
        super().setUp()
        self.events_dir = self.dir / "events"
        self.events_dir.mkdir()
        self.file = self.events_dir / f"{DAY}.jsonl"

    def day_file(self, events: list[dict], extra: str = "") -> None:
        self.file.write_text("".join(json.dumps(e) + "\n" for e in events) + extra, "utf-8")

    def stored(self, events: list[dict]) -> None:
        with self.db() as db:
            db.write_events(events)

    def read(self) -> tuple[list[dict], int]:
        return store.read_captured(self.file)

    def sample(self) -> list[dict]:
        return [focus(1, 0), save(1, 10), save(2, 60), focus(2, 90),
                save(3, 5000, action="deleted"), save(4, 20, f"{REPO}/part.sldprt"),
                save(5, 30, f"{REPO}/build/a.o", generated=True),
                save(6, 40, f"{REPO}/build/b.o", generated=True)]


class OneRule(Reading):
    def test_a_day_reads_the_same_wherever_it_is_held(self) -> None:
        events = self.sample()
        self.day_file(events)
        from_files = self.read()
        self.stored(events[:5])                         # partly in the database
        self.assertEqual((plain(self.read()[0]), 0), (plain(from_files[0]), 0))
        self.stored(events)                             # in both
        self.assertEqual(plain(self.read()[0]), plain(from_files[0]))
        self.file.unlink()                              # only in the database
        self.assertEqual(plain(self.read()[0]), plain(from_files[0]))

    def test_saves_come_back_as_spans_and_counts(self) -> None:
        self.day_file(self.sample())
        spans = [(e["payload"]["path"].rsplit("/", 1)[1], e["payload"]["saves"],
                  e["payload"]["action"], e["ts_wall"], e["payload"]["until"])
                 for e in self.read()[0] if e["type"] == "FILE_CHANGE"]
        self.assertEqual(sorted(spans), [
            ("app.py", 1, "deleted", at(5000), at(5000)),
            ("app.py", 2, "modified", at(10), at(60)),
            ("build", 2, "modified", at(30), at(40)),
            ("part.sldprt", 1, "modified", at(20), at(20))])

    def test_what_the_database_never_got_is_read_from_the_day_file(self) -> None:
        self.stored([focus(1)])
        self.day_file([focus(1), focus(2, 5)])
        self.assertEqual([e["event_id"] for e in self.read()[0]], ["focus-1", "focus-2"])

    def test_the_better_copy_wins_across_the_two(self) -> None:
        self.stored([focus(1, trust="low_trust")])
        self.day_file([focus(1, trust="validated")])
        self.assertEqual([e["trust"] for e in self.read()[0]], ["validated"])

    def test_events_without_an_id_are_counted_as_often_as_they_happened(self) -> None:
        twin = {**focus(1), "event_id": ""}
        lone = {**save(1), "event_id": ""}
        self.stored([twin, lone])
        self.day_file([twin, twin, lone])
        self.assertEqual(sorted(e["type"] for e in self.read()[0]),
                         ["FILE_CHANGE", "FOCUS_SESSION", "FOCUS_SESSION"])

    def test_an_unusable_database_leaves_the_day_files_and_says_so(self) -> None:
        self.day_file([focus(1)])
        self.path.write_bytes(b"not a database, and longer than one header " * 40)
        with store.Captured(self.events_dir) as captured:
            self.assertEqual(captured.paths(), [self.file])
            self.assertEqual(len(captured.read(self.file)[0]), 1)
            self.assertIn("database", captured.problem)

    def test_a_day_held_nowhere_is_an_error(self) -> None:
        self.stored([focus(1)])
        with self.assertRaises(OSError):
            store.read_captured(self.events_dir / "20200101.jsonl")

    def test_days_in_either_place_are_listed(self) -> None:
        self.stored([focus(1)])
        other = self.events_dir / "20260601.jsonl"
        other.write_text("", "utf-8")
        with store.Captured(self.events_dir) as captured:
            self.assertEqual(captured.paths(), [other, self.file])
            self.assertGreater(captured.size(self.file), 0)

    def test_a_day_file_somewhere_else_is_read_as_it_is(self) -> None:
        self.stored([focus(1)])
        copy = self.dir / "copies" / f"{DAY}.jsonl"
        copy.parent.mkdir()
        copy.write_text(json.dumps(focus(2)) + "\n", "utf-8")
        self.assertEqual([e["event_id"] for e in store.read_captured(copy)[0]], ["focus-2"])

    def test_a_damaged_record_is_made_up_for_by_the_day_file_or_counted(self) -> None:
        events = [focus(1), save(1), save(2, 5)]
        self.stored(events)
        with sqlite3.connect(self.path) as raw:
            raw.execute("UPDATE events SET body = '{\"cut'")
            raw.execute("UPDATE file_days SET spans = '[['")
        raw.close()
        self.assertEqual(self.read(), ([], 2))
        self.day_file(events)
        got, damaged = self.read()
        self.assertEqual((len(got), damaged), (2, 0))
        self.assertEqual(got[1]["payload"]["saves"], 2)


class Repairs(Case):
    """Faults found in review of the database."""

    def test_a_failure_half_way_neither_repeats_an_event_nor_drops_the_state(self) -> None:
        db = self.db(group_sec=60, retry_sec=0)
        real, calls = store.Database._put_event, []

        def put(conn, ev, day, when):
            calls.append(ev["payload"]["anchor"])
            if ev["payload"]["anchor"] == "window 2":
                raise RuntimeError("surprise")
            if ev["payload"]["anchor"] == "window 3" and calls.count("window 3") == 1:
                raise sqlite3.OperationalError("disk trouble")
            return real(conn, ev, day, when)

        events = [{**focus(n, n), "event_id": ""} for n in (1, 2, 3)]
        db.save_source_health({"git": ("ok", "")})
        db._pending.extend(events)
        with mock.patch.object(store.Database, "_put_event", staticmethod(put)):
            self.assertFalse(db.flush())
            self.assertFalse(db.flush())        # one goes on waiting in the file
        self.assertEqual([e["payload"]["anchor"] for e in db.events()], ["window 1", "window 3"])
        self.assertIn("git", db.source_health())
        health = db.health()
        self.assertEqual((health["pending"], health["lost"]), (0, 0))
        self.assertGreater(health["waiting"], 0)

    def test_a_damaged_record_does_not_block_what_comes_after(self) -> None:
        with self.db() as db:
            db.write_events([focus(1), save(1)])
        with sqlite3.connect(self.path) as raw:
            raw.execute("UPDATE events SET body = '[1]'")
            raw.execute("UPDATE file_days SET spans = 'x', last_event = '{'")
        raw.close()
        db = self.db()
        for ev in (focus(1), save(2, 7), focus(2)):
            db.add_event(ev)
        self.assertTrue(db.flush())
        self.assertEqual([e["event_id"] for e in db.events()], ["focus-1", "focus-2"])
        self.assertEqual([(f["saves"], len(f["spans"])) for f in db.file_days(DAY)], [(2, 1)])
        self.assertIn("damaged record", db.health()["warning"])

    def test_threads_do_not_each_wait_out_a_long_lock(self) -> None:
        db = self.db(busy_sec=0.5, retry_sec=30, group_sec=60)
        db.write_events([focus(0)])
        other = sqlite3.connect(self.path, isolation_level=None)
        self.addCleanup(other.close)
        other.execute("BEGIN IMMEDIATE")
        threads = [threading.Thread(target=db.add_event, args=(focus(n, n),))
                   for n in range(1, 7)]
        start = time.monotonic()
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertLess(time.monotonic() - start, 1.5)
        other.execute("ROLLBACK")
        self.assertTrue(db.flush())
        self.assertEqual(len(list(db.events())), 7)

    def test_nothing_beside_a_foreign_database_is_touched(self) -> None:
        with sqlite3.connect(self.path) as raw:
            raw.execute("PRAGMA journal_mode = WAL")
            raw.execute("CREATE TABLE theirs (x)")
        self.addCleanup(raw.close)          # still in use, so its side files are there
        before = {p.name: p.read_bytes() for p in self.dir.iterdir() if "shm" not in p.name}
        self.assertEqual(len(before), 2)
        with mock.patch("throughlog.ownerfile.restrict", return_value="") as touched:
            with self.assertRaises(store.StoreError):
                self.db().write_events([focus(1)])
        self.assertEqual([c for c in touched.call_args_list
                          if not str(c.args[0]).endswith(".db")], [])
        self.assertEqual({p.name: p.read_bytes() for p in self.dir.iterdir()
                          if "shm" not in p.name}, before)

    def test_nothing_beside_a_newer_database_is_touched(self) -> None:
        with self.db() as db:
            db.write_events([focus(1)])
        with sqlite3.connect(self.path) as raw:
            raw.execute(f"PRAGMA user_version = {store.FORMAT_VERSION + 1}")
        raw.close()
        with self.assertRaises(store.NewerFormat):
            self.db().write_events([focus(2)])
        self.assertEqual([p.name for p in self.dir.iterdir()], [store.DB_NAME])


class Forgotten(Case):
    def test_a_forgotten_event_is_not_stored_again(self) -> None:
        db = self.db()
        with db.editing():
            db.remember_forgotten([store.fingerprint(focus(1)), store.fingerprint(save(1))])
        db.write_events([focus(1), save(1), focus(2)])
        self.assertEqual(db.day_counts(), {DAY: {"FOCUS_SESSION": 1}})

    def test_the_bus_does_not_write_it_to_the_day_file_again(self) -> None:
        db = self.db()
        bus = EventBus(self.dir / "events", Allowlist([REPO]), store=db)
        self.addCleanup(bus.close)
        with db.editing():
            db.remember_forgotten([store.fingerprint(focus(1))])
        self.assertFalse(bus.emit(NormalizedEvent.from_dict(focus(1))))
        self.assertTrue(bus.emit(NormalizedEvent.from_dict(focus(2))))
        self.assertEqual(bus.dropped["forgotten"], 1)

    def test_a_check_that_fails_records_the_event(self) -> None:
        db = self.db()
        bus = EventBus(self.dir / "events", Allowlist([REPO]), store=db)
        self.addCleanup(bus.close)
        self.path.write_bytes(b"garbage " * 100)
        self.assertTrue(bus.emit(NormalizedEvent.from_dict(focus(1))))
        self.assertTrue(db.health()["error"])


if __name__ == "__main__":
    unittest.main()
