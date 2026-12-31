"""Pluggable LLM client — stdlib `urllib` to an OpenAI-compatible chat endpoint.

Design constraints (from the determinism boundary):
  * stdlib only — no SDK, no new dependency. A raw REST POST to
    `{base_url}/chat/completions` with a Bearer key. OpenRouter is the default
    target; the same shape works for Ollama (`/v1`) or any OpenAI-compatible API.
  * This is the single egress door to a remote model. `chat()` re-runs the
    egress gate (`throughlog.privacy.egress`) on the system+user prompt before sending,
    so already-gated data is scrubbed a second time — a gate bug cannot leak.
  * Robust to weak/free models and flaky free tiers: transport errors, HTTP 429,
    and 5xx retry with capped backoff; a terminal failure raises `LLMError`, which
    callers MUST turn into `needs_review` (never a crash, never a dropped event).

The client returns the raw assistant *text*. Parsing structured answers (the
categorization JSON) is the caller's job — kept separate so transport retries and
content-parse retries don't entangle.
"""

from __future__ import annotations

import http.client
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable

from throughlog import keystore
from throughlog.privacy import egress
from throughlog.llm.prompts import est_tokens
from throughlog.llm.ratelimit import RateLimiter
from throughlog.store import SendLog

DEFAULT_BASE_URL = "https://openrouter.ai/api/v1"
DEFAULT_KEY_ENV = "OPENROUTER_API_KEY"
# Never ask a model for less than this, however tight the window looks: our token estimate
# is a ~4-chars-per-token heuristic, and refusing useful work on the strength of a heuristic
# is worse than letting the server give its own precise answer.
_MIN_REPLY_TOKENS = 256


class LLMError(RuntimeError):
    """Terminal failure: the model could not be reached or gave no usable content
    after retries. Phase 1/2 must degrade gracefully (needs_review), never crash.

    ``attempts`` is how many times the prompt was sent before giving up."""

    def __init__(self, message: str, *, attempts: int = 1) -> None:
        super().__init__(message)
        self.attempts = attempts


class _Retryable(Exception):
    """Internal: a transient transport failure worth retrying."""


