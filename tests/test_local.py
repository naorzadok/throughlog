"""Local-backend tests — the no-key, in-machine LLM path (client wiring + `tl local` core +
dashboard model management). All offline: a fake `opener` stands in for Hugging Face / Ollama /
the model server, so nothing here touches the network."""

import io
import json
import os
import sys
import time
import unittest
import urllib.error
from pathlib import Path
from tempfile import TemporaryDirectory

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from throughlog.llm.client import LLMConfig, LLMClient, LLMError
from throughlog.llm import local as L
from throughlog import server as S


# --------------------------------------------------------------------------- #
# Fake HTTP plumbing
# --------------------------------------------------------------------------- #
class _Resp:
    def __init__(self, body: bytes, headers: dict | None = None, status: int = 200):
        self._b = body
        self.headers = headers or {}
        self.status = status

    def read(self, n: int = -1) -> bytes:
        if n is None or n < 0:
            b, self._b = self._b, b""
            return b
        b, self._b = self._b[:n], self._b[n:]
        return b

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _chat_opener(capture: list | None = None, reply: str = "pong", *,
                 context_length: int = 0):
    """A fake urlopen for a model server: records every request, echoes a chat reply, and
    answers the context probe. Non-chat, non-probe URLs 404 — the same way llama.cpp's
    server (which has no ``/api/show``) really behaves, so the probe's fallback is exercised
    rather than papered over."""
    body = json.dumps({"choices": [{"message": {"content": reply}}]}).encode()

    def opener(req, timeout=None):
        if capture is not None:
            capture.append({
                "url": req.full_url,
                "headers": {k.lower(): v for k, v in req.header_items()},
                "body": json.loads(req.data.decode()) if req.data else None,
            })
        if req.full_url.endswith("/api/show"):
            if not context_length:
                raise urllib.error.HTTPError(req.full_url, 404, "no", {}, None)  # type: ignore[arg-type]
            return _Resp(json.dumps(
                {"model_info": {"llama.context_length": context_length}}).encode())
        return _Resp(body)
    return opener


def _chats(capture: list) -> list[dict]:
    """Just the chat requests from a capture log (the context probe is infrastructure)."""
    return [c for c in capture if c["url"].endswith("/chat/completions")]


def _cfg(**llm) -> dict:
    return {"llm": llm}


