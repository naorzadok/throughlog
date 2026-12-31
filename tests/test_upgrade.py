"""Settings files from every earlier stage must load, and be told what they lack.

The three files below are what ``config.example.json`` was before stage 0, at the end of
stage 0 and in stage 1, because an installed ``config.json`` starts as a copy of it.
"""
from __future__ import annotations

import contextlib
import copy
import io
import json
import os
import re
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from html.parser import HTMLParser
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from throughlog import appconfig, cli, hooks, keystore, retention, server, upgrade
from throughlog import config as cfgmod
from throughlog.llm.client import LLMConfig
from throughlog.safejson import UnreadableFile

BEFORE_STAGE_0 = json.loads("""{
  "llm": {
    "provider": "openrouter", "base_url": "https://openrouter.ai/api/v1",
    "model": "nvidia/nemotron-3-super-120b-a12b:free",
    "model_fallback": "qwen/qwen3-next-80b-a3b-instruct:free",
    "reasoning_effort": "", "api_key_env": "OPENROUTER_API_KEY", "api_key": "",
    "timeout_sec": 600, "max_retries": 3, "max_requests_per_min": 18,
    "circuit_breaker": false, "mode": "cloud",
    "local_endpoint": "http://127.0.0.1:8080", "local_model": "local",
    "local_context": 0, "local_timeout_sec": 1800
  },
  "capture": {
    "enable_git": true, "git_poll_sec": 30, "enable_shell": true,
    "shell_poll_sec": 2, "shell_coalesce_sec": 120
  },
  "privacy": {
    "allowlist_extra": [], "capture_diffs": false, "diff_digest": true,
    "commit_body": true, "diffstat": true, "diff_max_lines": 400,
    "diff_max_bytes": 65536, "ignore_globs": [], "clipboard_preview": true,
    "clipboard_preview_chars": 256, "deny_sensitive_apps": true, "app_denylist": []
  },
  "retention": {"enabled": true, "raw_days": 90, "sidecar_days": 90},
  "synthesis": {
    "write_entries": true, "entry_max_tokens": 1500, "entry_period": "month",
    "summary_cadence": "weekly", "entry_batch": "adaptive",
    "max_input_tokens": "auto", "max_batch_days": 7
  },
  "init": {"llm_enrich": false},
  "paths": {"data_dir": "data", "journal_dir": "journal"},
  "schedule": {"synthesize_at": ""},
  "report": {"slack_webhook": "", "github_token": ""},
  "integrations": {"github": {"token": ""}},
  "relay": {"tokens": {"CHANGE-ME-secret-token": "my-account"}},
  "sync": {"endpoint": "", "token": ""}
}""")

STAGE_0 = copy.deepcopy(BEFORE_STAGE_0)
STAGE_0["llm"].update(model_fallback="google/gemma-4-31b-it:free", reasoning_effort="low")
STAGE_0["synthesis"].update(entry_max_tokens=4000, run_window_days=3, catch_up_days=3,
                            skip_unchanged=True)

STAGE_1 = copy.deepcopy(STAGE_0)
for _key in ("capture_diffs", "clipboard_preview", "clipboard_preview_chars"):
    del STAGE_1["privacy"][_key]
del STAGE_1["relay"], STAGE_1["sync"], STAGE_1["integrations"]
STAGE_1["llm"].update(local_endpoint="http://127.0.0.1:11434", local_model="")
STAGE_1["retention"]["auto_delete_agreed"] = ""

# The first public release, before the privacy, capture and batching settings existed.
FIRST_RELEASE = {
    "llm": {"provider": "openrouter", "base_url": "https://openrouter.ai/api/v1",
            "model": "openai/gpt-oss-120b:free",
            "model_fallback": "qwen/qwen3-next-80b-a3b-instruct:free",
            "reasoning_effort": "", "api_key_env": "OPENROUTER_API_KEY", "api_key": "",
            "timeout_sec": 600, "max_retries": 3,
            "local_endpoint": "http://localhost:11434", "local_model": "llama3.1:8b"},
    "privacy": {"allowlist_extra": [], "capture_diffs": False, "diff_max_lines": 400,
                "diff_max_bytes": 65536, "ignore_globs": [], "clipboard_preview": False,
                "clipboard_preview_chars": 256},
    "synthesis": {"daily_journal": True, "journal_max_tokens": 1500,
                  "journal_period": "month", "summary_cadence": "weekly"},
    "paths": {"data_dir": "data", "diaries_dir": "diaries"},
}

