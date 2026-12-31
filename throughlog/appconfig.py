"""Guarded writers for ``config.json`` / ``projects.json`` behind the settings UI.

The dashboard ([throughlog/server.py](server.py)) lets a non-technical user configure ThroughLog
from the browser instead of hand-editing JSON. Those writes are security-relevant —
``projects.json`` ``signals.paths`` drive the privacy allowlist
(:func:`throughlog.config.allowlist_roots`), so adding a project is what *makes a directory
observable*. This module is the deliberately conservative chokepoint for them:

  * **Pure + atomic.** No ``http.server`` import; every write goes through a
    tmp-file ``replace`` so a crash never leaves a half-written config (same trick as
    :meth:`throughlog.capture.Supervisor.write_status`).
  * **Known keys only.** Config writes touch a fixed allow-set per section and
    preserve every other key already on disk (so a UI bug can't drop your Slack
    webhook). Seeds from ``config.example.json`` on first write.
  * **Merge-only projects.** :func:`add_project` never edits or deletes an existing
    project (same contract as :func:`throughlog.onboard.init_registry`); it reuses
    :func:`throughlog.onboard.build_project` to infer signals from the folder on disk.
  * **Confirm-before-widening.** :func:`allowlist_delta` lets the caller show exactly
    which directory would become observable, so the UI can require an explicit
    confirmation before the allowlist grows. No LLM, no network, fully testable.
"""

from __future__ import annotations

import os
from datetime import date, datetime
from pathlib import Path
from typing import Any

from throughlog import config as cfgmod
from throughlog import keystore, safejson

# The only keys the settings UI may write, per config section. Anything else on
# disk is preserved untouched.
ALLOWED_LLM = frozenset({"api_key", "model", "base_url", "model_fallback",
                         "provider", "api_key_env", "local_endpoint", "local_model",
                         "reasoning_effort", "max_requests_per_min", "mode",
                         "local_context", "local_timeout_sec"})
# Egress modes for `llm.mode`. Validated on write because this key is a PRIVACY control,
# not a preference: a typo that silently fell back to a cloud-capable chain would defeat
# the guarantee. An unrecognised value is rejected rather than coerced.
LLM_MODES = frozenset({"cloud", "local", "hybrid"})
ALLOWED_PRIVACY = frozenset({"diff_max_lines", "diff_max_bytes",
                             "allowlist_extra", "ignore_globs",
                             "deny_sensitive_apps", "app_denylist",
                             "diff_digest", "commit_body", "diffstat",
                             "privacy_mode"})
ALLOWED_RETENTION = frozenset({"enabled", "raw_days", "sidecar_days",
                               "auto_delete_agreed"})
ALLOWED_SYNTHESIS = frozenset({"write_entries", "entry_period", "summary_cadence",
                               "entry_max_tokens", "skip_unchanged",
                               "entry_batch", "max_input_tokens", "max_batch_days",
                               "run_window_days", "catch_up_days"})
# Weekdays a project may be scheduled on (plus "daily" = every run), for the per-project
# synthesis-day picker. Enforced by update_project_synthesis so a bad value can't land.
SYNTHESIS_DAYS = frozenset({"daily", "mon", "tue", "wed", "thu", "fri", "sat", "sun"})
ALLOWED_INIT = frozenset({"llm_enrich"})
# What the code does when a key is missing, for the keys a Settings form sends. A form
# always sends every field, so a missing key that comes back with this value was not
# touched. Writing it would look like the user's own choice and withdraw the offer of the
# new default (upgrade.py).
WITHOUT_KEY: dict[str, dict[str, Any]] = {
    "llm": {"provider": "openrouter", "model_fallback": "", "reasoning_effort": "",
            "max_requests_per_min": 0},
    "privacy": {"diff_digest": False, "commit_body": False, "deny_sensitive_apps": True,
                "app_denylist": [], "diff_max_lines": 400, "diff_max_bytes": 65536},
    "retention": {"enabled": True, "raw_days": 90, "sidecar_days": 90,
                  "auto_delete_agreed": ""},
    "synthesis": {"write_entries": True, "skip_unchanged": True, "entry_period": "month",
                  "summary_cadence": "off", "entry_batch": "day", "max_input_tokens": 0,
                  "max_batch_days": 7},
    "init": {"llm_enrich": False},
}
# What the offer of new defaults (upgrade.py) may write: never a key, where prompts may
# go, what may be observed, the switch that deletes titles, or the agreement to automatic
# deletion.
_OFFERABLE = {
    "llm": ALLOWED_LLM - {"api_key", "mode", "provider", "base_url"},
    "privacy": ALLOWED_PRIVACY - {"allowlist_extra", "privacy_mode"},
    "retention": ALLOWED_RETENTION - {"auto_delete_agreed"},
    "synthesis": ALLOWED_SYNTHESIS,
}


