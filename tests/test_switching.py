"""Moving from an older version and back: what the app says about old day files, the key and
an export, and that a Settings form keeps a value it has no name for."""
from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.test_import import PROJECTS, Command, Importing as _Importing
from tests.test_upgrade import STAGE_1, RunningDashboard
from throughlog import appconfig, capture, cli, forget, purged, server, titles, tray, upgrade
from throughlog import config as cfgmod
from throughlog.safejson import UnreadableFile


_tl = Command.tl
del Command             # its own tests run in its own module


def output(call, *args) -> tuple[int, str]:
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
        code = call(*args)
    return code, out.getvalue()


class OldDayFiles(_Importing):
    """The notice that old day files are not in the database yet."""

    def setUp(self) -> None:
        super().setUp()
        self.config = self.dir / "config.json"
        self.config.write_text(json.dumps({**STAGE_1, "paths": {
            "data_dir": str(self.dir), "journal_dir": str(self.journal)}}), "utf-8")
        for owner, name, value in ((cfgmod, "CONFIG_PATH", self.config),
                                   (cfgmod, "PROJECTS_PATH", self.dir / "projects.json"),
                                   (cfgmod, "BASE_DIR", self.dir),
                                   (upgrade, "_old_cursor_hook", lambda: "")):
            patch = mock.patch.object(owner, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def test_every_place_names_them_until_they_are_imported(self) -> None:
        self.day_file(self.sample())
        n = upgrade.current()
        self.assertIn("1 old day file is not in the database yet", n.line)
        self.assertIn("1 old day file", tray.upgrade_line())
        self.assertIn("1 old day file", upgrade.banner_html(n))
        for text in ("\n".join(upgrade.start_lines(n)), upgrade.card_html(n, STAGE_1, ""),
                     "\n".join(upgrade.text_lines(n, STAGE_1))):
            self.assertIn("tl import --preview", text)
            self.assertIn("Switching and going back", text)
        self.assertNotIn("<button", upgrade.card_html(n, STAGE_1, ""))
        upgrade.dismiss()
        self.assertTrue(upgrade.current())
        self.run_import()
        self.assertFalse(upgrade.current())

    def test_never_on_a_fresh_installation(self) -> None:
        self.assertFalse(upgrade.current())
        self.stored(self.sample())
        self.assertFalse(upgrade.current())
        self.config.unlink()
        self.assertFalse(upgrade.current())

    def test_a_torn_last_line_does_not_keep_it_there(self) -> None:
        self.day_file(self.sample(), '{"type": "FOCUS_SES')
        self.run_import()
        self.assertFalse(upgrade.current())

    def test_a_file_that_grew_after_the_import_brings_it_back(self) -> None:
        self.day_file(self.sample())
        self.run_import()
        path = next((self.dir / "events").glob("*.jsonl"))
        with path.open("ab") as f:
            f.write(b'{"type": "NOTE"}\n')
        self.assertTrue(upgrade.current())

    def test_a_deleted_day_is_not_waiting(self) -> None:
        self.day_file(self.sample())
        day = next((self.dir / "events").glob("*.jsonl")).stem
        with mock.patch.object(purged, "days", return_value={day: {}}):
            self.assertFalse(upgrade.current())

    def test_the_import_command_does_not_ask_for_itself(self) -> None:
        self.day_file(self.sample())
        self.assertNotIn("Switching", output(cli.main, ["import", "--preview"])[1])
        self.assertIn("Switching", output(cli.main, ["key"])[1])


class ImportText(_Importing):
    def setUp(self) -> None:
        super().setUp()
        self.listed = self.dir / "list.json"
        self.listed.write_text(json.dumps({"projects": PROJECTS}), "utf-8")

    tl = _tl

    def test_the_preview_and_the_import_say_what_happens_to_old_titles(self) -> None:
        self.day_file(self.sample())
        for args in (("--preview",), ()):
            text = self.tl(*args)[1]
            self.assertIn("older than 7 days are deleted from the old files too", text)
            self.assertIn("Back up", text)
        self.tl("--yes")
        self.assertNotIn("Back up", self.tl("--preview")[1])

    def test_an_export_with_nothing_to_write_says_nothing_is_needed(self) -> None:
        self.day_file(self.sample())
        self.tl("--yes")
        code, text = self.tl("--export", str(self.dir / "back"))
        self.assertEqual((code, list((self.dir / "back").glob("*.jsonl"))), (0, []), text)
        self.assertIn("No day file is needed", text)
        self.assertNotIn("in place of", text)
        self.assertIn("cannot read a key", text)

    def test_an_export_that_writes_names_the_key_too(self) -> None:
        self.stored(self.sample())
        text = self.tl("--export", str(self.dir / "back"))[1]
        self.assertIn("in place of", text)
        self.assertIn("cannot read a key", text)


class Commands(unittest.TestCase):
    def test_moving_the_key_says_an_older_version_cannot_read_it(self) -> None:
        with mock.patch.object(appconfig, "move_key", return_value=""), \
                mock.patch.object(appconfig, "key_source", return_value=""):
            code, text = output(cli.cmd_key, argparse.Namespace(action="move"))
        self.assertEqual(code, 0)
        self.assertIn("older version cannot read", text)

    def up(self, problem: Exception) -> str:
        args = cli.build_parser().parse_args(["up", "--no-browser"])
        with mock.patch.object(capture, "build_runtime", side_effect=problem), \
                mock.patch.object(cli, "_server_running", return_value=False), \
                mock.patch.object(cli, "load_projects", return_value=[]), \
                mock.patch.object(cli, "load_config", return_value={}), \
                mock.patch("throughlog.nightly.NightlyTimer"), \
                mock.patch.object(server, "serve"):
            return output(cli.cmd_up, args)[1]

    def test_only_a_missing_package_suggests_installing_one(self) -> None:
        self.assertIn("pip install", self.up(ImportError("No module named 'psutil'")))
        text = self.up(OSError("disk full"))
        self.assertIn("disk full", text)
        self.assertNotIn("pip install", text)

    def test_capture_says_that_the_project_list_is_damaged(self) -> None:
        args = cli.build_parser().parse_args(["capture"])
        with mock.patch.object(capture, "run_capture") as run:
            damaged = UnreadableFile("projects.json", "not JSON")
            with mock.patch.object(cli, "load_projects", side_effect=damaged):
                code, text = output(cli.cmd_capture, args)
            self.assertIn("projects.json", text)
            self.assertIn("No project folder is watched", text)
            with mock.patch.object(cli, "load_projects", return_value=[]):
                self.assertEqual(output(cli.cmd_capture, args)[1], "")
        self.assertEqual((code, run.call_count), (0, 2))

    def test_forget_names_the_prose_when_all_its_days_are_partly_read(self) -> None:
        day = argparse.Namespace(date="20260506")
        plan = mock.Mock(days=[day])
        text = forget.format_outcome(forget.ForgetOutcome(), plan, ["20260506"])
        self.assertIn("overview.md", text)


class SettingsKept(RunningDashboard):
    def config(self, **sections) -> dict:
        return {**STAGE_1, **{k: {**STAGE_1[k], **v} for k, v in sections.items()}}

    def test_a_budget_that_is_no_preset_is_shown_and_kept(self) -> None:
        self.write(self.config(synthesis={"max_input_tokens": 6500}))
        self.assertIn('<option value="6500" selected>', self.get("/settings"))
        self.post("/settings/synthesis", ("max_input_tokens", "6500"))
        self.assertEqual(self.saved()["synthesis"]["max_input_tokens"], 6500)

    def test_a_reasoning_level_it_does_not_know_is_shown_and_kept(self) -> None:
        self.write(self.config(llm={"reasoning_effort": "none"}))
        self.assertIn('<option value="none" selected>', self.get("/settings"))
        self.post("/settings/llm", ("reasoning_effort", "none"))
        self.assertEqual(self.saved()["llm"]["reasoning_effort"], "none")
        self.post("/settings/llm", ("reasoning_effort", ""))
        self.assertEqual(self.saved()["llm"]["reasoning_effort"], "")

    def test_the_privacy_card_says_what_a_cloud_model_gets(self) -> None:
        self.write(STAGE_1)
        page = self.get("/settings")
        self.assertNotIn("none of it leaves", page)
        self.assertIn("part of what is sent", page)

    def test_the_project_list_says_what_leaving_it_deletes(self) -> None:
        self.write(STAGE_1)
        self.assertIn(f"older than {titles.KEEP_DAYS} days", self.get("/settings"))


if __name__ == "__main__":
    unittest.main()
