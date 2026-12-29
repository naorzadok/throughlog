"""What the cloud provider says its models can actually take.

``budget_for_model`` guessed a context window from the *model id string*: ``:free`` meant
6,000 tokens, a name containing "claude"/"gpt-4"/"gemini" meant 200,000, everything else
16,000. Every part of that is wrong about the model this product ships with. The default
``nvidia/nemotron-3-super-120b-a12b:free`` is a 262,144-token model, and the rule filed it
under "weak, chunk aggressively" purely because the id ends in ``:free`` — a *billing*
fact that the rule read as a *capability* one. So the strongest available signal was
thrown away and every day was packed as though the window were 4% of its real size.

The provider already publishes the answer. OpenRouter's ``GET /models`` is public,
unauthenticated, carries no user data in either direction, and reports both the model's
own ``context_length`` and — more usefully — ``top_provider.context_length``, which is
what the endpoint will *actually* accept rather than what the weights theoretically
support. Any OpenAI-compatible provider that implements ``/models`` answers the same way.

Design rules, all of them about failing toward the old behaviour:

* **The answer is cached to disk and refreshed rarely** (:data:`CACHE_TTL_SEC`, 7 days).
  A context window is a property of a model, not of this minute, and a synthesis run that
  cannot start until a network round-trip completes is the failure this whole area of the
  codebase has been fixing.
* **Never in local mode.** ``llm.mode == "local"`` is an enforced no-egress promise
  (``llm/local.py``), and a metadata GET is still a packet leaving the machine. The mode
  check happens in the caller *before* this module is reached; :func:`context_window`
  refuses on its own too, because a routing bug must not become the thing that breaks it.
* **Unknown is not an error.** No network, a provider without ``/models``, a model id the
  catalog has never heard of, a malformed body — each returns 0 and the caller keeps the
  static tier guess it has always used.
* **The source travels with the number**, exactly as ``local.resolve_context_detail``
  does. "16,000 because we recognised nothing" and "262,144 because the provider said so"
  are different facts, and a user only ever discovers the first one if we say it out loud.
"""

from __future__ import annotations

import json
import time
import urllib.request
from pathlib import Path
from typing import Any, Callable

#: A model's context window does not change between Tuesdays. Long enough that no ordinary
#: run pays for a fetch, short enough that a provider raising a limit is picked up without
#: anyone having to know this file exists.
CACHE_TTL_SEC = 7 * 24 * 3600

#: The metadata GET is not on any hot path — it happens at most once a week — but it must
#: never be the reason a nightly run hangs. Shorter than the LLM timeout by two orders.
FETCH_TIMEOUT_SEC = 6.0

CACHE_NAME = "model_catalog.json"


def models_url(endpoint: str) -> str:
    """The provider's model-list URL derived from the configured chat endpoint, or ``""``.

    Derived rather than configured because a second URL to keep in sync is a second URL to
    get wrong, and because the whole point is to ask *the endpoint the prompts go to*. Only
    an endpoint that names ``/chat/completions`` is rewritten: anything else is a shape we
    do not recognise, and inventing a URL for it would mean sending a request to a path the
    user never configured.
    """
    e = str(endpoint or "").strip().rstrip("/")
    if not e.endswith("/chat/completions"):
        return ""
    return e[: -len("/chat/completions")] + "/models"


def _parse(body: Any) -> dict[str, int]:
    """``{model_id: window}`` from a provider's ``/models`` body; unusable entries dropped."""
    out: dict[str, int] = {}
    data = (body or {}).get("data") if isinstance(body, dict) else None
    if not isinstance(data, list):
        return out
    for item in data:
        if not isinstance(item, dict):
            continue
        mid = str(item.get("id") or "").strip()
        if not mid:
            continue
        # `top_provider` is what the endpoint will really accept for this model, which can
        # be well below what the weights support. Budgeting against the larger number is
        # how a prompt gets rejected outright, so the narrower one wins when both exist.
        n = 0
        top = item.get("top_provider")
        if isinstance(top, dict):
            n = _int(top.get("context_length"))
        if n <= 0:
            n = _int(item.get("context_length"))
        if n > 0:
            out[mid] = n
    return out


def _int(v: Any) -> int:
    try:
        n = int(v)
    except (TypeError, ValueError):
        return 0
    return n if n > 0 else 0


def _cache_path(data_dir: Path | str | None) -> Path | None:
    return Path(data_dir) / CACHE_NAME if data_dir else None


def read_cache(data_dir: Path | str | None, *, now: float | None = None
               ) -> dict[str, int] | None:
    """The cached catalog if it is present and fresh, else ``None`` (never raises)."""
    path = _cache_path(data_dir)
    if not path:
        return None
    try:
        blob = json.loads(path.read_text(encoding="utf-8"))
        age = (now if now is not None else time.time()) - float(blob.get("fetched") or 0)
        if age < 0 or age > CACHE_TTL_SEC:
            return None
        models = blob.get("models")
        return {str(k): int(v) for k, v in models.items()} if isinstance(models, dict) else None
    except Exception:
        return None


def write_cache(data_dir: Path | str | None, models: dict[str, int], *,
                now: float | None = None) -> None:
    """Persist the catalog (tmp+replace, like every other status file here). Never raises —
    a store we cannot write costs a fetch next time and nothing else."""
    path = _cache_path(data_dir)
    if not path or not models:
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(
            {"fetched": now if now is not None else time.time(), "models": models},
            indent=2), encoding="utf-8")
        tmp.replace(path)
    except Exception:
        pass


def fetch(url: str, *, opener: Callable[..., Any] | None = None) -> dict[str, int]:
    """``{model_id: window}`` from a provider's ``/models``; ``{}` on any failure.

    No API key is sent. The endpoint is public on OpenRouter, and a key would turn a
    capability lookup into an authenticated request against the user's account for no gain.
    """
    if not url:
        return {}
    op = opener or urllib.request.urlopen
    try:
        req = urllib.request.Request(url, method="GET",
                                     headers={"Accept": "application/json"})
        with op(req, timeout=FETCH_TIMEOUT_SEC) as resp:
            return _parse(json.loads(resp.read().decode("utf-8", "replace")))
    except Exception:
        return {}


def context_window(model: str, endpoint: str, *, data_dir: Path | str | None = None,
                   mode: str = "cloud", opener: Callable[..., Any] | None = None,
                   now: float | None = None, allow_fetch: bool = True) -> tuple[int, str]:
    """``(window, source)`` for a cloud model — ``"catalog"`` when the provider answered
    (from the cache or a fresh fetch), ``(0, "unknown")`` when nothing could tell us.

    Returning 0 rather than a guess is deliberate: the guess belongs to the caller, which
    already has one and has had it since before this module existed.
    """
    mid = str(model or "").strip()
    if not mid or mode == "local":
        return 0, "unknown"          # no-egress mode; also see the module docstring
    cached = read_cache(data_dir, now=now)
    if cached is not None:
        n = _int(cached.get(mid))
        return (n, "catalog") if n else (0, "unknown")
    if not allow_fetch:
        return 0, "unknown"
    models = fetch(models_url(endpoint), opener=opener)
    if not models:
        return 0, "unknown"
    write_cache(data_dir, models, now=now)
    n = _int(models.get(mid))
    return (n, "catalog") if n else (0, "unknown")
