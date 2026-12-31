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
from tests.test_synthesize import focus as work

from throughlog import (
    adopt, appconfig, cli, config, daystatus, purged, safejson, server, store,
)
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
        size = daystatus.day_sizes([self.file])[DAY]
        for recorded, safe in ((size, 1), (size - 1, 0)):
            daystatus.save(self.journal, {DAY: {"size": recorded}})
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

    has_model = False          # whatever key this machine has must not decide a test

    def run_with(self, agreed: str, *flags: str) -> str:
        real = policy_from
        block = {"retention": {"raw_days": 1, "auto_delete_agreed": agreed}}
        with mock.patch("throughlog.retention.policy_from", lambda cfg: real(block)), \
                mock.patch.object(cli, "_has_model", return_value=self.has_model):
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


class ADeletedDay(Aged):
    """What is written down about it, and what may arrive for it afterwards."""

    def purge(self) -> None:
        self.both()
        self.journaled("app", "gear")
        self.assertEqual(apply_retention(self.plan()).errors, [])

    def again(self) -> None:
        """The same day captured once more after it was deleted."""
        self.day_file(self.events)
        daystatus.save(self.journal, {DAY: {"size": daystatus.day_sizes([self.file])[DAY]}})

    def test_it_is_written_down_twice_without_captured_text(self) -> None:
        self.purge()
        record = purged.days(self.journal)[DAY]
        self.assertEqual((record["times"], record["projects"], record["unassigned"],
                          record["open"]), (1, ["app", "gear"], {"FOCUS_SESSION": 1}, False))
        for name in purged.FILES:
            self.assertNotIn(PHRASE, (self.journal / name).read_text("utf-8"))

    def test_one_lost_or_damaged_copy_is_enough_and_is_repaired(self) -> None:
        self.purge()
        whole = purged.days(self.journal)
        for name in purged.FILES:
            for damage in (Path.unlink, lambda p: p.write_text("{broken", "utf-8")):
                damage(self.journal / name)
                self.assertEqual(purged.days(self.journal), whole)
                purged.repair(self.journal)
                self.assertEqual(safejson.read_object(self.journal / name), whole)

    def test_no_readable_copy_deletes_nothing(self) -> None:
        self.both()
        self.journaled("app", "gear")
        plan = self.plan()
        for name in purged.FILES:
            (self.journal / name).write_text("{broken", "utf-8")
        with self.assertRaises(purged.Unknown):
            purged.days(self.journal)
        self.assertIn("already deleted", self.held())
        self.assertTrue(apply_retention(plan).errors)
        self.assertTrue(self.file.exists())

    def test_nothing_is_deleted_when_it_cannot_be_written_down(self) -> None:
        self.both()
        self.journaled("app", "gear")
        with mock.patch.object(safejson, "write_atomic", side_effect=OSError("full")):
            self.assertTrue(apply_retention(self.plan()).errors)
        self.assertTrue(self.file.exists())
        self.assertIn(PHRASE.encode(), self.path.read_bytes() + self.file.read_bytes())

    def test_a_deletion_that_did_not_start_is_taken_back(self) -> None:
        self.both()
        self.journaled("app", "gear")
        with mock.patch.object(store.Database, "remove_day",
                               side_effect=store.StoreError("locked")):
            self.assertTrue(apply_retention(self.plan()).errors)
        self.assertEqual(purged.days(self.journal), {})

    def test_a_deletion_that_stopped_half_way_counts_once(self) -> None:
        self.both()
        self.journaled("app", "gear")
        with mock.patch.object(Path, "unlink", side_effect=OSError("in use")):
            self.assertTrue(apply_retention(self.plan()).errors)
        self.assertTrue(purged.days(self.journal)[DAY]["open"])
        self.assertEqual(apply_retention(self.plan()).errors, [])
        record = purged.days(self.journal)[DAY]
        self.assertEqual((record["times"], record["unassigned"]), (1, {"FOCUS_SESSION": 1}))
        self.assertFalse(self.file.exists())

    def test_a_second_deletion_adds_to_the_unassigned_counts(self) -> None:
        self.purge()
        self.again()
        self.assertEqual(apply_retention(self.plan()).errors, [])
        self.assertEqual(purged.days(self.journal)[DAY]["times"], 2)
        self.assertIn("- window sessions: 2\n",
                      (self.journal / "unassigned.md").read_text("utf-8"))

    def test_late_events_wait_for_a_run_that_covers_them(self) -> None:
        self.purge()
        self.day_file(self.events)
        self.assertIn("no run has covered", self.held())

    def test_text_an_interrupted_clean_up_left_is_removed_without_a_day_to_delete(self) -> None:
        self.stored([])
        old = self.dir / "diffs" / f"{'a' * 64}.patch"
        old.parent.mkdir()
        old.write_text("x", "utf-8")
        os.utime(old, (1, 1))
        plan = self.plan()
        self.assertEqual((plan.days, len(plan.sidecars)), ([], 1))
        with mock.patch.object(store.Database, "clean_up", return_value="") as cleaned:
            apply_retention(plan)
        cleaned.assert_called_once()


