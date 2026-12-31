"""Retention: report-first, and never purge a day the journal has not absorbed.

The tests that matter here are the ones proving nothing deletes by accident — a
plan that writes nothing, a config value that cannot mean "purge everything", and
the archive check that makes ageing raw data a compaction rather than a loss.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from throughlog.retention import (
    RetentionPolicy, apply_retention, archived_days, format_plan, parse_day,
    plan_retention, policy_from, retention_notice,
)

TODAY = date(2026, 8, 8)


def _key(days_ago: int) -> str:
    return (TODAY - timedelta(days=days_ago)).strftime("%Y%m%d")


def _label(days_ago: int) -> str:
    return (TODAY - timedelta(days=days_ago)).strftime("%Y-%m-%d")


class Config(unittest.TestCase):
    def test_defaults(self):
        p = policy_from({})
        self.assertEqual((p.enabled, p.raw_days, p.sidecar_days), (True, 90, 90))

    def test_zero_window_disables_rather_than_purging_everything(self):
        """The reading that cannot destroy data wins."""
        p = policy_from({"retention": {"raw_days": 0}})
        self.assertFalse(p.is_active)

    def test_negative_and_junk_windows_are_not_obeyed(self):
        self.assertFalse(policy_from({"retention": {"raw_days": -30}}).is_active)
        self.assertEqual(policy_from({"retention": {"raw_days": "soon"}}).raw_days, 90)

    def test_disabled(self):
        self.assertFalse(policy_from({"retention": {"enabled": False}}).is_active)


class DayParsing(unittest.TestCase):
    def test_only_yyyymmdd_files_are_candidates(self):
        self.assertEqual(parse_day("20260807"), date(2026, 8, 7))
        for junk in ("notes", "2026-08-07", "20261307", ""):
            self.assertIsNone(parse_day(junk), junk)


class Planning(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="tl_retention_"))
        self.data = self.tmp / "data"
        self.journal = self.tmp / "journal"
        (self.data / "events").mkdir(parents=True)
        (self.data / "diffs").mkdir(parents=True)
        (self.journal / "project_p").mkdir(parents=True)
        self.policy = RetentionPolicy(enabled=True, raw_days=90, sidecar_days=90)

    def _day(self, days_ago: int, n: int = 3, diff_ref: str | None = None):
        rows = []
        for i in range(n):
            payload = {"path": f"~/p/{i}.py"}
            if diff_ref and i == 0:
                payload["diff_ref"] = diff_ref
            rows.append(json.dumps({"event_id": f"e{days_ago}-{i}",
                                    "type": "FILE_CHANGE", "payload": payload}))
        (self.data / "events" / f"{_key(days_ago)}.jsonl").write_text(
            "\n".join(rows) + "\n", encoding="utf-8")

    def _archive(self, *days_ago: int):
        body = "\n".join(f"---\n## {_label(d)}\n\n### Sessions\n" for d in days_ago)
        (self.journal / "project_p" / "archive.md").write_text(body, encoding="utf-8")

    def test_recent_days_are_never_candidates(self):
        self._day(10)
        self._archive(10)
        plan = plan_retention(self.data, self.journal, self.policy, today=TODAY, projects=[])
        self.assertEqual(plan.days, [])
        self.assertEqual(plan.kept_days, 1)

    def test_old_and_archived_day_is_a_candidate(self):
        self._day(200)
        self._archive(200)
        plan = plan_retention(self.data, self.journal, self.policy, today=TODAY, projects=[])
        self.assertEqual([d.date for d in plan.days], [_key(200)])
        self.assertEqual(plan.events, 3)

    def test_old_but_unarchived_day_is_held_back(self):
        """The guard that makes this a compaction instead of a loss."""
        self._day(200)
        self._archive(365)                          # some other day
        plan = plan_retention(self.data, self.journal, self.policy, today=TODAY, projects=[])
        self.assertEqual(plan.days, [])
        self.assertEqual([d.date for d in plan.held], [_key(200)])
        self.assertIn("holding back", format_plan(plan, self.policy))

    def test_a_missing_journal_holds_everything_back(self):
        self._day(200)
        plan = plan_retention(self.data, self.journal / "nope", self.policy, today=TODAY, projects=[])
        self.assertEqual(plan.days, [])
        self.assertEqual(len(plan.held), 1)

    def test_planning_writes_nothing(self):
        self._day(200)
        self._archive(200)
        path = self.data / "events" / f"{_key(200)}.jsonl"
        before = path.read_bytes()
        plan_retention(self.data, self.journal, self.policy, today=TODAY, projects=[])
        self.assertEqual(path.read_bytes(), before)
        self.assertTrue(path.exists())

    def test_disabled_policy_plans_nothing(self):
        self._day(200)
        self._archive(200)
        plan = plan_retention(self.data, self.journal,
                              RetentionPolicy(enabled=False), today=TODAY, projects=[])
        self.assertTrue(plan.is_empty)
        self.assertIn("retention is off", format_plan(plan, RetentionPolicy(enabled=False)))

    def test_unknown_files_in_events_are_left_alone(self):
        (self.data / "events" / "scratch.jsonl").write_text("{}\n", encoding="utf-8")
        plan = plan_retention(self.data, self.journal, self.policy, today=TODAY, projects=[])
        self.assertEqual(plan.days, [])

    def test_orphan_sidecar_is_collectable_at_any_age(self):
        self._day(10, diff_ref="live")
        self._archive(10)
        (self.data / "diffs" / "live.patch").write_text("x", encoding="utf-8")
        (self.data / "diffs" / "orphan.patch").write_text("y", encoding="utf-8")
        plan = plan_retention(self.data, self.journal, self.policy, today=TODAY, projects=[])
        self.assertEqual([p.name for p in plan.sidecars], ["orphan.patch"])

    def test_referenced_sidecar_survives_until_its_own_window(self):
        self._day(10, diff_ref="live")
        self._archive(10)
        patch = self.data / "diffs" / "live.patch"
        patch.write_text("x", encoding="utf-8")
        plan = plan_retention(self.data, self.journal, self.policy, today=TODAY, projects=[])
        self.assertEqual(plan.sidecars, [])
        # Age it past the window and it goes, referenced or not.
        old = time.time() - 200 * 86400
        os.utime(patch, (old, old))
        plan = plan_retention(self.data, self.journal, self.policy, today=date.today(),
                              projects=[])
        self.assertEqual([p.name for p in plan.sidecars], ["live.patch"])


class Applying(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="tl_retention_apply_"))
        self.data = self.tmp / "data"
        self.journal = self.tmp / "journal"
        (self.data / "events").mkdir(parents=True)
        (self.data / "diffs").mkdir(parents=True)
        (self.journal / "project_p").mkdir(parents=True)

    def test_purge_removes_exactly_the_planned_files(self):
        old = self.data / "events" / f"{_key(200)}.jsonl"
        new = self.data / "events" / f"{_key(2)}.jsonl"
        for p in (old, new):
            p.write_text('{"event_id":"x","type":"FILE_CHANGE","payload":{}}\n',
                         encoding="utf-8")
        (self.journal / "project_p" / "archive.md").write_text(
            f"---\n## {_label(200)}\n\n### Sessions\n", encoding="utf-8")
        plan = plan_retention(self.data, self.journal,
                              RetentionPolicy(enabled=True), today=TODAY, projects=[])
        out = apply_retention(plan)
        self.assertEqual((out.days_removed, out.events_removed), (1, 1))
        self.assertFalse(old.exists())
        self.assertTrue(new.exists())

    def test_journal_is_never_touched(self):
        old = self.data / "events" / f"{_key(200)}.jsonl"
        old.write_text('{"event_id":"x","type":"FILE_CHANGE","payload":{}}\n',
                       encoding="utf-8")
        archive = self.journal / "project_p" / "archive.md"
        archive.write_text(f"---\n## {_label(200)}\n\n### Sessions\n", encoding="utf-8")
        before = archive.read_bytes()
        plan = plan_retention(self.data, self.journal,
                              RetentionPolicy(enabled=True), today=TODAY, projects=[])
        apply_retention(plan)
        self.assertEqual(archive.read_bytes(), before)

    def test_an_empty_plan_deletes_nothing(self):
        keep = self.data / "events" / f"{_key(1)}.jsonl"
        keep.write_text("{}\n", encoding="utf-8")
        plan = plan_retention(self.data, self.journal,
                              RetentionPolicy(enabled=True), today=TODAY, projects=[])
        out = apply_retention(plan)
        self.assertEqual(out.days_removed, 0)
        self.assertTrue(keep.exists())


class Notice(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="tl_retention_notice_"))
        (self.tmp / "data" / "events").mkdir(parents=True)
        (self.tmp / "journal").mkdir(parents=True)

    def test_quiet_when_nothing_is_due(self):
        """A message printed every night is a message nobody reads."""
        plan = plan_retention(self.tmp / "data", self.tmp / "journal",
                              RetentionPolicy(enabled=True), today=TODAY, projects=[])
        self.assertIsNone(retention_notice(plan, RetentionPolicy(enabled=True)))

    def test_speaks_up_when_something_is_due(self):
        (self.tmp / "data" / "events" / f"{_key(200)}.jsonl").write_text(
            '{"event_id":"x","type":"FILE_CHANGE","payload":{}}\n', encoding="utf-8")
        proj = self.tmp / "journal" / "project_p"
        proj.mkdir(parents=True)
        (proj / "archive.md").write_text(f"---\n## {_label(200)}\n", encoding="utf-8")
        pol = RetentionPolicy(enabled=True)
        plan = plan_retention(self.tmp / "data", self.tmp / "journal", pol, today=TODAY, projects=[])
        notice = retention_notice(plan, pol)
        self.assertIn("could be purged", notice)
        self.assertIn("nothing was deleted", notice)


class ArchiveScan(unittest.TestCase):
    def test_reads_dated_sections_from_every_project(self):
        tmp = Path(tempfile.mkdtemp(prefix="tl_retention_arch_"))
        for pid, day in (("a", "2026-08-01"), ("b", "2026-08-02")):
            d = tmp / f"project_{pid}"
            d.mkdir(parents=True)
            (d / "archive.md").write_text(f"---\n## {day}\n\n### Sessions\n",
                                          encoding="utf-8")
        self.assertEqual(archived_days(tmp), {"20260801", "20260802"})

    def test_missing_journal_is_empty_not_an_error(self):
        self.assertEqual(archived_days(Path(tempfile.mkdtemp()) / "nope"), set())


if __name__ == "__main__":
    unittest.main()
