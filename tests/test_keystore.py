"""The model key: kept in Windows Credential Manager, never printed, never moved unasked.

Every store here is a fake. The real one is off while tests run, and the first class
checks that.
"""
from __future__ import annotations

import contextlib
import ctypes
import io
import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.parse
import urllib.request
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from throughlog import appconfig, cli, keystore, server  # noqa: E402
from throughlog import setup_flow as sf  # noqa: E402
from throughlog.llm.client import LLMConfig  # noqa: E402

KEY = "example-key-1234567890"
OTHER = "example-key-abcdefgh"
ENV = "TL_TEST_UNSET_KEY"


class FakeStore:
    def __init__(self, key: str = "", fail: str = "") -> None:
        self.key, self.fail = key, fail

    def _check(self) -> None:
        if self.fail:
            raise OSError(self.fail)

    def read(self) -> str:
        self._check()
        return self.key

    def write(self, key: str) -> None:
        self._check()
        self.key = key

    def delete(self) -> bool:
        self._check()
        had, self.key = bool(self.key), ""
        return had


def using(store):
    return mock.patch.object(keystore, "system_store", return_value=store)


class NotInTests(unittest.TestCase):
    def test_the_real_store_is_off_while_tests_run(self):
        self.assertIsNone(keystore.system_store())

    @unittest.skipUnless(sys.platform == "win32", "Windows only")
    def test_and_on_in_the_app(self):
        with mock.patch.object(keystore, "_under_test", return_value=False):
            self.assertIsInstance(keystore.system_store(), keystore.CredentialManager)


@unittest.skipUnless(sys.platform == "win32", "Windows structures")
class WindowsCalls(unittest.TestCase):
    """The structures handed to Windows, checked against a fake of its library."""

    def setUp(self):
        self.saved: dict[str, bytes] = {}
        self.kept: list = []
        self.freed = 0
        self.error = keystore._NOT_FOUND
        self.api = mock.Mock()
        self.api.CredWriteW.side_effect = self._write
        self.api.CredReadW.side_effect = self._read
        self.api.CredDeleteW.side_effect = self._delete
        self.api.CredFree.side_effect = self._free
        self.store = keystore.CredentialManager(
            api=self.api, last_error=lambda: self.error)

    def _write(self, ref, flags):
        c = ref._obj
        self.assertEqual((c.Type, c.Persist, flags), (1, 2, 0))   # generic, this machine only
        self.saved[c.TargetName] = ctypes.string_at(c.CredentialBlob, c.CredentialBlobSize)
        return 1

    def _read(self, target, kind, flags, out):
        if target not in self.saved:
            return 0
        blob = self.saved[target]
        buf = ctypes.create_string_buffer(blob, len(blob))
        cred = keystore._Credential(CredentialBlobSize=len(blob),
                                    CredentialBlob=ctypes.cast(buf, ctypes.c_void_p))
        self.kept += [buf, cred]
        out._obj.contents = cred
        return 1

    def _delete(self, target, kind, flags):
        return int(self.saved.pop(target, None) is not None)

    def _free(self, _):
        self.freed += 1

    def test_round_trip(self):
        self.assertEqual(self.store.read(), "")
        self.store.write(KEY)
        self.assertEqual(self.store.read(), KEY)
        self.assertEqual(self.freed, 1)
        self.assertTrue(self.store.delete())
        self.assertFalse(self.store.delete())

    def test_a_refusal_is_an_error_not_an_empty_key(self):
        self.error = 1312                       # no logon session
        with self.assertRaises(OSError):
            self.store.read()
        with self.assertRaises(OSError):
            self.store.delete()
        self.api.CredWriteW.side_effect = lambda *a: 0
        with self.assertRaises(OSError) as got:
            self.store.write(KEY)
        self.assertNotIn(KEY, str(got.exception))

    @unittest.skipUnless(ctypes.sizeof(ctypes.c_void_p) == 8, "64-bit layout")
    def test_the_structure_has_the_size_windows_expects(self):
        self.assertEqual(ctypes.sizeof(keystore._Credential), 80)