OLDEST = test_catch_up.OLD[0]
CONSENT = "2026-08-01T10:00:00"


class LateEvents(test_catch_up._Home):
    """A day is deleted, then something else arrives for it."""

    def setUp(self) -> None:
        super().setUp()
        self.capture(OLDEST, test_catch_up.LAST)
        self.synthesize(test_catch_up._Model())
        self.shape = self.journal / "shapes" / "2026-06-01.json"
        self.before = (self.archive(), self.entries(), self.shape.read_bytes())
        self.delete()

    def archive(self) -> str:
        return (self.project / "archive.md").read_text("utf-8")

    def delete(self) -> None:
        projects = [{"id": "logger", "signals": {"keywords": ["parser"]}}]
        plan = plan_retention(self.tmp / "data", self.journal, RetentionPolicy(raw_days=5),
                              today=date(2026, 6, 22), projects=projects)
        self.assertEqual([d.date for d in plan.days], [OLDEST], plan.held)
        self.assertEqual(apply_retention(plan).errors, [])

    def late(self, name: str) -> None:
        ev = work(f"parser {name}", pid="logger",
                  ts="2026-06-01T15:00:00+03:00")
        with (self.events / f"{OLDEST}.jsonl").open("a", encoding="utf-8") as f:
            f.write(ev.to_json() + "\n")

    def survives(self) -> None:
        archive, entries, shape = self.before
        self.assertIn(f"parser work {OLDEST} 0", self.archive())
        self.assertEqual(self.archive().count("## 2026-06-01"), 1)
        for section in archive.split("---\n"):
            self.assertIn(section.strip(), self.archive())
        self.assertEqual(self.entries(), entries)
        self.assertEqual(self.shape.read_bytes(), shape)

    def test_the_section_the_entry_and_the_shape_survive(self) -> None:
        self.late("later one")
        model = test_catch_up._Model()
        self.synthesize(model)
        self.survives()
        self.assertIn("### Records that arrived later", self.archive())
        self.assertIn("parser later one", self.archive())
        self.assertNotIn(OLDEST, model.asked)
        self.assertEqual(self.statuses()[OLDEST], "written")
        self.assertIn(OLDEST, retention_days(self.journal)["logger"])
        self.assertEqual(server._was_deleted(self.journal, OLDEST), True)

        once = self.archive()
        self.synthesize(test_catch_up._Model())
        self.assertEqual(self.archive(), once)
        self.assertFalse(any("missed days" in s for s in self.said), self.said)

    def test_the_page_keeps_showing_the_whole_day(self) -> None:
        def page() -> str:
            return server.day_shape_html(self.tmp / "data", OLDEST, [OLDEST],
                                         journal_dir_path=self.journal)
        self.late("later one")
        with_late = page()
        (self.events / f"{OLDEST}.jsonl").unlink()
        self.assertEqual(with_late.count("<section"), page().count("<section"))
        self.assertIn("10:00", with_late)
        self.assertNotIn("15:00", with_late)

    def test_the_status_of_a_project_with_nothing_new_is_kept(self) -> None:
        records = daystatus.load(self.journal)
        records[OLDEST]["projects"]["other"] = {"status": "written", "reason": ""}
        daystatus.save(self.journal, records)
        self.late("later one")
        self.synthesize(test_catch_up._Model())
        self.assertEqual(set(daystatus.load(self.journal)[OLDEST]["projects"]),
                         {"logger", "other"})

    def test_every_kind_of_run(self) -> None:
        self.late("later one")
        for flags in (("--all",), ("--all", "--redo"), ("--date", OLDEST, "--redo"),
                      ("--all", "--redo", "--no-llm")):
            with self.subTest(flags):
                self.synthesize(None if "--no-llm" in flags else test_catch_up._Model(), *flags)
                self.survives()
                self.assertEqual(self.archive().count("parser later one"), 1)

    def test_one_lost_or_damaged_list(self) -> None:
        self.late("later one")
        (self.journal / purged.FILES[0]).unlink()
        (self.journal / purged.FILES[1]).write_text("{broken", "utf-8")
        self.synthesize(test_catch_up._Model(), "--all", "--redo")      # no copy is readable
        self.survives()
        self.assertIn("parser later one", self.archive())

    def test_a_second_deletion_keeps_the_first_late_records(self) -> None:
        self.late("later one")
        self.synthesize(test_catch_up._Model())
        self.delete()
        self.late("later two")
        self.synthesize(test_catch_up._Model())
        self.survives()
        self.assertIn("parser later one", self.archive())
        self.assertIn("### Records that arrived later (2)", self.archive())
        self.assertIn("parser later two", self.archive())

    def test_an_entry_that_can_no_longer_be_written_is_not_asked_for(self) -> None:
        records = daystatus.load(self.journal)
        records[OLDEST]["projects"]["logger"] = {"status": "failed", "reason": "x"}
        records[OLDEST]["status"] = "failed"
        daystatus.save(self.journal, records)
        self.late("later one")
        model = test_catch_up._Model()
        self.synthesize(model)
        self.assertNotIn(OLDEST, model.asked)
        self.assertEqual(daystatus.load(self.journal)[OLDEST]["reason"], daystatus.DELETED_RAW)


