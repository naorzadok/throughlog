"""New defaults that an existing settings file does not have, and the offer to use them.

``config.json`` is copied from ``config.example.json`` once, so a default added or raised
later never reaches someone who already has a file, and nothing used to say so. This
module compares the two and names what is not active. **It never changes a setting by
itself**: reading, starting and showing the notice write nothing, and :func:`apply` writes
only the settings the user named.

``settings_version`` in the file means "the user has seen every notice up to this
version". A file without one is the oldest. One that is junk also counts as the oldest,
and one from a newer ThroughLog has nothing to be told; neither is an error, and neither
is corrected by reading it.

A default is offered in two cases: the key is missing and the code then does something
else, or the file still holds a value that an earlier ``config.example.json`` shipped. Any
other value is the user's own and is left alone.

**To add a default**, add one :class:`Default` to :data:`DEFAULTS` (with ``since`` one
higher than :data:`VERSION` if that version was already released), put the same value in
``config.example.json`` with its ``settings_version`` equal to :data:`VERSION`, and let
``appconfig`` write the key. If a Settings form has the key, add what the code does
without it to ``appconfig.WITHOUT_KEY``. ``tests/test_upgrade.py`` checks that these agree.
"""
from __future__ import annotations

import html
import json
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from throughlog import appconfig, safejson
from throughlog import config as cfgmod

VERSION_KEY = "settings_version"


@dataclass(frozen=True)
class Default:
    """One default that an older settings file may not have."""
    section: str
    key: str
    value: Any                      # the default now, as in config.example.json
    since: int                      # the settings version that introduced it
    what: str                       # what it does, in one plain sentence
    absent: Any = None              # what the code does without the key; None: do not offer
    shipped: tuple[Any, ...] = ()   # what earlier example files had here
    warning: str = ""               # required if it sends more out or deletes anything
    limit: str = ""                 # the default that keeps this one within a size limit
    only_with: tuple[str, Any] | None = None   # (key, value) its section must also hold

    @property
    def name(self) -> str:
        return f"{self.section}.{self.key}"


_OTHER_MODEL = "Your prompts then go to this model instead of the one you have now."

DEFAULTS: tuple[Default, ...] = (
    # A missing model or fallback is not offered: an empty fallback can be a choice, and
    # filling it in could give a hybrid setup a cloud model it did not have.
    Default("llm", "model", "nvidia/nemotron-3-super-120b-a12b:free", 1,
            "The model that writes the journal.",
            shipped=("openai/gpt-oss-120b:free",), warning=_OTHER_MODEL),
    Default("llm", "model_fallback", "google/gemma-4-31b-it:free", 1,
            "The model used when the first one fails.",
            shipped=("qwen/qwen3-next-80b-a3b-instruct:free",),
            warning="When the first model fails, your prompts then go to this model "
                    "instead of the one you have now."),
    Default("llm", "reasoning_effort", "low", 1,
            "Asks the model to think briefly, so its answer is not cut off.",
            absent="", shipped=("",)),
    Default("llm", "max_requests_per_min", 18, 1,
            "Spaces out requests so a free model does not refuse them.", absent=0),
    # The old example named the server ThroughLog used to start. An address beside any
    # other model name is the user's own server.
    Default("llm", "local_endpoint", "http://127.0.0.1:11434", 1,
            "Points the local model at Ollama's address, not at the server ThroughLog "
            "used to start. Then choose the model under Settings > Local model.",
            shipped=("http://127.0.0.1:8080",), only_with=("local_model", "local")),
    Default("privacy", "diff_digest", True, 1,
            "Records line counts and the names of the functions touched in each commit, "
            "never the code.", absent=False,
            warning="Sends more out: those names and counts become part of what your "
                    "language model is sent."),
    Default("privacy", "commit_body", True, 1,
            "Records the full commit message, not only its first line.", absent=False,
            warning="Sends more out: the full message becomes part of what your "
                    "language model is sent."),
    Default("privacy", "diffstat", True, 1,
            "Records which files each commit changed and by how many lines. "
            "It stays on this computer.", absent=False),
    Default("synthesis", "entry_max_tokens", 4000, 1,
            "Lets a journal entry be longer, so a busy day is not cut off. "
            "A paid model may cost more.", absent=1500, shipped=(1500,)),
    Default("synthesis", "summary_cadence", "weekly", 1,
            "Writes a summary of each week across all projects.", absent="off",
            warning="Sends more out: your language model is also sent the week's "
                    "journal text."),
    Default("synthesis", "entry_batch", "adaptive", 1,
            "Writes several quiet days in one request, so there are fewer requests.",
            absent="day",
            # Without a budget, batching skips the shortening step and nothing limits the
            # size of a request, so one is never turned on without the other.
            limit="synthesis.max_input_tokens",
            warning="Sends more out: busy days are sent to your language model in full "
                    "detail, not shortened. If synthesis.max_input_tokens is not set, "
                    "this also sets it to \"auto\", so that each request keeps a size "
                    "limit."),
    Default("synthesis", "max_input_tokens", "auto", 1,
            "Fits each request to your model, instead of shortening busy days first.",
            absent=0,
            warning="Sends more out: busy days are sent to your language model in full "
                    "detail, not shortened."),
)

