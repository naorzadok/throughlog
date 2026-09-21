"""Files the machine wrote, told apart from files you wrote.

A day of Android work in the real store files 34,588 FILE_CHANGE events, and
27,922 of them are Gradle build output under ``app/build/intermediates`` — a
tree the user has never opened and would not recognize. The archive counted
them, the "Files changed" list was made of them, and a day that touched forty
real files claimed two thousand.

There is already a perfect, per-project, user-authored description of exactly
which files are generated: the repo's own ``.gitignore``. Measured on that
store it catches 80.7% of file events on its own. A hand-written folder list
adds 1.2% on top, and all of it is one entry (``.git-rewrite``); every other
candidate segment measured *zero*, because git already knew. So git is the
rule and the folder list is the fallback for the case git cannot serve — a
project that is not a repo at all, where the list is the only thing standing
between the journal and a ``node_modules`` flood.

This is a leaf module for the reason :mod:`throughlog.gitlog` is one: capture
marks these as they arrive and the renderer has to reach the same verdict about
the 34,588 already on disk, and if the two lists ever drift the same file is
work on one page and noise on the next.

**Marked, never dropped.** A generated file is a real fact about the day — the
build ran, and that is sometimes the thing you are looking for. What it loses
is its claim on the file count, its place in the LLM prompt, and its share of
the page. That is the opposite of the transient-write filter in
``sources/fs_git.py``, which drops atomic-save scratch on sight: a
``client.py.tmp.19992.27f0a4208`` is an artifact of *how* a save works and
records nothing, whereas ``app/build/outputs/apk/debug/app-debug.apk`` records
that you built the app.

**Failure means "not generated".** A missing git, a repo that has moved, a
subprocess that times out — each costs a mark and none invents one. Marking too
much hides work that really happened; marking too little leaves the page exactly
as noisy as it is today, which is a known state and not a regression.
"""

from __future__ import annotations

import os
import re

# The payload key capture stamps and the renderer reads. Deliberately a plain
# key rather than a `_`-prefixed transient: unlike `_first_party`, this one is a
# derived fact about the file that we *want* persisted and re-read months later.
PAYLOAD_KEY = "generated"

# The git-free fallback. Every entry here is build/tool output in some ecosystem
# under a name that is not plausibly hand-written source. `bin`, `out`, `obj` and
# `target` were candidates and are deliberately absent for the same reason
# `app_policy.py` refuses "chase" and "signal": they are ordinary words that name
# real source directories, and all four measured zero marginal catch — git had
# already found every one of them.
GENERATED_DIRS = frozenset({
    # measured: the only segment that caught anything git missed (415 events)
    ".git-rewrite",
    # python
    "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".tox",
    ".venv", "venv", "site-packages", ".eggs",
    # js
    "node_modules", ".next", ".nuxt", ".svelte-kit", ".parcel-cache",
    # jvm / android
    ".gradle",
    # generic build + tool output
    "dist", "build", ".cache", "coverage", "htmlcov",
    # ide caches
    ".idea", ".vs",
})

# Not a bare segment: `worktrees` on its own is a plausible folder someone made.
# These are matched as a path fragment, so only the tool's own scratch is caught.
GENERATED_FRAGMENTS = ("/.claude/worktrees/", "/.git/worktrees/")


def _segments(path: str) -> list[str]:
    return [s for s in str(path or "").replace("\\", "/").split("/") if s]


def is_generated_path(path: str) -> bool:
    """Path-only verdict: no git, no I/O, no repo required.

    Used as the fallback when the git oracle is unavailable, and as the *only*
    rule at render time — the renderer meets a markdown line, not a file, and
    must not shell out once per row of a 1,810-line archive.
    """
    norm = str(path or "").replace("\\", "/")
    if not norm:
        return False
    lowered = norm.lower()
    if any(f in lowered for f in GENERATED_FRAGMENTS):
        return True
    # The file's own name is not a folder: `build.gradle` is source, `build/x` is not.
    return any(s.lower() in GENERATED_DIRS for s in _segments(norm)[:-1])


