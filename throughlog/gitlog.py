"""Reading git history — the one parser both the backfill and the live watcher use.

Local commits reach the journal by two different routes: ``tl adopt`` replays a
range after the fact, and ``fs_git.watch_commits_live`` notices them as they
happen. They must agree on two things or the product quietly breaks:

  * **The event id.** ``commit_event_id`` is ``gitc-<sha>`` for both, which is the
    sole reason the two paths are idempotent *against each other* —
    ``timeline.reconcile`` collapses "adopted, then also watched" to one event per
    commit instead of double-counting a day's work.
  * **The parse.** One fixed ``--pretty`` format, one parser. A second
    implementation would drift, and the failure mode of a drifted git-log parse is
    silence (zero commits, no error), not a crash.

So they live here, in a leaf module that imports nothing from the package. Event
*construction* deliberately stays out — it needs ``fs_git.make_git_commit``, and
keeping this module dependency-free is what lets the adapter import it without a
cycle.

Everything is pure except :func:`run_git`, which is the same bounded, shell-free
subprocess discipline used in ``fs_git._git_diff_worktree``: argv list (no shell,
no injection), read at most ``max_bytes`` then kill, degrade to ``""`` on any
failure. A repo we cannot read must never abort the others.
"""

from __future__ import annotations

import subprocess
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable

from throughlog.proc import NO_WINDOW

#: Field/record separators in the fixed ``git log`` *output*. NUL starts each
#: record and 0x1f separates fields, so neither can be produced by a commit
#: subject or an author name and the parse cannot be knocked out of alignment.
_REC = "\x00"
_FLD = "\x1f"

#: The same two bytes as git's own format escapes. They must be written this way,
#: not as the literal characters: an argv string is NUL-terminated by the OS, so a
#: literal ``\x00`` in the ``--pretty`` argument silently truncates it to nothing
#: and git falls back to its default format — which parses to zero commits, with no
#: error anywhere. ``%x00``/``%x1f`` are expanded by git when it writes the output,
#: which is where we actually want the bytes.
_REC_FMT = "%x00"
_FLD_FMT = "%x1f"

#: The commit fields we replay. Anything not here is not recovered.
_PRETTY = _REC_FMT + _FLD_FMT.join(["%H", "%an", "%ae", "%aI", "%s"])

DEFAULT_SINCE_DAYS = 90


@dataclass(frozen=True)
class Commit:
    """One commit read out of ``git log``. Frozen: parsing is pure, the result is
    a value, and nothing downstream should be editing history."""
    sha: str
    author: str
    email: str
    ts: str                                   # ISO-8601 from %aI
    subject: str
    files: tuple[str, ...] = ()

    @property
    def event_id(self) -> str:
        return commit_event_id(self.sha)

    @property
    def date_key(self) -> str:
        return date_key_for(self.ts)


# --------------------------------------------------------------------------- #
# Pure core
# --------------------------------------------------------------------------- #
def commit_event_id(sha: str) -> str:
    """Deterministic event id for a commit, so the same commit is the same event
    however it was observed.

    ``reconcile`` keys on ``event_id``; a uuid4 (the schema default) would make
    every ``tl adopt`` run duplicate the whole history it imports, *and* would let
    a commit seen live and later adopted appear twice."""
    return f"gitc-{(sha or '').strip().lower()}"


def date_key_for(ts: str) -> str:
    """``YYYYMMDD`` bucket for an ISO timestamp — matches ``bus._date_key`` so the
    days reported are exactly the day files that were written into."""
    try:
        return datetime.fromisoformat(ts).strftime("%Y%m%d")
    except (ValueError, TypeError):
        return (ts or "")[:10].replace("-", "") or "00000000"


def git_log_command(repo: str | Path, *, since: str, max_count: int = 5000) -> list[str]:
    """argv (never a shell string) for the fixed log format this module parses.

    ``--no-pager`` because a configured pager would hang the read; ``--date-order``
    so the output order is a property of the history rather than of the local
    branch layout; ``max_count`` bounds a pathological repo."""
    return [
        "git", "-C", str(repo), "--no-pager", "log",
        "--no-color", "--date-order", "--name-only",
        f"--since={since}", f"--max-count={int(max_count)}",
        f"--pretty=format:{_PRETTY}",
    ]


def parse_git_log(raw: str) -> list[Commit]:
    """Parse the fixed-format ``git log`` output into Commits. Pure and total —
    a malformed record is skipped, never raised, so one odd commit cannot abort an
    adoption that would otherwise recover months of history."""
    out: list[Commit] = []
    for chunk in (raw or "").split(_REC):
        if not chunk.strip():
            continue
        lines = chunk.splitlines()
        head, rest = lines[0], lines[1:]
        parts = head.split(_FLD)
        if len(parts) < 5:
            continue                          # not a header we wrote — skip it
        sha, author, email, ts, subject = (p.strip() for p in parts[:5])
        if not sha:
            continue
        files = tuple(dict.fromkeys(               # de-dup, preserve order
            ln.strip() for ln in rest if ln.strip()))
        out.append(Commit(sha=sha, author=author, email=email, ts=ts,
                          subject=subject, files=files))
    return out


