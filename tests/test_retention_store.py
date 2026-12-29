"""Clean-up of old raw days across the day files, the database and the journal."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

from tests import test_catch_up
from tests.test_database import DAY, focus, save
from tests.test_store_reading import Reading

from throughlog import appconfig, cli, config, daystatus, server, store
from throughlog.retention import (
    RetentionPolicy, apply_retention, format_plan, plan_retention, policy_from,
    retention_notice,
)

APP, GEAR = "C:/dev/app", "D:/cad/gear"
PROJECTS = [{"id": "app", "signals": {"paths": [APP]}},
            {"id": "gear", "signals": {"paths": [GEAR]}}]      # a folder without git
PHRASE = "zebra-lantern-4417"
LATER = date(2027, 6, 1)


class Aged(Reading):
    def setUp(self) -> None:
        super().setUp()
        self.journal = self.dir / "journal"
        self.events = [
            save(1, 0, f"{APP}/{PHRASE}.py"), save(2, 5, f"{GEAR}/gear.sldprt"),
            save(3, 9, f"{GEAR}/run.csv"),
            {**focus(4, 20), "payload": {"anchor": f"{PHRASE} " * 400, "duration_sec": 5}},
        ]

    def both(self) -> None:
        self.day_file(self.events)
        self.stored(self.events)

    def journaled(self, *projects: str, day: str = "2026-06-24") -> None:
        for pid in projects:
            path = self.journal / f"project_{pid}" / "archive.md"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(f"# {pid}\n\n## {day}\n\nfacts\n", "utf-8")

    def plan(self, projects=PROJECTS, **kw):
        return plan_retention(self.dir, self.journal, RetentionPolicy(**kw), today=LATER,
                              projects=projects)

    def held(self, **kw) -> str:
        plan = self.plan(**kw)
        self.assertEqual(plan.days, [])
        self.assertIn(plan.held[0].reason, format_plan(plan, RetentionPolicy()))
        return plan.held[0].reason

    def raw(self) -> bytes:
        return b"".join(p.read_bytes() for p in self.dir.rglob("*") if p.is_file())


class WhatIsSafe(Aged):
    def test_every_project_needs_its_own_section(self) -> None:
        self.both()
        self.journaled("app")
        self.assertIn("gear", self.held())
        self.journaled("gear")
        self.assertEqual([d.date for d in self.plan().days], [DAY])

    def test_work_in_no_project_is_listed_without_its_text(self) -> None:
        self.both()
        self.journaled("app", "gear")
        plan = self.plan()
        self.assertEqual((plan.events, plan.days[0].unassigned), (4, {"FOCUS_SESSION": 1}))
        shown = format_plan(plan, RetentionPolicy())
        self.assertIn("1 of those events belong to no project", shown)
        self.assertNotIn(PHRASE, shown)

    def test_a_day_no_run_has_covered(self) -> None:
        self.events = self.events[3:]
        self.both()
        self.assertIn("no journal section", self.held())

    def test_an_event_dated_another_day_needs_that_day(self) -> None:
        self.events.append(save(9, 86400, f"{APP}/late.py"))
        self.day_file(self.events)
        self.journaled("app", "gear")
        self.assertIn("app", self.held())

    def test_an_unreadable_project_list(self) -> None:
        self.both()
        self.journaled("app", "gear")
        self.assertIn("project list", self.held(projects=None))

    def test_a_missing_or_broken_list_is_not_an_empty_one(self) -> None:
        path = self.dir / "projects.json"
        with mock.patch.object(config, "PROJECTS_PATH", path):
            self.assertIsNone(config.registered_projects())
            path.write_text("{broken", "utf-8")
            self.assertIsNone(config.registered_projects())
            path.write_text(json.dumps({"projects": PROJECTS}), "utf-8")
            self.assertEqual(len(config.registered_projects()), 2)

    def test_an_unreadable_database(self) -> None:
        self.day_file(self.events)
        self.path.write_bytes(b"not a database, but somebody's file" * 40)
        self.journaled("app", "gear")
        self.assertTrue(self.held())

    def test_a_damaged_line(self) -> None:
        self.day_file(self.events, extra="{broken\n")
        self.journaled("app", "gear")
        self.assertIn("damaged", self.held())

    def test_a_day_that_grew_after_the_run(self) -> None:
        self.both()
        self.journaled("app", "gear")
        size = self.file.stat().st_size
        for recorded, safe in ((size, 1), (size - 1, 0)):
            with mock.patch.object(daystatus, "load",
                                   return_value={"2026-06-24": {"size": recorded}}):
                self.assertEqual(len(self.plan().days), safe)

    def test_a_held_day_keeps_its_old_diffs(self) -> None:
        self.events[0]["payload"]["diff_ref"] = "abc"
        self.day_file(self.events)
        diffs = self.dir / "diffs"
        diffs.mkdir()
        (diffs / "abc.patch").write_text("x", "utf-8")
        os.utime(diffs / "abc.patch", (0, 0))
        self.assertEqual((len(self.plan().held), self.plan().sidecars), (1, []))
        self.journaled("app", "gear")
        self.assertEqual(len(self.plan().sidecars), 1)
        self.file.write_bytes(b"")
        with mock.patch.object(store.Captured, "read", side_effect=OSError):
            self.assertEqual(self.plan().sidecars, [])


class Deleting(Aged):
    def purge(self):
        out = apply_retention(self.plan())
        self.assertEqual(out.errors, [])
        return out

    def test_it_is_gone_from_every_file_and_the_journal_stays(self) -> None:
        self.both()
        done = self.dir / "agent_drop" / "_processed"
        done.mkdir(parents=True)
        report = {**focus(7), "type": "AGENT_REPORT", "payload": {"summary": PHRASE}}
        (done / "one.json").write_text(json.dumps(report), "utf-8")
        self.events.append(report)
        self.both()
        self.journaled("app", "gear")
        archive = (self.journal / "project_app" / "archive.md").read_bytes()
        self.assertIn(PHRASE.encode(), self.raw())
        out = self.purge()
        self.assertEqual((out.days_removed, out.events_removed, out.reports_removed), (1, 5, 1))
        self.assertNotIn(PHRASE.encode(), self.raw())
        self.assertEqual(store.captured_days(self.events_dir), [])
        self.assertEqual((self.journal / "project_app" / "archive.md").read_bytes(), archive)
        listed = (self.journal / "unassigned.md").read_text("utf-8")
        self.assertIn("## 2026-06-24\n\n- agent reports: 1\n- window sessions: 1", listed)

    def test_a_day_only_in_the_database(self) -> None:
        self.stored(self.events)
        self.journaled("app", "gear")
        self.assertEqual(self.purge().days_removed, 1)
        self.assertNotIn(PHRASE.encode(), self.raw())

    def test_a_day_that_changed_after_the_plan_stays(self) -> None:
        self.both()
        self.journaled("app", "gear")
        plan = self.plan()
        self.stored([focus(50, 50)])
        out = apply_retention(plan)
        self.assertEqual(out.days_removed, 0)
        self.assertIn("changed", out.errors[0])
        self.assertTrue(self.file.exists())
        self.assertEqual(len(self.plan().days), 1)

    def test_a_day_stays_when_its_unassigned_work_cannot_be_listed(self) -> None:
        self.both()
        self.journaled("app", "gear")
        plan = self.plan()
        (self.journal / "unassigned.md").mkdir()
        out = apply_retention(plan)
        self.assertEqual((out.days_removed, len(out.errors)), (0, 1))
        self.assertEqual(len(self.plan().days), 1)

    def test_a_locked_database_keeps_the_day(self) -> None:
        self.both()
        self.journaled("app", "gear")
        plan = self.plan()
        with mock.patch.object(store.Database, "remove_day",
                               side_effect=store.StoreError("busy")):
            out = apply_retention(plan)
        self.assertEqual((out.days_removed, len(out.errors)), (0, 1))
        self.assertTrue(self.file.exists())

    def test_earlier_unassigned_days_stay_listed(self) -> None:
        self.journal.mkdir()
        (self.journal / "unassigned.md").write_text(
            "# Head\n\n## 2026-01-01\n\n- commits: 2\n\n## 2026-09-09\n\n- commits: 3\n", "utf-8")
        self.both()
        self.journaled("app", "gear")
        self.purge()
        text = (self.journal / "unassigned.md").read_text("utf-8")
        self.assertEqual([ln for ln in text.splitlines() if ln.startswith("## ")],
                         ["## 2026-01-01", "## 2026-06-24", "## 2026-09-09"])


class Consent(unittest.TestCase):
    def test_only_a_recorded_time_is_consent(self) -> None:
        for value in (None, "", True, "yes", 1, [], "true"):
            self.assertFalse(policy_from({"retention": {"auto_delete_agreed": value}})
                             .deletes_by_itself, value)
        when = {"auto_delete_agreed": "2026-08-01T10:00:00"}
        self.assertTrue(policy_from({"retention": when}).deletes_by_itself)
        self.assertFalse(policy_from({"retention": {**when, "raw_days": 0}}).deletes_by_itself)

    def test_it_is_kept_until_taken_back(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"

            def saved(**patch) -> str:
                return appconfig.update_retention(patch, config_path=path)[
                    "retention"].get("auto_delete_agreed", "")

            self.assertEqual(saved(raw_days=90), "")
            self.assertEqual(saved(auto_delete_agreed="2026-01-01"), "")
            first = saved(auto_delete=True)
            self.assertTrue(first)
            with mock.patch.object(appconfig, "datetime", side_effect=AssertionError):
                self.assertEqual(saved(auto_delete=True), first)
                self.assertEqual(saved(raw_days=60), first)
            self.assertEqual(saved(auto_delete=False), "")

    def test_the_command_records_it(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            path.write_text("{}", "utf-8")
            with mock.patch.object(config, "CONFIG_PATH", path), \
                    mock.patch.object(cli, "BASE_DIR", Path(tmp)), \
                    mock.patch.object(cli, "load_config", return_value={}), \
                    mock.patch("builtins.print"):
                self.assertEqual(cli.main(["retention", "--allow-auto"]), 0)
                self.assertTrue(policy_from(json.loads(path.read_text("utf-8"))).agreed)
                self.assertEqual(cli.main(["retention", "--stop-auto"]), 0)
                self.assertFalse(policy_from(json.loads(path.read_text("utf-8"))).agreed)

    def test_the_settings_box_shows_it(self) -> None:
        for block, checked in (({}, False),
                               ({"auto_delete_agreed": "2026-08-01T10:00:00"}, True)):
            page = server.settings_html({"retention": block}, [], token="t")
            at = page.index('name="auto_delete"')
            self.assertEqual("checked" in page[at:at + 60], checked)


class AfterARun(test_catch_up._Home):
    """The same command the nightly run starts."""

    def setUp(self) -> None:
        super().setUp()
        self.capture(test_catch_up.OLD[0], test_catch_up.LAST)
        self.old = self.events / f"{test_catch_up.OLD[0]}.jsonl"
        patched = mock.patch.object(config, "registered_projects",
                                    return_value=test_catch_up.PROJECTS)
        self.listed = patched.start()
        self.addCleanup(patched.stop)

    def run_with(self, agreed: str, *flags: str) -> str:
        real = policy_from
        block = {"retention": {"raw_days": 1, "auto_delete_agreed": agreed}}
        with mock.patch("throughlog.retention.policy_from", lambda cfg: real(block)):
            self.synthesize(None, "--no-llm", *flags)
        return "\n".join(self.said)

    def test_without_consent_it_only_reports(self) -> None:
        self.run_with("", "--all")
        said = self.run_with("")
        self.assertIn("nothing was deleted", said)
        self.assertIn("--allow-auto", said)
        self.assertTrue(self.old.exists())

    def test_with_consent_only_a_full_run_deletes(self) -> None:
        self.run_with("2026-08-01T10:00:00", "--all")
        self.assertTrue(self.old.exists())
        self.assertIn("purged", self.run_with("2026-08-01T10:00:00"))
        self.assertFalse(self.old.exists())
        self.assertIn("## 2026-06-01", (self.project / "archive.md").read_text("utf-8"))

    def test_a_failure_is_said_and_does_not_fail_the_run(self) -> None:
        self.listed.side_effect = RuntimeError("no")
        self.assertIn("could not be checked", self.run_with("2026-08-01T10:00:00"))
        self.assertTrue(self.old.exists())