# --------------------------------------------------------------------------- #
# Low-level helpers
# --------------------------------------------------------------------------- #
def _load_config_or_seed(path: Path) -> dict[str, Any]:
    """Current ``config.json`` if present, else the shipped example as a starting
    point (so the first browser write produces a complete, valid file). A config that
    exists but cannot be read raises: saving over it would lose every setting in it."""
    current = safejson.read_object(path)
    if current is not None:
        return current
    try:
        return safejson.read_object(cfgmod.BASE_DIR / "config.example.json") or {}
    except safejson.UnreadableFile:
        return {}


def settings_to_show() -> dict[str, Any]:
    """What the Settings forms show: the file, or with no file the shipped defaults that
    the first save starts from. Raises when the file cannot be read."""
    return _load_config_or_seed(cfgmod.CONFIG_PATH)


# --------------------------------------------------------------------------- #
# Config writes (known keys only, unknown keys preserved)
# --------------------------------------------------------------------------- #
def _untouched(section: str, key: str, value: Any, current: dict[str, Any],
               patch: dict[str, Any]) -> bool:
    """Whether ``key`` is missing from the file and ``value`` is what the code does then."""
    if key in current:
        return False
    if (section, key) == ("llm", "mode"):       # a missing mode follows the provider
        from throughlog.llm.client import _derive_mode
        before = str(current.get("provider") or "")
        after = str(patch.get("provider") or before)
        return _derive_mode(None, before) == _derive_mode(None, after) == value
    known = WITHOUT_KEY.get(section, {})
    return key in known and type(known[key]) is type(value) and known[key] == value


def update_config_section(section: str, patch: dict[str, Any], *,
                          allowed: frozenset[str],
                          config_path: str | Path | None = None) -> dict[str, Any]:
    """Merge ``patch`` into ``config[section]`` for keys in ``allowed`` only, leaving
    every other key/section on disk intact, and atomically write the file. ``None``
    values in ``patch`` are ignored (lets the UI omit "leave unchanged" fields such
    as a blank API-key box), and so is a missing key that would only be given the value
    the code already uses without it. Returns the full config that was written."""
    path = Path(config_path) if config_path else cfgmod.CONFIG_PATH
    cfg = _load_config_or_seed(path)
    current = dict(cfg.get(section) or {})
    changes = {k: v for k, v in patch.items() if k in allowed and v is not None
               and not _untouched(section, k, v, current, patch)}
    if changes:
        cfg[section] = {**current, **changes}
    safejson.write_atomic(path, cfg)
    return cfg


def apply_defaults(patches: dict[str, dict[str, Any]], *, version: int | None = None,
                   config_path: str | Path | None = None) -> None:
    """Write the new defaults the user chose, and ``version`` as the last notice they have
    answered, in one save. Refuses a key that may not be offered rather than skipping it."""
    for section, patch in patches.items():
        refused = set(patch) - _OFFERABLE.get(section, frozenset())
        if refused:
            raise ValueError(f"Not a default that can be applied: {section}."
                             + ", ".join(sorted(refused)))
    path = Path(config_path) if config_path else cfgmod.CONFIG_PATH
    cfg = _load_config_or_seed(path)
    for section, patch in patches.items():
        cfg[section] = {**(cfg.get(section) or {}), **patch}
    if version is not None:
        cfg["settings_version"] = version
    safejson.write_atomic(path, cfg)