# --------------------------------------------------------------------------- #
# Config
# --------------------------------------------------------------------------- #
@dataclass
class LLMConfig:
    provider: str = "openrouter"
    base_url: str = DEFAULT_BASE_URL
    model: str = ""
    model_fallback: str = ""          # tried when `model` is exhausted/unreachable (e.g. a
                                      # rate-limited free model); empty = no fallback
    api_key: str = ""                 # inline key (gitignored config.json) — optional
    api_key_env: str = DEFAULT_KEY_ENV
    timeout_sec: float = 600.0
    # In-machine targets get their own, much longer ceiling. A cloud model that has not
    # answered in 10 minutes is dead; a CPU-bound local model is merely SLOW — measured on a
    # 12-thread laptop, a 4B Q4 needs ~13 minutes for one 2.3k-token entry prompt + 1.5k
    # reply, so the cloud timeout would kill every Phase-2 call that was working fine. The
    # cost of a long ceiling (one stall instead of a fast failure) is bounded by local
    # targets getting a single attempt, and by the preflight check that a server is even up.
    local_timeout_sec: float = 1800.0
    max_retries: int = 3
    # Client-side pacing: at most this many physical requests per rolling minute
    # (0 = disabled, byte-identical to no gate). The "timing manager" that keeps a
    # free-tier key under its per-minute limit; it delays a call, never drops one.
    max_requests_per_min: int = 0
    # OpenRouter's unified reasoning knob ("low"/"medium"/"high"). Empty = provider
    # default (the param is omitted entirely). Models that don't support reasoning
    # safely ignore it, so this needs no per-model capability detection.
    reasoning_effort: str = ""
    # Per-run circuit-breaker (default OFF, byte-identical when off): once a model
    # terminally rate-limits (429) this run, stop re-attempting it on later calls and go
    # straight to the fallback — so the pacer isn't fighting a known-dead primary call
    # after call. It only ever SKIPS a model already proven dead; it never refuses a call
    # (if every model is dead it still tries the full chain).
    circuit_breaker: bool = False
    # Where prompts may go — the EGRESS POLICY, deliberately separate from `provider`
    # (which only names the wire dialect). This is a privacy control, not a routing hint:
    #   "cloud"  — the classic single-endpoint chain over `base_url`.
    #   "local"  — the in-machine endpoint ONLY. A cloud fallback is never appended, even
    #              when a key and `model_fallback` resolve, and a non-loopback target is
    #              REFUSED at send time (see `_post`). "Local" is enforced, not labelled.
    #   "hybrid" — local primary, cloud fallback. Must be chosen explicitly; it is never
    #              inferred from leftover cloud config, because "I picked local and my
    #              prompts went to a vendor anyway" is exactly the failure this prevents.
    # Absent from config, it derives back-compatibly from `provider` (see `_derive_mode`).
    mode: str = "cloud"
    # Local backend (a fully in-machine OpenAI-compatible server: Ollama, llama.cpp,
    # LM Studio, …). Consulted in "local"/"hybrid" mode, where the
    # *primary* target becomes {local_endpoint (normalized to /v1), local_model} and no
    # API key is required. Defaults keep the wire byte-identical for a cloud config.
    local_endpoint: str = "http://localhost:11434"
    local_model: str = ""
    # The local server's context window in tokens. 0 = discover it (see
    # `local.resolve_context`: Ollama reports it, otherwise a
    # conservative floor). A cloud model's window comes from the model registry instead;
    # a local one must be *established*, never assumed — assuming it is what silently
    # truncated every Phase-2 reply in the first cut of this backend.
    local_context: int = 0

    @classmethod
    def from_config(cls, config: dict[str, Any]) -> "LLMConfig":
        llm = (config or {}).get("llm", {}) or {}
        provider = str(llm.get("provider", "openrouter") or "openrouter")
        effort = str(llm.get("reasoning_effort", "") or "").strip().lower()
        try:
            rpm = int(llm.get("max_requests_per_min", 0) or 0)
        except (TypeError, ValueError):
            rpm = 0
        mode = _derive_mode(llm.get("mode"), provider)
        # A local endpoint has no shared per-minute quota, so client-side pacing is
        # pointless there — disable it so a copied config's cloud default (18/min) does
        # not needlessly slow local inference. (Hybrid keeps pacing: its fallback hop is
        # a real cloud endpoint with a real per-minute limit.)
        if mode == "local":
            rpm = 0
        return cls(
            mode=mode,
            provider=provider,
            base_url=str(llm.get("base_url", DEFAULT_BASE_URL)).rstrip("/"),
            model=llm.get("model", ""),
            model_fallback=str(llm.get("model_fallback", "") or "").strip(),
            api_key=llm.get("api_key", ""),
            api_key_env=llm.get("api_key_env", DEFAULT_KEY_ENV),
            timeout_sec=float(llm.get("timeout_sec", 600.0)),
            local_timeout_sec=float(llm.get("local_timeout_sec", 1800.0)),
            max_retries=int(llm.get("max_retries", 3)),
            max_requests_per_min=max(0, rpm),
            reasoning_effort=effort if effort in ("low", "medium", "high") else "",
            circuit_breaker=bool(llm.get("circuit_breaker", False)),
            local_endpoint=str(llm.get("local_endpoint", "http://localhost:11434")
                               or "http://localhost:11434"),
            local_model=str(llm.get("local_model", "") or "").strip(),
            local_context=max(0, _int(llm.get("local_context", 0))),
        )

    def resolve_key(self) -> str:
        """The key to use, from wherever it is kept (:func:`throughlog.keystore.find_key`)."""
        return keystore.find_key(self.api_key, self.api_key_env)[0]

    @property
    def is_local(self) -> bool:
        """True when the PRIMARY target genuinely resolves to this machine. Deliberately
        *honest* rather than declarative: `mode: local` alone does not make it True, because
        a `local_endpoint` pointing at someone else's server is not local no matter what the
        config calls it. Callers use this to decide a key is not required, so an over-
        optimistic answer here would hand a keyless request to a stranger. (A hybrid's cloud
        fallback is judged separately, per target.)"""
        if self.mode in ("local", "hybrid"):
            return _loopback_host(self.local_endpoint)
        return _loopback_host(self.base_url)

    @property
    def local_only(self) -> bool:
        """True when this config forbids egress entirely — the enforcement flag `_post`
        checks. Distinct from `is_local`, which reports where the primary target actually
        points; this reports what the user asked for."""
        return self.mode == "local"

    def endpoint_problem(self) -> str:
        """A human-readable reason the local endpoint is unusable in local-only mode, or ""
        when it is fine. Pure — the dashboard and the smoke call it to explain the refusal
        *before* a run silently degrades."""
        if self.mode != "local":
            return ""
        if not (self.local_endpoint or "").strip():
            return "llm.local_endpoint is empty — set it to your in-machine server."
        if not _loopback_host(self.local_endpoint):
            host = _host_of(self.local_endpoint) or self.local_endpoint
            return (f"llm.mode is \"local\" but llm.local_endpoint points at {host!r}, which is "
                    f"not this machine. Use a loopback address (127.0.0.1), or set "
                    f"llm.mode to \"hybrid\" if you meant to allow a remote model.")
        return ""

    def local_model_problem(self) -> str:
        """Why the local model cannot be asked for by name, or ``""``. A new config names
        none, because only the user knows what their server has."""
        if self.mode == "cloud" or self.local_model:
            return ""
        return ("llm.local_model is empty — set it to a model your local server has "
                "(`tl local status` lists Ollama's).")


# --------------------------------------------------------------------------- #
# Call metering (observability only — never touches the wire or the pipeline)
# --------------------------------------------------------------------------- #
@dataclass
class CallRecord:
    """One logical ``chat()`` invocation: which call site, which model finally
    answered, tokens (from the provider ``usage`` block), wall latency, physical
    attempts across the model chain, whether the fallback model was used, and whether
    it terminally failed. Purely descriptive — collected so the flow can be stress-tested
    and optimized; it changes no bytes sent and no pipeline behavior."""
    label: str = ""
    model: str = ""
    # Host that actually served (or was last attempted for) this call. Recorded so "did any
    # prompt leave this machine?" is an answerable question rather than a matter of trust —
    # the LLM path is the one egress door privacy/gate.py cannot audit.
    target_host: str = ""
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    latency_sec: float = 0.0
    attempts: int = 0
    fallback_used: bool = False
    ok: bool = True
    error: str = ""


def _int(v: Any) -> int:
    try:
        return int(v)
    except (TypeError, ValueError):
        return 0


