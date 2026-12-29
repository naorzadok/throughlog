"""A credential copied from an example is no credential."""
import json
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from throughlog.config import is_sample_value  # noqa: E402
from throughlog.llm.client import LLMConfig  # noqa: E402


class SampleValues(unittest.TestCase):
    def test_the_example_config_ships_no_usable_credential(self):
        cfg = json.loads((ROOT / "config.example.json").read_text(encoding="utf-8"))

        def walk(node, name=""):
            if isinstance(node, dict):
                for k, v in node.items():
                    self.assertFalse(is_sample_value(k), k)
                    walk(v, k)
            elif name in ("token", "api_key", "github_token", "slack_webhook", "tokens"):
                self.assertFalse(node, name)
        walk(cfg)

    def test_a_sample_key_is_refused(self):
        with mock.patch.dict(os.environ, {"OPENROUTER_API_KEY": ""}):
            cfg = LLMConfig.from_config({"llm": {"api_key": "CHANGE-ME-secret-token"}})
            self.assertEqual(cfg.resolve_key(), "")
            cfg = LLMConfig.from_config({"llm": {"api_key": "sk-or-v1-1234567890abcdefgh"}})
            self.assertEqual(cfg.resolve_key(), "sk-or-v1-1234567890abcdefgh")


if __name__ == "__main__":
    unittest.main()
