"""One damaged line must cost only itself, in every reader of the thin log."""

from __future__ import annotations

import contextlib
import io
import sys
import tempfile
import threading
import unittest
import urllib.request
from datetime import date
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from throughlog import cli, forget, retention, server, store, timeline  # noqa: E402
from throughlog.privacy import gate, inventory  # noqa: E402
from throughlog.schema import FOCUS_SESSION, make_event  # noqa: E402

CUT_OFF = b'{"event_id": "cut", "payload": {"anchor": "unfini'
BAD_BYTES = b'{"event_id": "bytes", "payload": {"anchor": "\xff\xfe"}}'
NOT_AN_OBJECT = b'42'
BAD_SHAPE = b'{"event_id": "shape", "payload": "text"}'
DAMAGED = [CUT_OFF, BAD_BYTES, NOT_AN_OBJECT, BAD_SHAPE]


def _event(anchor: str, hour: int):
    return make_event(FOCUS_SESSION, kind="os", adapter="os_focus",
                      payload={"anchor": anchor, "duration_sec": 600},
                      ts_wall=f"2026-06-24T{hour:02d}:00:00+00:00")


def _day_bytes() -> bytes:
    """Two good events, the first holding a separator str.splitlines would cut on."""
    good = [_event("alpha\u2028one", 10), _event("beta", 11)]
    lines = [good[0].to_json().encode("utf-8"), *DAMAGED,
             good[1].to_json().encode("utf-8")]
    return b"\n".join(lines) + b"\n\x00\x00\x00"


class Lines(unittest.TestCase):
    def test_each_kind_of_damage_is_recognised(self):
        for raw in DAMAGED:
            self.assertIsNone(store.parse_line(raw), raw)

    def test_a_missing_privacy_stamp_is_not_damage(self):
        self.assertEqual(store.parse_line(b'{"privacy": null}'), {"privacy": None})

    def test_blank_and_nul_lines_are_neither_events_nor_damage(self):
        self.assertEqual(list(store.iter_lines(b"\n  \r\n\x00\x00\n")), [])


class _DamagedDay(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.events = self.root / "data" / "events"
        self.events.mkdir(parents=True)
        self.day = self.events / "20260624.jsonl"
        self.day.write_bytes(_day_bytes())

    def _quiet(self, fn, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            result = fn(*args)
        return result, out.getvalue()


class Readers(_DamagedDay):
    def test_read_day_keeps_the_good_and_counts_the_rest(self):
        events, damaged = store.read_day(self.day)
        self.assertEqual([e["payload"]["anchor"] for e in events],
                         ["alpha\u2028one", "beta"])
        self.assertEqual(damaged, 4)
        self.assertEqual(len(timeline.load_jsonl(self.day)), 2)

    def test_a_file_that_cannot_be_opened_still_raises(self):
        with self.assertRaises(OSError):
            store.read_day(self.events / "nope.jsonl")

    def test_gather_says_how_many_it_skipped(self):
        events, said = self._quiet(cli.gather_events, [self.day])
        self.assertEqual(len(events), 2)
        self.assertIn("20260624.jsonl: skipped 4 damaged line(s)", said)

    def test_a_whole_run_completes_without_the_damaged_records(self):
        journal = self.root / "journal"
        projects = [{"id": "demo", "name": "Demo",
                     "signals": {"keywords": ["alpha", "beta"]}}]
        events, _ = self._quiet(cli.gather_events, [self.day])
        res = cli.run_pipeline(events, projects, journal_dir=journal,
                               client=None, today="2026-06-24")
        self.assertEqual(sum(p.event_count for p in res.projects), 2)

    def test_inventory_reads_past_it(self):
        inv = inventory.Inventory()
        inventory.scan_events([self.day], inv)
        self.assertEqual(inv.events, 2)

    def test_retention_keeps_a_day_with_damaged_lines(self):
        plan = retention.plan_retention(
            self.day.parent.parent, self.day.parent, retention.RetentionPolicy(),
            today=date(2099, 1, 1), projects=[])
        self.assertEqual(plan.days, [])
        self.assertIn("damaged", plan.held[0].reason)

    def test_the_audit_scans_damaged_lines_for_secrets(self):
        secret = b'{"payload": {"anchor": "ghp_' + b"a1B2" * 9
        self.day.write_bytes(_day_bytes() + b"\n" + secret + b"\n")
        code, said = self._quiet(gate._audit_main,
                                 ["--audit", str(self.day), "--no-inventory"])
        self.assertNotEqual(code, 0)
        self.assertIn("damaged lines      : 5", said)
        self.assertIn("LEAK damaged line", said)

    def test_dashboard_pages_load(self):
        journal = self.root / "journal"
        journal.mkdir()
        httpd = server.make_server("127.0.0.1", 0, journal_dir=journal,
                                   data_dir_path=self.root / "data",
                                   registry={"demo": "Demo"})
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        base = f"http://127.0.0.1:{httpd.server_address[1]}"
        for page in ("/", "/timeline", "/timeline?date=20260624",
                     "/timeline?date=20260624&raw=1", "/settings"):
            with mock.patch("throughlog.diskcrypt._shell_property", return_value=1), \
                    urllib.request.urlopen(base + page, timeout=20) as resp:
                self.assertEqual(resp.status, 200, page)
        with urllib.request.urlopen(base + "/timeline?date=20260624&raw=1",
                                    timeout=20) as resp:
            self.assertIn("· 2 events", resp.read().decode("utf-8"))


class Forgetting(_DamagedDay):
    def test_damaged_lines_survive_byte_for_byte_and_are_reported(self):
        criteria = forget.Criteria(texts=("beta",))
        plan = forget.plan_forget(self.events, criteria)
        self.assertEqual(plan.damaged, {"20260624": 4})
        self.assertIn("4 damaged record(s)", forget.format_plan(plan, criteria))
        out = forget.apply_forget(self.events, criteria)
        self.assertEqual((out.removed, out.damaged_kept), (1, 4))
        left = self.day.read_bytes()
        for raw in DAMAGED:
            self.assertIn(raw, left)
        self.assertNotIn(b"beta", left)

    def test_no_match_still_says_what_was_not_checked(self):
        criteria = forget.Criteria(texts=("absent",))
        plan = forget.plan_forget(self.events, criteria)
        self.assertIn("could not be checked", forget.format_plan(plan, criteria))


class DiffReferences(unittest.TestCase):
    def test_a_hash_on_a_damaged_line_still_protects_its_sidecar(self):
        sha = "ab" * 32
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "20260624.jsonl").write_bytes(
                b'{"payload": {"diff_ref": "' + sha.encode() + b'", "x')
            self.assertEqual(store.referenced_diffs(tmp), {sha})
            self.assertEqual(forget._referenced_diffs(Path(tmp)), {sha})
            self.assertEqual(retention._referenced_diffs(Path(tmp)), {sha})

    def test_an_unreadable_day_means_unknown(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "20260624.jsonl").mkdir()     # opening a folder raises OSError
            self.assertIsNone(store.referenced_diffs(tmp))


if __name__ == "__main__":
    unittest.main()
