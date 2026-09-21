"""llm/catalog.py + config.cloud_input_budget_detail — the cloud window comes from the provider.

The "auto" budget used to be a guess from the model id, and the shipped default proved how
wrong that goes: `nvidia/nemotron-3-super-120b-a12b:free` is a 262,144-token model that the
`:free` suffix filed under 6,000. These tests pin the three rungs (config -> catalog -> tier)
and, above all, the two promises that make a network lookup safe to put near budget
resolution: **local mode never egresses**, and **resolution itself never opens a socket** —
only `ensure_model_catalog`, called once by a command already talking to a provider, does.

Offline throughout: every fetch goes through an injected opener, and every test that touches
the cache points `paths.data_dir` at a temp dir so a real `data/model_catalog.json` written
by a live run cannot change what the suite asserts.
"""
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from throughlog.config import (LOCAL_BUDGET_FRACTION, cloud_input_budget_detail,
                               ensure_model_catalog, synthesis_options_from)
from throughlog.llm import catalog

MODEL = "nvidia/nemotron-3-super-120b-a12b:free"
ENDPOINT = "https://openrouter.ai/api/v1/chat/completions"
BODY = {"data": [
    {"id": MODEL, "context_length": 262144, "top_provider": {"context_length": 262144}},
    # the endpoint accepts less than the weights support — the narrower number must win
    {"id": "vendor/narrow", "context_length": 1_000_000,
     "top_provider": {"context_length": 131072}},
    {"id": "vendor/no-top", "context_length": 32768, "top_provider": None},
    {"id": "vendor/zero", "context_length": 0},
    {"id": "", "context_length": 9999},
    "not-a-dict",
]}


class _Resp:
    def __init__(self, body: bytes) -> None:
        self._body = body

    def read(self) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc) -> None:
        return None


class FakeOpener:
    """Records every request; answers with a canned body or raises."""

    def __init__(self, body=BODY, *, raises: Exception | None = None) -> None:
        self.body = body
        self.raises = raises
        self.calls: list = []

    def __call__(self, req, timeout=None):
        self.calls.append(req)
        if self.raises is not None:
            raise self.raises
        return _Resp(json.dumps(self.body).encode("utf-8"))


def NeverOpen(*_a, **_k):
    raise AssertionError("opened a socket on a path that promised never to")