# --------------------------------------------------------------------------- #
# Client wiring
# --------------------------------------------------------------------------- #
class LocalClientWiring(unittest.TestCase):
    def test_provider_local_reads_endpoint_model_and_zeroes_pacing(self):
        c = LLMConfig.from_config(_cfg(provider="local",
                                       local_endpoint="http://localhost:11434",
                                       local_model="nano", max_requests_per_min=18))
        self.assertTrue(c.is_local)
        self.assertEqual(c.local_model, "nano")
        self.assertEqual(c.max_requests_per_min, 0)          # pacing disabled for local

    def test_loopback_base_url_is_local(self):
        self.assertTrue(LLMConfig.from_config(_cfg(base_url="http://127.0.0.1:1234/v1")).is_local)
        self.assertTrue(LLMConfig.from_config(_cfg(base_url="http://localhost:8080/v1")).is_local)
        self.assertFalse(LLMConfig.from_config(_cfg(base_url="https://openrouter.ai/api/v1")).is_local)

    def test_local_target_keyless_no_referer_and_v1_normalized(self):
        cap = []
        c = LLMClient(LLMConfig.from_config(_cfg(provider="local",
                                                 local_endpoint="http://localhost:11434",
                                                 local_model="nano")),
                      opener=_chat_opener(cap), sleep=lambda _: None)
        self.assertEqual(c.chat("s", "u"), "pong")
        sent = _chats(cap)[0]
        self.assertEqual(sent["url"], "http://localhost:11434/v1/chat/completions")
        self.assertEqual(sent["body"]["model"], "nano")
        self.assertEqual(sent["headers"]["authorization"], "Bearer sk-local")
        self.assertNotIn("http-referer", sent["headers"])     # OpenRouter attribution dropped

    def test_cloud_wire_keeps_referer_and_real_key(self):
        cap = []
        c = LLMClient(LLMConfig.from_config(_cfg(model="m", api_key="real-key")),
                      opener=_chat_opener(cap), sleep=lambda _: None)
        c.chat("s", "u")
        self.assertEqual(cap[0]["headers"]["authorization"], "Bearer real-key")
        self.assertIn("http-referer", cap[0]["headers"])      # unchanged for openrouter

    def test_cloud_requires_key_local_does_not(self):
        with self.assertRaises(LLMError):
            LLMClient(LLMConfig.from_config(_cfg(model="m")),   # cloud, no key
                      opener=_chat_opener(), sleep=lambda _: None).chat("s", "u")
        # local, no key -> fine
        out = LLMClient(LLMConfig.from_config(_cfg(provider="local", local_model="nano")),
                        opener=_chat_opener(), sleep=lambda _: None).chat("s", "u")
        self.assertEqual(out, "pong")

    def test_hybrid_local_primary_cloud_fallback_when_EXPLICITLY_chosen(self):
        seen = []
        good = json.dumps({"choices": [{"message": {"content": "cloud"}}]}).encode()

        def opener(req, timeout=None):
            seen.append(req.full_url)
            if "11434" in req.full_url:               # local primary is down
                raise urllib.error.URLError("refused")
            return _Resp(good)

        c = LLMClient(LLMConfig.from_config(_cfg(
            mode="hybrid",                            # <- the deliberate opt-in
            provider="local", local_endpoint="http://localhost:11434", local_model="nano",
            model_fallback="cloud/model", api_key="k", base_url="https://openrouter.ai/api/v1")),
            opener=opener, sleep=lambda _: None)
        self.assertEqual(c.chat("s", "u"), "cloud")
        self.assertIn("11434", seen[0])               # tried local first
        self.assertIn("openrouter.ai", seen[-1])      # fell back to cloud
        self.assertTrue(c.calls[-1].fallback_used)

    def test_local_mode_NEVER_falls_back_to_cloud(self):
        """The privacy guarantee. Same config as the hybrid test — a resolvable key and a
        cloud model_fallback both present — but without an explicit `mode: hybrid` the cloud
        hop must not exist. This is the inversion of the behaviour shipped in PR #2, where
        leftover cloud config silently re-opened egress under a "local" label."""
        seen = []

        def opener(req, timeout=None):
            seen.append(req.full_url)
            raise urllib.error.URLError("refused")    # local is down; nothing may replace it

        cfg = LLMConfig.from_config(_cfg(
            provider="local", local_endpoint="http://127.0.0.1:8080", local_model="nano",
            model_fallback="cloud/model", api_key="k", base_url="https://openrouter.ai/api/v1"))
        self.assertEqual(cfg.mode, "local")           # derived, not hybrid
        c = LLMClient(cfg, opener=opener, sleep=lambda _: None)
        self.assertEqual(len(c._targets()), 1)
        with self.assertRaises(LLMError):             # degrades instead of egressing
            c.chat("s", "u")
        self.assertTrue(seen, "expected the local endpoint to be tried")
        for url in seen:
            self.assertNotIn("openrouter.ai", url)
        self.assertFalse(c.metrics_summary()["egressed"])

    def test_local_mode_refuses_a_non_loopback_endpoint(self):
        """`mode: local` pointed at a remote host must be refused before the send, not
        quietly honoured — otherwise "local" is a label anyone can misapply."""
        sent = []
        cfg = LLMConfig.from_config(_cfg(
            mode="local", local_endpoint="https://not-my-machine.example.com",
            local_model="nano"))
        self.assertFalse(cfg.is_local)                # honest: this is NOT in-machine
        self.assertTrue(cfg.local_only)               # ...but the user asked for local-only
        self.assertIn("not this machine", cfg.endpoint_problem())
        c = LLMClient(cfg, opener=_chat_opener(sent), sleep=lambda _: None)
        with self.assertRaises(LLMError) as ctx:
            c.chat("s", "u")
        self.assertIn("local-only", str(ctx.exception))
        self.assertEqual(sent, [], "nothing may reach the wire")

    def test_pure_local_has_no_cloud_fallback_without_key(self):
        c = LLMClient(LLMConfig.from_config(_cfg(provider="local", local_model="nano",
                                                 model_fallback="cloud/model")))
        targets = c._targets()
        self.assertEqual(len(targets), 1)             # no key -> no cloud fallback target
        self.assertTrue(targets[0].is_local)

    def test_explicit_mode_overrides_legacy_provider(self):
        self.assertEqual(LLMConfig.from_config(_cfg(provider="local")).mode, "local")
        self.assertEqual(LLMConfig.from_config(_cfg(provider="openrouter")).mode, "cloud")
        self.assertEqual(LLMConfig.from_config(_cfg(mode="hybrid", provider="local")).mode,
                         "hybrid")
        self.assertEqual(LLMConfig.from_config(_cfg(mode="junk")).mode, "cloud")  # bad -> safe

    def test_zero_address_is_not_loopback(self):
        """0.0.0.0 is a bind address meaning "every interface"; as a destination it must not
        be blessed as in-machine (that server is reachable from the whole LAN)."""
        self.assertFalse(LLMConfig.from_config(_cfg(base_url="http://0.0.0.0:8080/v1")).is_local)

    def test_metrics_record_the_host_that_answered(self):
        c = LLMClient(LLMConfig.from_config(_cfg(provider="local", local_model="nano",
                                                 local_endpoint="http://127.0.0.1:8080")),
                      opener=_chat_opener(), sleep=lambda _: None)
        c.chat("s", "u")
        self.assertEqual(c.calls[-1].target_host, "127.0.0.1")
        self.assertEqual(c.metrics_summary()["hosts"], ["127.0.0.1"])
        self.assertFalse(c.metrics_summary()["egressed"])


