"""What *kind* of work a window was — meetings, code review, docs, and the site.

Half the day is not code, and the journal read as if it were. An hour on a call
arrived as a focus session on ``zoom.exe`` with no parseable file and no intent, so
the ladder fell through to a keystroke guess and the archive rendered a shrug; an
afternoon reviewing pull requests looked exactly like an afternoon of idle browsing.
The work happened, it was captured, and nothing downstream could name it.

**This module reads; it never captures.** It derives its answer from the ``anchor``
title and ``process`` a focus session already carries, at synthesis time — the same
posture as attribution, which ``run_pipeline`` recomputes on every run and never
writes back (see CLAUDE.md, "Attribution is never frozen to disk"). That choice is
load-bearing in three ways:

* **No new payload key, so no new capture surface at all.** Nothing here can widen
  what reaches disk, which is why this phase needed no gate change and no denylist
  keep-list change.
* **It works on the whole existing store.** Every day already captured gains
  meetings and review time the moment this ships, with no re-capture.
* **The classifier can be improved later and history improves with it.** A rule
  frozen into events at capture time would only ever help the future.

Two axes, mirroring ``privacy/app_policy.py``: a *process* (Zoom is Zoom whatever
its title says) and a *title substring* (a Google Meet call is ``chrome.exe``).
Precision over recall, for the same reason as the denylist inverted: a false
"meeting" quietly inflates a number someone will quote in a standup, while a false
negative merely leaves today's behaviour. Anything unrecognized returns ``""`` —
this module never guesses a kind, exactly as ``intent/ladder.py`` never fabricates
an intent.

Pure, stdlib, no I/O.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import PureWindowsPath

# The kinds. Deliberately three and deliberately disjoint — a taxonomy that needs a
# tie-breaker is a taxonomy that will be applied inconsistently.
MEETING = "meeting"     # a call: you were in it, not typing in it
REVIEW = "review"       # reading someone's diff — reviewing is work, not browsing
DOCS = "docs"           # a document surface: Word, Notion, Obsidian, Google Docs

# `docs` names the *surface*, not the act. Whether you were writing or reading is
# already answered, better, by the session's own `mode` (PRODUCING / READING) — one
# fact should have one home, and duplicating it here would let the two disagree.

# --------------------------------------------------------------------------- #
# Meetings
# --------------------------------------------------------------------------- #
# Exact on the process stem. Dedicated conferencing binaries only: being in the
# foreground *is* being in a call. Deliberately ABSENT — `teams`, `slack`,
# `discord`: they are chat-first, so a process match would file a whole day of
# messaging as time in meetings. They are caught on the title axis instead, where
# an actual call announces itself.
MEETING_PROCESSES: tuple[str, ...] = (
    "zoom", "cpthost", "webex", "webexmta", "bluejeans", "gotomeeting",
    "ringcentral", "whereby",
)

# Lowercased substrings of the window title.
MEETING_TITLES: tuple[str, ...] = (
    "zoom meeting", "zoom webinar", "google meet", "meet.google.com",
    "webex meeting", "microsoft teams meeting", "teams meeting",
    "huddle", "gotomeeting", "bluejeans", "whereby.com",
    "join meeting", "daily standup", "stand-up",
)

# --------------------------------------------------------------------------- #
# Code review
# --------------------------------------------------------------------------- #
# Title-only: review happens in a browser tab under an ordinary process, so there is
# no process to match. Each term names the review surface itself rather than the
# word "review", which appears in ordinary prose ("review the docs", "performance
# review") often enough to be useless as a signal.
REVIEW_TITLES: tuple[str, ...] = (
    "pull request", "pull requests", "merge request", "merge requests",
    "changes requested", "review requested", "files changed",
    "/pull/", "/merge_requests/", "gerrit", "code review", "reviewable",
)

# --------------------------------------------------------------------------- #
# Documents
# --------------------------------------------------------------------------- #
DOCS_PROCESSES: tuple[str, ...] = (
    "winword", "onenote", "notion", "obsidian", "typora", "scrivener",
    "ulysses", "zettlr", "logseq", "joplin", "bear", "marktext", "pages",
)

DOCS_TITLES: tuple[str, ...] = (
    "google docs", "docs.google.com", "confluence", "- notion", "notion.so",
    "- obsidian", "microsoft word", "onenote", "quip", "coda.io", "slite",
    "read the docs", "readthedocs",
)


@dataclass(frozen=True)
class Activity:
    """What a window was, as far as we are willing to say.

    ``kind`` is ``""`` when nothing matched — the normal case for ordinary coding,
    which needs no label because the file and the project already say everything.
    ``method`` records which axis fired, so a surprising classification can be
    traced to one line of data instead of re-derived by reading the module.
    """
    kind: str = ""
    method: str = ""
    domain: str = ""

    def __bool__(self) -> bool:
        return bool(self.kind or self.domain)


def _stem(process: str) -> str:
    """Lowercased executable basename, ``.exe``/``.app`` stripped — the same shape
    ``app_policy._stem`` uses, so both lists are written against the same thing."""
    name = PureWindowsPath(str(process or "")).name.lower()
    for suffix in (".exe", ".app"):
        if name.endswith(suffix):
            return name[: -len(suffix)]
    return name


def _hit(text: str, terms: tuple[str, ...]) -> str:
    for term in terms:
        if term in text:
            return term
    return ""


def classify(title: str, process: str = "") -> Activity:
    """Name the kind of work a window represents, or return an empty Activity.

    Order is precedence, and it is decided by specificity rather than importance: a
    Zoom window whose title mentions a pull request is still a call, because the
    process is a fact and the title is a description of something on screen.
    """
    text = str(title or "").lower()
    stem = _stem(process)
    domain = extract_domain(title)

    if stem and stem in MEETING_PROCESSES:
        return Activity(MEETING, "meeting_process", domain)
    if stem and stem in DOCS_PROCESSES:
        return Activity(DOCS, "docs_process", domain)
    if text:
        if _hit(text, MEETING_TITLES):
            return Activity(MEETING, "meeting_title", domain)
        if _hit(text, REVIEW_TITLES):
            return Activity(REVIEW, "review_title", domain)
        if _hit(text, DOCS_TITLES):
            return Activity(DOCS, "docs_title", domain)
    return Activity("", "", domain)


# --------------------------------------------------------------------------- #
# The site, and only the site
# --------------------------------------------------------------------------- #
# A brand name in a title is mapped to a domain **only when that product cannot be
# self-hosted**. GitLab, Jira, Confluence and Gitea are deliberately absent: a
# self-hosted instance would be labelled with the vendor's domain, and since this
# feeds `categorize`'s `signal_domain` a confident wrong domain misattributes work.
# Those still resolve perfectly well when a real URL is in the title (rung 1).
SITE_DOMAINS: dict[str, str] = {
    "github": "github.com",
    "stack overflow": "stackoverflow.com",
    "stackoverflow": "stackoverflow.com",
    "notion": "notion.so",
    "figma": "figma.com",
    "linear": "linear.app",
    "youtube": "youtube.com",
    "reddit": "reddit.com",
    "hacker news": "news.ycombinator.com",
    "google docs": "docs.google.com",
    "google drive": "drive.google.com",
    "google meet": "meet.google.com",
    "npm": "npmjs.com",
    "pypi": "pypi.org",
    "mdn web docs": "developer.mozilla.org",
}

# Curated on purpose, and curated *against source code*. Several perfectly real
# TLDs are deliberately left out because they double as common file extensions:
# `.py` (Paraguay), `.rs` (Serbia), `.sh` (Saint Helena), `.ml` (Mali), `.pl`
# (Poland), `.md` (Moldova), `.ts`/`.tf`/`.cs` and friends. In a window title
# `client.py` is a file a thousand times for every once it is a hostname, and
# calling it a domain would put a filename into the one field documented to hold
# only a site. An unlisted TLD costs a domain; a listed collision costs the
# contract — so the list only ever grows on evidence.
TLDS: frozenset[str] = frozenset("""
com org net edu gov mil int io dev app ai co cloud xyz info biz me tv online site
tech store blog page live space team work news wiki
uk de fr nl ca au jp cn kr br mx ar es it ch se dk fi no ie be at pt gr cz tr ru
il in nz za sg hk tw th ph vn id ua ro hu bg hr si sk lt lv ee lu
""".split())

_URL_RE = re.compile(r"https?://([^\s/?#\"'<>]+)", re.I)
_HOST_RE = re.compile(r"(?:^|[\s(\[|·—–>])((?:[a-z0-9][a-z0-9-]*\.)+[a-z]{2,24})"
                      r"(?=$|[\s)\]/:,?#|·—–<]|\Z)", re.I)


def _clean_host(authority: str) -> str:
    """An authority (possibly ``user:pw@host:port``) reduced to a bare hostname.

    Userinfo and port are dropped rather than trimmed later: a title containing a
    URL with credentials in it is exactly the case where keeping "most of" the
    authority would be a leak.
    """
    host = authority.split("@")[-1].split(":")[0].strip().strip(".").lower()
    if host.startswith("www."):
        host = host[4:]
    return host


def extract_domain(text: str) -> str | None:
    """The site a window was on — **a host, never a URL**.

    There is no path, no query string, no fragment, no port and no userinfo in the
    result, by construction: rung 1 cuts the URL at the authority before doing
    anything else, and rung 2 never sees a URL at all. That is the contract the
    whole feature rests on — a full URL identifies a *document* (which invoice, which
    patient, which search), while a host identifies a *place*, and only the second
    one is a work signal worth keeping.

    Three rungs, strongest first, and ``None`` is a normal answer:

      1. an explicit ``http(s)://`` URL in the title;
      2. a bare hostname token, accepted only on a curated TLD (see :data:`TLDS`);
      3. a non-self-hostable product name from :data:`SITE_DOMAINS`.
    """
    raw = str(text or "")
    if not raw:
        return None

    m = _URL_RE.search(raw)
    if m:
        host = _clean_host(m.group(1))
        if "." in host:
            return host

    for cand in _HOST_RE.finditer(raw):
        host = _clean_host(cand.group(1))
        if host.rsplit(".", 1)[-1] in TLDS:
            return host

    low = raw.lower()
    for name, domain in SITE_DOMAINS.items():
        # Bounded on both sides so `npm` does not match "npmjs" and `linear` does
        # not match "linearize" — a substring match here would invent sites.
        if re.search(rf"(?<![a-z0-9]){re.escape(name)}(?![a-z0-9])", low):
            return domain
    return None


# --------------------------------------------------------------------------- #
# Rollup — the number the journal was missing
# --------------------------------------------------------------------------- #
def rollup(sessions: list[tuple[str, str, float]]) -> dict[str, float]:
    """``[(title, process, duration_sec)]`` → seconds per kind, unclassified omitted.

    The point of the whole module in one function: "3h in meetings" is a sentence a
    person can act on, and until now the day could not produce it.
    """
    totals: dict[str, float] = {}
    for title, process, secs in sessions:
        act = classify(title, process)
        if act.kind:
            totals[act.kind] = totals.get(act.kind, 0.0) + max(0.0, float(secs or 0))
    return totals