def is_generated_event(payload: dict | None) -> bool:
    """Verdict for a persisted FILE_CHANGE payload.

    Prefers the mark capture stamped (which had the repo's real ``.gitignore``
    in hand) and falls back to the path rule, so the 34,588 events already on
    disk — captured before any of this existed — get the same treatment.
    """
    p = payload or {}
    if p.get(PAYLOAD_KEY) is True:
        return True
    return is_generated_path(str(p.get("path") or ""))


# --------------------------------------------------------------------------- #
# The other half: a file the machine wrote under a name nobody chose
# --------------------------------------------------------------------------- #
# Atomic-save scratch and editor locks. These are invisible to `.gitignore` and
# to any folder rule — `client.py.tmp.19992.27f0a4208a9d` exists for milliseconds
# in the same directory as the file it is saving — so the *name* is the only thing
# that can identify them. Capture drops them on sight (`sources/fs_git.py`); this
# is what the read side needs, because 370 of them are already on disk in a single
# archive and a day that touched forty files claimed 253.
#
# It lives here rather than in the renderer for the reason the whole module exists:
# the timeline, the archive page and the day-shape all have to reach the same
# verdict about the same file, and a second copy of the list is how they stop.
TRANSIENT_PATTERNS = (
    re.compile(r"\.tmp\.\d+\.[0-9a-f]+$", re.I),   # foo.py.tmp.19992.27f0a4208a9d
    re.compile(r"\.\d+$"),                          # foo.py.24836
    re.compile(r"\.(tmp|temp|pyc|pyo|swp|swo|swx|orig|rej|bak|"
               r"crdownload|part|partial|lock)$", re.I),
    re.compile(r"^~\$"),                            # ~$report.docx (Office lock)
    re.compile(r"^\.#"),                            # .#file (Emacs lock)
    re.compile(r"^(\.DS_Store|Thumbs\.db|desktop\.ini)$", re.I),
)


def is_transient_name(name: str) -> bool:
    """Whether a *basename* is save/lock scratch rather than a file someone named."""
    base = str(name or "").replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]
    if not base:
        return False
    return any(p.search(base) for p in TRANSIENT_PATTERNS)


def is_noise_event(payload: dict | None) -> bool:
    """Whether a persisted ``FILE_CHANGE`` payload should count toward the day.

    The union of the two halves — the build tree and the save scratch — because
    every caller that asks "how many files did I touch" wants both excluded, and
    asking that question in two places is how they come to disagree.
    """
    p = payload or {}
    return is_generated_event(p) or is_transient_name(str(p.get("path") or ""))


def mark_generated(events, *, oracle=None) -> int:
    """Re-ask ``.gitignore`` about file events captured before capture could ask.

    The static :data:`GENERATED_DIRS` fallback is exactly that — a fallback — and it
    cannot know that *this* repo generates ``graphify-out/``. Only the repo's own
    ``.gitignore`` knows, and only capture had it in hand. Measured on the real store
    after the render-side rollup: 809 surviving file events under ``graphify-out/``,
    the fourth-largest subtree reaching the prompt, every one of them ignored at
    ``.gitignore:16`` and none of them catchable by any list this module could ship.

    So the read side asks the same question with the same oracle. This is *capture's*
    predicate applied to days that predate it — not a second, weaker copy of the rule,
    which is the failure mode the whole module exists to prevent.

    **In memory, never written back.** The same posture as attribution (which
    ``cli.run_pipeline`` recomputes on every run and never persists): a mark is a
    derived fact about a file, so the day it stops being true — a path added to
    ``.gitignore``, a file finally committed — every day already on disk should change
    its mind with it. That is also why this runs in the pipeline and not on a dashboard
    GET: it spends subprocesses (measured 10.4s / 416 calls over 14 days of the real
    store, ~2s at the default 3-day window), and a GET has no budget for that.

    ``~`` is expanded because the gate normalized it away; on a store copied from
    another machine the expansion simply names nothing, no repo is found, and the
    verdict is "not generated" — the module's stated failure direction.

    Returns the number of events newly marked.
    """
    from throughlog.schema import FILE_CHANGE

    ask = oracle if oracle is not None else GitIgnoreOracle()
    marked = 0
    for e in events:
        if getattr(e, "type", None) != FILE_CHANGE:
            continue
        p = getattr(e, "payload", None)
        if not isinstance(p, dict):
            continue
        path = str(p.get("path") or "")
        # Anything the free rules already settle is skipped, so the returned count
        # means what it says: events only `.gitignore` could have caught. It also
        # keeps a subprocess from being spent on save scratch that existed for
        # milliseconds, or on a `node_modules` the folder list had already named.
        if not path or is_noise_event(p):
            continue
        try:
            if ask(os.path.expanduser(path)):
                p[PAYLOAD_KEY] = True
                marked += 1
        except Exception:
            pass                     # a git hiccup costs a mark, never an event
    return marked


