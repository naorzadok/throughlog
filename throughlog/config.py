"""Config + project registry loading, and the privacy allowlist.

The privacy allowlist DEFAULTS to the tracked-project paths
(`projects.json` -> signals.paths), plus any explicit `privacy.allowlist_extra`
in config.json. Rather than watching every drive, you only observe directories
that belong to a project you are actually tracking.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from throughlog import safejson

BASE_DIR = Path(__file__).resolve().parent.parent
CONFIG_PATH = BASE_DIR / "config.json"
PROJECTS_PATH = BASE_DIR / "projects.json"
PROJECTS_EXAMPLE_PATH = BASE_DIR / "projects.example.json"


def load_config(path: str | Path | None = None) -> dict[str, Any]:
    p = Path(path) if path else CONFIG_PATH
    data = safejson.read_object(p)
    if data is None:
        raise FileNotFoundError(f"No such file: {p}")
    return data


def is_sample_value(value: Any) -> bool:
    """Is this credential a placeholder copied from an example? One shipped in
    `config.example.json` until this check existed, so anyone could have known it. A sample
    value is treated as no credential at all, never as one that happens to be public."""
    return any(mark in str(value or "").lower()
               for mark in ("change-me", "changeme", "your-key", "your_key", "sk-or-..."))


def load_projects(path: str | Path | None = None) -> list[dict[str, Any]]:
    """Load the project registry. `projects.json` is user-specific and gitignored
    (like config.json) because its signal paths define the privacy allowlist; on a
    fresh clone it is absent, so we fall back to the shipped example template. The
    example's paths don't exist on the user's machine, so the allowlist fails
    closed (nothing observed) until they configure or run `tl init`."""
    if path:
        if not Path(path).exists():
            raise FileNotFoundError(f"No such file: {path}")
        return safejson.read_projects(path)[1]
    src = PROJECTS_PATH if PROJECTS_PATH.exists() else PROJECTS_EXAMPLE_PATH
    return safejson.read_projects(src)[1]


def registered_projects() -> list[dict[str, Any]] | None:
    """The user's own registry, or None when it is missing, unreadable or without its
    ``projects`` list. For decisions that must not mistake "unknown" for "no projects", such as deleting old days."""
    try:
        return load_projects(PROJECTS_PATH)
    except (OSError, ValueError):
        return None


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


def build_allowlist(config: dict[str, Any], projects: list[dict[str, Any]]) -> Any:
    """The boundary capture works within: the tracked folders, and the git addresses of
    the same projects for reports that name one instead of a folder."""
    from throughlog.privacy.allowlist import Allowlist
    remotes = [r for p in projects
               for r in (p.get("signals", {}) or {}).get("git_remotes", []) or [] if r]
    return Allowlist(allowlist_roots(config, projects), remotes)


def data_dir(config: dict[str, Any] | None = None) -> Path:
    cfg = config if config is not None else (load_config() if CONFIG_PATH.exists() else {})
    return BASE_DIR / cfg.get("paths", {}).get("data_dir", "data")


def agent_drop_dir(config: dict[str, Any] | None = None) -> Path:
    """Where agents leave reports and capture reads them.

    One function for both sides: if they disagree, reports are written and never read.
    """
    return data_dir(config) / "agent_drop"


def budget_for_model(model: str) -> int:
    """The ``"auto"`` input budget guessed from the model *id string* — the last resort.

    Chunking is a fidelity tax paid only to protect a WEAK model, so the budget scales with
    what the id suggests: ``:free`` -> 6000 (conservative), a known frontier long-context
    family -> ~200000 (effectively "never chunk"), anything else -> 16000.

    Every one of those is a guess about a *capability* made from a *name*, and the shipped
    default proves how badly that can go: ``nvidia/nemotron-3-super-120b-a12b:free`` is a
    262,144-token model filed under 6,000 because its id ends in a billing suffix. So this
    is now the fallback and :func:`cloud_input_budget` asks the provider first.
    """
    m = (model or "").lower()
    if ":free" in m:
        return 6000
    frontier = ("claude", "sonnet", "opus", "haiku", "gpt-4", "gpt-5", "gpt4", "o1",
                "o3", "o4", "gemini")
    if any(k in m for k in frontier):
        return 200000
    return 16000


def ensure_model_catalog(config: dict[str, Any], *, opener: Any = None) -> tuple[int, str]:
    """Refresh the cached provider catalog if it is stale, and report what this model got.

    Split out from :func:`cloud_input_budget_detail` because budget resolution is a hot,
    synchronous path called from everywhere including tests, and a path that *might* open a
    socket is not one. Only a command that has already decided to talk to a provider calls
    this — once, up front, before options are resolved so the same run gets the benefit.
    """
    return cloud_input_budget_detail(config, allow_fetch=True, opener=opener)


def cloud_input_budget_detail(config: dict[str, Any], *, allow_fetch: bool = False,
                              opener: Any = None) -> tuple[int, str]:
    """``(budget, source)`` for a cloud model, preferring what the provider actually says.

    Three rungs, each strictly better informed than the one below it:

    1. ``llm.context_window`` — an explicit number the user set, honoured verbatim;
    2. the provider's own ``/models`` catalog (``llm/catalog.py``, cached for a week),
       times :data:`LOCAL_BUDGET_FRACTION`;
    3. :func:`budget_for_model`, the id-string guess, unchanged and byte-identical.

    ``allow_fetch`` defaults **off** here: this is reached from ``"auto"`` budget resolution,
    which happens on every run and in every test, and it must never open a socket. The
    refresh is :func:`ensure_model_catalog`, called deliberately by the commands that were
    going to talk to a provider anyway.

    The same fraction as the local path, for the same reason: ``est_tokens`` is calibrated
    on prose and under-counts our path-heavy event lines by a measured 1.43x, so half a
    window is what actually lands inside it once the reply and the chat template are paid
    for. On a 262k window that costs nothing anyone will notice; on a small one it is the
    difference between an entry and an HTTP 400.
    """
    llm = (config.get("llm", {}) or {})
    override = 0
    try:
        override = int(llm.get("context_window", 0) or 0)
    except (TypeError, ValueError):
        override = 0
    if override > 0:
        return max(512, int(override * LOCAL_BUDGET_FRACTION)), "config"

    from throughlog.llm import catalog
    from throughlog.llm.client import _derive_mode
    mode = _derive_mode(llm.get("mode"), str(llm.get("provider", "") or ""))
    window, source = catalog.context_window(
        str(llm.get("model", "") or ""), str(llm.get("endpoint", "") or ""),
        data_dir=data_dir(config), mode=mode, opener=opener, allow_fetch=allow_fetch)
    if window > 0:
        return max(512, int(window * LOCAL_BUDGET_FRACTION)), source
    return budget_for_model(llm.get("model", "")), "tier"


def cloud_input_budget(config: dict[str, Any]) -> int:
    return cloud_input_budget_detail(config)[0]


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
            return cloud_input_budget(config)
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


# Settings of features that no longer exist: (section, key), key None = the section.
_REMOVED_SETTINGS = (
    ("relay", None), ("sync", None),
    ("privacy", "capture_diffs"), ("privacy", "clipboard_preview"),
    ("privacy", "clipboard_preview_chars"),
    ("capture", "enable_clipboard"), ("capture", "clipboard_check_interval_sec"),
    ("integrations", "github"),
)


def removed_settings_notice(config: dict[str, Any]) -> str:
    """One plain line naming the settings in ``config`` that no longer do anything,
    or "". They are ignored, never an error, and the file is not rewritten."""
    found: list[str] = []
    for section, key in _REMOVED_SETTINGS:
        if key is None:
            if section in config:
                found.append(section)
        elif isinstance(config.get(section), dict) and key in config[section]:
            found.append(f"{section}.{key}")
    if not found:
        return ""
    note = ("Ignored settings of removed features: " + ", ".join(found)
            + ". You can delete them from config.json.")
    priv = config.get("privacy")
    if (isinstance(priv, dict) and priv.get("capture_diffs")
            and not (priv.get("commit_body") and priv.get("diffstat"))):
        note += (" Commit bodies and diffstat now need privacy.commit_body "
                 "and privacy.diffstat.")
    return note


def diff_policy_from(config: dict[str, Any] | None = None,
                     projects: list[dict[str, Any]] | None = None):
    """Build the (opt-in, default-OFF) DiffPolicy from `config.privacy.*` plus the
    per-project `signals.ignore_globs`. With no config the policy keeps nothing."""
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
        max_lines=int(priv.get("diff_max_lines", 400)),
        max_bytes=int(priv.get("diff_max_bytes", 65536)),
        ignore_globs=tuple(dict.fromkeys(globs)),          # de-dup, preserve order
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
