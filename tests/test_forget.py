"""tl forget — selection is pure and exact; applying is atomic and bounded.

The properties under test are the safety ones: an empty selection never means "all",
an unplaceable timestamp is never matched by a time window, and a diff sidecar only
disappears once nothing references it.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from throughlog.forget import (
    Criteria, apply_forget, matches, parse_date_key, parse_duration, parse_when,
    plan_forget, select_events,
)

TZ = timezone(timedelta(hours=3))


def _ev(eid: str, ts: str, type_="FOCUS_SESSION", payload=None, project=""):
    return {"schema_version": 2, "event_id": eid, "type": type_, "ts_wall": ts,
            "payload": payload or {}, "attribution": {"project_id": project}}


class Parsing(unittest.TestCase):
    def test_durations(self):
        self.assertEqual(parse_duration("90m"), timedelta(minutes=90))
        self.assertEqual(parse_duration("2h"), timedelta(hours=2))
        self.assertEqual(parse_duration(" 3d "), timedelta(days=3))
        with self.assertRaises(ValueError):
            parse_duration("soon")

    def test_bare_time_means_today(self):
        now = datetime(2026, 8, 7, 15, 30, tzinfo=TZ)
        self.assertEqual(parse_when("14:00", now=now),
                         datetime(2026, 8, 7, 14, 0, tzinfo=TZ))

    def test_naive_iso_takes_the_local_zone(self):
        now = datetime(2026, 8, 7, 15, 30, tzinfo=TZ)
        self.assertEqual(parse_when("2026-08-06T09:00", now=now).tzinfo, TZ)

    def test_date_keys(self):
        self.assertEqual(parse_date_key("2026-08-07"), "20260807")
        self.assertEqual(parse_date_key("20260807"), "20260807")
        with self.assertRaises(ValueError):
            parse_date_key("august")


class Matching(unittest.TestCase):
    def test_empty_criteria_match_nothing(self):
        """A bare `tl forget` must never be readable as "forget everything"."""
        self.assertFalse(matches(_ev("a", "2026-08-07T10:00:00+03:00"), Criteria()))
        self.assertEqual(select_events([_ev("a", "2026-08-07T10:00:00+03:00")],
                                       Criteria()), [])

    def test_time_window_is_inclusive_at_both_ends(self):
        c = Criteria(since=datetime(2026, 8, 7, 10, 0, tzinfo=TZ),
                     until=datetime(2026, 8, 7, 11, 0, tzinfo=TZ))
        self.assertTrue(matches(_ev("a", "2026-08-07T10:00:00+03:00"), c))
        self.assertTrue(matches(_ev("b", "2026-08-07T11:00:00+03:00"), c))
        self.assertFalse(matches(_ev("c", "2026-08-07T11:00:01+03:00"), c))

    def test_unparseable_timestamp_is_never_matched_by_a_window(self):
        c = Criteria(since=datetime(2026, 1, 1, tzinfo=TZ))
        self.assertFalse(matches(_ev("a", "whenever"), c))

    def test_app_matches_a_background_satellite_too(self):
        ev = _ev("a", "2026-08-07T10:00:00+03:00", payload={
            "process": "Code.exe",
            "satellites": [{"title": "WhatsApp", "process": "WhatsApp.exe"}]})
        self.assertTrue(matches(ev, Criteria(apps=("whatsapp",))))

    def test_title_searches_every_payload_string(self):
        commit = _ev("a", "2026-08-07T10:00:00+03:00", type_="GIT_COMMIT",
                     payload={"message": "bump acmecorp client", "repo": "~/x"})
        self.assertTrue(matches(commit, Criteria(texts=("acmecorp",))))
        self.assertFalse(matches(commit, Criteria(texts=("othercorp",))))

    def test_criteria_of_different_kinds_are_anded(self):
        ev = _ev("a", "2026-08-07T10:00:00+03:00", payload={"process": "chrome.exe"})
        self.assertFalse(matches(ev, Criteria(apps=("chrome",), texts=("nope",))))
        self.assertTrue(matches(ev, Criteria(apps=("chrome",), texts=("chrome",))))

    def test_project_filter_is_exact(self):
        ev = _ev("a", "2026-08-07T10:00:00+03:00", project="checkout")
        self.assertTrue(matches(ev, Criteria(projects=("checkout",))))
        self.assertFalse(matches(ev, Criteria(projects=("check",))))


class PlanAndApply(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="tl_forget_")
        self.events = Path(self.tmp) / "events"
        self.diffs = Path(self.tmp) / "diffs"
        self.events.mkdir(parents=True)
        self.diffs.mkdir(parents=True)

    def _write(self, date: str, events: list[dict]):
        (self.events / f"{date}.jsonl").write_text(
            "\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")

    def test_plan_reads_and_does_not_write(self):
        rows = [_ev("a", "2026-08-07T10:00:00+03:00", payload={"process": "WhatsApp.exe"}),
                _ev("b", "2026-08-07T11:00:00+03:00", payload={"process": "Code.exe"})]
        self._write("20260807", rows)
        before = (self.events / "20260807.jsonl").read_text(encoding="utf-8")
        plan = plan_forget(self.events, Criteria(apps=("whatsapp",)))
        self.assertEqual(plan.matched, 1)
        self.assertEqual((self.events / "20260807.jsonl").read_text(encoding="utf-8"),
                         before)

    def test_apply_removes_only_the_matches(self):
        rows = [_ev("a", "2026-08-07T10:00:00+03:00", payload={"process": "WhatsApp.exe"}),
                _ev("b", "2026-08-07T11:00:00+03:00", payload={"process": "Code.exe"})]
        self._write("20260807", rows)
        out = apply_forget(self.events, Criteria(apps=("whatsapp",)), diffs_dir=self.diffs)
        self.assertEqual((out.removed, out.kept, out.files_rewritten), (1, 1, 1))
        left = (self.events / "20260807.jsonl").read_text(encoding="utf-8")
        self.assertNotIn("WhatsApp", left)
        self.assertIn("Code.exe", left)

    def test_a_date_only_selection_takes_the_whole_day(self):
        self._write("20260807", [_ev("a", "2026-08-07T10:00:00+03:00")])
        self._write("20260808", [_ev("b", "2026-08-08T10:00:00+03:00")])
        out = apply_forget(self.events, Criteria(dates=("20260807",)), diffs_dir=self.diffs)
        self.assertEqual(out.removed, 1)
        self.assertFalse((self.events / "20260807.jsonl").exists())   # emptied -> gone
        self.assertTrue((self.events / "20260808.jsonl").exists())
        self.assertEqual(out.files_deleted, 1)

    def test_empty_criteria_cannot_reach_the_rewrite_loop(self):
        self._write("20260807", [_ev("a", "2026-08-07T10:00:00+03:00")])
        out = apply_forget(self.events, Criteria(), diffs_dir=self.diffs)
        self.assertEqual(out.removed, 0)
        self.assertTrue((self.events / "20260807.jsonl").exists())

    def test_orphaned_sidecar_is_removed_but_a_referenced_one_survives(self):
        self._write("20260807", [
            _ev("a", "2026-08-07T10:00:00+03:00", type_="FILE_CHANGE",
                payload={"path": "~/p/a.py", "diff_ref": "aaa", "process": "WhatsApp.exe"}),
            _ev("b", "2026-08-07T11:00:00+03:00", type_="FILE_CHANGE",
                payload={"path": "~/p/b.py", "diff_ref": "bbb"})])
        (self.diffs / "aaa.patch").write_text("x", encoding="utf-8")
        (self.diffs / "bbb.patch").write_text("y", encoding="utf-8")
        out = apply_forget(self.events, Criteria(apps=("whatsapp",)), diffs_dir=self.diffs)
        self.assertEqual(out.sidecars_removed, 1)
        self.assertFalse((self.diffs / "aaa.patch").exists())
        self.assertTrue((self.diffs / "bbb.patch").exists())

    def test_unparseable_lines_are_kept_not_silently_dropped(self):
        path = self.events / "20260807.jsonl"
        path.write_text(json.dumps(_ev("a", "2026-08-07T10:00:00+03:00",
                                       payload={"process": "WhatsApp.exe"}))
                        + "\n{ this is not json\n", encoding="utf-8")
        out = apply_forget(self.events, Criteria(apps=("whatsapp",)), diffs_dir=self.diffs)
        self.assertEqual(out.removed, 1)
        self.assertIn("not json", path.read_text(encoding="utf-8"))

    def test_missing_events_dir_is_a_no_op(self):
        out = apply_forget(Path(self.tmp) / "nope", Criteria(apps=("x",)))
        self.assertEqual(out.removed, 0)


if __name__ == "__main__":
    unittest.main()