RAISED = ["llm.model_fallback", "llm.reasoning_effort", "llm.local_endpoint",
          "synthesis.entry_max_tokens"]
REMOVED = ("relay", "sync", "privacy.capture_diffs", "privacy.clipboard_preview",
           "privacy.clipboard_preview_chars", "integrations.github")


def names(config) -> list[str]:
    return [d.name for d in upgrade.notice(config).offers]


class SettingsFile(unittest.TestCase):
    """A made-up config.json that everything in the app takes for the real one."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.path = self.tmp / "config.json"
        for target, value in (("CONFIG_PATH", self.path),
                              ("PROJECTS_PATH", self.tmp / "projects.json"),
                              ("data_dir", lambda cfg=None: self.tmp / "data")):
            patch = mock.patch.object(cfgmod, target, value)
            patch.start()
            self.addCleanup(patch.stop)
        home = mock.patch.object(hooks.Path, "home", return_value=self.tmp / "home")
        home.start()
        self.addCleanup(home.stop)

    def write(self, config) -> bytes:
        self.path.write_text(json.dumps(config), encoding="utf-8")
        return self.path.read_bytes()

    def saved(self):
        return json.loads(self.path.read_text(encoding="utf-8"))


class EveryStage(SettingsFile):
    def load_everything(self, config) -> None:
        config = {**config, "paths": {"data_dir": str(self.tmp / "data")}}
        before = self.write(config)
        loaded = cfgmod.load_config()
        self.assertTrue(LLMConfig.from_config(loaded).model)
        self.assertTrue(cfgmod.synthesis_options_from(loaded).write_entries)
        self.assertEqual(cfgmod.diff_policy_from(loaded, []).max_lines, 400)
        self.assertEqual(retention.policy_from(loaded).raw_days, 90)
        upgrade.current()
        self.assertEqual(self.path.read_bytes(), before)

    def test_all_of_them_load_and_loading_writes_nothing(self):
        for config in (FIRST_RELEASE, BEFORE_STAGE_0, STAGE_0, STAGE_1):
            self.load_everything(config)

    def test_before_stage_0_names_the_raised_defaults_and_the_removed_settings(self):
        self.assertEqual(names(BEFORE_STAGE_0), RAISED)
        for name in REMOVED:
            self.assertIn(name, upgrade.notice(BEFORE_STAGE_0).removed)

    def test_stage_0_names_the_removed_settings_and_the_old_server_address(self):
        self.assertEqual(names(STAGE_0), ["llm.local_endpoint"])
        for name in REMOVED:
            self.assertIn(name, upgrade.notice(STAGE_0).removed)

    def test_stage_1_has_nothing_to_be_told(self):
        self.assertFalse(upgrade.notice(STAGE_1))

    def test_the_first_release_names_everything_added_since(self):
        self.assertEqual(names(FIRST_RELEASE), [
            "llm.model", "llm.model_fallback", "llm.reasoning_effort",
            "llm.max_requests_per_min", "privacy.diff_digest", "privacy.commit_body",
            "privacy.diffstat", "synthesis.entry_max_tokens", "synthesis.entry_batch",
            "synthesis.max_input_tokens"])


class Versions(SettingsFile):
    def test_a_junk_version_loads_as_the_oldest_and_is_not_corrected(self):
        for junk in ("two", None, True, 1.0, -4, [1], {}):
            before = self.write({**BEFORE_STAGE_0, "settings_version": junk})
            self.assertEqual([d.name for d in upgrade.current().offers], RAISED, junk)
            self.assertEqual(self.path.read_bytes(), before)

    def test_a_newer_version_loads_and_survives_a_save(self):
        self.write({**BEFORE_STAGE_0, "settings_version": 99})
        self.assertFalse(upgrade.current())
        appconfig.update_init({"llm_enrich": False})
        upgrade.dismiss()
        self.assertEqual(self.saved()["settings_version"], 99)

    def test_a_later_default_is_offered_after_an_earlier_no(self):
        self.write(BEFORE_STAGE_0)
        upgrade.dismiss()
        later = upgrade.Default("privacy", "made_up", 7, upgrade.VERSION + 1, "x", absent=0)
        with mock.patch.object(upgrade, "DEFAULTS", upgrade.DEFAULTS + (later,)):
            self.assertEqual(names(self.saved()), ["privacy.made_up"])


class TheList(unittest.TestCase):
    """The list, the example file and the code have to agree, or the notice is wrong."""

    def setUp(self):
        self.example = json.loads((cfgmod.BASE_DIR / "config.example.json")
                                  .read_text(encoding="utf-8"))

    def test_the_example_file_has_these_values_and_this_version(self):
        self.assertEqual(self.example[upgrade.VERSION_KEY], upgrade.VERSION)
        for d in upgrade.DEFAULTS:
            self.assertEqual(self.example[d.section][d.key], d.value, d.name)
        unversioned = {k: v for k, v in self.example.items() if k != upgrade.VERSION_KEY}
        self.assertFalse(upgrade.notice(unversioned))

    def test_absent_is_what_the_code_does_without_the_key(self):
        opts, diff = cfgmod.synthesis_options_from({}), cfgmod.diff_policy_from({}, [])
        llm = LLMConfig.from_config({})
        sources = {"llm": llm, "privacy": diff, "synthesis": opts}
        for d in upgrade.DEFAULTS:
            if d.absent is not None:
                self.assertEqual(getattr(sources[d.section], d.key), d.absent, d.name)

    def test_no_default_can_agree_to_deletion_or_widen_what_is_seen(self):
        for section, key in (("retention", "auto_delete_agreed"), ("llm", "mode"),
                             ("llm", "api_key"), ("privacy", "allowlist_extra")):
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "config.json"
                path.write_text("{}", encoding="utf-8")
                with self.assertRaises(ValueError):
                    appconfig.apply_defaults({section: {key: "x"}}, config_path=path)
                self.assertEqual(path.read_text(encoding="utf-8"), "{}")

    def test_defaults_that_send_more_out_say_so(self):
        by_name = {d.name: d for d in upgrade.DEFAULTS}
        for name in ("privacy.commit_body", "privacy.diff_digest",
                     "synthesis.summary_cadence", "synthesis.entry_batch",
                     "synthesis.max_input_tokens"):
            self.assertIn("Sends more out", by_name[name].warning)


class Offering(unittest.TestCase):
    def test_a_value_the_user_set_is_not_offered(self):
        config = copy.deepcopy(BEFORE_STAGE_0)
        config["llm"].update(model_fallback="", reasoning_effort="high")
        config["synthesis"]["entry_max_tokens"] = 900
        config["privacy"]["commit_body"] = False
        self.assertEqual(names(config), ["llm.local_endpoint"])

    def test_the_old_server_address_is_offered_only_with_the_old_model_name(self):
        for model, endpoint, offered in (
                ("local", "http://127.0.0.1:8080", True),
                ("qwen2.5:3b", "http://127.0.0.1:8080", False),
                ("", "http://127.0.0.1:8080", False),
                ("local", "http://127.0.0.1:1234", False)):
            config = {"llm": {"local_endpoint": endpoint, "local_model": model}}
            self.assertEqual("llm.local_endpoint" in names(config), offered, config)
        self.assertNotIn("llm.local_endpoint", names({"llm": {"local_model": "local"}}))

    def test_a_missing_model_is_not_filled_in(self):
        self.assertNotIn("llm.model_fallback", names({"llm": {"mode": "hybrid"}}))

    def test_odd_shapes_are_not_errors(self):
        self.assertEqual(names({"llm": "x", "privacy": [], "synthesis": 3}), [])
        self.assertIn("privacy.commit_body", names({"privacy": None}))


class Applying(SettingsFile):
    def test_only_the_chosen_ones_are_written(self):
        self.write(BEFORE_STAGE_0)
        upgrade.apply(["synthesis.entry_max_tokens"])
        expected = copy.deepcopy(BEFORE_STAGE_0)
        expected["synthesis"]["entry_max_tokens"] = 4000
        self.assertEqual(self.saved(), expected)
        self.assertEqual(names(self.saved()), [n for n in RAISED if "entry_max" not in n])

    def test_a_missing_or_empty_section_is_created(self):
        self.write({"privacy": None})
        upgrade.apply(["privacy.commit_body", "synthesis.entry_batch"])
        self.assertEqual(self.saved(), {"privacy": {"commit_body": True},
                                        "synthesis": {"entry_batch": "adaptive",
                                                      "max_input_tokens": "auto"}})

    def test_batching_alone_never_sends_days_without_a_size_limit(self):
        # Without a budget, batching skips the shortening step and has no size limit.
        self.write(FIRST_RELEASE)
        chosen = upgrade.apply(["synthesis.entry_batch"])
        options = cfgmod.synthesis_options_from(self.saved())
        self.assertEqual(options.entry_batch, "adaptive")
        self.assertGreater(options.max_input_tokens, 0)
        self.assertIn("synthesis.max_input_tokens", upgrade.applied_message(chosen))
        batch = next(d for d in upgrade.DEFAULTS if d.name == "synthesis.entry_batch")
        self.assertIn("synthesis.max_input_tokens", batch.warning)

    def test_the_users_own_budget_is_never_changed_by_batching(self):
        for budget, offered in ((0, False), (None, False), ("junk", False),
                                (6000, True), ("auto", True)):
            self.write({"synthesis": {"max_input_tokens": budget}})
            with self.subTest(budget=budget):
                self.assertEqual("synthesis.entry_batch" in names(self.saved()), offered)
                if offered:
                    upgrade.apply(["synthesis.entry_batch"])
                    self.assertEqual(self.saved()["synthesis"]["max_input_tokens"], budget)
                else:
                    with self.assertRaises(ValueError):
                        upgrade.apply(["synthesis.entry_batch"])

    def test_after_the_last_one_going_back_is_not_answered_with_an_offer(self):
        config = {k: v for k, v in STAGE_1.items()}
        config["llm"] = {**STAGE_1["llm"], "reasoning_effort": ""}
        self.write(config)
        upgrade.apply(["llm.reasoning_effort"])
        appconfig.update_llm({"reasoning_effort": ""})
        self.assertFalse(upgrade.current())

    def test_a_value_set_since_the_page_was_opened_is_kept(self):
        config = copy.deepcopy(BEFORE_STAGE_0)
        config["synthesis"]["entry_max_tokens"] = 2500
        before = self.write(config)
        with self.assertRaises(ValueError):
            upgrade.apply(["llm.reasoning_effort", "synthesis.entry_max_tokens"])
        self.assertEqual(self.path.read_bytes(), before)

    def test_nothing_or_an_unknown_name_changes_nothing(self):
        before = self.write(BEFORE_STAGE_0)
        for chosen in ([], ["retention.auto_delete_agreed"], ["llm"]):
            with self.assertRaises(ValueError):
                upgrade.apply(chosen)
        self.assertEqual(self.path.read_bytes(), before)

    def test_applying_everything_does_not_agree_to_deletion(self):
        self.write(FIRST_RELEASE)
        upgrade.apply(names(FIRST_RELEASE))
        self.assertEqual(names(self.saved()), [])
        self.assertEqual(retention.policy_from(self.saved()).agreed, "")

    def test_dismissing_changes_no_setting_and_is_remembered(self):
        self.write(BEFORE_STAGE_0)
        upgrade.dismiss()
        self.assertEqual(self.saved(),
                         {**BEFORE_STAGE_0, "settings_version": upgrade.VERSION})
        self.assertFalse(upgrade.current())

    def test_an_unreadable_file_is_never_saved_over(self):
        self.path.write_text('{"llm": {', encoding="utf-8")
        self.assertFalse(upgrade.current())
        for act in (upgrade.dismiss, lambda: upgrade.apply(["llm.reasoning_effort"])):
            with self.assertRaises(UnreadableFile):
                act()
        self.assertEqual(self.path.read_text(encoding="utf-8"), '{"llm": {')

    def test_without_a_file_there_is_no_notice_and_none_is_made(self):
        self.assertFalse(upgrade.current())
        upgrade.dismiss()
        self.assertFalse(self.path.exists())


class Command(SettingsFile):
    def run_tl(self, *argv: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def test_another_command_names_them_until_dismissed(self):
        before = self.write(BEFORE_STAGE_0)
        with mock.patch.object(cli, "cmd_key", return_value=0):
            err = self.run_tl("key")[2]
            for name in (*RAISED, *REMOVED):
                self.assertIn(name, err)
            self.assertEqual(self.path.read_bytes(), before)
            self.assertEqual(self.run_tl("defaults", "dismiss")[0], 0)
            self.assertEqual(self.run_tl("key")[2], "")

    def test_the_list_explains_and_writes_nothing(self):
        before = self.write(FIRST_RELEASE)
        code, out, err = self.run_tl("defaults")
        self.assertEqual((code, err), (0, ""))
        for text in (*names(FIRST_RELEASE), "4000", "Sends more out",
                     "privacy.capture_diffs"):
            self.assertIn(text, out)
        self.assertEqual(self.path.read_bytes(), before)

    def test_apply_takes_names(self):
        self.write(BEFORE_STAGE_0)
        code, out, _ = self.run_tl("defaults", "apply", "llm.reasoning_effort")
        self.assertEqual(code, 0)
        self.assertIn("llm.reasoning_effort", out)
        self.assertEqual(self.saved()["llm"]["reasoning_effort"], "low")
        self.assertEqual(self.run_tl("defaults", "apply")[0], 1)
        self.assertEqual(self.run_tl("defaults", "apply", "made.up")[0], 1)

    def test_names_without_apply_are_refused_not_ignored(self):
        before = self.write(BEFORE_STAGE_0)
        self.assertEqual(self.run_tl("defaults", "dismiss", "llm.reasoning_effort")[0], 1)
        self.assertEqual(self.path.read_bytes(), before)


class OldCursorHookIsNamed(SettingsFile):
    """An installed Cursor hook points at a script that is gone, so it has to be said."""

    def hook(self, text: str | None = None) -> Path:
        path = self.tmp / "home" / ".cursor" / "hooks.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text if text is not None else json.dumps(
            {"version": 1, "hooks": {"stop": [{"command": "python tl_hook.py"}]}}),
            encoding="utf-8")
        return path

    def test_every_place_that_shows_the_notice_says_how_to_remove_it(self):
        self.write(STAGE_1)
        path = self.hook()
        before = path.read_bytes(), self.path.read_bytes()
        n = upgrade.current()
        self.assertTrue(n)
        for text in ("\n".join(upgrade.start_lines(n)), "\n".join(upgrade.text_lines(n, STAGE_1)),
                     upgrade.card_html(n, STAGE_1, "")):
            self.assertIn("tl hook disable cursor", text)
        self.assertIn("Cursor", n.line)
        self.assertNotIn("<button", upgrade.card_html(n, STAGE_1, ""))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(cli.main(["defaults"]), 0)
        self.assertIn("tl hook disable cursor", out.getvalue())
        self.assertEqual((path.read_bytes(), self.path.read_bytes()), before)

    def test_it_stays_after_a_dismiss_and_goes_once_the_hook_is_gone(self):
        self.write(BEFORE_STAGE_0)
        self.hook()
        upgrade.dismiss()
        self.assertIn("tl hook disable cursor", "\n".join(upgrade.start_lines(upgrade.current())))
        self.assertTrue(hooks.uninstall_hook("cursor")[0])
        self.assertFalse(upgrade.current())

    def test_it_is_said_without_a_settings_file(self):
        self.hook()
        self.assertTrue(upgrade.current())
        self.assertFalse(self.path.exists())

    def test_a_missing_or_unreadable_cursor_file_says_nothing(self):
        self.write(STAGE_1)
        self.assertFalse(upgrade.current())
        for text in ("{", "[]", '{"hooks": 3}', '{"hooks": {"stop": [3]}}'):
            self.hook(text)
            self.assertFalse(upgrade.current(), text)


class RunningDashboard(SettingsFile):

    def setUp(self):
        super().setUp()
        for owner, target, value in (
                (server, "automation_state", lambda: {}),
                (server, "local_settings_card", lambda *a, **k: ""),
                (server, "untracked_work", lambda *a, **k: []),
                # Asks the model server on this computer, if there is one.
                (cfgmod, "local_input_budget", lambda *a, **k: 6000)):
            patch = mock.patch.object(owner, target, value)
            patch.start()
            self.addCleanup(patch.stop)
        (self.tmp / "journal").mkdir()
        httpd = server.make_server("127.0.0.1", 0, journal_dir=self.tmp / "journal",
                                   data_dir_path=self.tmp / "data", registry={},
                                   projects=[], csrf_token="tok")
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        self.url = f"http://127.0.0.1:{httpd.server_address[1]}"

    def get(self, path: str) -> str:
        with urllib.request.urlopen(self.url + path, timeout=10) as r:
            return r.read().decode("utf-8")

    def post(self, path: str, *fields: tuple[str, str], token: str = "tok") -> tuple[int, str]:
        body = urllib.parse.urlencode([("_token", token), *fields]).encode()
        try:
            with urllib.request.urlopen(self.url + path, data=body, timeout=10) as r:
                return r.status, r.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            with exc:
                return exc.code, exc.read().decode("utf-8")


class Dashboard(RunningDashboard):
    """Real requests: someone who runs the app without a console sees only this."""

    def test_the_first_page_and_settings_show_it_and_write_nothing(self):
        before = self.write(BEFORE_STAGE_0)
        self.assertIn("4 new default settings are not active", self.get("/"))
        page = self.get("/settings")
        for name in (*RAISED, *REMOVED):
            self.assertIn(name, page)
        card = page[page.index('id="new-defaults"'):].split("</section>")[0]
        self.assertEqual(card.count('name="use"'), 4)
        self.assertNotIn("checked", card)
        self.assertEqual(self.path.read_bytes(), before)

    def test_only_ticked_ones_are_applied(self):
        self.write(BEFORE_STAGE_0)
        code, page = self.post("/settings/defaults", ("action", "apply"),
                               ("use", RAISED[1]), ("use", RAISED[3]))
        self.assertEqual(code, 200)
        self.assertIn("Now in use: llm.reasoning_effort, synthesis.entry_max_tokens", page)
        self.assertEqual(names(self.saved()), [RAISED[0], RAISED[2]])

    def test_dismissing_hides_it_everywhere(self):
        self.write(BEFORE_STAGE_0)
        self.assertEqual(self.post("/settings/defaults", ("action", "dismiss"))[0], 200)
        self.assertNotIn("not active", self.get("/"))
        self.assertNotIn("new-defaults", self.get("/settings"))

    def test_a_forged_or_unclear_post_changes_nothing(self):
        before = self.write(BEFORE_STAGE_0)
        self.assertEqual(self.post("/settings/defaults", ("action", "apply"),
                                   ("use", RAISED[1]), token="no")[0], 403)
        self.assertEqual(self.post("/settings/defaults", ("use", RAISED[1]))[0], 400)
        self.assertEqual(self.post("/settings/defaults", ("action", "apply"))[0], 400)
        self.assertEqual(self.path.read_bytes(), before)

    def test_a_failing_notice_does_not_break_a_page(self):
        self.write(BEFORE_STAGE_0)
        with mock.patch.object(upgrade, "notice", side_effect=RuntimeError("boom")), \
                mock.patch.object(upgrade, "card_html", side_effect=RuntimeError("boom")):
            self.assertIn("<h1>Overview</h1>", self.get("/"))
            self.assertIn("<h1>Settings</h1>", self.get("/settings"))

    def test_text_is_escaped(self):
        odd = upgrade.Default("llm", "x", "<b>", 1, "<script>", warning="<i>")
        page = upgrade.card_html(upgrade.Notice((odd,), "<u>"), {}, "")
        for tag in ("<b><i>", "<script>", "<i>", "<u>"):
            self.assertNotIn(tag, page)

    def test_the_forms_show_what_the_code_does_when_a_key_is_missing(self):
        def ticked(page: str, name: str) -> bool:
            return "checked" in re.search(f'<input [^>]*name="{name}"[^>]*>', page)[0]

        for config in (FIRST_RELEASE, {}):
            page = server.settings_html(config, [], token="t")
            self.assertFalse(ticked(page, "commit_body"))
            self.assertFalse(ticked(page, "diff_digest"))
            self.assertTrue(ticked(page, "skip_unchanged"))
            self.assertIn('<option value="0" selected>', page)


class _Forms(HTMLParser):
    """What a browser would send for each form on a page, if nobody touched it."""

    def __init__(self, page: str):
        super().__init__()
        self.forms: dict[str, dict[str, str]] = {}
        self._form: dict[str, str] | None = None
        self._select = self._area = ""
        self.feed(page)

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "form":
            self._form = self.forms[a.get("action", "")] = {}
        elif self._form is None:
            return
        elif tag == "input" and a.get("name") and (
                a.get("type") != "checkbox" or "checked" in a):
            self._form[a["name"]] = a.get("value") or ""
        elif tag == "select":
            self._select = a["name"]
        elif tag == "option" and ("selected" in a or self._select not in self._form):
            self._form[self._select] = a["value"]
        elif tag == "textarea":
            self._area = a["name"]
            self._form[self._area] = ""

    def handle_data(self, data):
        if self._area:
            self._form[self._area] += data

    def handle_endtag(self, tag):
        if tag == "form":
            self._form = None
        elif tag == "textarea":
            self._area = ""


class SavingAForm(RunningDashboard):
    """Each form sends every field, so saving one must not answer an offer by accident."""
    FORMS = ("llm", "privacy", "retention", "synthesis", "init")

    def save(self, form: str, **changed: str | None) -> None:
        """Send the form as the page shows it; None unticks a box."""
        fields = {**_Forms(self.get("/settings")).forms[f"/settings/{form}"], **changed}
        code, _ = self.post(f"/settings/{form}",
                            *((k, v) for k, v in fields.items()
                              if v is not None and k != "_token"))
        self.assertEqual(code, 200)

    def test_an_untouched_form_writes_no_setting_and_keeps_every_offer(self):
        files = {"first release": FIRST_RELEASE, "before stage 0": BEFORE_STAGE_0,
                 "stage 0": STAGE_0, "empty": {}, "local": {"llm": {"provider": "local"}}}
        for label, config in files.items():
            for form in self.FORMS:
                with self.subTest(file=label, form=form):
                    self.write(config)
                    self.save(form)
                    self.assertEqual(names(self.saved()), names(config))
                    self.assertEqual(self.saved(), config)

    def test_with_no_file_an_untouched_form_starts_one_with_the_shipped_defaults(self):
        example = json.loads((cfgmod.BASE_DIR / "config.example.json")
                             .read_text(encoding="utf-8"))
        for form in self.FORMS:
            with self.subTest(form=form):
                self.path.unlink(missing_ok=True)
                self.save(form)
                self.assertEqual(self.saved(), example)

    def test_looking_at_settings_with_no_file_makes_none(self):
        self.get("/settings")
        self.assertFalse(self.path.exists())

    def test_a_missing_setting_the_user_changes_is_saved(self):
        self.write(FIRST_RELEASE)
        self.save("privacy", commit_body="1", deny_sensitive_apps=None)
        self.save("synthesis", entry_batch="week", max_input_tokens="6000")
        self.save("llm", max_requests_per_min="5", mode="local")
        self.save("retention", raw_days="30", auto_delete="1")
        saved = self.saved()
        self.assertEqual(saved["privacy"], {**FIRST_RELEASE["privacy"], "commit_body": True,
                                            "deny_sensitive_apps": False})
        self.assertEqual(saved["synthesis"], {**FIRST_RELEASE["synthesis"],
                                              "entry_batch": "week",
                                              "max_input_tokens": 6000})
        self.assertEqual(saved["llm"], {**FIRST_RELEASE["llm"], "max_requests_per_min": 5,
                                        "mode": "local", "provider": "local"})
        self.assertEqual(saved["retention"]["raw_days"], 30)
        self.assertTrue(retention.policy_from(saved).agreed)

    def test_a_setting_in_the_file_can_go_back_to_what_the_code_does(self):
        self.write(STAGE_1)
        self.save("privacy", commit_body=None, diff_digest=None)
        self.save("synthesis", entry_batch="day", max_input_tokens="0",
                  summary_cadence="off")
        self.save("llm", max_requests_per_min="0", reasoning_effort="", model_fallback="")
        saved = self.saved()
        self.assertIs(saved["privacy"]["commit_body"], False)
        self.assertIs(saved["privacy"]["diff_digest"], False)
        self.assertEqual([saved["synthesis"][k] for k in
                          ("entry_batch", "max_input_tokens", "summary_cadence")],
                         ["day", 0, "off"])
        self.assertEqual([saved["llm"][k] for k in ("max_requests_per_min",
                          "reasoning_effort", "model_fallback")], [0, "", ""])
        self.assertNotIn("privacy.commit_body", names(saved))

    def test_leaving_the_cloud_is_written_even_when_only_the_provider_said_so(self):
        for before, mode in (({"provider": "local"}, "cloud"), ({}, "local")):
            self.write({"llm": before})
            self.save("llm", mode=mode)
            self.assertEqual(self.saved()["llm"]["mode"], mode)


class SavingAKey(RunningDashboard):
    """M9: the old copy in the file is erased, and the user is told."""
    OLD, NEW = "made-up-old-value", "made-up-new-value"

    def save(self, inline: str, problem: str = "") -> str:
        self.write({**STAGE_1, "llm": {**STAGE_1["llm"], "api_key": inline}})
        with mock.patch.object(keystore, "save", return_value=problem):
            code, page = self.post("/settings/llm", ("api_key", self.NEW),
                                   ("model", "made/up"))
        self.assertEqual(code, 200)
        self.assertNotIn(self.OLD, page)
        self.assertNotIn(self.NEW, page)
        return page

    def test_erasing_the_old_copy_is_said(self):
        self.assertIn(appconfig.OLD_KEY_ERASED, self.save(self.OLD))
        self.assertEqual(self.saved()["llm"]["api_key"], "")

    def test_nothing_is_claimed_when_there_was_no_old_copy_or_it_stayed(self):
        self.assertNotIn(appconfig.OLD_KEY_ERASED, self.save(""))
        self.assertNotIn(appconfig.OLD_KEY_ERASED, self.save(self.OLD, "it is locked"))


class Tray(SettingsFile):
    def test_the_menu_line_is_there_only_while_there_is_something_to_say(self):
        from throughlog import tray
        self.write(BEFORE_STAGE_0)
        self.assertIn("4 new default settings", tray.upgrade_line())
        upgrade.dismiss()
        self.assertEqual(tray.upgrade_line(), "")


if __name__ == "__main__":
    unittest.main()
