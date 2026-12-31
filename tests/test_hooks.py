import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from throughlog import cli, hooks


CMD = 'python "C:/repo/integrations/claude_code/tl_hook.py"'
CMD2 = 'python "C:/repo2/integrations/claude_code/tl_hook.py"'
CUR_CMD = 'python "C:/repo/integrations/cursor/tl_hook.py"'


def _old_cursor_settings() -> dict:
    """What an earlier version wrote to ``~/.cursor/hooks.json``, beside a hook of the
    user's own."""
    return {"version": 1, "hooks": {
        "beforeSubmitPrompt": [{"command": "other.py"}],
        "afterFileEdit": [{"command": CUR_CMD}],
        "stop": [{"command": CUR_CMD}]}}


class MergeClaudeCode(unittest.TestCase):
    def test_preserves_real_pretooluse_entry(self):
        # Shaped exactly like this machine's real ~/.claude/settings.json.
        settings = {
            "effortLevel": "medium",
            "hooks": {
                "PreToolUse": [
                    {"matcher": "Edit|Write|MultiEdit",
                     "hooks": [{"type": "command",
                                "command": "python3 C:/Users/dev/.claude/hooks/security_reminder_hook.py"}]}
                ]
            },
        }
        out = hooks.merge_claude_code(settings, CMD)
        self.assertEqual(out["effortLevel"], "medium")
        self.assertEqual(out["hooks"]["PreToolUse"],
                         settings["hooks"]["PreToolUse"])
        self.assertEqual(len(out["hooks"]["PostToolUse"]), 1)
        self.assertEqual(out["hooks"]["PostToolUse"][0]["matcher"],
                         "Edit|Write|MultiEdit")
        self.assertEqual(out["hooks"]["PostToolUse"][0]["hooks"][0]["command"], CMD)
        self.assertEqual(len(out["hooks"]["Stop"]), 1)
        self.assertEqual(out["hooks"]["Stop"][0]["hooks"][0]["command"], CMD)
        self.assertNotIn("matcher", out["hooks"]["Stop"][0])

    def test_idempotent_no_duplicates(self):
        out = hooks.merge_claude_code({}, CMD)
        out = hooks.merge_claude_code(out, CMD)
        self.assertEqual(len(out["hooks"]["PostToolUse"]), 1)
        self.assertEqual(len(out["hooks"]["Stop"]), 1)

    def test_replaces_stale_command_path(self):
        out = hooks.merge_claude_code({}, CMD)
        out = hooks.merge_claude_code(out, CMD2)
        self.assertEqual(len(out["hooks"]["PostToolUse"]), 1)
        self.assertEqual(out["hooks"]["PostToolUse"][0]["hooks"][0]["command"], CMD2)
        self.assertEqual(out["hooks"]["Stop"][0]["hooks"][0]["command"], CMD2)


class StripClaudeCode(unittest.TestCase):
    def test_removes_only_ours(self):
        settings = {
            "effortLevel": "medium",
            "hooks": {
                "PreToolUse": [
                    {"matcher": "Edit|Write|MultiEdit",
                     "hooks": [{"type": "command",
                                "command": "python3 C:/Users/dev/.claude/hooks/security_reminder_hook.py"}]}
                ]
            },
        }
        merged = hooks.merge_claude_code(settings, CMD)
        out = hooks.strip_claude_code(merged)
        self.assertEqual(out["effortLevel"], "medium")
        self.assertEqual(out["hooks"]["PreToolUse"], settings["hooks"]["PreToolUse"])
        self.assertNotIn("PostToolUse", out["hooks"])
        self.assertNotIn("Stop", out["hooks"])

    def test_drops_hooks_key_when_empty(self):
        out = hooks.merge_claude_code({}, CMD)
        out = hooks.strip_claude_code(out)
        self.assertNotIn("hooks", out)

    def test_keeps_hooks_key_when_others_remain(self):
        settings = {"hooks": {"PreToolUse": [{"hooks": [{"type": "command", "command": "x"}]}]}}
        merged = hooks.merge_claude_code(settings, CMD)
        out = hooks.strip_claude_code(merged)
        self.assertIn("hooks", out)
        self.assertIn("PreToolUse", out["hooks"])


class OldCursorHook(unittest.TestCase):
    """Cursor hooks are no longer installed; one installed earlier can still be found
    and removed."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        patch = mock.patch.object(hooks.Path, "home", return_value=self.home)
        patch.start()
        self.addCleanup(patch.stop)
        self.path = self.home / ".cursor" / "hooks.json"

    def _write_old(self):
        self.path.parent.mkdir(parents=True)
        self.path.write_text(json.dumps(_old_cursor_settings()), encoding="utf-8")

    def _tl(self, *argv) -> tuple[int, str]:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cli.main(list(argv))
        return code, out.getvalue()

    def test_disable_removes_only_ours(self):
        self._write_old()
        code, _ = self._tl("hook", "disable", "cursor")
        self.assertEqual(code, 0)
        left = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(left, {"version": 1,
                                "hooks": {"beforeSubmitPrompt": [{"command": "other.py"}]}})

    def test_strip_drops_an_emptied_hooks_key(self):
        only_ours = {"version": 1, "hooks": {"stop": [{"command": CUR_CMD}]}}
        self.assertEqual(hooks.strip_cursor(only_ours), {"version": 1})

    def test_status_still_finds_it_and_says_how_to_remove_it(self):
        self._write_old()
        code, out = self._tl("hook", "status", "cursor")
        self.assertEqual(code, 0)
        self.assertIn("installed at", out)
        self.assertIn("tl hook disable cursor", out)

    def test_enable_is_refused_and_writes_nothing(self):
        code, out = self._tl("hook", "enable", "cursor")
        self.assertEqual(code, 1)
        self.assertIn("no longer", out)
        self.assertFalse(self.path.exists())
        self.assertNotIn("cursor", hooks.TOOLS)


class Installed(unittest.TestCase):
    def test_claude_code_installed_flag(self):
        self.assertFalse(hooks._cc_installed({}))
        merged = hooks.merge_claude_code({}, CMD)
        self.assertTrue(hooks._cc_installed(merged))
        self.assertFalse(hooks._cc_installed(hooks.strip_claude_code(merged)))

    def test_cursor_installed_flag(self):
        self.assertFalse(hooks._cur_installed({}))
        old = _old_cursor_settings()
        self.assertTrue(hooks._cur_installed(old))
        self.assertFalse(hooks._cur_installed(hooks.strip_cursor(old)))


class HookCommand(unittest.TestCase):
    def test_quotes_both_path_components(self):
        cmd = hooks.hook_command("claude-code", python="C:/Program Files/Python/python.exe")
        self.assertTrue(cmd.startswith('"C:/Program Files/Python/python.exe"'))
        self.assertIn("tl_hook.py", cmd)

    def test_no_quotes_needed_for_simple_paths(self):
        with mock.patch.object(hooks.cfgmod, "BASE_DIR", Path("repo")):
            cmd = hooks.hook_command("claude-code", python="python")
        self.assertTrue(cmd.startswith("python "))
        self.assertNotIn('"', cmd)

    def test_runs_the_claude_code_script(self):
        cmd = hooks.hook_command("claude-code", python="python")
        self.assertIn("integrations/claude_code/tl_hook.py", cmd.replace("\\", "/"))


if __name__ == "__main__":
    unittest.main()