#: What ``commit_detail_command`` can be asked for. ``--format=`` empties git's own
#: header so each read returns exactly one thing and nothing has to be sliced out.
_DETAIL_ARGS: dict[str, list[str]] = {
    "body":     ["show", "--no-color", "--no-patch", "--format=%b"],
    "diffstat": ["show", "--no-color", "--format=", "--stat"],
    "diff":     ["show", "--no-color", "--format=", "--patch"],
}


def commit_detail_command(repo: str | Path, sha: str, what: str) -> list[str]:
    """argv for one extra read about a single commit (``body``/``diffstat``/``diff``).

    ``--`` before the sha would be wrong here (a sha is a revision, not a pathspec),
    so the injection defence is the argv list itself plus the caller only ever
    passing shas it parsed out of ``git log``."""
    args = _DETAIL_ARGS.get(what)
    if args is None:
        raise ValueError(f"unknown commit detail: {what!r}")
    return ["git", "-C", str(repo), "--no-pager", *args, str(sha)]


def since_arg(last_seen: str, now: str, *, overlap_sec: float = 300.0,
              cap_days: int = 30) -> str:
    """The ``--since`` value for the next poll of a repo whose watermark is `last_seen`.

    Two corrections, both deliberate:

    * **Overlap.** Look slightly further back than the watermark, because commit
      timestamps come from the committer's clock, not ours. Re-reading a few
      commits costs one bounded subprocess read and they are de-duplicated by sha.
    * **Cap.** A daemon that was off for a year must not come back and import a
      year of history as if it had just happened — that is ``tl adopt``'s job, and
      it is an explicit user action. The window is clamped to `cap_days`.

    Degrades to ``cap_days`` ago when the watermark is unparseable, which is the
    conservative direction: it bounds the read rather than widening it.
    """
    try:
        n = datetime.fromisoformat(now)
    except (ValueError, TypeError):
        return f"{max(1, int(cap_days))} days ago"
    floor = n - timedelta(days=max(1, int(cap_days)))
    try:
        start = datetime.fromisoformat(last_seen) - timedelta(seconds=max(0.0, overlap_sec))
    except (ValueError, TypeError):
        return floor.isoformat()
    if start.tzinfo != floor.tzinfo and (start.tzinfo is None or floor.tzinfo is None):
        return floor.isoformat()              # can't compare naive to aware — take the cap
    return (start if start > floor else floor).isoformat()


def repo_fingerprint(repo: str | Path) -> tuple | None:
    """Cheap "did any ref move?" token: (mtime_ns, size) of ``HEAD``, ``logs/HEAD``,
    ``packed-refs`` and every loose ref under ``refs/`` — a few stats, no subprocess.

    ``None`` whenever it cannot be trusted (``.git`` is a file as in a linked
    worktree or submodule, or anything unreadable), which callers treat as "poll".
    """
    import os
    git = os.path.join(str(repo), ".git")
    if not os.path.isdir(git):
        return None
    parts: list = []
    try:
        for name in ("HEAD", os.path.join("logs", "HEAD"), "packed-refs"):
            try:
                st = os.stat(os.path.join(git, name))
                parts.append((name, st.st_mtime_ns, st.st_size))
            except FileNotFoundError:
                parts.append((name, None, None))
        for base, _dirs, files in os.walk(os.path.join(git, "refs")):
            for f in files:
                st = os.stat(os.path.join(base, f))
                parts.append((os.path.join(base, f), st.st_mtime_ns, st.st_size))
    except OSError:
        return None
    return tuple(sorted(parts, key=lambda t: str(t[0])))


# --------------------------------------------------------------------------- #
# Thin driver (subprocess)
# --------------------------------------------------------------------------- #
def run_git(argv: list[str], *, max_bytes: int = 8_000_000,
            timeout: float = 30.0) -> str:
    """Bounded, shell-free ``git`` read. See the module docstring for the contract."""
    try:
        # pythonw (the tray) has no console: without NO_WINDOW git.exe gets a visible one.
        proc = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                creationflags=NO_WINDOW)
    except Exception:
        return ""
    try:
        data = proc.stdout.read(max_bytes) if proc.stdout else b""
    except Exception:
        data = b""
    finally:
        try:
            proc.kill()
        except Exception:
            pass
        try:
            proc.wait(timeout=timeout)
        except Exception:
            pass
    return data.decode("utf-8", "replace")


Runner = Callable[[list[str]], str]


def read_commits(repo: str | Path, *, since_days: int = DEFAULT_SINCE_DAYS,
                 since: str | None = None, max_count: int = 5000,
                 runner: Runner | None = None) -> list[Commit]:
    """Read `repo`'s recent commits. `runner` is injectable so tests never shell out."""
    run = runner or run_git
    window = since or f"{max(1, int(since_days))} days ago"
    return parse_git_log(run(git_log_command(repo, since=window, max_count=max_count)))


def read_commit_detail(repo: str | Path, sha: str, what: str, *,
                       max_bytes: int = 1_000_000,
                       runner: Runner | None = None) -> str:
    """One extra read about a commit, or ``""`` on any failure.

    Bounded separately from the log read: a single commit's patch can dwarf the
    history listing (a vendored dependency bump, a regenerated lockfile), and the
    gate's own size cap applies only after the bytes are already in memory."""
    run = runner or (lambda argv: run_git(argv, max_bytes=max_bytes))
    try:
        return run(commit_detail_command(repo, sha, what)).strip("\n")
    except Exception:
        return ""