# The version in which the settings in config._REMOVED_SETTINGS last grew.
REMOVED_SINCE = 1

VERSION = max(REMOVED_SINCE, *(d.since for d in DEFAULTS))


@dataclass(frozen=True)
class Notice:
    """What to tell the user. False when there is nothing to say."""
    offers: tuple[Default, ...] = ()
    removed: str = ""               # settings in the file that no longer do anything
    cursor: str = ""                # how to remove a hook that now fails
    old_days: int = 0               # day files of an older version not imported yet

    def __bool__(self) -> bool:
        return bool(self.offers or self.removed or self.cursor or self.old_days)

    @property
    def line(self) -> str:
        """The whole notice in one short line, for the tray and the first page."""
        n = len(self.offers)
        parts = [f"{n} new default setting{'s are' if n != 1 else ' is'} not active."] if n else []
        if self.removed:
            parts.append("Some of your settings no longer do anything.")
        if self.cursor:
            parts.append("A Cursor hook needs removing.")
        if self.old_days:
            parts.append(self._old_days)
        return " ".join(parts)

    @property
    def _old_days(self) -> str:
        n = self.old_days
        return f"{n} old day file{'s are' if n != 1 else ' is'} not in the database yet."

    @property
    def switching(self) -> str:
        """What to do about the old day files, or ``""``."""
        return (f"{self._old_days} Until then, hours from before this version may be counted "
                "too high. Quit ThroughLog, back up data/ and journal/, then run `tl import "
                "--preview` and `tl import`. See \"Switching and going back\" in "
                "instructions.md.") if self.old_days else ""


# --------------------------------------------------------------------------- #
# Reading (never writes)
# --------------------------------------------------------------------------- #
def seen_version(config: dict[str, Any]) -> int:
    """The version in the file; 0, the oldest, when it is missing or not a version."""
    value = config.get(VERSION_KEY)
    return value if type(value) is int and value > 0 else 0


def _inactive(d: Default, config: dict[str, Any]) -> bool:
    section = config.get(d.section)
    if section is None:
        section = {}
    if not isinstance(section, dict):
        return False                # not ours to understand, so not ours to write into
    if d.only_with and section.get(d.only_with[0]) != d.only_with[1]:
        return False
    if d.key not in section:
        return d.absent is not None and d.absent != d.value
    current = section[d.key]
    return any(type(current) is type(old) and current == old for old in d.shipped)