class ContextWindow(unittest.TestCase):
    """The window contract. The first cut of this backend never established it: llama.cpp
    ran at its own 2048 default while real prompts measured ~2.3k tokens before a 1.5k reply,
    so every Phase-2 call overflowed — and because llama.cpp truncates the *reply* silently,
    the journal simply came out looking like a keyless run."""

    def test_serve_command_always_passes_n_ctx(self):
        cmd = L.serve_command("m.gguf")
        self.assertIn("--n_ctx", cmd)
        self.assertEqual(cmd[cmd.index("--n_ctx") + 1], str(L.DEFAULT_N_CTX))
        self.assertGreater(L.DEFAULT_N_CTX, 2048, "must beat llama.cpp's own default")
        self.assertEqual(L.serve_command("m.gguf", n_ctx=4096)[-1], "4096")

    def test_n_threads_is_a_passthrough_not_a_default(self):
        self.assertNotIn("--n_threads", L.serve_command("m.gguf"))
        cmd = L.serve_command("m.gguf", n_threads=10)
        self.assertEqual(cmd[cmd.index("--n_threads") + 1], "10")

    def test_ram_warning_only_when_it_will_not_fit(self):
        self.assertEqual(L.ram_warning(8192, 2.8, total_gb=32.0), "")
        warn = L.ram_warning(32768, 14.0, total_gb=16.0)
        self.assertIn("16.0 GB RAM", warn)
        self.assertEqual(L.ram_warning(8192, 0.0, total_gb=8.0), "")   # unknown size -> quiet

    def test_probe_context_reads_our_own_launch(self):
        with TemporaryDirectory() as td:
            p = Path(td) / ".serve_status.json"
            L.write_serve_status({"pid": os.getpid(), "endpoint": "http://127.0.0.1:8080",
                                  "n_ctx": 8192}, p)
            self.assertEqual(
                L.probe_context("http://127.0.0.1:8080/v1", status_path=p), 8192)
            # a different endpoint must not inherit that window
            self.assertEqual(
                L.probe_context("http://127.0.0.1:9999/v1", status_path=p,
                                opener=_chat_opener()), 0)

    def test_probe_context_reads_ollama(self):
        with TemporaryDirectory() as td:
            self.assertEqual(
                L.probe_context("http://127.0.0.1:11434/v1", "qwen3:4b",
                                opener=_chat_opener(context_length=40960),
                                status_path=Path(td) / "none.json"), 40960)

    def test_resolve_context_falls_back_low_never_high(self):
        with TemporaryDirectory() as td:
            none = Path(td) / "none.json"
            self.assertEqual(L.resolve_context("http://127.0.0.1:8080", opener=_chat_opener(),
                                               status_path=none), L.CONSERVATIVE_N_CTX)
            self.assertEqual(L.resolve_context("http://127.0.0.1:8080", override=16384,
                                               opener=_chat_opener(), status_path=none), 16384)

    def test_an_assumed_window_is_reported_as_assumed(self):
        """A bare llama.cpp server cannot report its window, so we guess low — and the guess
        has to be visible, or a user silently runs an 8192 server at a quarter capacity."""
        with TemporaryDirectory() as td:
            none = Path(td) / "none.json"
            self.assertEqual(
                L.resolve_context_detail("http://127.0.0.1:8080", opener=_chat_opener(),
                                         status_path=none),
                (L.CONSERVATIVE_N_CTX, "assumed"))
            self.assertEqual(
                L.resolve_context_detail("http://127.0.0.1:8080", override=16384,
                                         opener=_chat_opener(), status_path=none),
                (16384, "config"))
            self.assertEqual(
                L.resolve_context_detail("http://127.0.0.1:11434/v1", "qwen3:4b",
                                         opener=_chat_opener(context_length=40960),
                                         status_path=none),
                (40960, "server"))

    def test_max_tokens_clamped_so_prompt_plus_reply_fits(self):
        cap = []
        c = LLMClient(LLMConfig.from_config(_cfg(
            mode="local", local_endpoint="http://127.0.0.1:8080", local_model="nano",
            local_context=2048)), opener=_chat_opener(cap), sleep=lambda _: None)
        c.chat("s", "x" * 4000, max_tokens=1500)       # ~1000-token prompt
        body = _chats(cap)[0]["body"]
        self.assertLess(body["max_tokens"], 1500, "must shrink to fit the window")
        prompt = sum(len(m["content"]) // 4 for m in body["messages"])
        self.assertLessEqual(prompt + body["max_tokens"], 2048)

    def test_cloud_max_tokens_is_never_touched(self):
        cap = []
        c = LLMClient(LLMConfig.from_config(_cfg(model="m", api_key="k")),
                      opener=_chat_opener(cap), sleep=lambda _: None)
        c.chat("s", "x" * 40000, max_tokens=1500)
        self.assertEqual(_chats(cap)[0]["body"]["max_tokens"], 1500)

    def test_auto_input_budget_derives_from_the_local_window(self):
        """It used to size the budget from `llm.model` — the *cloud* model — even when every
        prompt was going to a 2048-token local server."""
        from throughlog.config import _resolve_input_budget, LOCAL_BUDGET_FRACTION
        self.assertEqual(
            _resolve_input_budget("auto", {"llm": {"mode": "local", "local_context": 8192,
                                                   "local_endpoint": "http://127.0.0.1:8080"}}),
            int(8192 * LOCAL_BUDGET_FRACTION))
        # cloud is unchanged: the budget still comes from the model tier
        self.assertEqual(_resolve_input_budget("auto", {"llm": {"model": "some/model:free"}}),
                         6000)

    def test_the_budget_leaves_room_for_the_estimator_being_wrong(self):
        """The budget is denominated in est_tokens (len//4), which a real tokenizer beats by
        ~1.43x on our path-heavy event lines (measured, see LOCAL_BUDGET_FRACTION). Half a
        window has to survive that bias *and* still fit a full-size reply, or an over-window
        400 comes back and the day degrades to the deterministic archive."""
        from throughlog.config import _resolve_input_budget
        window, reply, measured_bias = 8192, 1500, 1.43
        budget = _resolve_input_budget(
            "auto", {"llm": {"mode": "local", "local_context": window,
                             "local_endpoint": "http://127.0.0.1:8080"}})
        self.assertLessEqual(budget * measured_bias + reply, window)


class AnExplicitBudgetStillHasToFitTheWindow(unittest.TestCase):
    """LOCAL_BUDGET_FRACTION only ever applied to `max_input_tokens: "auto"`. A hand-set
    integer went through untouched, so it could name a prompt the server rejects outright —
    and _fit_tokens cannot rescue that, because it clamps the reply and the prompt is what
    overflows. The budget is capped instead."""

    LOCAL = {"mode": "local", "local_context": 8192,
             "local_endpoint": "http://127.0.0.1:8080"}

    def test_an_oversized_explicit_budget_is_capped(self):
        from throughlog.config import _resolve_input_budget, local_input_budget
        cfg = {"llm": dict(self.LOCAL)}
        self.assertEqual(_resolve_input_budget(6000, cfg), local_input_budget(cfg))

    def test_the_string_form_is_capped_too(self):
        """Config written by hand says "6000"; the dashboard writes an int. Same wall."""
        from throughlog.config import _resolve_input_budget, local_input_budget
        cfg = {"llm": dict(self.LOCAL)}
        self.assertEqual(_resolve_input_budget(" 6000 ", cfg), local_input_budget(cfg))

    def test_a_budget_that_already_fits_is_left_alone(self):
        """The cap only shrinks. Asking for less detail than the window allows is a real
        preference — usually "make each call faster" — and must be honoured."""
        from throughlog.config import _resolve_input_budget
        self.assertEqual(_resolve_input_budget(1200, {"llm": dict(self.LOCAL)}), 1200)

    def test_hybrid_is_capped_to_the_local_hop(self):
        """In hybrid the local server is the *primary*. Sizing prompts for the cloud fallback
        would mean the primary 400s on every call and the fallback does all the work — which
        is the opposite of what choosing hybrid asks for."""
        from throughlog.config import _resolve_input_budget, local_input_budget
        cfg = {"llm": dict(self.LOCAL, mode="hybrid", model="some/model", api_key="k")}
        self.assertEqual(_resolve_input_budget(6000, cfg), local_input_budget(cfg))

    def test_cloud_budgets_are_byte_identical(self):
        """Including the pre-existing asymmetry on negatives — the int path floors at 0, the
        string path does not. Pinned as-is rather than tidied: both mean "unbounded" to every
        consumer, and changing either is a behaviour change that does not belong here."""
        from throughlog.config import _resolve_input_budget
        expected = {6000: 6000, "6000": 6000, 200000: 200000, 0: 0,
                    -5: 0, "-5": -5, "nonsense": 0, None: 0}
        for raw, want in expected.items():
            with self.subTest(raw=raw):
                self.assertEqual(_resolve_input_budget(raw, {"llm": {"model": "x/y:free"}}),
                                 want)

    def test_the_legacy_condense_path_is_untouched(self):
        """0 means "no budget, use the old condense path". Capping it to a positive local
        window would silently switch a local user onto chunking they never asked for."""
        from throughlog.config import _resolve_input_budget
        self.assertEqual(_resolve_input_budget(0, {"llm": dict(self.LOCAL)}), 0)

    def test_the_preflight_names_the_number_it_overrode(self):
        """Shrinking a number the user typed, silently, sends them hunting in the wrong place
        when the entries come back thin."""
        import io, contextlib
        from throughlog import cli
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            cli._warn_budget_capped({"llm": dict(self.LOCAL),
                                     "synthesis": {"max_input_tokens": 6000}})
        out = buf.getvalue()
        self.assertIn("6000", out)
        self.assertIn("4096", out)                       # 8192 * LOCAL_BUDGET_FRACTION

    def test_the_preflight_stays_quiet_when_nothing_was_overridden(self):
        import io, contextlib
        from throughlog import cli
        for syn in ({"max_input_tokens": "auto"}, {"max_input_tokens": 1200}, {}):
            with self.subTest(syn=syn):
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    cli._warn_budget_capped({"llm": dict(self.LOCAL), "synthesis": syn})
                self.assertEqual(buf.getvalue(), "")


class ReplyHygieneAndRetry(unittest.TestCase):
    def test_think_block_stripped_from_every_reply(self):
        """Small local models think out loud. categorize.py tolerated it while hunting for
        JSON; the prose callers did not, so reasoning landed verbatim in overview.md."""
        c = LLMClient(LLMConfig.from_config(_cfg(provider="local", local_model="nano")),
                      opener=_chat_opener(reply="<think>weighing it up</think>\nShipped auth."),
                      sleep=lambda _: None)
        self.assertEqual(c.chat("s", "u"), "Shipped auth.")

    def test_think_only_reply_does_not_become_empty(self):
        from throughlog.llm.client import strip_reasoning
        self.assertEqual(strip_reasoning("<think>all of it</think>"), "all of it")
        self.assertEqual(strip_reasoning("<think>cut off mid-thou"), "cut off mid-thou")
        self.assertEqual(strip_reasoning("plain"), "plain")

    def test_a_finished_reasoning_only_reply_is_still_the_answer(self):
        """The gpt-oss shape: nothing in `content`, the whole answer in `reasoning`, and the
        model stopped because it was done. That tolerance is why this fallback exists."""
        from throughlog.llm.client import _extract_content
        self.assertEqual(
            _extract_content({"choices": [{"finish_reason": "stop",
                                           "message": {"content": "",
                                                       "reasoning": "Shipped auth."}}]}),
            "Shipped auth.")

    def test_a_truncated_reasoning_only_reply_is_not_treated_as_the_answer(self):
        """A reasoning model on a long prompt with a small max_tokens burns the budget
        thinking and never starts the answer. Handing that back put "We need to write a
        detailed entry for 2026-08-09" into five days of entries/ — worse than the
        deterministic archive, which is at least honest about being raw."""
        from throughlog.llm.client import _extract_content, _Retryable
        with self.assertRaises(_Retryable):
            _extract_content({"choices": [{
                "finish_reason": "length",
                "message": {"content": "",
                            "reasoning": "We need to write a detailed entry for 2026-08-09"
                                         " based on the activity log provided. Let's st"}}]})

    def test_truncation_is_read_from_either_finish_reason_field(self):
        """OpenRouter normalizes `finish_reason` but also passes the upstream provider's
        verdict through as `native_finish_reason`; either one saying so is enough."""
        from throughlog.llm.client import _was_truncated
        self.assertTrue(_was_truncated({"finish_reason": "length"}))
        self.assertTrue(_was_truncated({"native_finish_reason": "MAX_TOKENS"}))
        self.assertFalse(_was_truncated({"finish_reason": "stop"}))
        self.assertFalse(_was_truncated({}))             # absent -> assume it finished
        self.assertFalse(_was_truncated(None))

    def test_truncation_never_discards_real_content(self):
        """The guard is about the *reasoning* fallback only. A truncated reply that did
        write prose is a short entry, not a failed one — dropping it would delete work the
        model actually did, and the caller has no way to get it back."""
        from throughlog.llm.client import _extract_content
        self.assertEqual(
            _extract_content({"choices": [{"finish_reason": "length",
                                           "message": {"content": "Refactored the gate and",
                                                       "reasoning": "thinking..."}}]}),
            "Refactored the gate and")

    def test_a_truncated_reply_fails_over_to_the_next_model(self):
        """End to end: the retry path treats it exactly like an empty completion, so the
        fallback model gets its turn and only then does the caller's C5 path degrade."""
        seen: list[str] = []

        def opener(req, timeout=None):
            model = json.loads(req.data.decode())["model"]
            seen.append(model)
            if model == "primary":
                return _Resp(json.dumps({"choices": [{
                    "finish_reason": "length",
                    "message": {"content": "", "reasoning": "We need to write"}}]}).encode())
            return _Resp(json.dumps(
                {"choices": [{"message": {"content": "Shipped auth."}}]}).encode())

        c = LLMClient(LLMConfig.from_config(_cfg(model="primary", model_fallback="backup",
                                                 api_key="k", max_retries=2)),
                      opener=opener, sleep=lambda _: None)
        self.assertEqual(c.chat("s", "u"), "Shipped auth.")
        self.assertEqual(seen[-1], "backup")

    def test_local_gets_a_far_longer_timeout_than_cloud(self):
        """A cloud model silent for 10 minutes is dead; a CPU-bound local model is just slow.
        Measured on this machine, one 2.3k-token entry prompt + 1.5k reply needs ~13 minutes
        on a 4B Q4 — the cloud ceiling would kill Phase 2 calls that were working."""
        seen: list[float | None] = []

        def timing(req, timeout=None):
            seen.append(timeout)
            return _chat_opener()(req, timeout=timeout)

        LLMClient(LLMConfig.from_config(_cfg(mode="local", local_model="nano",
                                             local_endpoint="http://127.0.0.1:8080")),
                  opener=timing, sleep=lambda _: None).chat("s", "u")
        self.assertEqual(seen[-1], 1800.0)

        seen.clear()
        LLMClient(LLMConfig.from_config(_cfg(model="m", api_key="k")),
                  opener=timing, sleep=lambda _: None).chat("s", "u")
        self.assertEqual(seen[-1], 600.0)          # cloud unchanged

    def test_local_target_is_tried_once_cloud_still_retries(self):
        """A local server that refused the connection will refuse it again; retrying with
        capped backoff turns a fast failure into a 30-minute stall (600s timeout x 3)."""
        def dead(req, timeout=None):
            hits.append(req.full_url)
            raise urllib.error.URLError("refused")

        hits: list[str] = []
        with self.assertRaises(LLMError):
            LLMClient(LLMConfig.from_config(_cfg(mode="local", local_model="nano",
                                                 local_endpoint="http://127.0.0.1:8080")),
                      opener=dead, sleep=lambda _: None).chat("s", "u")
        self.assertEqual(len([h for h in hits if "chat/completions" in h]), 1)

        hits.clear()
        with self.assertRaises(LLMError):
            LLMClient(LLMConfig.from_config(_cfg(model="m", api_key="k", max_retries=3)),
                      opener=dead, sleep=lambda _: None).chat("s", "u")
        self.assertEqual(len(hits), 3)                 # cloud retry unchanged


class ServeLifecycle(unittest.TestCase):
    def test_status_round_trip_and_dead_pid_reads_as_stopped(self):
        with TemporaryDirectory() as td:
            p = Path(td) / ".serve_status.json"
            self.assertEqual(L.read_serve_status(p), {})
            L.write_serve_status({"pid": os.getpid(), "n_ctx": 8192}, p)
            self.assertTrue(L.read_serve_status(p)["running"])
            L.write_serve_status({"pid": 999999999, "n_ctx": 8192}, p)
            self.assertFalse(L.read_serve_status(p)["running"])
            L.clear_serve_status(p)
            self.assertEqual(L.read_serve_status(p), {})

    def test_stop_is_a_no_op_when_nothing_of_ours_runs(self):
        with TemporaryDirectory() as td:
            p = Path(td) / ".serve_status.json"
            L.write_serve_status({"pid": 999999999}, p)
            self.assertFalse(L.stop_server(path=p))    # never signals a pid we didn't record

    def test_serve_refuses_a_port_already_in_use(self):
        """The dashboard's Serve button had no guard: each click spawned another 2.6 GB
        loader that then failed to bind — detached, so the failure was invisible."""
        if not L.have_llama_cpp():
            self.skipTest("llama-cpp-python not installed")
        import socket
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        s.listen(16)                                   # room for the probes, not just one
        port = s.getsockname()[1]
        try:
            self.assertTrue(L.port_in_use("127.0.0.1", port))
            with TemporaryDirectory() as td:
                gguf = Path(td) / "m.gguf"
                gguf.write_bytes(b"x")
                with self.assertRaises(L.LocalError) as ctx:
                    L.serve(gguf, port=port, status_path=Path(td) / ".serve_status.json")
                self.assertIn("already in use", str(ctx.exception))
        finally:
            s.close()


class DeadLocalModelDegradesWithoutEgress(unittest.TestCase):
    """The whole pipeline against a local server that isn't running, with a cloud key and a
    fallback model sitting right there in config.

    This is the case the first cut got wrong in both directions at once: it degraded
    correctly (which is why nobody noticed anything), and it degraded *by quietly calling
    OpenRouter*. Both halves are asserted here — the deterministic output survives, and not
    one byte was offered to a non-loopback host."""

    def _events(self):
        from throughlog.schema import make_event, FOCUS_SESSION
        evs = []
        for i in range(3):
            ev = make_event(FOCUS_SESSION, kind="os", adapter="os_focus",
                            ts_wall=f"2026-06-21T1{i}:00:00+03:00",
                            payload={"anchor": f"window {i}", "process": "Code.exe",
                                     "satellites": [], "duration_sec": 1800,
                                     "mode": "producing",
                                     "intent": {"label": f"unclear work {i}",
                                                "method": "title", "confidence": 0.3}})
            evs.append(ev)
        return evs

    def test_pipeline_degrades_deterministically_and_stays_on_this_machine(self):
        from throughlog.categorize import categorize_events
        from throughlog import synthesize as syn

        attempted: list[str] = []

        def dead(req, timeout=None):
            attempted.append(req.full_url)
            raise urllib.error.URLError("connection refused")

        client = LLMClient(
            LLMConfig.from_config(_cfg(
                mode="local", local_endpoint="http://127.0.0.1:8080", local_model="nano",
                api_key="a-real-cloud-key", model_fallback="some/cloud-model:free")),
            opener=dead, sleep=lambda _: None)

        projects = [{"id": "logger", "name": "ThroughLog", "description": "the pipeline"}]
        events = categorize_events(self._events(), projects, client=client)

        # C5: never dropped, never crashed — just unattributed.
        self.assertEqual(len(events), 3)
        self.assertTrue(all(e.attribution.method == "needs_review" for e in events))
        self.assertTrue(all(not e.attribution.project_id for e in events))

        events[0].attribution.project_id = "logger"        # give Phase 2 something to write
        events[0].attribution.method = "signal_path"
        events[0].attribution.confidence = 0.95
        with TemporaryDirectory() as td:
            run = syn.run(events, projects, journal_dir=td, client=client,
                          today="2026-06-21")
            archive = Path(td) / "project_logger" / "archive.md"
            self.assertTrue(archive.is_file(), "deterministic archive must survive")
            self.assertIn("### Sessions", archive.read_text(encoding="utf-8"))
            self.assertTrue([p for p in run.projects if p.error],
                            "the degrade should be reported, not silent")

        # The privacy assertion. Every physical request — including the context probe and
        # anything a fallback would have issued — went to loopback.
        self.assertTrue(attempted, "the local target should at least have been tried")
        for url in attempted:
            self.assertRegex(url, r"^http://(127\.0\.0\.1|localhost|\[::1\]):", url)
        self.assertFalse(client.metrics_summary()["egressed"])
        self.assertEqual(client.metrics_summary()["hosts"], ["127.0.0.1"])


class ModeSelectorUI(unittest.TestCase):
    def test_selector_is_three_way(self):
        out = S.settings_html({}, [], token="t")
        for value in ('value="cloud"', 'value="local"', 'value="hybrid"'):
            self.assertIn(value, out)

    def test_hybrid_names_the_host_prompts_can_reach(self):
        out = S.settings_html({"llm": {"mode": "hybrid", "base_url": "https://openrouter.ai/api/v1",
                                       "model_fallback": "some/model"}}, [], token="t")
        self.assertIn("can leave this machine", out)
        self.assertIn("openrouter.ai", out)

    def test_local_states_the_fallback_is_off(self):
        out = S.settings_html({"llm": {"mode": "local",
                                       "local_endpoint": "http://127.0.0.1:8080"}}, [],
                              token="t")
        self.assertIn("No prompt leaves this machine", out)
        self.assertIn("fallback is disabled", out)

    def test_the_budget_presets_say_what_the_local_window_allows(self):
        """Every preset above "auto" is bigger than a typical local window, and the settings
        page is where a user would pick one. Choosing too much doesn't buy a bigger prompt —
        it buys a 400 and a day of raw archive — so the effective cap has to be on screen."""
        out = S.settings_html({"llm": {"mode": "local", "local_context": 8192,
                                       "local_endpoint": "http://127.0.0.1:8080"}}, [],
                              token="t")
        self.assertIn("4096", out)                       # 8192 * LOCAL_BUDGET_FRACTION
        self.assertIn("capped to that", out)

    def test_cloud_settings_say_nothing_about_a_window(self):
        out = S.settings_html({"llm": {"model": "x/y:free"}}, [], token="t")
        self.assertNotIn("capped to that", out)


class BuildClientKeylessLocal(unittest.TestCase):
    def test_cli_build_client_builds_local_without_key(self):
        from throughlog.cli import build_client
        client = build_client(_cfg(provider="local", local_model="nano"), enable=True)
        self.assertIsNotNone(client)

    def test_cli_build_client_none_for_cloud_without_key(self):
        from throughlog.cli import build_client
        self.assertIsNone(build_client(_cfg(model="m"), enable=True))

    def test_server_llm_client_builds_local_without_key(self):
        self.assertIsNotNone(S._llm_client(_cfg(provider="local", local_model="nano")))


# --------------------------------------------------------------------------- #
# Registry + reference resolution (pure)
# --------------------------------------------------------------------------- #
class ResolveSpec(unittest.TestCase):
    def test_curated_alias(self):
        spec = L.resolve_spec("nemotron-3-nano-4b")
        self.assertEqual(spec.repo, "nvidia/NVIDIA-Nemotron-3-Nano-4B-GGUF")
        self.assertIn("q4_k_m", spec.gguf_pattern.lower())

    def test_escape_hatch_with_and_without_prefix_and_quant(self):
        self.assertEqual(L.resolve_spec("hf.co/foo/bar:Q5_K_M").repo, "foo/bar")
        self.assertEqual(L.resolve_spec("hf.co/foo/bar:Q5_K_M").gguf_pattern, "*q5_k_m*.gguf")
        self.assertEqual(L.resolve_spec("foo/bar").repo, "foo/bar")
        self.assertEqual(L.resolve_spec("https://huggingface.co/a/b").repo, "a/b")

    def test_explicit_quant_overrides_curated_pattern(self):
        self.assertEqual(L.resolve_spec("nemotron-3-nano-4b", quant="Q8_0").gguf_pattern,
                         "*q8_0*.gguf")

    def test_bad_ref_raises(self):
        with self.assertRaises(L.LocalError):
            L.resolve_spec("not-an-alias-and-no-slash")

    def test_pick_gguf_prefers_pattern_and_keeps_split_set(self):
        files = ["README.md", "m-Q4_K_M.gguf", "m-Q8_0.gguf",
                 "big-Q4_K_M-00001-of-00002.gguf", "big-Q4_K_M-00002-of-00002.gguf"]
        picks = L._pick_gguf(files, "*q4_k_m*.gguf")
        self.assertIn("m-Q4_K_M.gguf", picks)
        self.assertIn("big-Q4_K_M-00001-of-00002.gguf", picks)
        self.assertNotIn("m-Q8_0.gguf", picks)

    def test_pick_gguf_falls_back_to_any_gguf(self):
        self.assertEqual(L._pick_gguf(["only.gguf", "x.txt"], "*nomatch*.gguf"), ["only.gguf"])


# --------------------------------------------------------------------------- #
# Download + Ollama detection (stdlib, injected opener)
# --------------------------------------------------------------------------- #
class DownloadAndDetect(unittest.TestCase):
    def _hf_opener(self, files: list[str], blob: bytes = b"GGUF" * 8):
        def opener(req, timeout=None):
            if "/api/models/" in req.full_url:
                return _Resp(json.dumps(
                    {"siblings": [{"rfilename": f} for f in files]}).encode())
            if req.full_url.endswith(".gguf"):
                return _Resp(blob, headers={"Content-Length": str(len(blob))})
            raise AssertionError(req.full_url)
        return opener

    def test_pull_downloads_matching_gguf_with_progress(self):
        with TemporaryDirectory() as d:
            seen = []
            p = L.pull("foo/bar", dest_dir=Path(d),
                       opener=self._hf_opener(["m-Q4_K_M.gguf", "x.md"]),
                       progress=lambda a, b: seen.append((a, b)))
            self.assertEqual(Path(p).name, "m-Q4_K_M.gguf")
            self.assertTrue(Path(p).is_file())
            self.assertEqual(seen[-1][0], seen[-1][1])       # progress reached total

    def test_pull_no_matching_file_raises(self):
        with TemporaryDirectory() as d:
            with self.assertRaises(L.LocalError):
                L.pull("foo/bar", dest_dir=Path(d), opener=self._hf_opener(["only.txt"]))

    def test_list_repo_files_network_error_raises_localerror(self):
        def opener(req, timeout=None):
            raise urllib.error.URLError("down")
        with self.assertRaises(L.LocalError):
            L.list_repo_files("foo/bar", opener=opener)

    def test_ollama_models_parses(self):
        def opener(req, timeout=None):
            return _Resp(json.dumps({"models": [{"name": "qwen2.5:3b", "size": 2_000_000_000},
                                                {"name": "nano:latest"}]}).encode())
        got = L.ollama_models(opener=opener)
        self.assertEqual([m["name"] for m in got], ["qwen2.5:3b", "nano:latest"])

    def test_ollama_models_tolerates_failure(self):
        def opener(req, timeout=None):
            raise urllib.error.URLError("refused")
        self.assertEqual(L.ollama_models(opener=opener), [])

    def test_installed_models_folds_split_parts(self):
        with TemporaryDirectory() as d:
            for name in ("a-00001-of-00002.gguf", "a-00002-of-00002.gguf", "solo.gguf"):
                (Path(d) / name).write_bytes(b"x" * 10)
            names = {m["name"] for m in L.installed_models(Path(d))}
            self.assertEqual(names, {"a-00001-of-00002.gguf", "solo.gguf"})

    def test_configure_writes_provider_local(self):
        with TemporaryDirectory() as d:
            cfgp = Path(d) / "config.json"
            cfgp.write_text(json.dumps({"llm": {"provider": "openrouter"}}), encoding="utf-8")
            L.configure(endpoint="http://127.0.0.1:8080", model="local", config_path=cfgp)
            llm = json.loads(cfgp.read_text())["llm"]
            self.assertEqual(llm["provider"], "local")
            self.assertEqual(llm["local_endpoint"], "http://127.0.0.1:8080")
            self.assertEqual(llm["local_model"], "local")


# --------------------------------------------------------------------------- #
# Dashboard model management
# --------------------------------------------------------------------------- #
class DashboardLocal(unittest.TestCase):
    def _ollama_opener(self, tags):
        def opener(req, timeout=None):
            return _Resp(json.dumps({"models": [{"name": t} for t in tags]}).encode())
        return opener

    def test_local_model_choices_lists_downloaded_and_ollama(self):
        with TemporaryDirectory() as d:
            (Path(d) / "nano-Q4_K_M.gguf").write_bytes(b"x" * 100)
            cfg = _cfg(provider="local", local_model="local",
                       local_endpoint="http://127.0.0.1:8080")
            choices = S.local_model_choices(cfg, Path(d), opener=self._ollama_opener(["q:3b"]))
            kinds = {c["kind"] for c in choices}
            self.assertEqual(kinds, {"bundled", "ollama"})
            bundled = next(c for c in choices if c["kind"] == "bundled")
            self.assertTrue(bundled["active"])               # matches current config
            self.assertTrue(bundled["value"].startswith("bundled::"))

    def test_local_settings_card_renders_download_options(self):
        with TemporaryDirectory() as d:
            card = S.local_settings_card(_cfg(provider="openrouter"), "tok",
                                         models_dir=Path(d), opener=self._ollama_opener([]))
            self.assertIn("Local model", card)
            self.assertIn("nemotron-3-nano-4b", card)        # curated option present
            self.assertIn("/settings/local/pull", card)

    def test_background_pull_writes_status_transitions(self):
        orig = L.pull
        try:
            def fake_pull(ref, *, quant=None, dest_dir=None, progress=None, **kw):
                if progress:
                    progress(5, 10)
                p = Path(dest_dir) / "m.gguf"
                p.write_bytes(b"x")
                return p
            L.pull = fake_pull
            with TemporaryDirectory() as d:
                md = Path(d)
                self.assertTrue(S.start_background_pull("foo/bar", quant=None, models_dir=md))
                for _ in range(200):                          # wait for the daemon thread
                    st = S.read_pull_status(md)
                    if st and st.get("state") == "done":
                        break
                    time.sleep(0.01)
                self.assertEqual(S.read_pull_status(md)["state"], "done")
                self.assertEqual(S.read_pull_status(md)["name"], "m.gguf")
        finally:
            L.pull = orig

    def test_background_pull_single_flight(self):
        # Hold the lock to simulate an in-flight pull; a second start is refused.
        acquired = S._pull_lock.acquire(blocking=False)
        try:
            with TemporaryDirectory() as d:
                self.assertFalse(S.start_background_pull("x/y", quant=None, models_dir=Path(d)))
        finally:
            if acquired:
                S._pull_lock.release()


if __name__ == "__main__":
    unittest.main()