class WhichKey(unittest.TestCase):
    def find(self, inline="", store=None, env=""):
        with using(store), mock.patch.dict(os.environ, {ENV: env}):
            return keystore.find_key(inline, ENV)

    def test_order(self):
        self.assertEqual(self.find(KEY, FakeStore(OTHER), "e"), (KEY, keystore.CONFIG_FILE))
        self.assertEqual(self.find("", FakeStore(OTHER), "e"), (OTHER, keystore.CREDENTIALS))
        self.assertEqual(self.find("", FakeStore(), "e"), ("e", "$" + ENV))
        self.assertEqual(self.find("", None, "e"), ("e", "$" + ENV))
        self.assertEqual(self.find(), ("", ""))

    def test_a_sample_value_is_no_key(self):
        self.assertEqual(self.find("your-key", FakeStore(KEY))[0], KEY)

    def test_a_store_that_fails_is_reported_and_the_environment_still_works(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(self.find("", FakeStore(fail="locked"), "e")[0], "e")
        self.assertIn("locked", err.getvalue())

    def test_the_client_and_the_settings_page_agree(self):
        cfg = {"llm": {"api_key_env": ENV}}
        with using(FakeStore(KEY)):
            self.assertEqual(LLMConfig.from_config(cfg).resolve_key(), KEY)
            self.assertTrue(appconfig.key_is_set(cfg))
            self.assertEqual(appconfig.key_source(cfg), keystore.CREDENTIALS)
        with using(None):
            self.assertFalse(appconfig.key_is_set(cfg))


class Saving(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "config.json"

    def config(self, key: str) -> str:
        self.path.write_text(json.dumps({"llm": {"api_key": key, "model": "m"}, "own": 1}),
                             encoding="utf-8")
        return self.path.read_text(encoding="utf-8")

    def test_a_saved_key_never_reaches_the_file(self):
        store = FakeStore()
        with using(store):
            self.assertEqual(appconfig.save_key(KEY, config_path=self.path), "")
        self.assertEqual(store.key, KEY)
        self.assertFalse(self.path.exists())

    def test_saving_clears_the_old_key_which_would_otherwise_win(self):
        self.config(OTHER)
        with using(FakeStore()):
            appconfig.save_key(KEY, config_path=self.path)
        self.assertEqual(json.loads(self.path.read_text(encoding="utf-8")),
                         {"llm": {"api_key": "", "model": "m"}, "own": 1})

    def test_without_a_store_the_key_goes_to_the_file_and_that_is_said(self):
        for store in (None, FakeStore(fail="locked")):
            self.config(OTHER)
            with using(store):
                problem = appconfig.save_key(KEY, config_path=self.path)
            self.assertTrue(problem)
            self.assertNotIn(KEY, problem)
            self.assertEqual(json.loads(self.path.read_text(encoding="utf-8"))["llm"]["api_key"],
                             KEY)

    def test_a_store_that_does_not_give_the_key_back_is_not_trusted(self):
        store = FakeStore()
        store.write = lambda key: None
        self.config(KEY)
        with using(store):
            self.assertTrue(appconfig.move_key(config_path=self.path))
        self.assertIn(KEY, self.path.read_text(encoding="utf-8"))

    def test_an_unreadable_settings_file_stops_the_save_first(self):
        self.path.write_text("{broken", encoding="utf-8")
        store = FakeStore()
        with using(store), self.assertRaises(Exception):
            appconfig.save_key(KEY, config_path=self.path)
        self.assertEqual(store.key, "")

    def test_reading_never_rewrites_an_old_key(self):
        before = self.config(KEY)
        with using(FakeStore()):
            appconfig.key_source(json.loads(before))
            appconfig.update_llm({"model": "m"}, config_path=self.path)
        self.assertEqual(json.loads(self.path.read_text(encoding="utf-8")), json.loads(before))


class Command(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "config.json"
        patch = mock.patch("throughlog.config.CONFIG_PATH", self.path)
        patch.start()
        self.addCleanup(patch.stop)

    def run_key(self, action, store):
        out = io.StringIO()
        with using(store), contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = cli.main(["key", action])
        self.assertNotIn(KEY, out.getvalue())
        return code, out.getvalue()

    def write(self, key):
        self.path.write_text(json.dumps({"llm": {"api_key": key, "api_key_env": ENV}}),
                             encoding="utf-8")

    def test_move(self):
        self.write(KEY)
        store = FakeStore()
        code, _ = self.run_key("move", store)
        self.assertEqual((code, store.key), (0, KEY))
        self.assertNotIn(KEY, self.path.read_text(encoding="utf-8"))

    def test_move_without_a_store_changes_nothing(self):
        self.write(KEY)
        before = self.path.read_bytes()
        code, said = self.run_key("move", None)
        self.assertEqual(code, 1)
        self.assertIn("not available", said)
        self.assertEqual(self.path.read_bytes(), before)

    def test_move_with_nothing_to_move(self):
        self.write("")
        self.assertEqual(self.run_key("move", FakeStore())[0], 1)

    def test_status_names_the_place(self):
        self.write("")
        self.assertIn(keystore.CREDENTIALS, self.run_key("status", FakeStore(KEY))[1])
        self.assertIn("No model key", self.run_key("status", FakeStore())[1])

    def test_remove(self):
        self.write("")
        store = FakeStore(KEY)
        self.assertEqual(self.run_key("remove", store)[0], 0)
        self.assertEqual(store.key, "")


class SetupAndSettings(unittest.TestCase):
    """The two places a person types a key."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.path = self.dir / "config.json"
        self.path.write_text(json.dumps({"llm": {"api_key": "", "api_key_env": ENV}}),
                             encoding="utf-8")
        for patch in (mock.patch("throughlog.config.CONFIG_PATH", self.path),
                      mock.patch("throughlog.diskcrypt._shell_property", return_value=1)):
            patch.start()
            self.addCleanup(patch.stop)

    def post(self, store):
        httpd = server.make_server("127.0.0.1", 0, journal_dir=self.dir / "journal",
                                   data_dir_path=self.dir / "data", registry={}, projects=[],
                                   csrf_token="tok")
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        form = urllib.parse.urlencode({"_token": "tok", "model": "m", "api_key": KEY}).encode()
        with using(store), urllib.request.urlopen(
                f"http://127.0.0.1:{httpd.server_address[1]}/settings/llm", form,
                timeout=20) as resp:
            page = resp.read().decode("utf-8")
        self.assertNotIn(KEY, page)
        return page

    def test_settings(self):
        store = FakeStore()
        page = self.post(store)
        self.assertEqual(store.key, KEY)
        self.assertNotIn(KEY, self.path.read_text(encoding="utf-8"))
        self.assertIn("comes from " + keystore.CREDENTIALS, page)

    def test_settings_says_when_the_key_went_to_the_file(self):
        page = self.post(None)
        self.assertIn(KEY, self.path.read_text(encoding="utf-8"))
        self.assertIn(keystore.UNAVAILABLE, page)

    def setup_step(self, store):
        state = sf.SetupState(
            platform="windows", agent_tools=(), hooks_installed={}, project_count=0,
            key_set=False, nightly_at=None, autostart_on=False, capture_live=False)
        out = io.StringIO()
        with using(store), mock.patch.object(sf, "detect_state", return_value=state), \
                mock.patch.object(sf, "ask_text", return_value=KEY), \
                mock.patch.object(sys.stdin, "isatty", return_value=True, create=True), \
                contextlib.redirect_stdout(out):
            cli.main(["setup", "--key", "--no-hooks", "--no-init", "--no-nightly",
                      "--no-autostart", "--no-start"])
        self.assertNotIn(KEY, out.getvalue())
        return out.getvalue()

    def test_setup(self):
        store = FakeStore()
        self.assertIn("saved in " + keystore.CREDENTIALS, self.setup_step(store))
        self.assertEqual(store.key, KEY)
        self.assertNotIn(KEY, self.path.read_text(encoding="utf-8"))

    def test_setup_says_when_the_key_went_to_the_file(self):
        self.assertIn(keystore.UNAVAILABLE, self.setup_step(None))


if __name__ == "__main__":
    unittest.main()