class GitIgnoreOracle:
    """``.gitignore`` as a live predicate, cheap enough to run inside capture.

    Two things make one subprocess per file affordable. The *directory* is asked
    first, because ignore status is overwhelmingly a property of the folder — one
    answer for ``app/build/intermediates/dex`` settles the several thousand files
    under it and the Gradle flood costs a handful of calls, not thousands. And
    every answer is cached, so a file saved forty times is asked about once.

    ``git check-ignore`` is also exactly the right question rather than an
    approximation of it: by default it reports a *tracked* file as not ignored
    even when a pattern matches, which is the answer we want — a file you have
    committed is yours no matter what the patterns say.
    """

    # A capture daemon runs for weeks; the cache is bounded and simply cleared
    # when it fills. A cold cache costs one subprocess, so the failure mode of
    # being wrong about the bound is slowness, never a wrong verdict.
    MAX_CACHE = 20_000

    def __init__(self, *, repo_fn=None, check=None) -> None:
        self._repo_fn = repo_fn or _default_repo_fn
        self._check = check or _default_check
        self._cache: dict[str, bool] = {}

    def _ask(self, repo: str, path: str) -> bool:
        key = f"{repo}\x00{path}"
        hit = self._cache.get(key)
        if hit is not None:
            return hit
        try:
            ans = bool(self._check(repo, path))
        except Exception:
            ans = False              # never let git failing stop capture
        if len(self._cache) >= self.MAX_CACHE:
            self._cache.clear()
        self._cache[key] = ans
        return ans

    def __call__(self, path: str) -> bool:
        p = str(path or "")
        if not p:
            return False
        if is_generated_path(p):
            return True              # free, and true with or without a repo
        try:
            repo = self._repo_fn(p)
        except Exception:
            repo = None
        if not repo:
            return False             # not in a repo -> the path rule was the whole answer
        parent = os.path.dirname(p)
        if parent and parent != repo and self._ask(repo, parent):
            return True
        return self._ask(repo, p)


def _default_repo_fn(path: str):
    from throughlog.sources.fs_git import _find_repo_root
    return _find_repo_root(path)


def _default_check(repo: str, path: str) -> bool:
    """One ``git check-ignore``, answered by exit code.

    ``-q`` and the return code rather than parsing stdout: on Windows a
    ``text=True`` stdin write turns every ``\\n`` into ``\\r\\n``, so paths fed
    through ``--stdin`` come back quoted with a trailing carriage return and
    match nothing. That mistake silently reported 8 ignored files out of 34,588.
    ``--`` keeps a flag-shaped path a pathspec; argv list means no shell.
    """
    import subprocess
    try:
        r = subprocess.run(["git", "-C", repo, "check-ignore", "-q", "--", path],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           timeout=5.0,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))  # no console flash under pythonw
    except Exception:
        return False
    return r.returncode == 0
