"""A settings file that cannot be read is reported and never replaced.

Saving used to treat an unreadable file as an empty one, so one bad comma turned the next
save into the loss of every project, or of the owner's Claude Code settings.
"""

from __future__ import annotations

import contextlib
import http.client
import io
import json
import sys
import tempfile
import threading
import unittest
import urllib.parse
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from throughlog import appconfig, cli, hooks, onboard, safejson, server
from throughlog import config as cfgmod

DAMAGED = {
    "cut off": b'{"projects": [{"id": "alpha", "sig',
    "bad encoding": b'{"projects": [], "note": "\xff\xfe"}',
    "not an object": b'["alpha"]',
    "empty": b"",
}


class TempCase(unittest.TestCase):
    """Points every default settings path at a temporary folder."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="tl_safejson_")
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.config = self.dir / "config.json"
        self.projects = self.dir / "projects.json"
        for name, value in (("CONFIG_PATH", self.config), ("PROJECTS_PATH", self.projects)):
            patcher = mock.patch.object(cfgmod, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)


class DamagedFilesAreKept(TempCase):
    def _assert_kept(self, path, save):
        for name, raw in DAMAGED.items():
            with self.subTest(damage=name):
                path.write_bytes(raw)
                with self.assertRaises(safejson.UnreadableFile) as caught:
                    save()
                self.assertEqual(path.read_bytes(), raw)
                self.assertIn(str(path), str(caught.exception))
                self.assertFalse(path.with_name(path.name + ".tmp").exists())

    def test_config_save(self):
        self._assert_kept(self.config, lambda: appconfig.update_schedule("22:30"))

    def test_add_project(self):
        folder = self.dir / "newapp"
        folder.mkdir()
        self._assert_kept(self.projects, lambda: appconfig.add_project(folder))

    def test_project_day(self):
        self._assert_kept(self.projects,
                          lambda: appconfig.update_project_synthesis("alpha", "fri"))

    def test_discovery(self):
        (self.dir / "repos" / "one" / ".git").mkdir(parents=True)
        self._assert_kept(self.projects,
                          lambda: onboard.init_registry(self.dir / "repos", self.projects))

    def test_loading_says_so_instead_of_returning_nothing(self):
        self._assert_kept(self.config, cfgmod.load_config)
        self._assert_kept(self.projects, cfgmod.load_projects)


class HealthyFilesStillSave(TempCase):
    def test_a_registry_without_its_list_is_kept(self):
        folder = self.dir / "work"
        folder.mkdir()
        for raw in (b"{}", b'{"project": []}'):
            self.projects.write_bytes(raw)
            with self.assertRaises(safejson.UnreadableFile):
                appconfig.add_project(folder)
            self.assertEqual(self.projects.read_bytes(), raw)

    def test_missing_registry_is_created(self):
        folder = self.dir / "newapp"
        folder.mkdir()
        entry = appconfig.add_project(folder)
        self.assertEqual([p["id"] for p in cfgmod.load_projects()], [entry["id"]])

    def test_byte_order_mark_is_not_damage(self):
        self.config.write_bytes(b'\xef\xbb\xbf{"llm": {"model": "m"}}')
        appconfig.update_schedule("22:30")
        saved = cfgmod.load_config()
        self.assertEqual(saved["llm"], {"model": "m"})
        self.assertEqual(saved["schedule"]["synthesize_at"], "22:30")

    def test_other_top_level_keys_survive(self):
        self.projects.write_text(json.dumps(
            {"note": "keep me", "projects": [{"id": "alpha", "name": "Alpha"}]}), encoding="utf-8")
        folder = self.dir / "newapp"
        folder.mkdir()
        appconfig.add_project(folder)
        appconfig.update_project_synthesis("alpha", "fri")
        data = json.loads(self.projects.read_text(encoding="utf-8"))
        self.assertEqual(data["note"], "keep me")
        self.assertEqual(len(data["projects"]), 2)


class HookSettings(TempCase):
    def setUp(self):
        super().setUp()
        self.path = self.dir / "settings.json"
        patcher = mock.patch.object(hooks, "settings_path", lambda tool, scope="user": self.path)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_damaged_file_is_kept(self):
        for tool in hooks.TOOLS:
            for name, raw in DAMAGED.items():
                for change in (hooks.install_hook, hooks.uninstall_hook):
                    with self.subTest(tool=tool, damage=name, change=change.__name__):
                        self.path.write_bytes(raw)
                        ok, message = change(tool)
                        self.assertFalse(ok)
                        self.assertIn(str(self.path), message)
                        self.assertEqual(self.path.read_bytes(), raw)

    def test_unexpected_shape_is_kept(self):
        raw = b'{"model": "x", "hooks": ["something else"]}'
        for tool in hooks.TOOLS:
            with self.subTest(tool=tool):
                self.path.write_bytes(raw)
                self.assertFalse(hooks.install_hook(tool)[0])
                self.assertEqual(self.path.read_bytes(), raw)

    def test_round_trip_keeps_other_settings(self):
        for tool in hooks.TOOLS:
            with self.subTest(tool=tool):
                self.path.write_text('{"model": "x"}', encoding="utf-8")
                self.assertTrue(hooks.install_hook(tool)[0])
                self.assertTrue(hooks.is_installed(tool, self.path))
                self.assertTrue(hooks.uninstall_hook(tool)[0])
                self.assertFalse(hooks.is_installed(tool, self.path))
                self.assertEqual(json.loads(self.path.read_text(encoding="utf-8"))["model"], "x")


class CommandLine(TempCase):
    def test_message_instead_of_traceback(self):
        self.projects.write_bytes(DAMAGED["cut off"])
        (self.dir / "repos" / "one" / ".git").mkdir(parents=True)
        err = io.StringIO()
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            code = cli.main(["init", str(self.dir / "repos"), "--out", str(self.projects)])
        self.assertEqual(code, 2)
        self.assertIn("could not be read", err.getvalue())
        self.assertEqual(self.projects.read_bytes(), DAMAGED["cut off"])


class SettingsPage(TempCase):
    def setUp(self):
        super().setUp()
        disk = mock.patch("throughlog.diskcrypt._shell_property", return_value=1)
        disk.start()
        self.addCleanup(disk.stop)
        httpd = server.make_server(
            "127.0.0.1", 0, journal_dir=self.dir / "journal", data_dir_path=self.dir / "data",
            registry={}, projects=[], controller=server.Controller(on_synthesize=lambda: None),
            csrf_token="tok")
        self.port = httpd.server_address[1]
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)

    def _req(self, method, path, form=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        self.addCleanup(conn.close)
        conn.request(method, path, body=urllib.parse.urlencode(form) if form else None,
                     headers={"Content-Type": "application/x-www-form-urlencoded"})
        resp = conn.getresponse()
        return resp.status, resp.read().decode("utf-8")

    def test_damage_is_shown_and_a_save_is_refused(self):
        raw = DAMAGED["cut off"]
        self.config.write_bytes(raw)
        status, page = self._req("GET", "/settings")
        self.assertEqual(status, 200)
        self.assertIn("could not be read", page)
        self.assertNotIn('action="/settings/llm"', page)
        status, page = self._req("POST", "/settings/llm", {"_token": "tok", "model": "m"})
        self.assertEqual(status, 400)
        self.assertIn("could not be read", page)
        self.assertEqual(self.config.read_bytes(), raw)


if __name__ == "__main__":
    unittest.main()