def _is_rate_limit(msg: str) -> bool:
    """True when a terminal LLMError message reflects provider throttling (HTTP 429),
    the signal the circuit-breaker trips on. Matched on text because that is all a
    terminal LLMError carries."""
    low = msg.lower()
    return "429" in low or "rate-limit" in low or "rate limit" in low


def _usage_tuple(usage: dict[str, Any]) -> tuple[int, int, int]:
    """(prompt, completion, total) from an OpenAI-style ``usage`` block; total falls
    back to prompt+completion when the provider omits it."""
    pt = _int((usage or {}).get("prompt_tokens"))
    ct = _int((usage or {}).get("completion_tokens"))
    tt = _int((usage or {}).get("total_tokens")) or (pt + ct)
    return pt, ct, tt


# --------------------------------------------------------------------------- #
# Response extraction (tolerant of provider quirks)
# --------------------------------------------------------------------------- #
_THINK_BLOCK = re.compile(r"<think\b[^>]*>.*?</think\s*>", re.DOTALL | re.IGNORECASE)
_THINK_OPEN = re.compile(r"<think\b[^>]*>", re.IGNORECASE)
_THINK_TAG = re.compile(r"</?think\b[^>]*>", re.IGNORECASE)


def leaves_computer(client: Any) -> bool:
    """Can a prompt given to ``client`` reach another machine? Then it may hold only what
    belongs to a tracked project. A client that does not say counts as a cloud one."""
    return bool(getattr(client, "leaves_computer", True))


def strip_reasoning(text: str) -> str:
    """Drop a reasoning model's ``<think>…</think>`` preamble from a reply.

    Small local models — including the ones this product recommends — think out loud inline.
    ``categorize.py`` tolerated that incidentally while hunting for a JSON object, but the
    PROSE callers (synthesize, ask, onboard) did not, so the model's chain of thought landed
    verbatim in ``overview.md``. Stripping here, at the one point every reply passes through,
    fixes all of them at once and keeps cloud replies (which contain no such tags) untouched.

    Degrades safely in both odd directions: a reply that is *only* a think block keeps its
    inner text rather than becoming empty, and an unterminated block (a truncated reply)
    yields whatever real content sits outside it."""
    if not text or "<think" not in text.lower():
        return text
    out = _THINK_BLOCK.sub("", text)
    if _THINK_OPEN.search(out):                 # unterminated — usually a truncated reply
        head, tail = _THINK_OPEN.split(out, maxsplit=1)
        out = head if head.strip() else tail
    out = _THINK_TAG.sub("", out).strip()
    return out or _THINK_TAG.sub("", text).strip()


def _extract_content(data: dict[str, Any]) -> str:
    """Pull assistant text from an OpenAI-compatible response.

    Tolerates: a top-level provider `error`; `content` as a list of parts; and
    the reasoning/content split some models (e.g. gpt-oss) emit, where `content`
    is empty but the answer is in a `reasoning` field.

    That last tolerance is only correct when the model *finished*. A reasoning model
    handed a long prompt and a small `max_tokens` spends the whole budget thinking and
    is cut off before it writes a word of the answer — and then `reasoning` is not the
    answer, it is an unfinished thought about how to produce one. Returning it anyway
    is how five days of `entries/` came to open with "We need to write a detailed entry
    for 2026-08-09" and end mid-word, which is strictly worse than the deterministic
    archive: the archive is at least honest about being raw. `finish_reason == "length"`
    is the provider-agnostic way to tell the two apart, so a truncated reasoning-only
    reply is treated exactly like an empty one — retried, then failed over, then
    degraded by the caller's C5 path.
    """
    if isinstance(data, dict) and data.get("error"):
        err = data["error"]
        msg = err.get("message") if isinstance(err, dict) else str(err)
        raise LLMError(f"provider error: {msg}")
    try:
        choice = data["choices"][0]
        msg = choice["message"]
    except (KeyError, IndexError, TypeError) as exc:
        raise _Retryable(f"no choices in response: {str(data)[:200]}") from exc

    content = msg.get("content") if isinstance(msg, dict) else None
    if isinstance(content, list):                      # parts -> concatenate text
        content = "".join(p.get("text", "") for p in content if isinstance(p, dict))
    if not content and isinstance(msg, dict):          # gpt-oss reasoning fallback
        if _was_truncated(choice):
            raise _Retryable("reply truncated before the answer began "
                             "(reasoning-only, finish_reason=length)")
        content = msg.get("reasoning") or ""
    if not content or not str(content).strip():
        raise _Retryable("empty completion")
    return strip_reasoning(str(content))


def _was_truncated(choice: Any) -> bool:
    """True when the provider says it stopped on the token cap rather than at the end."""
    if not isinstance(choice, dict):
        return False
    reason = choice.get("finish_reason") or choice.get("native_finish_reason") or ""
    return str(reason).strip().lower() in ("length", "max_tokens")


# --------------------------------------------------------------------------- #
# Request targets (endpoint routing) — one per model in the try chain
# --------------------------------------------------------------------------- #
MODES = ("cloud", "local", "hybrid")


def _derive_mode(raw: Any, provider: str) -> str:
    """Resolve the egress mode. An explicit, valid ``llm.mode`` always wins; otherwise it
    derives from the legacy ``provider`` key so existing configs keep working.

    Note ``provider == "local"`` derives to **local**, not hybrid: a config that merely
    still contains a stale ``model_fallback`` and an API key must not silently become a
    cloud-capable chain. Hybrid is opt-in, always."""
    mode = str(raw or "").strip().lower()
    if mode in MODES:
        return mode
    return "local" if provider == "local" else "cloud"