def update_llm(patch: dict[str, Any], *,
               config_path: str | Path | None = None) -> dict[str, Any]:
    """Write the LLM section. ``mode`` is enum-validated here (the guarded chokepoint) so a
    bad value can never reach disk and quietly widen where prompts may be sent."""
    mode = patch.get("mode")
    if mode is not None and str(mode).strip().lower() not in LLM_MODES:
        raise ValueError(f"llm.mode must be one of {sorted(LLM_MODES)}, got {mode!r}")
    return update_config_section("llm", patch, allowed=ALLOWED_LLM,
                                 config_path=config_path)


OLD_KEY_ERASED = (f"Your key is now in {keystore.CREDENTIALS}. The old copy in "
                  "config.json was erased.")


def has_key_in_file() -> bool:
    """Whether ``config.json`` holds a key, so that erasing it can be said."""
    config = safejson.read_object(cfgmod.CONFIG_PATH) or {}
    return bool((config.get("llm") or {}).get("api_key"))


def save_key(key: str, *, config_path: str | Path | None = None) -> str:
    """Save a model key where it belongs. Returns "" when Windows Credential Manager took
    it, or why it had to go into ``config.json`` instead.

    An old key in the file is erased, or it would go on being used instead of this one."""
    path = Path(config_path) if config_path else cfgmod.CONFIG_PATH
    cfg = _load_config_or_seed(path)        # an unreadable file stops us before any change
    problem = keystore.save(key)
    if problem:
        update_llm({"api_key": key}, config_path=path)
    elif path.exists() and (cfg.get("llm") or {}).get("api_key"):
        update_llm({"api_key": ""}, config_path=path)
    return problem


def move_key(*, config_path: str | Path | None = None) -> str:
    """Move a key from ``config.json`` to Windows Credential Manager. Returns "" or why
    not, in which case the file is untouched."""
    path = Path(config_path) if config_path else cfgmod.CONFIG_PATH
    llm = (_load_config_or_seed(path).get("llm") or {}) if path.exists() else {}
    key, source = keystore.find_key(str(llm.get("api_key") or "").strip(), "")
    if source != keystore.CONFIG_FILE:
        return "there is no key in config.json to move"
    problem = keystore.save(key)
    if not problem:
        update_llm({"api_key": ""}, config_path=path)
    return problem


def update_privacy(patch: dict[str, Any], *,
                   config_path: str | Path | None = None) -> dict[str, Any]:
    return update_config_section("privacy", patch, allowed=ALLOWED_PRIVACY,
                                 config_path=config_path)


def update_retention(patch: dict[str, Any], *,
                     config_path: str | Path | None = None) -> dict[str, Any]:
    """Write the retention window (``config.retention.*``).

    The day counts are validated here rather than left to :func:`throughlog.retention.policy_from`
    because the two failure modes are not symmetric. ``policy_from`` reads whatever is on
    disk and resolves junk *toward keeping data* — it has to, since it runs unattended. A
    settings write is a person stating an intention, and silently storing ``"ninety"`` as a
    value that disables ageing would leave them believing they had configured something.
    So a non-integer or negative window is refused with a message; ``0`` is accepted and
    means off, exactly as it does on disk.

    ``auto_delete`` (true/false) is the consent to automatic deletion. What is stored is
    the time it was given; saving the form again keeps the first time.
    """
    clean = dict(patch)
    agree = clean.pop("auto_delete", None)
    clean.pop("auto_delete_agreed", None)
    if agree is not None:
        from throughlog.retention import policy_from
        path = Path(config_path) if config_path else cfgmod.CONFIG_PATH
        clean["auto_delete_agreed"] = (policy_from(_load_config_or_seed(path)).agreed or
                                       datetime.now().isoformat(timespec="seconds")
                                       ) if agree else ""
    for key in ("raw_days", "sidecar_days"):
        if clean.get(key) is None:
            continue
        try:
            days = int(clean[key])
        except (TypeError, ValueError):
            raise ValueError(f"retention.{key} must be a whole number of days "
                             f"(0 = keep everything), got {clean[key]!r}")
        if days < 0:
            raise ValueError(f"retention.{key} cannot be negative (0 = keep everything)")
        clean[key] = days
    return update_config_section("retention", clean, allowed=ALLOWED_RETENTION,
                                 config_path=config_path)