class _TmpData(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.data = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def cfg(self, **llm) -> dict:
        base = {"model": MODEL, "endpoint": ENDPOINT}
        base.update(llm)
        return {"llm": base, "paths": {"data_dir": str(self.data)}}


class ModelsUrl(unittest.TestCase):
    def test_the_chat_endpoint_becomes_the_model_list(self):
        self.assertEqual(catalog.models_url(ENDPOINT), "https://openrouter.ai/api/v1/models")
        self.assertEqual(catalog.models_url(ENDPOINT + "/"), "https://openrouter.ai/api/v1/models")

    def test_an_unrecognised_shape_is_never_guessed_at(self):
        """Inventing a URL would send a request to a path the user never configured."""
        for e in ("", None, "https://example.com/v1/generate", "http://localhost:11434"):
            with self.subTest(e=e):
                self.assertEqual(catalog.models_url(e), "")


class Parse(unittest.TestCase):
    def test_what_the_endpoint_accepts_wins_over_what_the_weights_support(self):
        got = catalog._parse(BODY)
        self.assertEqual(got[MODEL], 262144)
        self.assertEqual(got["vendor/narrow"], 131072)
        self.assertEqual(got["vendor/no-top"], 32768)

    def test_unusable_entries_are_dropped_not_zeroed(self):
        got = catalog._parse(BODY)
        self.assertNotIn("vendor/zero", got)
        self.assertNotIn("", got)
        self.assertEqual(len(got), 3)

    def test_a_malformed_body_is_empty_never_an_exception(self):
        for body in (None, [], "x", {"data": "nope"}, {"nodata": []}):
            with self.subTest(body=body):
                self.assertEqual(catalog._parse(body), {})


class Cache(_TmpData):
    def test_a_fresh_cache_is_read_back(self):
        catalog.write_cache(self.data, {MODEL: 262144}, now=1000.0)
        self.assertEqual(catalog.read_cache(self.data, now=1000.0 + 3600), {MODEL: 262144})

    def test_a_stale_cache_is_ignored(self):
        catalog.write_cache(self.data, {MODEL: 262144}, now=1000.0)
        self.assertIsNone(catalog.read_cache(self.data, now=1000.0 + catalog.CACHE_TTL_SEC + 1))

    def test_a_cache_from_the_future_is_ignored(self):
        """A clock that jumped backwards must not pin a stale catalog forever."""
        catalog.write_cache(self.data, {MODEL: 262144}, now=5000.0)
        self.assertIsNone(catalog.read_cache(self.data, now=1000.0))

    def test_a_corrupt_or_missing_cache_reads_as_absent(self):
        self.assertIsNone(catalog.read_cache(self.data))
        self.assertIsNone(catalog.read_cache(None))
        (self.data / catalog.CACHE_NAME).write_text("{not json", encoding="utf-8")
        self.assertIsNone(catalog.read_cache(self.data))

    def test_an_empty_catalog_is_never_written(self):
        """An empty write would read back as 'fresh and knows nothing' for a week."""
        catalog.write_cache(self.data, {}, now=1000.0)
        self.assertFalse((self.data / catalog.CACHE_NAME).exists())


class Fetch(unittest.TestCase):
    def test_no_key_is_ever_sent(self):
        op = FakeOpener()
        catalog.fetch("https://openrouter.ai/api/v1/models", opener=op)
        req = op.calls[0]
        self.assertEqual(req.get_method(), "GET")
        self.assertIsNone(req.get_header("Authorization"))
        self.assertIsNone(req.data)

    def test_any_failure_is_an_empty_answer(self):
        self.assertEqual(catalog.fetch("u", opener=FakeOpener(raises=OSError("down"))), {})
        self.assertEqual(catalog.fetch("", opener=NeverOpen), {})


class ContextWindow(_TmpData):
    def test_a_fetch_answers_and_is_cached_for_the_next_run(self):
        op = FakeOpener()
        self.assertEqual(catalog.context_window(MODEL, ENDPOINT, data_dir=self.data,
                                                opener=op, now=1000.0), (262144, "catalog"))
        self.assertEqual(len(op.calls), 1)
        # second call inside the TTL: answered from disk, no request
        self.assertEqual(catalog.context_window(MODEL, ENDPOINT, data_dir=self.data,
                                                opener=NeverOpen, now=2000.0),
                         (262144, "catalog"))

    def test_local_mode_never_egresses(self):
        """`mode=local` is an enforced no-egress promise, and a metadata GET is a packet."""
        self.assertEqual(catalog.context_window(MODEL, ENDPOINT, data_dir=self.data,
                                                mode="local", opener=NeverOpen),
                         (0, "unknown"))

    def test_allow_fetch_false_never_opens_a_socket(self):
        self.assertEqual(catalog.context_window(MODEL, ENDPOINT, data_dir=self.data,
                                                opener=NeverOpen, allow_fetch=False),
                         (0, "unknown"))

    def test_a_model_the_catalog_has_never_heard_of_is_unknown(self):
        self.assertEqual(catalog.context_window("vendor/brand-new", ENDPOINT, data_dir=self.data,
                                                opener=FakeOpener(), now=1000.0),
                         (0, "unknown"))

    def test_a_provider_that_cannot_answer_is_unknown(self):
        self.assertEqual(catalog.context_window(MODEL, ENDPOINT, data_dir=self.data,
                                                opener=FakeOpener(raises=OSError("down"))),
                         (0, "unknown"))
        self.assertFalse((self.data / catalog.CACHE_NAME).exists())


class BudgetRungs(_TmpData):
    def test_an_explicit_window_wins_and_asks_nobody(self):
        got = cloud_input_budget_detail(self.cfg(context_window=100_000),
                                        allow_fetch=True, opener=NeverOpen)
        self.assertEqual(got, (int(100_000 * LOCAL_BUDGET_FRACTION), "config"))

    def test_the_catalog_beats_the_name_guess(self):
        """The whole point: 262k, not the 6,000 a `:free` suffix used to buy."""
        got = ensure_model_catalog(self.cfg(), opener=FakeOpener())
        self.assertEqual(got, (int(262144 * LOCAL_BUDGET_FRACTION), "catalog"))

    def test_nothing_known_falls_back_to_the_tier_guess_unchanged(self):
        got = ensure_model_catalog(self.cfg(), opener=FakeOpener(raises=OSError("down")))
        self.assertEqual(got, (6000, "tier"))

    def test_budget_resolution_itself_never_opens_a_socket(self):
        """`"auto"` is resolved on every run and in every test; only `ensure_model_catalog`
        may refresh, so a cold cache resolves to the tier guess rather than fetching."""
        got = cloud_input_budget_detail(self.cfg(), opener=NeverOpen)
        self.assertEqual(got, (6000, "tier"))

    def test_auto_reads_a_warm_cache_without_fetching(self):
        catalog.write_cache(self.data, {MODEL: 262144})
        cfg = self.cfg()
        cfg["synthesis"] = {"entry_batch": "adaptive", "max_input_tokens": "auto"}
        self.assertEqual(synthesis_options_from(cfg).max_input_tokens,
                         int(262144 * LOCAL_BUDGET_FRACTION))

    def test_local_mode_budget_never_consults_the_catalog(self):
        catalog.write_cache(self.data, {MODEL: 262144})
        got = cloud_input_budget_detail(self.cfg(mode="local"), allow_fetch=True,
                                        opener=NeverOpen)
        self.assertEqual(got, (6000, "tier"))

    def test_junk_override_is_ignored_not_fatal(self):
        for junk in ("lots", -5, None, 0):
            with self.subTest(junk=junk):
                got = cloud_input_budget_detail(self.cfg(context_window=junk), opener=NeverOpen)
                self.assertEqual(got[1], "tier")

    def test_a_tiny_window_is_floored(self):
        self.assertEqual(cloud_input_budget_detail(self.cfg(context_window=100))[0], 512)


class WarnCloudWindow(_TmpData):
    def _run(self, cfg) -> str:
        from throughlog import cli
        buf = io.StringIO()
        with redirect_stdout(buf):
            cli._warn_cloud_window(cfg)
        return buf.getvalue()

    def test_names_the_window_and_where_it_came_from(self):
        catalog.write_cache(self.data, {MODEL: 262144})
        out = self._run(self.cfg())
        self.assertIn(str(int(262144 * LOCAL_BUDGET_FRACTION)), out)
        self.assertIn("catalog", out)

    def test_an_explicit_budget_is_not_second_guessed(self):
        cfg = self.cfg()
        cfg["synthesis"] = {"max_input_tokens": 8000}
        self.assertEqual(self._run(cfg), "")


if __name__ == "__main__":
    unittest.main()