def _host_of(url: str) -> str:
    try:
        return (urllib.parse.urlsplit(url).hostname or "").lower()
    except ValueError:
        return ""


def _loopback_host(url: str) -> bool:
    """True when ``url`` points at this machine (localhost / 127.0.0.1 / ::1 / *.localhost).
    A loopback target is treated as local: keyless-OK, no OpenRouter headers.

    ``0.0.0.0`` is deliberately NOT loopback: it is a *bind* address meaning "every
    interface", and accepting it as a destination would bless a server reachable from the
    whole LAN as in-machine."""
    host = _host_of(url)
    return host in ("localhost", "127.0.0.1", "::1") or host.endswith(".localhost")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None                     # the 3xx then surfaces as an HTTPError


_DIRECT = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())


def open_url(req: Any, *, timeout: float) -> Any:
    """``urlopen``, except that a request to this machine stays on it.

    The plain opener sends even a loopback request to a proxy named in the environment,
    prompt and all, and follows a redirect wherever it points. Other addresses keep both,
    because a proxy can be the only way to reach a cloud model."""
    url = req if isinstance(req, str) else req.full_url
    if _loopback_host(url):
        return _DIRECT.open(req, timeout=timeout)
    return urllib.request.urlopen(req, timeout=timeout)


def _ensure_v1(endpoint: str) -> str:
    """Normalize a local endpoint to its OpenAI-compatible ``/v1`` root (Ollama, llama.cpp,
    LM Studio all serve there), so a bare ``http://localhost:11434`` works out of the box."""
    base = (endpoint or "").rstrip("/")
    if not base:
        return base
    return base if base.endswith("/v1") else base + "/v1"


@dataclass
class _Target:
    """One endpoint the try chain may hit: its base_url, the model to request, the provider
    (for attribution-header gating), the resolved key, and whether it is in-machine (keyless-
    OK). The chain is a *list* of these so a local primary and a cloud fallback can live on
    different servers — the whole of "hybrid"."""
    base_url: str
    model: str
    provider: str
    key: str
    is_local: bool