def _limited(d: Default, config: dict[str, Any], waiting: dict[str, Default]) -> bool:
    """Whether ``d`` would run within a size limit: one in the file already, or one that
    can be applied with it. A user who turned the limit off is not offered ``d``."""
    if not d.limit or d.limit in waiting:
        return True
    section, key = d.limit.split(".")
    current = (config.get(section) or {}).get(key)
    return current == "auto" or (type(current) is int and current > 0)


def notice(config: dict[str, Any]) -> Notice:
    """What this settings file should be told about and has not been yet."""
    seen = seen_version(config)
    waiting = {d.name: d for d in DEFAULTS if d.since > seen and _inactive(d, config)}
    return Notice(
        offers=tuple(d for d in waiting.values() if _limited(d, config, waiting)),
        removed=cfgmod.removed_settings_notice(config) if REMOVED_SINCE > seen else "")


def _old_cursor_hook() -> str:
    """What to say while Cursor still runs our removed hook script, or ``""``.

    It comes from Cursor's file, not from ``config.json``, so dismissing does not hide it:
    it goes when the hook does. That file is only ever read here."""
    try:
        from throughlog import hooks
        commands = [f"`tl hook disable cursor{flag}`"
                    for scope, flag in (("user", ""), ("project", " --scope project"))
                    if hooks.is_installed("cursor", hooks.settings_path("cursor", scope=scope))]
    except Exception:                                  # noqa: BLE001
        return ""
    if not commands:
        return ""
    return ("Cursor still runs a ThroughLog hook that no longer exists, and its work is "
            "not recorded. Run " + " and ".join(commands) + ".")


def _old_day_files() -> int:
    """How many day files of an older version are not in the database. Like the Cursor hook,
    this comes from the files themselves: it goes when they are imported, not when the
    notice is dismissed."""
    try:
        from throughlog import importer
        config = cfgmod.load_config() if cfgmod.CONFIG_PATH.exists() else {}
        journal = cfgmod.BASE_DIR / (config.get("paths") or {}).get("journal_dir", "journal")
        return len(importer.waiting_days(cfgmod.data_dir(config), journal))
    except Exception:                                  # noqa: BLE001
        return 0


def current() -> Notice:
    """The notice for ``config.json``, Cursor's hooks and old day files. A missing or
    unreadable file adds nothing: whoever needs it reports that, and a notice must never
    break a page or a tray."""
    try:
        found = notice(cfgmod.load_config())
    except Exception:                                  # noqa: BLE001
        found = Notice()
    return replace(found, cursor=_old_cursor_hook(), old_days=_old_day_files())


def current_value(d: Default, config: dict[str, Any]) -> str:
    """What the file has now. Only ever an old shipped value, or that there is none."""
    section = config.get(d.section) or {}
    return json.dumps(section[d.key]) if d.key in section else "not set"


# --------------------------------------------------------------------------- #
# Writing (only from the user's own action)
# --------------------------------------------------------------------------- #
def apply(names: list[str], *, config_path: str | Path | None = None) -> list[Default]:
    """Write the named defaults, and the size limit one of them needs if that is still
    waiting too; returns everything written.

    The file is read again here, so a page left open cannot overwrite a value the user
    has set since. Offers that were not named stay open until they are dismissed."""
    path = Path(config_path) if config_path else cfgmod.CONFIG_PATH
    config = safejson.read_object(path)
    waiting = {d.name: d for d in notice(config).offers} if config is not None else {}
    if not names:
        raise ValueError("Choose at least one setting to apply.")
    unknown = [n for n in names if n not in waiting]
    if unknown:
        raise ValueError("Nothing was changed. Not waiting to be applied: "
                         + ", ".join(unknown) + ".")
    limits = [waiting[n].limit for n in names if waiting[n].limit in waiting]
    chosen = [waiting[n] for n in dict.fromkeys([*names, *limits])]
    patches: dict[str, dict[str, Any]] = {}
    for d in chosen:
        patches.setdefault(d.section, {})[d.key] = d.value
    after = {**config, **{s: {**(config.get(s) or {}), **p} for s, p in patches.items()}}
    # With nothing left to say, record that, or going back to an old value would be
    # answered with the same offer again.
    appconfig.apply_defaults(patches, version=None if notice(after) else VERSION,
                             config_path=path)
    return chosen


