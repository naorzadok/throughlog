"""Sensitive-app denylist — turn a private window into an anonymous time block.

Window titles are the widest capture surface in this product. ``gate._PATH_GATED``
covers only ``FILE_CHANGE``/``GIT_COMMIT``, so a focus session is persisted no matter
which app produced it. That is deliberate — it is exactly what makes work in a
not-yet-tracked folder recoverable later (see ``adopt.py``) — but it also means a
banking tab or a WhatsApp thread lands in the captured events scrubbed only for secrets.

The answer here is **anonymization, not dropping**. A denied session keeps its
duration and is marked ``private``; everything identifying is discarded. The day
still reconstructs to 100% of its hours, so a private stretch reads as "30 minutes,
deliberately not recorded" rather than an unexplained gap the user re-investigates.

Two axes are required, not one: a browser tab for a bank is a *title* match under a
perfectly ordinary process (``chrome.exe``), while a password manager is a *process*
match whose title may say nothing. Matching only one axis would miss half of each
category.

**A denylist fails open by construction.** An app nobody thought of is captured
normally. This is a cheap, high-value default — not a guarantee. ``tl forget`` is the
deliberate mitigation for what the list misses, and the docs say so plainly instead
of implying completeness.

Pure, stdlib, no I/O — mirrors ``diff_policy.py``. The policy is resolved once in
``config.py::app_policy_from`` and threaded through the single chokepoint (bus →
gate), so there is exactly one place where the decision is made.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import PureWindowsPath
from typing import Any, Iterable, Mapping

# Audit codes stamped into the event's privacy trail.
APP_DENIED = "app_denied"                    # the whole session was anonymized
SATELLITE_DENIED = "app_denied_satellite"    # a background window was removed

# The *only* payload keys an anonymized session keeps. A keep-list, not a drop-list:
# a drop-list fails open the day an adapter adds a new identifying key, and this is
# the one place in the codebase where failing open means leaking exactly the thing
# the user asked to hide. ``private`` is added by ``anonymize_focus`` so the block is
# legible downstream (the archive can say "private" instead of showing nothing).
ANON_KEEP_KEYS: tuple[str, ...] = ("duration_sec", "ended", "mode")


# --------------------------------------------------------------------------- #
# The shipped default denylist (data, not logic — user-extendable)
# --------------------------------------------------------------------------- #
# Curated for **precision over recall**. Every entry is a term that is very unlikely
# to appear in ordinary work context, because a false positive silently destroys real
# journal detail while a false negative merely leaves the status quo. That rules out
# single generic words ("chase", "signal", "credit card") that collide with prose —
# note "signal" is a word this project's own README uses constantly.
#
# Deliberately ABSENT: Slack, Discord, Teams, email. They are usually work.

# Matched against the process basename (case-insensitive, ``.exe`` stripped), exact.
DEFAULT_DENY_PROCESSES: tuple[str, ...] = (
    # password & identity
    "1password", "bitwarden", "keepass", "keepass2", "keepassxc", "lastpass",
    "dashlane", "keeper", "enpass", "nordpass", "protonpass", "roboform",
    # messaging & personal comms
    "whatsapp", "signal", "telegram", "telegramdesktop", "messenger", "viber",
    "wechat", "imessage", "messages", "threema", "kakaotalk",
    # personal finance desktop apps
    "quicken", "gnucash", "ynab", "turbotax",
)

# Matched as a lowercased substring of the window title.
DEFAULT_DENY_TITLES: tuple[str, ...] = (
    # password & identity
    "1password", "bitwarden", "keepass", "lastpass", "dashlane", "nordpass",
    "proton pass", "password manager",
    # messaging & personal comms
    "whatsapp", "telegram", "signal desktop", "facebook messenger",
    "messenger.com", "wechat", "viber",
    # banking & finance (domain-ish or multi-word forms only — see the note above)
    "online banking", "internet banking", "mobile banking", "net banking",
    "bank of america", "wells fargo", "chase.com", "citibank", "capital one",
    "hsbc", "barclays", "lloyds bank", "santander", "revolut", "monzo",
    "paypal", "venmo", "coinbase", "binance", "robinhood", "charles schwab",
    "fidelity investments", "vanguard",
    # health & private browsing
    "incognito", "inprivate", "private browsing", "mychart", "patient portal",
    "medical record", "zocdoc", "doctolib",
)

# What Settings shows and what a user's ``-entry`` removals are matched against.
DEFAULT_DENYLIST: tuple[str, ...] = DEFAULT_DENY_PROCESSES + DEFAULT_DENY_TITLES


@dataclass(frozen=True)
class AppPolicy:
    """Frozen, resolved denylist. Threaded bus → gate like ``DiffPolicy``.

    The dataclass defaults are **off/empty** so ``DEFAULT_APP_POLICY`` is a no-op and
    every existing test stays byte-identical; ``config.py::app_policy_from`` is what
    turns it on for real runs (a privacy default that silently stays off for existing
    users would be worse than useless).
    """
    enabled: bool = False
    processes: tuple[str, ...] = ()
    titles: tuple[str, ...] = ()


DEFAULT_APP_POLICY = AppPolicy()


def resolve_denylist(user_entries: Iterable[str] | None) -> tuple[tuple[str, ...],
                                                                 tuple[str, ...]]:
    """Merge the shipped defaults with the user's ``privacy.app_denylist``.

    A plain entry is **additive on both axes** — a user who writes ``"pokerstars"``
    wants it hidden whether it shows up as a process or as a tab title, and erring
    toward more privacy is the safe direction for a user-supplied term.

    An entry prefixed with ``-`` is **subtractive**: it removes that exact term from
    the shipped defaults (gitignore-style negation). This exists because a curated
    list is wrong for *somebody* — "coinbase" and "paypal" are personal finance for
    most people and daily work for a payments developer — and the alternative escape
    (turning the whole feature off) is far too blunt a trade.
    """
    removed: set[str] = set()
    extra: list[str] = []
    for raw in user_entries or ():
        term = str(raw or "").strip().lower()
        if not term:
            continue
        if term.startswith("-"):
            removed.add(term[1:].strip())
        else:
            extra.append(term)
    procs = [p for p in DEFAULT_DENY_PROCESSES if p not in removed] + extra
    titles = [t for t in DEFAULT_DENY_TITLES if t not in removed] + extra
    return tuple(dict.fromkeys(procs)), tuple(dict.fromkeys(titles))


def _stem(process: str) -> str:
    """Lowercased executable basename with any ``.exe``/``.app`` suffix removed.

    ``PureWindowsPath`` handles both separators, so this is correct for the Windows
    paths the focus adapter reports and for the bare names macOS/Linux report.
    """
    name = PureWindowsPath(str(process or "")).name.lower()
    for suffix in (".exe", ".app"):
        if name.endswith(suffix):
            return name[: -len(suffix)]
    return name


def is_denied(title: str, process: str, policy: AppPolicy) -> bool:
    """True if this window belongs to a category the user asked not to record.

    Process matching is **exact on the stem** (not substring) so ``chase.exe`` cannot
    be matched by an unrelated ``purchase.exe``; title matching is substring, because
    a window title is a sentence and the signal is one term inside it.
    """
    if not policy.enabled:
        return False
    stem = _stem(process)
    if stem and stem in policy.processes:
        return True
    text = str(title or "").lower()
    if not text:
        return False
    return any(term in text for term in policy.titles)


def anonymize_focus(payload: Mapping[str, Any]) -> dict[str, Any]:
    """The anonymous time block that replaces a denied session's payload.

    Keeps only ``ANON_KEEP_KEYS`` plus a ``private`` marker. Everything else — anchor,
    process, active_file, satellites, intent, cmdline, cwd, and anything a future
    adapter invents — is gone by construction rather than by enumeration.
    """
    out: dict[str, Any] = {k: payload[k] for k in ANON_KEEP_KEYS if k in payload}
    out["private"] = True
    return out


def filter_satellites(satellites: Any, policy: AppPolicy) -> tuple[list[Any], int]:
    """Drop denied background windows from a session that is otherwise fine to keep.

    A WhatsApp window glimpsed during an hour of coding arrives as a *satellite* of a
    legitimate session. Anonymizing the whole session over it would destroy an hour of
    real journal detail to hide one background title, so the satellite is removed on
    its own. Returns ``(kept, removed_count)``; a non-list input yields ``([], 0)`` so
    a malformed payload can never raise inside the gate.
    """
    if not policy.enabled or not isinstance(satellites, list):
        return (satellites if isinstance(satellites, list) else []), 0
    kept: list[Any] = []
    removed = 0
    for sat in satellites:
        if isinstance(sat, dict) and is_denied(str(sat.get("title", "")),
                                               str(sat.get("process", "")), policy):
            removed += 1
            continue
        kept.append(sat)
    return kept, removed