def update_synthesis(patch: dict[str, Any], *,
                     config_path: str | Path | None = None) -> dict[str, Any]:
    """Write the journal/summary knobs (``config.synthesis.*``) from the settings UI —
    ``write_entries``, ``entry_period``, ``summary_cadence``, ``entry_max_tokens``.
    Enum validation is the caller's job; this only enforces the key allow-set."""
    return update_config_section("synthesis", patch, allowed=ALLOWED_SYNTHESIS,
                                 config_path=config_path)


def update_init(patch: dict[str, Any], *,
                config_path: str | Path | None = None) -> dict[str, Any]:
    """Write the init knobs (``config.init.*``) — currently just ``llm_enrich`` (opt-in
    metadata-only LLM enrichment of newly-added projects)."""
    return update_config_section("init", patch, allowed=ALLOWED_INIT,
                                 config_path=config_path)


def init_enrich_enabled(config: dict[str, Any] | None = None) -> bool:
    """True if opt-in LLM enrichment of new projects is turned on (``config.init.llm_enrich``).
    The server pairs this with a resolvable key before ever building a client."""
    cfg = config if config is not None else (
        cfgmod.load_config() if cfgmod.CONFIG_PATH.exists() else {})
    return bool((cfg.get("init") or {}).get("llm_enrich", False))


def update_schedule(time_hhmm: str | None, *,
                    config_path: str | Path | None = None) -> dict[str, Any]:
    """Set or clear the in-app nightly-synthesis time (``config.schedule.synthesize_at``).

    This is the **no-admin** nightly path: the always-on app (``tl up``) runs an
    in-process timer that synthesizes at this time, so no elevated scheduled task is
    needed (``schtasks /Create`` requires admin). A falsy ``time_hhmm`` clears the
    key (the timer becomes a no-op). Atomic; every other config key is preserved."""
    path = Path(config_path) if config_path else cfgmod.CONFIG_PATH
    cfg = _load_config_or_seed(path)
    sched = dict(cfg.get("schedule") or {})
    if time_hhmm:
        sched["synthesize_at"] = time_hhmm
    else:
        sched.pop("synthesize_at", None)
    cfg["schedule"] = sched
    safejson.write_atomic(path, cfg)
    return cfg


def nightly_time(config: dict[str, Any] | None = None) -> str | None:
    """The configured in-app nightly-synthesis time, or ``None`` if not set."""
    cfg = config if config is not None else (
        cfgmod.load_config() if cfgmod.CONFIG_PATH.exists() else {})
    val = (cfg.get("schedule") or {}).get("synthesize_at")
    return val if (isinstance(val, str) and val.strip()) else None


def key_is_set(config: dict[str, Any] | None = None) -> bool:
    """Whether a model key is available, so the UI can say so without ever showing it."""
    return bool(key_source(config))


def key_source(config: dict[str, Any] | None = None) -> str:
    """The name of the place the model key comes from, or "" without one."""
    cfg = config if config is not None else (
        cfgmod.load_config() if cfgmod.CONFIG_PATH.exists() else {})
    llm = cfg.get("llm") or {}
    return keystore.find_key(str(llm.get("api_key") or ""),
                             llm.get("api_key_env") or "OPENROUTER_API_KEY")[1]


# --------------------------------------------------------------------------- #
# Project writes (merge-only) + allowlist preview
# --------------------------------------------------------------------------- #
def _tracked_paths(projects: list[dict[str, Any]]) -> set[str]:
    from throughlog import onboard
    return {
        onboard._norm_path(pp)
        for p in projects
        for pp in (p.get("signals", {}) or {}).get("paths", []) or []
    }


def allowlist_delta(folder: str | Path,
                    projects_path: str | Path | None = None) -> list[str]:
    """The absolute directories that would become observable if ``folder`` were
    added as a project — i.e. ``[]`` when it is already covered by the allowlist,
    else the one new root. Drives the UI's confirm-before-widening prompt."""
    p = Path(folder).expanduser()
    try:
        ap = p.resolve()
    except OSError:
        ap = p
    from throughlog import onboard
    path = Path(projects_path) if projects_path else cfgmod.PROJECTS_PATH
    existing = safejson.read_projects(path)[1]
    known = _tracked_paths(existing)
    if onboard._norm_path(str(ap)) in known:
        return []
    return [str(ap)]