def dismiss(*, config_path: str | Path | None = None) -> None:
    """Remember that the user wants to keep their settings; changes no setting."""
    path = Path(config_path) if config_path else cfgmod.CONFIG_PATH
    config = safejson.read_object(path)
    if config is not None and notice(config):      # so a newer version is never lowered
        appconfig.apply_defaults({}, version=VERSION, config_path=path)


def applied_message(chosen: list[Default]) -> str:
    text = "Now in use: " + ", ".join(d.name for d in chosen) + "."
    if any(d.section in ("privacy", "capture") for d in chosen):
        text += " Restart ThroughLog so that recording uses the change."
    return text


DISMISSED = "Your settings stay as they are. These will not be offered again."


# --------------------------------------------------------------------------- #
# Showing it
# --------------------------------------------------------------------------- #
def banner_html(n: Notice) -> str:
    """One line for the first page. It links to the choice; it is not the choice."""
    if not n:
        return ""
    return (f'<div class=problem role=status>{html.escape(n.line)} '
            '<a href="/settings">Review in Settings</a></div>')


def card_html(n: Notice, config: dict[str, Any], token_field: str) -> str:
    """The Settings card. Nothing is ticked in advance."""
    if not n:
        return ""
    rows = []
    for d in n.offers:
        name = html.escape(d.name, quote=True)
        warning = f' <b>{html.escape(d.warning)}</b>' if d.warning else ""
        rows.append(
            f'<span class="fld row"><input type="checkbox" id="use-{name}" name="use" '
            f'value="{name}"><label for="use-{name}">{html.escape(d.what)}{warning} '
            f'<code>{name}</code>: {html.escape(current_value(d, config))} → '
            f'{html.escape(json.dumps(d.value))}</label></span>')
    intro = ('<p class="empty" style="font-size:13px">These defaults are newer than your '
             'settings file, so they are not active. Nothing changes unless you choose '
             'it.</p>' if rows else "")
    removed = "".join(f'<p class="note">{html.escape(text)}</p>'
                      for text in (n.removed, n.cursor, n.switching) if text)
    use = ('<button class="btn primary" name="action" value="apply">Use the ticked '
           'defaults</button> ' if rows else "")
    keep = "Keep my settings as they are" if rows else "Hide this notice"
    body = "".join(rows) + removed
    if n.offers or n.removed:       # the other lines have nothing to answer
        body = ('<form method="post" action="/settings/defaults">' + token_field + body + use +
                f'<button class="btn" name="action" value="dismiss">{keep}</button></form>')
    return ('<section class="card" id="new-defaults"><h2 class="sech" '
            'style="margin-top:0">New in this version</h2>' + intro + body + '</section>')


def text_lines(n: Notice, config: dict[str, Any]) -> list[str]:
    """The same notice for ``tl defaults``."""
    out: list[str] = []
    for d in n.offers:
        out.append(f"{d.name}: {current_value(d, config)} -> {json.dumps(d.value)}")
        out.append(f"    {d.what}")
        if d.warning:
            out.append(f"    {d.warning}")
    if n.removed:
        out.append(n.removed)
    out += [text for text in (n.cursor, n.switching) if text]
    return out


def start_lines(n: Notice) -> list[str]:
    """What every command says until the user has answered."""
    out = []
    if n.offers:
        out.append(f"{Notice(n.offers).line} "
                   "See `tl defaults`: " + ", ".join(d.name for d in n.offers) + ".")
    if n.removed:
        out.append(n.removed + " `tl defaults dismiss` hides this.")
    out += [text for text in (n.cursor, n.switching) if text]
    return out
