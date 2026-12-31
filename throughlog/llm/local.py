"""Local, in-machine LLM backend — the self-contained alternative to a cloud key.

ThroughLog connects to a model server the user installs and runs themselves (Ollama, llama.cpp,
LM Studio — anything OpenAI-compatible on this machine), so the whole pipeline runs with NO API
key and NO network egress. It does not install, download or start one. What is left here is
finding Ollama's models, discovering the server's context window, and pointing config at it.
Every probe is best-effort and testable with an injected `opener`. LLM failure is never fatal
upstream: a missing model / dead server surfaces as an `LLMError` and the pipeline degrades
deterministically, exactly as with the cloud.
"""

from __future__ import annotations

import json
import socket
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable

# 127.0.0.1, not "localhost": where Ollama binds, and it dodges the Windows IPv6-first
# ("::1") connect delay that makes a refused "localhost" probe take ~1s per call.
DEFAULT_OLLAMA = "http://127.0.0.1:11434"

# What to assume when the window cannot be established: llama.cpp's own default. Guessing
# LOW is the safe direction — it makes the pipeline chunk more than necessary, whereas
# guessing high silently truncates output.
CONSERVATIVE_N_CTX = 2048


# --------------------------------------------------------------------------- #
# Ollama detection — stdlib (the zero-download on-ramp)
# --------------------------------------------------------------------------- #
def ollama_models(endpoint: str = DEFAULT_OLLAMA, *,
                  opener: Callable[..., Any] | None = None) -> list[dict[str, Any]]:
    """Models a running Ollama has, via ``GET /api/tags``. Returns [] when
    Ollama isn't running — never raises (it's a best-effort probe)."""
    from throughlog.llm.client import open_url

    opener = opener or open_url
    try:
        with opener(f"{endpoint.rstrip('/')}/api/tags", timeout=1) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
        return [{"name": m.get("name", ""), "size_bytes": int(m.get("size") or 0)}
                for m in (data.get("models") or []) if m.get("name")]
    except Exception:
        return []


# --------------------------------------------------------------------------- #
# Reachability
# --------------------------------------------------------------------------- #
def port_in_use(host: str, port: int, *, timeout: float = 0.4) -> bool:
    """Is something listening there? Lets a run say up front that no model server answers."""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


# --------------------------------------------------------------------------- #
# Context discovery — never assume the window
# --------------------------------------------------------------------------- #
def probe_context(endpoint: str, model: str = "", *,
                  opener: Callable[..., Any] | None = None) -> int:
    """Best-known context window (in tokens) of the server at ``endpoint``, or 0 if unknown.

    ``GET /v1/models`` is deliberately NOT consulted: it lists model ids and no window, so it
    cannot answer this question. Instead:
      1. Ollama — ``POST /api/show`` reports ``model_info["<arch>.context_length"]``;
      2. unknown (0) — the caller falls back to ``CONSERVATIVE_N_CTX`` rather than guess high.
    An endpoint off this machine is never asked: ``llm.mode=local`` opens no such connection,
    not even for metadata. Never raises; an unreachable or surprising server yields 0."""
    from throughlog.llm.client import _loopback_host, open_url

    if not _loopback_host(endpoint):
        return 0
    root = endpoint.rstrip("/").removesuffix("/v1")
    opener = opener or open_url
    try:
        req = urllib.request.Request(f"{root}/api/show", method="POST",
                                     data=json.dumps({"model": model}).encode("utf-8"),
                                     headers={"Content-Type": "application/json"})
        with opener(req, timeout=2) as resp:
            info = json.loads(resp.read().decode("utf-8", "replace")).get("model_info") or {}
        for key, val in info.items():
            if key.endswith(".context_length"):
                return int(val)
    except Exception:
        return 0
    return 0


def resolve_context_detail(endpoint: str, model: str = "", *, override: int = 0,
                           opener: Callable[..., Any] | None = None) -> tuple[int, str]:
    """``(window, source)`` where source is ``"config"`` (an explicit ``llm.local_context``),
    ``"server"`` (discovered), or ``"assumed"`` (nothing could tell us, so the conservative
    floor). The source matters as much as the number: an *assumed* 2048 against a server
    actually serving 8192 wastes three quarters of the window on every call, and the only
    way a user ever finds that out is if we say so."""
    if override and override > 0:
        return int(override), "config"
    found = probe_context(endpoint, model, opener=opener)
    return (found, "server") if found else (CONSERVATIVE_N_CTX, "assumed")


def resolve_context(endpoint: str, model: str = "", *, override: int = 0,
                    opener: Callable[..., Any] | None = None) -> int:
    """The window to budget against: an explicit ``llm.local_context`` override, else what the
    server tells us, else the conservative floor. Always returns a usable positive number, so
    callers never have to handle "unknown"."""
    return resolve_context_detail(endpoint, model, override=override, opener=opener)[0]


# --------------------------------------------------------------------------- #
# Config write — reuse the guarded chokepoint (no new config path)
# --------------------------------------------------------------------------- #
def configure(*, endpoint: str, model: str, mode: str = "local",
              config_path: str | Path | None = None) -> dict[str, Any]:
    """Point config at a local model: mode + provider=local + local_endpoint + local_model,
    written through the same known-keys-only ``appconfig.update_llm`` chokepoint the dashboard
    uses. ``mode`` defaults to ``"local"`` — choosing a local model means no egress unless the
    caller explicitly asks for ``"hybrid"``."""
    from throughlog import appconfig
    return appconfig.update_llm(
        {"mode": mode, "provider": "local", "local_endpoint": endpoint, "local_model": model},
        config_path=config_path)