def retention_days(journal: Path) -> dict[str, set[str]]:
    from throughlog.retention import archived_sections
    return archived_sections(journal)


class AdoptAfterDeletion(unittest.TestCase):
    """``tl adopt`` reads git again, which still has the commits of a deleted day."""

    def setUp(self) -> None:
        from throughlog import synthesize
        from tests import test_adopt
        self.synthesize, self.log = synthesize, test_adopt.FAKE_LOG
        self.repo = test_adopt.REPO
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.journal = Path(tmp.name)
        self.archive = self.journal / "project_shop" / "archive.md"
        first = self.replay()
        self.assertEqual(len(first), 2)
        self.run_over(first + [work("parser session", pid="shop",
                                    ts="2026-07-14T12:00:00+03:00")])
        for day in ("20260714", "20260715"):
            purged.mark(self.journal, day, projects=["shop"], unassigned={}, sizes=(1, 1))
            purged.finish(self.journal, day)

    def replay(self) -> list:
        got: list = []
        adopt.backfill_commits(lambda e: got.append(e) or True, [self.repo],
                               runner=lambda argv: self.log, project_id="shop",
                               journal_dir=self.journal)
        for ev in got:
            ev.attribution.project_id = "shop"
        return got

    def run_over(self, events: list) -> None:
        self.synthesize.run(events, [{"id": "shop", "signals": {}}],
                            journal_dir=self.journal, today="2026-07-20")

    def test_a_commit_the_journal_lists_is_not_replayed(self) -> None:
        self.assertEqual(self.replay(), [])

    def test_one_it_does_not_list_is_replayed_and_added(self) -> None:
        text = self.archive.read_text("utf-8")
        self.archive.write_text(text.replace("add checkout retry", "add checkout"), "utf-8")
        got = self.replay()
        self.assertEqual(len(got), 1)
        self.run_over(got)
        after = self.archive.read_text("utf-8")
        self.assertIn("parser session", after)
        self.assertIn("### Records that arrived later", after)
        self.assertIn("add checkout retry", after)


