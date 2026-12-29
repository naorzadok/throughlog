"""A connection that breaks mid-reply is a failed call, never a failed run.

`http.client.IncompleteRead` is neither a `URLError` nor an `OSError`, so it used to
escape the client's retry handling and end the whole synthesis run."""

from __future__ import annotations

import http.client
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from throughlog import synthesize as syn
from throughlog.llm.client import LLMClient, LLMConfig, LLMError
from throughlog.synthesize import SynthesisOptions
from tests.test_synthesize import PROJECTS, focus


class _Resp:
    def __init__(self, body=b"", error=None):
        self.body, self.error = body, error

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self, *a):
        if self.error:
            raise self.error
        return self.body


def _good(text="hello"):
    return _Resp(json.dumps({"choices": [{"message": {"content": text}}]}).encode())


def _cut():
    return _Resp(error=http.client.IncompleteRead(b'{"choices"'))


def _client(opener, **kw):
    cfg = LLMConfig(model="test/model", api_key="test-key",
                    api_key_env="SAL_UNUSED_ENV_XYZ", max_retries=3, **kw)
    return LLMClient(cfg, opener=opener, sleep=lambda _: None)


class DroppedConnection(unittest.TestCase):
    def test_a_cut_reply_is_retried(self):
        for error in (http.client.IncompleteRead(b"x"),
                      http.client.RemoteDisconnected("closed"),
                      http.client.BadStatusLine("")):
            with self.subTest(type(error).__name__):
                replies = [_Resp(error=error), _good()]
                client = _client(lambda *a, **k: replies.pop(0))
                self.assertEqual(client.chat("s", "u"), "hello")

    def test_it_moves_on_to_the_fallback_model(self):
        def opener(req, *a, **k):
            model = json.loads(req.data)["model"]
            return _good("from backup") if model == "test/backup" else _cut()
        client = _client(opener, model_fallback="test/backup")
        self.assertEqual(client.chat("s", "u"), "from backup")

    def test_always_failing_is_an_llm_error(self):
        with self.assertRaises(LLMError) as caught:
            _client(lambda *a, **k: _cut()).chat("s", "u")
        self.assertIn("network", str(caught.exception))

    def test_the_run_finishes_and_the_day_is_still_owed(self):
        out = Path(tempfile.mkdtemp(prefix="tl_dropped_"))
        self.addCleanup(shutil.rmtree, out, ignore_errors=True)
        syn.run([focus("logger editor", pid="logger")], PROJECTS, journal_dir=out,
                client=_client(lambda *a, **k: _cut()), today="2026-06-21",
                options=SynthesisOptions(write_entries=True))
        self.assertTrue((out / "project_logger" / "archive.md").exists())
        state = json.loads((out / syn.SYNTH_STATE_FILE).read_text(encoding="utf-8"))
        self.assertFalse((state.get("logger") or {}).get("entered_days"))


if __name__ == "__main__":
    unittest.main()