# --------------------------------------------------------------------------- #
# Client
# --------------------------------------------------------------------------- #
class LLMClient:
    """Minimal OpenAI-compatible chat client over stdlib urllib.

    `opener` and `sleep` are injectable so tests exercise retries/egress with no
    network and no real delay.
    """

    def __init__(self, config: LLMConfig, *,
                 opener: Callable[..., Any] | None = None,
                 sleep: Callable[[float], None] = time.sleep,
                 monotonic: Callable[[], float] = time.monotonic,
                 send_log: SendLog | None = None) -> None:
        self.cfg = config
        # The lasting record of what left for a model (``store.SendLog``). The app
        # supplies one; without it nothing is recorded.
        self.send_log = send_log
        self._opener = opener or open_url
        self._sleep = sleep
        self._mono = monotonic
        # Per-call metering log (observability only). Appended one row per chat();
        # read via `metrics_summary()` or directly by the stress harness. Empty and
        # inert unless something reads it — it never influences a request.
        self.calls: list[CallRecord] = []
        # Circuit-breaker state (only consulted when cfg.circuit_breaker): models that
        # terminally rate-limited this run and should be skipped on later calls.
        self._dead_models: set[str] = set()
        # Client-side pacing gate. Shares the injected `sleep`, so tests never really
        # wait; disabled (rpm<=0) it is a no-op, keeping the wire byte-identical.
        self._limiter = RateLimiter(config.max_requests_per_min, sleep=sleep)
        # Discovered context window per in-machine endpoint, resolved lazily and once.
        # Cloud endpoints are never probed and never appear here.
        self._windows: dict[str, int] = {}

    # -- public ------------------------------------------------------------- #
    @property
    def leaves_computer(self) -> bool:
        """True when any endpoint this client may try is not on this machine: a hybrid's
        fallback counts, whichever answers. So does a model name that a local server only
        forwards (Ollama's ``-cloud`` models)."""
        return any(not t.is_local or t.model.lower().endswith(("-cloud", ":cloud"))
                   for t in self._targets())

    def chat(self, system: str, user: str, *, temperature: float = 0.0,
             max_tokens: int = 1500, label: str = "") -> str:
        """Send system+user, return assistant text. Egress-scrubs the outbound
        prompt, retries transient failures with backoff per model, and — when the
        primary model is exhausted/unreachable (e.g. a rate-limited free model) —
        falls through to ``model_fallback`` before giving up. Raises LLMError only
        once every configured model has failed, so Phase 1/2 degrade, never crash.

        ``label`` names the call site (e.g. "categorize"/"entry"/"overview") for the
        metering log only; it never reaches the wire."""
        sys_clean, _ = egress.egress_check(system)
        usr_clean, _ = egress.egress_check(user)
        messages = [
            {"role": "system", "content": sys_clean},
            {"role": "user", "content": usr_clean},
        ]
        t0 = self._mono()
        last = ""
        last_host = ""
        attempts = 0
        targets = self._targets()
        primary = targets[0].model if targets else ""
        for target in self._live_targets(targets):
            try:
                text, usage, tries = self._chat_one(target, messages, temperature, max_tokens,
                                                   label=label)
                attempts += tries
                pt, ct, tt = _usage_tuple(usage)
                self.calls.append(CallRecord(
                    label=label, model=target.model, target_host=_host_of(target.base_url),
                    prompt_tokens=pt, completion_tokens=ct,
                    total_tokens=tt, latency_sec=round(self._mono() - t0, 4),
                    attempts=attempts, fallback_used=target.model != primary, ok=True))
                return text
            except LLMError as exc:
                attempts += self._attempts_for(target)
                last_host = _host_of(target.base_url)
                last = f"{target.model}: {exc}"
                if self.cfg.circuit_breaker and _is_rate_limit(str(exc)):
                    self._dead_models.add(target.model)   # trip the breaker for the rest of the run
                continue
        self.calls.append(CallRecord(
            label=label, model=primary, target_host=last_host,
            latency_sec=round(self._mono() - t0, 4),
            attempts=attempts, fallback_used=len(targets) > 1, ok=False, error=last))
        raise LLMError(last or self.cfg.local_model_problem() or "no model configured")

    def _live_targets(self, targets: list[_Target]) -> list[_Target]:
        """The targets to attempt this call: the full chain, minus any whose model the
        breaker has proven dead this run — but never empty (if every one is dead we still
        try the full chain, because refusing a call the pipeline needs is not allowed)."""
        if not self.cfg.circuit_breaker or not self._dead_models:
            return targets
        live = [t for t in targets if t.model not in self._dead_models]
        return live or targets

    def _targets(self) -> list[_Target]:
        """The ordered endpoints to try, per the egress mode.

        * ``cloud``  — one target per model in ``_model_chain()``, all on ``base_url``.
        * ``local``  — the in-machine {local_endpoint, local_model} target and **nothing
          else**. No cloud hop is appended even when ``model_fallback`` and a key both
          resolve; that silent second hop is precisely what "local" must exclude.
        * ``hybrid`` — the local primary followed by a CLOUD fallback ({base_url,
          model_fallback} with a resolved key), crossing two servers by explicit choice.

        ``is_local`` on each target is *measured* from its host, never assumed — so a
        "local" endpoint that is secretly remote is flagged here and refused in ``_post``.
        """
        cfg = self.cfg
        if cfg.mode in ("local", "hybrid"):
            targets = [_Target(_ensure_v1(cfg.local_endpoint), cfg.local_model,
                               "local", "", _loopback_host(cfg.local_endpoint))]
            if cfg.mode == "hybrid":
                cloud_key = cfg.resolve_key()
                if cfg.model_fallback and cloud_key and cfg.base_url:
                    prov = "openrouter" if "openrouter.ai" in cfg.base_url else "openai"
                    targets.append(_Target(cfg.base_url, cfg.model_fallback, prov, cloud_key,
                                           _loopback_host(cfg.base_url)))
            return [t for t in targets if t.model]
        key = cfg.resolve_key()
        local = _loopback_host(cfg.base_url)
        return [_Target(cfg.base_url, m, cfg.provider, key, local)
                for m in self._model_chain()]

    def metrics_summary(self) -> dict[str, Any]:
        """Aggregate the metering log for a run: call/degrade/fallback counts, token
        totals, and summed wall latency. Read by the CLI and the stress harness."""
        c = self.calls
        hosts = sorted({r.target_host for r in c if r.target_host})
        return {
            "calls": len(c),
            "ok": sum(1 for r in c if r.ok),
            "degraded": sum(1 for r in c if not r.ok),
            "fallbacks": sum(1 for r in c if r.fallback_used),
            "prompt_tokens": sum(r.prompt_tokens for r in c),
            "completion_tokens": sum(r.completion_tokens for r in c),
            "total_tokens": sum(r.total_tokens for r in c),
            "latency_sec": round(sum(r.latency_sec for r in c), 3),
            # The auditable privacy answer for this run: which hosts were talked to, and
            # whether any of them was off-machine.
            "hosts": hosts,
            "egressed": any(not _loopback_host(f"//{h}") for h in hosts),
        }

    # -- context window (local targets only) --------------------------------- #
    def window_for(self, target: _Target) -> int:
        """The context window of ``target`` in tokens, or 0 when it isn't ours to know.

        Only in-machine targets are probed: a cloud model's window comes from the model
        registry (``llm_budget.budget_for_model``), whereas a local server's is a property
        of how *this machine* launched it. Resolved once per endpoint and cached; a probe
        failure yields the conservative floor, never an optimistic guess."""
        if not target.is_local:
            return 0
        key = target.base_url
        if key not in self._windows:
            try:
                from throughlog.llm import local as local_backend
                self._windows[key] = local_backend.resolve_context(
                    target.base_url, target.model, override=self.cfg.local_context,
                    opener=self._opener)
            except Exception:
                from throughlog.llm.local import CONSERVATIVE_N_CTX
                self._windows[key] = CONSERVATIVE_N_CTX
        return self._windows[key]

    def _fit_tokens(self, target: _Target, messages: list[dict[str, str]],
                    max_tokens: int) -> int:
        """Shrink ``max_tokens`` so ``prompt + reply`` fits the target's window.

        This is the fix for the quietest failure in the local backend: llama.cpp raises when
        the *prompt* overflows the window but SILENTLY TRUNCATES the reply when only
        prompt+max_tokens does — producing half-written journal prose and unparseable
        categorization JSON with no error anywhere. Asking for a reply that cannot fit is
        never useful, so we ask for one that can.

        We only ever shrink, never grow, and never below ``_MIN_REPLY_TOKENS``: if even that
        does not fit, the prompt itself is too big and the server should say so loudly rather
        than have us refuse on the strength of a ~4-chars-per-token estimate."""
        window = self.window_for(target)
        if window <= 0:
            return max_tokens
        prompt = sum(est_tokens(m.get("content", "")) for m in messages)
        # Chat-template scaffolding (role markers, BOS/EOS) isn't in our estimate.
        margin = max(64, window // 20)
        allowed = window - prompt - margin
        return max(_MIN_REPLY_TOKENS, min(max_tokens, allowed))

    def _attempts_for(self, target: _Target) -> int:
        """How many physical attempts this target gets. A local server is single-tenant:
        if it refused the connection or hung, it will do so again — retrying with capped
        backoff only turns a fast failure into a long stall (600s timeout x 3 retries is a
        30-minute hang per call). Cloud retry behaviour is unchanged."""
        return 1 if target.is_local else max(1, self.cfg.max_retries)

    def _timeout_for(self, target: _Target) -> float:
        """How long to wait for this target. Slowness means different things on either side
        of the machine boundary — see ``LLMConfig.local_timeout_sec``."""
        return self.cfg.local_timeout_sec if target.is_local else self.cfg.timeout_sec

    def _model_chain(self) -> list[str]:
        """The models to try, in order: the primary then the (distinct) fallback."""
        chain = [self.cfg.model]
        fb = self.cfg.model_fallback
        if fb and fb not in chain:
            chain.append(fb)
        return [m for m in chain if m]

    def probe(self, target: _Target, *, max_tokens: int = 16) -> str:
        """One-shot ping to a single target with no fallback — used by the connectivity
        smoke so it can report exactly which link in the chain works."""
        sys_clean, _ = egress.egress_check(
            "You are a terse echo. Reply with exactly one word.")
        usr_clean, _ = egress.egress_check("Reply with the single word: pong")
        messages = [{"role": "system", "content": sys_clean},
                    {"role": "user", "content": usr_clean}]
        text, _usage, _tries = self._chat_one(target, messages, 0.0, max_tokens,
                                             label="test")
        return text

    def probe_workload(self, target: _Target, *, reply_tokens: int = 400) -> dict[str, Any]:
        """A ping the size of the real job: a prompt as long as this pipeline actually sends,
        and a reply as long as it actually needs.

        The connectivity ping above asks for one word and 16 tokens, so it passes green
        against a server whose context window is far too small to synthesize anything — which
        is precisely how an unusable local backend once looked healthy. This probe instead
        fills most of the discovered window and asks the model to finish with a sentinel, so
        a truncated reply is *visible* rather than inferred.

        Returns the window used, the prompt/reply sizes, the text, and whether it completed."""
        window = self.window_for(target)
        # Size the filler by MEASURED tokens, not by a guess at tokens-per-line: getting this
        # wrong is how you build a 17k-token "probe" for an 8k window and learn nothing.
        budget = int((window or 3000) * 0.6)
        line = "{:04d}. focus session on a tracked file, then a commit touching it\n"
        per_line = est_tokens(line.format(0))
        filler = "".join(line.format(i) for i in range(max(1, budget // max(1, per_line))))
        system = ("You summarize developer activity. Read the log and answer briefly. "
                  "End your reply with the single word DONE on its own line.")
        user = (f"Activity log:\n{filler}\n"
                f"Write 5 short bullet points summarizing the above, then DONE.")
        sys_clean, _ = egress.egress_check(system)
        usr_clean, _ = egress.egress_check(user)
        messages = [{"role": "system", "content": sys_clean},
                    {"role": "user", "content": usr_clean}]
        asked = self._fit_tokens(target, messages, reply_tokens)
        text, usage, _tries = self._chat_one(target, messages, 0.0, reply_tokens,
                                            label="test")
        return {"window": window, "prompt_tokens": sum(est_tokens(m["content"]) for m in messages),
                "reported_prompt_tokens": _usage_tuple(usage)[0], "asked_tokens": asked,
                "text": text, "complete": "done" in text.strip().lower()[-40:]}

    # -- internals ---------------------------------------------------------- #
    def _chat_one(self, target: _Target, messages: list[dict[str, str]],
                  temperature: float, max_tokens: int, *,
                  label: str = "") -> tuple[str, dict[str, Any], int]:
        """One target: POST with capped-backoff retries on transient failures. Returns
        (text, usage, attempts_made) on success; raises LLMError once retries are
        exhausted (the caller may then fall back to the next target)."""
        payload: dict[str, Any] = {
            "model": target.model,
            "temperature": temperature,
            "max_tokens": self._fit_tokens(target, messages, max_tokens),
            "messages": messages,
        }
        if self.cfg.reasoning_effort:     # omit entirely when default -> unchanged wire
            payload["reasoning"] = {"effort": self.cfg.reasoning_effort}
        body = json.dumps(payload).encode("utf-8")
        if self.send_log is None or self._refusal(target):
            return self._send(body, target)

        send = {"label": label, "model": target.model, "host": _host_of(target.base_url),
                "bytes": len(body)}
        row = self.send_log.record_send(send)      # first, so a killed run leaves a trace
        try:
            text, usage, tries = self._send(body, target)
        except LLMError as exc:
            self.send_log.record_send({**send, "attempts": exc.attempts,
                                       "result": _result_of(str(exc))}, row)
            raise
        prompt_tokens, completion_tokens, _total = _usage_tuple(usage)
        self.send_log.record_send({**send, "attempts": tries, "result": "ok",
                                   "prompt_tokens": prompt_tokens,
                                   "completion_tokens": completion_tokens}, row)
        return text, usage, tries

    def _send(self, body: bytes, target: _Target) -> tuple[str, dict[str, Any], int]:
        """``body`` to one target, with retries."""
        last = ""
        tries = self._attempts_for(target)
        for attempt in range(1, tries + 1):
            try:
                text, usage = self._post(body, target)
                return text, usage, attempt
            except _Retryable as exc:
                last = str(exc)
                if attempt < tries:
                    self._sleep(min(2.0 ** attempt, 30.0))
                    continue
                raise LLMError(f"exhausted {tries} retries: {last}", attempts=tries) from exc
        raise LLMError(last or "no attempt made")

    def _refusal(self, target: _Target) -> str:
        """Why nothing may be sent to ``target``, or ""."""
        # Fail-closed egress guard. In local-only mode nothing may leave the machine, so a
        # non-loopback target is refused *before* the send — the same belt-and-suspenders
        # posture privacy/gate.py takes: a routing bug must not become a leak. Raising
        # LLMError (not a crash) keeps the pipeline's degrade contract intact.
        if self.cfg.local_only and not target.is_local:
            return (
                f"local-only mode: refused to send a prompt to non-loopback host "
                f"{_host_of(target.base_url) or target.base_url!r}. Point llm.local_endpoint "
                f"at 127.0.0.1, or set llm.mode to \"hybrid\" to allow a remote model.")
        if not target.key and not target.is_local:
            return f"no API key — save one in Settings, or set ${self.cfg.api_key_env}"
        return ""

    def _post(self, body: bytes, target: _Target) -> tuple[str, dict[str, Any]]:
        refusal = self._refusal(target)
        if refusal:
            raise LLMError(refusal)
        key = target.key or "sk-local"  # local servers ignore Authorization; send a placeholder
        headers = {
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
        }
        if target.provider == "openrouter":       # attribution — OpenRouter only, dropped for local
            headers["HTTP-Referer"] = "https://github.com/naorzadok/throughlog"
            headers["X-Title"] = "throughlog"
        req = urllib.request.Request(
            f"{target.base_url}/chat/completions",
            data=body, method="POST", headers=headers,
        )
        # Pace before we actually send — this is the per-request layer, so retries
        # and fallback-model requests are throttled too (they all count against the
        # provider's per-minute limit). Delays only; never skips the send.
        self._limiter.acquire()
        try:
            with self._opener(req, timeout=self._timeout_for(target)) as resp:
                raw = resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", "replace")[:300]
            except Exception:
                pass
            if exc.code == 429 or 500 <= exc.code < 600:
                raise _Retryable(f"HTTP {exc.code}: {detail}") from exc
            raise LLMError(f"HTTP {exc.code}: {detail}") from exc
        except (urllib.error.URLError, http.client.HTTPException, OSError) as exc:
            # HTTPException covers a reply cut off part way (IncompleteRead), which is
            # neither a URLError nor an OSError and used to end the whole run.
            raise _Retryable(f"network: {str(exc) or type(exc).__name__}") from exc

        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise _Retryable(f"non-JSON response: {raw[:200]}") from exc
        usage = data.get("usage") if isinstance(data, dict) else None
        return _extract_content(data), (usage if isinstance(usage, dict) else {})


def _result_of(error: str) -> str:
    """A failed send in a word or two. Never the message itself: a provider's error text
    can repeat part of the prompt."""
    found = re.search(r"\bHTTP (\d{3})\b", error)
    if found:
        return f"HTTP {found[1]}"
    for sign, result in (("network: ", "no connection"), ("empty completion", "empty reply"),
                         ("reply truncated", "reply cut off")):
        if sign in error:
            return result
    return "failed"


def bad_reply(exc: LLMError) -> bool:
    """The model was reached and what it sent cannot be used. Anything else is an outage."""
    return _result_of(str(exc)) in ("empty reply", "reply cut off")


def from_config(config: dict[str, Any], *, opener: Callable[..., Any] | None = None,
                sleep: Callable[[float], None] = time.sleep) -> LLMClient:
    return LLMClient(LLMConfig.from_config(config), opener=opener, sleep=sleep)


# --------------------------------------------------------------------------- #
# Connectivity smoke test (live) — `python -m throughlog.llm.client --smoke`
# --------------------------------------------------------------------------- #
# Distinct exit codes so a script/CI can branch on *why* a ping failed.
SMOKE_OK = 0          # reachable and answered
SMOKE_HARD = 1        # a real problem — wrong key / base_url / model id; won't self-heal
SMOKE_RATELIMIT = 2   # reachable but throttled (HTTP 429) — transient, not your fault
SMOKE_NO_KEY = 3      # no key configured


def _classify_error(msg: str) -> tuple[str, int]:
    """Map a terminal LLMError message to a one-line verdict + exit code.

    The whole point of the smoke: a *failed* ping must distinguish transient
    free-tier rate-limiting (your account is fine — retry later or add credits)
    from a real auth/config problem (a wrong key, base_url, or model id) that
    will never fix itself. We classify on the message because that is all a
    terminal LLMError carries; unknown failures stay "hard" so a genuine problem
    is never masked as merely transient."""
    low = msg.lower()
    if "no api key" in low:
        return ("NO KEY - save one in Settings, or set $OPENROUTER_API_KEY", SMOKE_NO_KEY)
    if "http 429" in low or "rate-limit" in low or "rate limit" in low:
        return ("RATE-LIMITED (429) - reachable but throttled; transient. "
                "Retry later, or add OpenRouter credits to draw on your own quota.",
                SMOKE_RATELIMIT)
    if "http 401" in low or "http 403" in low:
        return ("AUTH ERROR - key rejected. `tl key status` says which key is used.",
                SMOKE_HARD)
    if "http 404" in low:
        return ("CONFIG ERROR (404) - check llm.base_url and the model id.", SMOKE_HARD)
    if "network" in low or "urlopen" in low or "refused" in low or "timed out" in low:
        return ("UNREACHABLE - could not connect. If this is a local model, is the server "
                "running (e.g. Ollama)? Otherwise check llm.base_url.",
                SMOKE_HARD)
    return (f"FAILED - {msg}", SMOKE_HARD)


def _overall_exit(codes: list[int]) -> int:
    """Collapse per-model probe codes into one process exit code. Success wins
    (any model answered ⇒ the chain works); otherwise report the most
    fundamental problem first: no key > hard error > transient rate-limit."""
    if SMOKE_OK in codes:
        return SMOKE_OK
    if SMOKE_NO_KEY in codes:
        return SMOKE_NO_KEY
    if SMOKE_HARD in codes:
        return SMOKE_HARD
    if SMOKE_RATELIMIT in codes:
        return SMOKE_RATELIMIT
    return SMOKE_HARD


def _smoke(argv: list[str] | None = None) -> int:
    import argparse
    from throughlog.config import load_config

    ap = argparse.ArgumentParser(
        description="Ping each configured model (live) and classify the outcome.")
    ap.add_argument("--smoke", action="store_true")
    ap.add_argument("--quick", action="store_true",
                    help="connectivity only — skip the realistic-workload probe")
    args = ap.parse_args(argv)

    cfg = LLMConfig.from_config(load_config())
    client = LLMClient(cfg)
    targets = client._targets()
    print(f"mode={cfg.mode}  provider={cfg.provider}  base_url={cfg.base_url}"
          f"  reasoning={cfg.reasoning_effort or 'default'}")
    if cfg.mode == "local":
        print("egress      : none — local only, enforced (a non-loopback target is refused)")
    elif cfg.mode == "hybrid":
        print(f"egress      : ALLOWED — falls back to {cfg.model_fallback or '(unset)'} "
              f"at {_host_of(cfg.base_url) or cfg.base_url}")
    chain_desc = " -> ".join(f"{t.model}@{t.base_url}" for t in targets) or "(none configured)"
    print(f"model chain : {chain_desc}")
    key_state = ("present" if cfg.resolve_key()
                 else ("not required (local endpoint)" if cfg.is_local else "MISSING"))
    print(f"api key     : {key_state}")
    problem = cfg.endpoint_problem()
    if problem:
        print(f"\nRESULT: FAILED — {problem}")
        return SMOKE_HARD

    if not targets:
        print("\nRESULT: FAILED — " + (cfg.local_model_problem()
              or "no model configured (set llm.model in config.json)"))
        return SMOKE_HARD

    # Probe each target on its own (no fallback) so the report says exactly which
    # link in the chain works — e.g. primary rate-limited but fallback healthy.
    codes: list[int] = []
    for target in targets:
        try:
            out = client.probe(target)
            print(f"\n  {target.model} @ {target.base_url}\n    OK  <- {out.strip()[:80]!r}")
            codes.append(SMOKE_OK)
        except LLMError as exc:
            verdict, code = _classify_error(str(exc))
            print(f"\n  {target.model} @ {target.base_url}\n    {verdict}")
            codes.append(code)
            continue
        if args.quick:
            continue
        # Connectivity is not capability: a one-word ping succeeds against a server whose
        # context window is far too small to synthesize anything. Exercise the real shape.
        try:
            r = client.probe_workload(target)
            window = f"{r['window']} tok" if r["window"] else "n/a (cloud)"
            counted = r["reported_prompt_tokens"]
            measured = f" (server counted {counted})" if counted else ""
            print(f"    workload  window={window}  prompt~{r['prompt_tokens']} tok{measured}"
                  f"  reply<={r['asked_tokens']} tok")
            if r["complete"]:
                print("    OK  full-size prompt answered completely")
            else:
                print("    TRUNCATED — the reply was cut off. The window is too small for "
                      "this pipeline; give your server a larger one.")
                codes.append(SMOKE_HARD)
        except LLMError as exc:
            verdict, code = _classify_error(str(exc))
            print(f"    workload FAILED — {verdict}")
            codes.append(code)

    rc = _overall_exit(codes)
    summary = {
        SMOKE_OK: "OK - the model chain works.",
        SMOKE_NO_KEY: "NO KEY - add a key to config.json or the API-key env var.",
        SMOKE_HARD: "FAILED - a real auth/config problem (see above); won't self-heal.",
        SMOKE_RATELIMIT: "RATE-LIMITED - every model is throttled right now. "
                         "Transient: retry later, or add OpenRouter credits.",
    }[rc]
    print(f"\nRESULT: {summary}")
    return rc


if __name__ == "__main__":
    import sys
    sys.exit(_smoke())