class MissingEntries(AfterARun):
    """Automatic deletion waits for a day's written entry. The command warns."""

    def setUp(self) -> None:
        super().setUp()
        self.listed.return_value = [{"id": "logger", "signals": {"keywords": ["parser"]}}]

    def first(self, client) -> None:
        self.synthesize(client, "--all")

    def plan(self, **kw):
        kw = {"writes_entries": True, "has_model": True, **kw}
        return plan_retention(self.tmp / "data", self.journal, RetentionPolicy(raw_days=1),
                              today=date(2026, 6, 22), projects=self.listed.return_value, **kw)

    def test_a_failed_entry_keeps_the_day_and_names_it(self) -> None:
        self.first(test_catch_up._Model(OLDEST))
        said = self.run_with(CONSENT)
        self.assertIn(f"{OLDEST}: no written entry for logger (failed", said)
        self.assertTrue(self.old.exists())

    def test_a_project_only_a_model_could_name_counts_too(self) -> None:
        self.first(test_catch_up._Model(OLDEST))
        self.listed.return_value = test_catch_up.BASE_PROJECTS  # no rule matches the events
        self.assertIn(f"{OLDEST}: no written entry for logger", self.run_with(CONSENT))
        self.assertTrue(self.old.exists())

    def test_a_run_without_the_model_does_not_make_the_entry_unneeded(self) -> None:
        self.first(None)
        self.has_model = True
        self.assertIn(f"{OLDEST}: no written entry for logger", self.run_with(CONSENT))
        self.assertTrue(self.old.exists())

    def test_a_written_entry_lets_it_go(self) -> None:
        self.first(test_catch_up._Model())
        self.assertIn("purged", self.run_with(CONSENT))
        self.assertFalse(self.old.exists())

    def test_every_kind_of_missing_entry(self) -> None:
        self.first(test_catch_up._Model())
        records = daystatus.load(self.journal)
        for status, reason, model, owed in (
                ("failed", "HTTP 429", False, True), ("pending", daystatus.NOT_DUE, True, True),
                ("facts only", daystatus.NO_MODEL, True, True),
                ("facts only", daystatus.NO_MODEL, False, False),
                ("facts only", daystatus.ENTRIES_OFF, True, True),
                ("written", "", True, False), (None, "", True, True)):
            with self.subTest(status=status, reason=reason, model=model):
                records[OLDEST]["projects"] = (
                    {"logger": {"status": status, "reason": reason}} if status else {})
                daystatus.save(self.journal, records)
                plan = self.plan(automatic=True, has_model=model)
                self.assertEqual(OLDEST in [d.date for d in plan.held], owed)
                off = self.plan(automatic=True, has_model=model, writes_entries=False)
                self.assertIn(OLDEST, [d.date for d in off.days])

    def test_the_command_may_take_it_but_says_so_first(self) -> None:
        self.first(test_catch_up._Model(OLDEST))
        plan = self.plan()
        self.assertIn(OLDEST, [d.date for d in plan.days])
        shown = format_plan(plan, RetentionPolicy(raw_days=1))
        self.assertIn("WARNING", shown)
        self.assertIn("can never be written", shown)
        self.assertIn(f"{OLDEST}: no written entry for logger (failed", shown)
        self.assertIn("miss a written entry", retention_notice(plan, RetentionPolicy(raw_days=1)))

    def test_an_unreadable_status_holds_the_day_either_way(self) -> None:
        self.first(test_catch_up._Model())
        (self.journal / daystatus.STATUS_FILE).write_text("{broken", "utf-8")
        for automatic in (True, False):
            plan = self.plan(automatic=automatic)
            self.assertEqual(plan.days, [])
            self.assertIn("could not be read", plan.held[0].reason)