def add_project(folder: str | Path, *, projects_path: str | Path | None = None,
                today: str | None = None, client: Any = None) -> dict[str, Any]:
    """Infer one project entry from ``folder`` (via :func:`throughlog.onboard.build_project`)
    and append it to ``projects.json`` (merge-only). Returns the new entry. Works for
    non-git folders too (``build_project`` just yields empty ``git_remotes``).

    When ``client`` is given, the entry is then enriched by one metadata-only LLM call
    (:func:`throughlog.onboard.enrich_registered`) — descriptive signals only; ``signals.paths``
    stays deterministic so the privacy allowlist is never widened by the model.

    Raises ``ValueError`` if ``folder`` is not a real directory or its path is
    already tracked — the UI surfaces the message verbatim. Existing projects are
    preserved byte-for-byte; only an append ever happens."""
    from throughlog import onboard

    p = Path(folder).expanduser()
    if not p.is_dir():
        raise ValueError(f"Not a directory: {folder}")

    path = Path(projects_path) if projects_path else cfgmod.PROJECTS_PATH
    data, existing = safejson.read_projects(path)
    if onboard._norm_path(str(p)) in _tracked_paths(existing):
        raise ValueError(f"Already tracked: {p}")

    taken_ids = {pr.get("id") for pr in existing if pr.get("id")}
    entry = onboard.build_project(p, today or date.today().isoformat(), taken_ids)
    safejson.write_atomic(path, {**data, "projects": existing + [entry]})
    return onboard.enrich_registered(path, [entry], client)[0]


def update_project_synthesis(project_id: str, day: str, *,
                             projects_path: str | Path | None = None) -> dict[str, Any]:
    """Set one project's synthesis weekday (``synthesis.day``) in ``projects.json``,
    preserving every other field on that project (and every other project). ``day`` must
    be in :data:`SYNTHESIS_DAYS`; ``"daily"`` clears the schedule (the project synthesizes
    every run, the default). Raises ``ValueError`` on an unknown id or an invalid day —
    the UI surfaces the message verbatim, same as :func:`add_project`."""
    day = str(day or "daily").strip().lower()
    if day not in SYNTHESIS_DAYS:
        raise ValueError(f"Invalid synthesis day: {day}")
    path = Path(projects_path) if projects_path else cfgmod.PROJECTS_PATH
    data, projects = safejson.read_projects(path)
    for proj in projects:
        if proj.get("id") == project_id:
            syn = dict(proj.get("synthesis") or {})
            if day == "daily":
                syn.pop("day", None)
            else:
                syn["day"] = day
            if syn:
                proj["synthesis"] = syn
            else:
                proj.pop("synthesis", None)
            safejson.write_atomic(path, {**data, "projects": projects})
            return proj
    raise ValueError(f"Unknown project: {project_id}")


# --------------------------------------------------------------------------- #
# Scan a root for git repos (the `tl init` discovery, exposed to the UI)
# --------------------------------------------------------------------------- #
def scan_projects(root: str | Path, *, projects_path: str | Path | None = None,
                  max_depth: int = 4) -> list[dict[str, Any]]:
    """Preview the *new* projects a scan of ``root`` would add (merge-only; never
    writes). Reuses :func:`throughlog.onboard.discover_projects`, so already-tracked repos
    are skipped. Drives the UI's scan confirmation (each entry's first signal path is
    a directory that would become observable)."""
    from throughlog import onboard
    r = Path(root).expanduser()
    if not r.is_dir():
        raise ValueError(f"Not a directory: {root}")
    path = Path(projects_path) if projects_path else cfgmod.PROJECTS_PATH
    return onboard.discover_projects(r, existing=safejson.read_projects(path)[1],
                                     max_depth=max_depth)


def add_scanned_projects(root: str | Path, *,
                         projects_path: str | Path | None = None,
                         today: str | None = None,
                         max_depth: int = 4) -> list[dict[str, Any]]:
    """Discover repos under ``root`` and append them to ``projects.json``
    (merge-only, via :func:`throughlog.onboard.init_registry`). Returns the added entries."""
    from throughlog import onboard
    r = Path(root).expanduser()
    if not r.is_dir():
        raise ValueError(f"Not a directory: {root}")
    path = Path(projects_path) if projects_path else cfgmod.PROJECTS_PATH
    discovered, _existing, _path = onboard.init_registry(
        r, path, today=today, max_depth=max_depth)
    return discovered
