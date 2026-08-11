"""Config + project registry loading, and the privacy allowlist.

The privacy allowlist DEFAULTS to the tracked-project paths
(`projects.json` -> signals.paths), plus any explicit `privacy.allowlist_extra`
in config.json. Rather than watching every drive, you only observe directories
that belong to a project you are actually tracking.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parent.parent
CONFIG_PATH = BASE_DIR / "config.json"
PROJECTS_PATH = BASE_DIR / "projects.json"
PROJECTS_EXAMPLE_PATH = BASE_DIR / "projects.example.json"


def load_config(path: str | Path | None = None) -> dict[str, Any]:
    p = Path(path) if path else CONFIG_PATH
    with open(p, encoding="utf-8") as f:
        return json.load(f)


def load_projects(path: str | Path | None = None) -> list[dict[str, Any]]:
    """Load the project registry. `projects.json` is user-specific and gitignored
    (like config.json) because its signal paths define the privacy allowlist; on a
    fresh clone it is absent, so we fall back to the shipped example template. The
    example's paths don't exist on the user's machine, so the allowlist fails
    closed (nothing observed) until they configure or run `tl init`."""
    if path:
        with open(path, encoding="utf-8") as f:
            return json.load(f).get("projects", [])
    src = PROJECTS_PATH if PROJECTS_PATH.exists() else PROJECTS_EXAMPLE_PATH
    if not src.exists():
        return []
    with open(src, encoding="utf-8") as f:
        return json.load(f).get("projects", [])


def allowlist_roots(config: dict[str, Any] | None = None,
                    projects: list[dict[str, Any]] | None = None) -> list[Path]:
    """Resolve the directory allowlist: every tracked project's signal paths,
    plus config `privacy.allowlist_extra`. Returns absolute, existing-or-not paths.
    """
    if projects is None:
        projects = load_projects()
    if config is None:
        try:
            config = load_config()
        except FileNotFoundError:
            config = {}

    roots: list[Path] = []
    for proj in projects:
        for raw in proj.get("signals", {}).get("paths", []) or []:
            roots.append(Path(raw))

    for raw in config.get("privacy", {}).get("allowlist_extra", []) or []:
        roots.append(Path(raw))

    # De-dup by normalized form, preserve order.
    seen: set[str] = set()
    out: list[Path] = []
    for r in roots:
        key = os.path.normcase(os.path.abspath(str(r)))
        if key not in seen:
            seen.add(key)
            out.append(r)
    return out


def data_dir(config: dict[str, Any] | None = None) -> Path:
    cfg = config if config is not None else (load_config() if CONFIG_PATH.exists() else {})
    return BASE_DIR / cfg.get("paths", {}).get("data_dir", "data")


def budget_for_model(model: str) -> int:
    """Resolve the ``"auto"`` per-call input budget from the configured model's tier.
    Chunking is a fidelity tax paid only to protect a WEAK model — a strong long-context
    model should be fed raw detail — so the budget scales with model capability:

    * free tier (``:free``, the default Nemotron/Qwen) -> 6000 (conservative);
    * a known frontier long-context family -> ~200000 (effectively "never chunk");
    * anything else (a capable paid/local model) -> 16000.
    """
    m = (model or "").lower()
    if ":free" in m:
        return 6000
    frontier = ("claude", "sonnet", "opus", "haiku", "gpt-4", "gpt-5", "gpt4", "o1",
                "o3", "o4", "gemini")
    if any(k in m for k in frontier):
        return 200000
    return 16000


#: Fraction of a local window the ``"auto"`` budget hands to the prompt. Deliberately *half*,
#: not the two-thirds that looks natural, because the budget is denominated in ``est_tokens``
#: (``len//4``) and that heuristic is calibrated on English prose. Our event lines are not
#: prose — ``[21:52] file modified: ~\Desktop\...\throughlog\llm\client.py`` is timestamps,
#: backslashes and snake_case, all of which tokenize far denser than 4 chars/token. Measured
#: against a real server's own tokenizer on a real day (440 events): the rendered event block
#: came back **1.43x** its estimate (11,023 est -> 15,738 real), while the prose scaffolding
#: measured 0.92x. At two thirds of an 8192 window that lands a "5,461-token" prompt on the
#: server as ~7,600 real tokens, leaving too little for the reply; at one half it lands as
#: ~5,600 and the full ``entry_max_tokens`` reply still fits. Against a 128k cloud window the
#: same estimator error is free, which is why it went unnoticed for so long.
LOCAL_BUDGET_FRACTION = 0.5


def local_input_budget(config: dict[str, Any]) -> int:
    """The ``"auto"`` input budget when prompts go to an in-machine model: derived from the
    window that server actually has, not from the cloud model id.

    A local server's limit is a hard wall a few thousand tokens wide, and overflowing it is
    the difference between real journal prose and a silently truncated stub — so the budget
    must come from the machine, never from ``llm.model`` (which in local mode names a cloud
    model that isn't even being called). See ``LOCAL_BUDGET_FRACTION`` for why only half the
    window is offered to the prompt; the rest absorbs the estimator's bias on path-heavy
    content plus the reply and the chat template."""
    from throughlog.llm import local as local_backend

    llm = (config.get("llm", {}) or {})
    try:
        override = int(llm.get("local_context", 0) or 0)
    except (TypeError, ValueError):
        override = 0
    window = local_backend.resolve_context(
        str(llm.get("local_endpoint", "") or ""), str(llm.get("local_model", "") or ""),
        override=override)
    return max(512, int(window * LOCAL_BUDGET_FRACTION))


def cap_to_local_window(budget: int, config: dict[str, Any]) -> int:
    """A hand-set ``max_input_tokens``, held to what the local server can actually accept.

    ``"auto"`` derives from the window (``local_input_budget``), but an explicit integer used
    to be honoured verbatim — so ``max_input_tokens: 6000`` against an 8192-token local server
    produced a prompt *estimated* at 6000 and *delivered* at ~8600 (see
    ``LOCAL_BUDGET_FRACTION`` for the bias), which llama.cpp rejects outright with a 400.
    Nothing downstream recovers that: ``LLMClient._fit_tokens`` clamps the *reply*, and here it
    is the prompt that overflows, so every call fails and the whole day degrades to the
    deterministic archive. A budget the server cannot accept is not a preference, it is a
    broken run — so the number is capped rather than obeyed, and the CLI preflight says so.

    Only ever shrinks, and only when prompts are going to a local server: the cloud path and
    the ``<= 0`` legacy condense path are byte-identical."""
    if budget <= 0:
        return budget
    llm = config.get("llm", {}) or {}
    from throughlog.llm.client import _derive_mode
    if _derive_mode(llm.get("mode"), str(llm.get("provider", "") or "")) == "cloud":
        return budget
    return min(budget, local_input_budget(config))


def _resolve_input_budget(raw: Any, config: dict[str, Any]) -> int:
    """Map the ``max_input_tokens`` config value to an int budget: ``"auto"`` -> tier
    (via ``budget_for_model`` on ``llm.model``, or the discovered window when the prompts
    are going to a local server); an int/number -> itself, capped to the local window when
    there is one; junk -> 0 (the legacy condense path, byte-identical)."""
    if isinstance(raw, str):
        if raw.strip().lower() == "auto":
            llm = config.get("llm", {}) or {}
            from throughlog.llm.client import _derive_mode
            if _derive_mode(llm.get("mode"), str(llm.get("provider", "") or "")) != "cloud":
                return local_input_budget(config)
            return budget_for_model(llm.get("model", ""))
        try:
            explicit = int(raw.strip())
        except ValueError:
            return 0
    else:
        try:
            explicit = max(0, int(raw))
        except (TypeError, ValueError):
            return 0
    # Capped outside the try: a probe failure inside must not be mistaken for junk input
    # and silently turn the budget off.
    return cap_to_local_window(explicit, config)


def synthesis_options_from(config: dict[str, Any] | None = None):
    """Build the Phase-2 SynthesisOptions from `config.synthesis.*`. The PRODUCT default
    is journaling ON (the tier-2 detailed journal is valuable and the calls are cheap on
    free models), so a missing/legacy `synthesis` block still enables it — distinct from
    the SynthesisOptions() library default, which is OFF for test/caller byte-identity.

    The batching knobs (`entry_batch`/`max_input_tokens`/`max_batch_days`) default to the
    OLD per-day, condense-on-overflow behavior when absent, so a legacy config.json upgrades
    without a surprise; a fresh `config.example.json` opts into adaptive/auto/7."""
    from throughlog.synthesize import SynthesisOptions

    if config is None:
        try:
            config = load_config()
        except FileNotFoundError:
            config = {}
    syn = config.get("synthesis", {}) or {}
    period = str(syn.get("entry_period", "month")).strip().lower()
    cadence = str(syn.get("summary_cadence", "off")).strip().lower()
    batch = str(syn.get("entry_batch", "day")).strip().lower()
    return SynthesisOptions(
        write_entries=bool(syn.get("write_entries", True)),
        entry_max_tokens=int(syn.get("entry_max_tokens", 1500)),
        entry_period=period if period in ("month", "week") else "month",
        summary_cadence=cadence if cadence in ("off", "weekly", "monthly") else "off",
        # Also a PRODUCT default of ON (library default stays OFF, as above): a project
        # whose whole batch is byte-identical has nothing new to say, and re-billing its
        # overview every night is the difference between a nightly run that fits inside a
        # free tier's daily request cap and one that spends it on repetition. Safe to turn
        # on only because it no longer outranks a day still owed an entry — see the
        # `unchanged` short-circuit in synthesize.run.
        skip_unchanged=bool(syn.get("skip_unchanged", True)),
        entry_batch=batch if batch in ("day", "week", "adaptive") else "day",
        max_input_tokens=_resolve_input_budget(syn.get("max_input_tokens", 0), config),
        max_batch_days=max(1, int(syn.get("max_batch_days", 7) or 7)),
    )


def diff_policy_from(config: dict[str, Any] | None = None,
                     projects: list[dict[str, Any]] | None = None):
    """Build the (opt-in, default-OFF) DiffPolicy from `config.privacy.*` plus the
    per-project `signals.ignore_globs`. With no config the policy captures nothing,
    so the gate strips diffs exactly as before."""
    from throughlog.privacy.diff_policy import DiffPolicy

    if config is None:
        try:
            config = load_config()
        except FileNotFoundError:
            config = {}
    if projects is None:
        projects = load_projects()

    priv = config.get("privacy", {}) or {}
    globs: list[str] = []
    for proj in projects:
        for g in proj.get("signals", {}).get("ignore_globs", []) or []:
            globs.append(g)
    for g in priv.get("ignore_globs", []) or []:
        globs.append(g)

    return DiffPolicy(
        capture_diffs=bool(priv.get("capture_diffs", False)),
        max_lines=int(priv.get("diff_max_lines", 400)),
        max_bytes=int(priv.get("diff_max_bytes", 65536)),
        ignore_globs=tuple(dict.fromkeys(globs)),          # de-dup, preserve order
        clipboard_preview=bool(priv.get("clipboard_preview", False)),
        clipboard_preview_chars=int(priv.get("clipboard_preview_chars", 256)),
        # Structure, not content. Absent from config these stay off, so a bare
        # `{}` still yields DEFAULT_POLICY; config.example.json is what opts in.
        diff_digest=bool(priv.get("diff_digest", False)),
        commit_body=bool(priv.get("commit_body", False)),
        diffstat=bool(priv.get("diffstat", False)),
    )


def app_policy_from(config: dict[str, Any] | None = None):
    """Build the sensitive-app denylist from `config.privacy.*`.

    Note the default here is **on** (`deny_sensitive_apps` defaults True) while the
    `AppPolicy` dataclass default is off. That asymmetry is deliberate and the
    opposite way round from `diff_policy_from`: a diff toggle that defaults off is a
    privacy *guarantee*, whereas a denylist that defaults off is a privacy *hole* —
    an existing user upgrading would keep recording their banking tabs until they
    found a setting. The dataclass default stays off purely so `DEFAULT_APP_POLICY`
    is a no-op and library callers/tests are byte-identical to before the feature.
    """
    from throughlog.privacy.app_policy import AppPolicy, resolve_denylist

    if config is None:
        try:
            config = load_config()
        except FileNotFoundError:
            config = {}

    priv = config.get("privacy", {}) or {}
    procs, titles = resolve_denylist(priv.get("app_denylist", []) or [])
    return AppPolicy(
        enabled=bool(priv.get("deny_sensitive_apps", True)),
        processes=procs,
        titles=titles,
    )
