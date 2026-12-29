"""The record of what was sent to a model: that something went, where, and what came of
it. Never the words."""

from __future__ import annotations

import io
import json
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from throughlog import cli, server, store  # noqa: E402
from throughlog.llm.client import LLMClient, LLMConfig, LLMError  # noqa: E402

PROMPT = "a phrase that must not be kept"
KEY = "sk-example-1234567890"


def config(**kw) -> LLMConfig:
    return LLMConfig(**{"api_key": KEY, "model": "first", "model_fallback": "",
                        "base_url": "https://models.example/v1", "max_retries": 1, **kw})


def reply(text: str) -> io.BytesIO:
    return io.BytesIO(json.dumps({
        "choices": [{"message": {"content": text}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 7, "completion_tokens": 3, "total_tokens": 10},
    }).encode())


class SendLog(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / store.DB_NAME

    def client(self, opener, **kw) -> LLMClient:
        return LLMClient(config(**kw), opener=opener, sleep=lambda _: None,
                         send_log=store.SendLog(self.path))

    def rows(self) -> list[dict]:
        with store.open_reader(self.path) as db:
            return db.model_sends()

    def test_a_reply_is_recorded_without_the_words(self) -> None:
        self.client(lambda req, timeout: reply("a private answer")).chat(
            "system", PROMPT, label="entry")
        row, = self.rows()
        self.assertEqual({k: row[k] for k in ("label", "model", "host", "attempts",
                                              "prompt_tokens", "completion_tokens", "result")},
                         {"label": "entry", "model": "first", "host": "models.example",
                          "attempts": 1, "prompt_tokens": 7, "completion_tokens": 3,
                          "result": "ok"})
        self.assertGreater(row["bytes"], len(PROMPT))
        raw = self.path.read_bytes()
        for secret in (PROMPT, "a private answer", KEY):
            self.assertNotIn(secret.encode(), raw)

    def test_the_row_exists_before_the_prompt_leaves(self) -> None:
        seen = []

        def opener(req, timeout):
            seen.append(self.rows()[-1]["result"])
            return reply("fine")

        self.client(opener).chat("s", PROMPT)
        self.assertEqual(seen, [store.NO_REPLY])

    def test_every_model_tried_gets_its_own_row(self) -> None:
        def opener(req, timeout):
            if json.loads(req.data)["model"] == "first":
                raise urllib.error.HTTPError(req.full_url, 429, "slow down", {},
                                             io.BytesIO(PROMPT.encode()))
            return reply("fine")

        self.client(opener, model_fallback="second", max_retries=2).chat("s", PROMPT)
        self.assertEqual([(r["model"], r["attempts"], r["result"]) for r in self.rows()],
                         [("first", 2, "HTTP 429"), ("second", 1, "ok")])
        # The provider's error text can repeat the prompt, so only its number is kept.
        self.assertNotIn(PROMPT.encode(), self.path.read_bytes())

    def test_a_dead_connection_is_named(self) -> None:
        def opener(req, timeout):
            raise urllib.error.URLError("no route")

        with self.assertRaises(LLMError):
            self.client(opener).chat("s", PROMPT)
        self.assertEqual([r["result"] for r in self.rows()], ["no connection"])

    def test_a_call_that_never_leaves_is_not_a_send(self) -> None:
        def opener(req, timeout):
            raise AssertionError("must not be called")

        with self.assertRaises(LLMError):
            self.client(opener, api_key="", api_key_env="TL_TEST_UNSET_KEY").chat("s", PROMPT)
        self.assertFalse(self.path.exists())

    def test_a_broken_database_does_not_stop_the_call(self) -> None:
        self.path.write_bytes(b"not a database" * 100)
        lines: list[str] = []
        client = LLMClient(config(), opener=lambda req, timeout: reply("fine"),
                           send_log=store.SendLog(self.path, log=lines.append))
        self.assertEqual(client.chat("s", PROMPT), "fine")
        self.assertEqual(client.chat("s", PROMPT), "fine")
        self.assertEqual(len(lines), 1)

    def test_the_app_supplies_one_and_a_library_caller_does_not(self) -> None:
        cfg = {"paths": {"data_dir": str(self.path.parent)},
               "llm": {"provider": "local", "local_model": "nano", "local_context": 8192}}
        for made in (cli.build_client(cfg, enable=True), server._llm_client(cfg)):
            self.assertEqual(made.send_log.path, self.path)
        self.assertIsNone(LLMClient(config()).send_log)


if __name__ == "__main__":
    unittest.main()
