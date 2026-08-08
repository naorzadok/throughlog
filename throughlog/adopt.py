"""Adopt a project after the fact — reclaim the history that survives.

The privacy allowlist fails closed: until a folder is a tracked project, nothing
under it is watched. That is the right default, but it made the natural workflow
("work for a week, then decide it's a project") lose data silently. This module
recovers what is recoverable, and is honest about what is not:

  * **Git commits — fully recoverable.** Git is itself a durable store, so the
    commits were never really lost; they just never became events. ``git log``
    replays them into the bus, through the normal gate, now that ``repo`` is
    inside the allowlist.
  * **Focus sessions, narration, clipboard, long-runs — already on disk.**
    ``privacy/gate.py::_PATH_GATED`` only path-checks FILE_CHANGE/GIT_COMMIT, so
    these were persisted all along; they were merely unattributed. Nothing needs
    re-capturing — attribution is recomputed from ``projects.json`` on every
    synthesize run (``cli.run_pipeline`` calls ``categorize_events`` in memory and
    never writes it back), so re-running synthesis is the whole fix.
  * **Working-tree file churn — gone.** It was never observed, and no store holds
    it. ``AdoptResult`` says so explicitly rather than letting the summary imply a
    completeness it does not have.

Backfill is **idempotent**: every replayed commit carries a deterministic
``event_id`` (``gitc-<sha>``), so ``timeline.reconcile`` collapses re-runs to one
event per commit even if the same range is adopted twice. On top of that the
emitter skips shas already present on disk, so a re-run does not grow the log.

Determinism boundary: everything here is stdlib-only and LLM-free. Commits are
emitted through ``bus.emit`` like any other event — this adds no new path to disk
and no new privacy surface, because the repo has just been explicitly adopted by
the user.
"""

from __future__ import annotations

import json
import re
import subprocess
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterable

from throughlog.schema import DEEP_WORK, FOCUS_SESSION
from throughlog.sources.fs_git import make_git_commit, ActorConfig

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
    """One replayed commit. Frozen: parsing is pure and the result is a value."""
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


@dataclass
class AdoptResult:
    """What adoption actually recovered — including what it could not."""
    project_id: str = ""
    repos: list[str] = field(default_factory=list)
    commits_found: int = 0
    commits_emitted: int = 0
    commits_skipped: int = 0                  # already on disk from an earlier run
    commits_dropped: int = 0                  # gate said no (repo outside the allowlist)
    days: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


# --------------------------------------------------------------------------- #
# Pure core
# --------------------------------------------------------------------------- #
def commit_event_id(sha: str) -> str:
    """Deterministic event id for a commit, so replaying a range twice de-dups.

    ``reconcile`` keys on ``event_id``; a uuid4 (the schema default) would make
    every ``tl adopt`` run duplicate the whole history it imports."""
    return f"gitc-{(sha or '').strip().lower()}"


def date_key_for(ts: str) -> str:
    """``YYYYMMDD`` bucket for an ISO timestamp — matches ``bus._date_key`` so the
    days we report are exactly the day files the backfill wrote into."""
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


def to_event(c: Commit, repo: str, *, actor_config: ActorConfig | None = None):
    """Build the GIT_COMMIT event for a replayed commit.

    Reuses ``fs_git.make_git_commit`` — the same constructor live capture uses — so
    a backfilled commit is indistinguishable from a watched one downstream, except
    for its deterministic id."""
    return make_git_commit(
        repo, c.author, c.subject, c.ts, files=list(c.files),
        actor_config=actor_config, event_id=c.event_id)


def is_git_repo(path: str | Path) -> bool:
    return (Path(path) / ".git").exists()


def repos_for_project(project: dict[str, Any]) -> list[str]:
    """The project's signal paths that are actually git repos."""
    paths = (project.get("signals", {}) or {}).get("paths", []) or []
    return [str(p) for p in paths if is_git_repo(p)]


# --------------------------------------------------------------------------- #
# Thin drivers (subprocess + filesystem)
# --------------------------------------------------------------------------- #
def _run_git(argv: list[str], *, max_bytes: int = 8_000_000,
             timeout: float = 30.0) -> str:
    """Bounded, shell-free ``git`` read. Mirrors the discipline in
    ``fs_git._git_diff_worktree``: argv list (no shell, no injection), read at most
    ``max_bytes`` then kill, and degrade to "" on any failure rather than raising —
    a repo we cannot read must not abort adoption of the others."""
    try:
        proc = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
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


def read_commits(repo: str | Path, *, since_days: int = DEFAULT_SINCE_DAYS,
                 since: str | None = None, max_count: int = 5000,
                 runner: Callable[[list[str]], str] | None = None) -> list[Commit]:
    """Replay `repo`'s recent commits. `runner` is injectable so tests never shell out."""
    run = runner or _run_git
    window = since or f"{max(1, int(since_days))} days ago"
    return parse_git_log(run(git_log_command(repo, since=window, max_count=max_count)))


_EID_RE = re.compile(r'"event_id"\s*:\s*"(gitc-[0-9a-f]+)"')


def existing_commit_ids(events_dir: str | Path) -> set[str]:
    """Commit event ids already on disk, so a re-run does not append duplicates.

    ``reconcile`` would hide them at read time anyway (that is what the deterministic
    id buys), but the thin-log is append-only and there is no reason to grow it with
    lines that will only ever be discarded. Scanned by regex rather than parsed as
    JSON: this runs over every day file and only needs one field."""
    found: set[str] = set()
    d = Path(events_dir)
    if not d.is_dir():
        return found
    for p in sorted(d.glob("*.jsonl")):
        try:
            text = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        found.update(_EID_RE.findall(text))
    return found


def backfill_commits(emit: Callable[[Any], bool], repos: Iterable[str | Path], *,
                     events_dir: str | Path | None = None,
                     since_days: int = DEFAULT_SINCE_DAYS,
                     since: str | None = None,
                     actor_config: ActorConfig | None = None,
                     runner: Callable[[list[str]], str] | None = None,
                     project_id: str = "") -> AdoptResult:
    """Replay each repo's recent commits through `emit` (normally ``bus.emit``).

    Emitting through the bus is deliberate: the commit passes the same privacy gate
    as a live one, so ``repo`` is allowlist-checked and the payload is scrubbed and
    stamped identically. A commit for a repo that is somehow still outside the
    allowlist is counted as dropped rather than forced through."""
    res = AdoptResult(project_id=project_id)
    seen = existing_commit_ids(events_dir) if events_dir is not None else set()
    days: set[str] = set()

    for repo in repos:
        repo_s = str(repo)
        res.repos.append(repo_s)
        try:
            commits = read_commits(repo_s, since_days=since_days, since=since,
                                   runner=runner)
        except Exception as exc:              # never let one repo abort the rest
            res.errors.append(f"{repo_s}: {type(exc).__name__}: {exc}")
            continue

        res.commits_found += len(commits)
        for c in commits:
            if c.event_id in seen:
                res.commits_skipped += 1
                continue
            seen.add(c.event_id)              # also de-dups within this run
            try:
                ok = emit(to_event(c, repo_s, actor_config=actor_config))
            except Exception as exc:
                res.errors.append(f"{repo_s}@{c.sha[:8]}: {type(exc).__name__}: {exc}")
                continue
            if ok:
                res.commits_emitted += 1
                days.add(c.date_key)
            else:
                res.commits_dropped += 1

    res.days = sorted(days)
    return res


# --------------------------------------------------------------------------- #
# Discovery — surface work done in folders that were never tracked
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class Suggestion:
    """Somewhere that saw real work but is not a tracked project.

    ``resolved`` says which kind this is, because the two are not equally
    actionable and the output must not blur them: a resolved suggestion is a real
    folder on disk that ``tl adopt --path`` can take verbatim, while an unresolved
    one is only the *name* of an editor workspace read out of a window title —
    real evidence of real work, but we do not know where it lives."""
    root: str                                 # home-normalized folder, or a workspace name
    seconds: float
    sessions: int
    days: tuple[str, ...] = ()
    resolved: bool = True

    @property
    def hours(self) -> float:
        return self.seconds / 3600.0


#: Taken from the schema rather than restated as literals — the persisted ``type``
#: is the constant's value, and a typo here fails *silently* (every folder simply
#: looks untracked-free), which is exactly the kind of bug that survives review.
_FOCUS_TYPES = frozenset({FOCUS_SESSION, DEEP_WORK})


def _expand_home(path: str, home: Path) -> str:
    """Undo the gate's ``~`` normalization so a stored path can be compared against
    the real allowlist roots."""
    p = (path or "").strip()
    if p.startswith("~"):
        return str(home) + p[1:]
    return p


def rollup_root(active_file: str, *, home: Path,
                repo_root_fn: Callable[[str], str | None] | None = None) -> str | None:
    """The folder a focus event should be attributed to, or None if unknowable.

    ``os_focus.extract_active_file`` yields either an absolute path or a *bare
    filename* parsed from a window title. A bare filename has no folder, so it
    cannot be rolled up and is deliberately skipped rather than guessed at.

    When the folder is inside a git repo we roll up to the repo root, so the
    suggestion is the project rather than whichever subdirectory happened to be
    open; otherwise the containing folder is the best deterministic answer."""
    from throughlog.sources.fs_git import _find_repo_root

    raw = _expand_home(active_file, home)
    if not raw:
        return None
    p = Path(raw)
    if not p.parent or str(p.parent) in (".", "", str(p)):
        return None                           # bare filename -> no folder to offer
    finder = repo_root_fn or _find_repo_root
    try:
        root = finder(raw)
    except Exception:
        root = None
    return root or str(p.parent)


#: Trailing window-title segment that marks the title as an editor's, i.e. that the
#: segment before it names the open *workspace* rather than a document. Matched as a
#: substring of the lowercased last segment, so version suffixes still match.
_EDITOR_MARKERS = (
    "visual studio code", "vscode", "cursor", "windsurf", "sublime text", "zed",
    "intellij", "pycharm", "webstorm", "goland", "rider", "clion", "phpstorm",
    "rubymine", "datagrip", "android studio", "notepad++", "atom", "eclipse",
    "neovim", "nvim", "vim", "emacs",
)

#: A workspace segment is a folder name; anything longer than this is prose (a
#: browser tab title that happens to sit before an editor-looking word).
_WORKSPACE_MAX_LEN = 48

_FILE_SUFFIX_RE = re.compile(r"\.[A-Za-z0-9]{1,6}$")


def extract_workspace(title: str) -> str | None:
    """The workspace/folder *name* an editor window title advertises, else None.

    ``01_eda.ipynb - CellML - Visual Studio Code`` -> ``CellML``.

    This exists because ``active_file`` turns out to be almost always empty in
    practice: measured over a real 32.5k-event corpus, only 0.3% of focus time
    resolved to a folder through it, while the editor's own title names the
    workspace for most of the rest. A suggestion engine that reads only
    ``active_file`` therefore reports almost nothing and looks like it found
    nothing — the worst failure mode for a feature whose whole job is to notice.

    Returns a *name*, never a path: it is one rung weaker than ``rollup_root`` and
    :class:`Suggestion` records the difference rather than papering over it."""
    from throughlog.sources.os_focus import _TITLE_SEP_RE

    parts = [p.strip() for p in _TITLE_SEP_RE.split(title or "") if p.strip()]
    if len(parts) < 3:                        # need file - workspace - editor
        return None
    if not any(m in parts[-1].lower() for m in _EDITOR_MARKERS):
        return None
    ws = parts[-2].lstrip("*● ").strip()      # editors mark unsaved buffers
    if not ws or len(ws) > _WORKSPACE_MAX_LEN:
        return None
    if _FILE_SUFFIX_RE.search(ws) or "\\" in ws or "/" in ws:
        return None                           # that's a document, not a workspace
    return ws


def resolve_workspace(name: str, search_roots: Iterable[str | Path]) -> str | None:
    """A real directory named `name` directly under one of `search_roots`, else None.

    `search_roots` are the *parents of folders the user already tracks* — so this
    only ever looks where they demonstrably keep projects, and only one level deep.
    It resolves nothing and returns None on ambiguity: two different parents each
    holding a ``src`` would make a confident wrong answer, and the whole value of
    the suggestion is that the user can trust the path enough to paste it.

    Note this widens no allowlist by itself — ``tl adopt --path`` is still an
    explicit user action; this only saves them looking the folder up."""
    hits: list[str] = []
    for root in search_roots:
        try:
            cand = Path(root) / name
            if cand.is_dir():
                hits.append(str(cand))
        except OSError:
            continue
    uniq = list(dict.fromkeys(hits))
    return uniq[0] if len(uniq) == 1 else None


def _iter_focus_roots(events: Iterable[dict], *, home: Path,
                      repo_root_fn: Callable[[str], str | None] | None,
                      search_roots: Iterable[str | Path] = ()
                      ) -> Iterable[tuple[str, bool, dict, dict]]:
    """``(root, resolved, payload, event)`` for every focus event we can place.

    The one traversal both directions of this question share: *which* folders were
    worked in. ``suggest_untracked`` keeps the ones outside the allowlist,
    ``touched_days`` keeps the ones inside it.

    Two rungs, strongest first — the same never-fabricate discipline as
    ``intent/ladder.py``: a real path from ``active_file``, else the workspace name
    from the window title (resolved to a path when exactly one candidate exists).
    An event that yields neither is skipped, never guessed at."""
    roots = list(search_roots)
    for ev in events:
        if (ev.get("type") or "") not in _FOCUS_TYPES:
            continue
        payload = ev.get("payload") or {}
        active = payload.get("active_file") or ""
        if active:
            root = rollup_root(str(active), home=home, repo_root_fn=repo_root_fn)
            if root:
                yield root, True, payload, ev
                continue
        ws = extract_workspace(str(payload.get("anchor") or ""))
        if not ws:
            continue
        found = resolve_workspace(ws, roots) if roots else None
        yield (found or ws), bool(found), payload, ev


def search_roots_from(projects: Iterable[dict[str, Any]]) -> list[str]:
    """Parents of the folders the user already tracks — where they keep projects.

    Used only to turn a workspace *name* into a path candidate. Deliberately not the
    home directory or a configurable scan root: this must look nowhere the user has
    not already pointed the tool."""
    out: list[str] = []
    for proj in projects:
        for p in (proj.get("signals", {}) or {}).get("paths", []) or []:
            try:
                parent = str(Path(str(p)).expanduser().parent)
            except (OSError, ValueError):
                continue
            if parent:
                out.append(parent)
    return list(dict.fromkeys(out))


def tracked_names(projects: Iterable[dict[str, Any]]) -> set[str]:
    """Lowercased ids, names and path basenames of tracked projects.

    An unresolved suggestion is only a workspace *name*, so it cannot be tested
    against the path-based allowlist. This is the name-level equivalent, and without
    it every tracked project would be re-suggested forever under its folder name."""
    names: set[str] = set()
    for proj in projects:
        for val in (proj.get("id"), proj.get("name")):
            if val:
                names.add(str(val).strip().lower())
        for p in (proj.get("signals", {}) or {}).get("paths", []) or []:
            base = Path(str(p)).name.strip().lower()
            if base:
                names.add(base)
    return names


def suggest_untracked(events: Iterable[dict], allowlist: Any, *,
                      min_seconds: float = 600.0, home: Path | None = None,
                      repo_root_fn: Callable[[str], str | None] | None = None,
                      limit: int = 20, search_roots: Iterable[str | Path] = (),
                      known_names: Iterable[str] = ()) -> list[Suggestion]:
    """Places with real focus time that no tracked project covers.

    Pure analysis over events **already on disk** — this reads the log, it does not
    widen capture. Focus events were never path-gated (``gate._PATH_GATED`` covers
    only FILE_CHANGE/GIT_COMMIT), which is precisely why this evidence exists to be
    found: the work was recorded all along, it just had no project to belong to.

    Rolls up to folder roots or workspace names only. Individual file names are used
    to *find* the folder and are never reported."""
    from throughlog.privacy import redactors

    h = home or Path.home()
    known = {str(n).strip().lower() for n in known_names}
    totals: dict[str, float] = {}
    counts: dict[str, int] = {}
    days: dict[str, set[str]] = {}
    kinds: dict[str, bool] = {}

    for root, resolved, payload, ev in _iter_focus_roots(
            events, home=h, repo_root_fn=repo_root_fn, search_roots=search_roots):
        if resolved:
            if allowlist.allows(root):
                continue                      # already tracked — nothing to suggest
            key = redactors.normalize_home_paths(root)
        else:
            if root.strip().lower() in known:
                continue                      # a tracked project under its own name
            key = root
        try:
            secs = float(payload.get("duration_sec") or 0.0)
        except (TypeError, ValueError):
            secs = 0.0
        totals[key] = totals.get(key, 0.0) + secs
        counts[key] = counts.get(key, 0) + 1
        kinds[key] = resolved
        days.setdefault(key, set()).add(date_key_for(str(ev.get("ts_wall") or "")))

    out = [Suggestion(root=k, seconds=v, sessions=counts[k],
                      days=tuple(sorted(days[k])), resolved=kinds[k])
           for k, v in totals.items() if v >= min_seconds]
    out.sort(key=lambda s: (-s.seconds, s.root))
    return out[:limit]


def touched_days(events: Iterable[dict], allowlist: Any, *, home: Path | None = None,
                 repo_root_fn: Callable[[str], str | None] | None = None,
                 search_roots: Iterable[str | Path] = ()) -> set[str]:
    """Day keys whose already-captured focus events belong to `allowlist`'s folders.

    The mirror image of :func:`suggest_untracked` — same rollup, opposite test. These
    are the days holding work that is on disk but attributed to nothing, so
    re-synthesizing exactly them is what reclaims it. Passing an ``Allowlist`` built
    from *one project's* paths scopes the re-synthesis to the project just adopted
    instead of the user's whole history.

    Only *resolved* roots count: an unresolved workspace name is a real signal for a
    suggestion but not evidence enough to re-synthesize a day against."""
    h = home or Path.home()
    return {date_key_for(str(ev.get("ts_wall") or ""))
            for root, resolved, _payload, ev in _iter_focus_roots(
                events, home=h, repo_root_fn=repo_root_fn, search_roots=search_roots)
            if resolved and allowlist.allows(root)}


def _span(seconds: float) -> str:
    h, m = int(seconds // 3600), int((seconds % 3600) // 60)
    return f"{h}h {m:02d}m" if h else f"{m}m"


def format_suggestions(suggestions: list[Suggestion]) -> str:
    """Render the two kinds separately — a path you can paste, and a name you cannot.

    Collapsing them into one list would invite pasting a workspace name into
    ``--path`` and getting "Not a directory", so the split is the point."""
    if not suggestions:
        return ("[tl] no untracked work found — every folder with recorded focus time "
                "already belongs to a tracked project.")
    resolved = [s for s in suggestions if s.resolved]
    named = [s for s in suggestions if not s.resolved]
    lines: list[str] = []

    if resolved:
        lines.append(f"[tl] {len(resolved)} folder(s) with work but no project:")
        for s in resolved:
            lines.append(f"  {s.root} — {_span(s.seconds)} over {len(s.days)} day(s), "
                         f"{s.sessions} session(s)")
            lines.append(f"      tl adopt --path {s.root}")
    if named:
        if resolved:
            lines.append("")
        lines.append(f"[tl] {len(named)} editor workspace(s) with work, location unknown:")
        for s in named:
            lines.append(f"  {s.root} — {_span(s.seconds)} over {len(s.days)} day(s), "
                         f"{s.sessions} session(s)")
        lines.append("      (read from the window title — pass the real folder:"
                     " tl adopt --path <folder>)")
    lines.append("")
    lines.append("  Adopting registers the folder, replays its git commits, and")
    lines.append("  re-synthesizes the days above so focus time already on disk")
    lines.append("  gets attributed. Working-tree changes from before adoption")
    lines.append("  were never observed and do not come back.")
    return "\n".join(lines)


def format_result(res: AdoptResult) -> str:
    """Human summary — states the limit as plainly as the recovery.

    Adoption recovers commits and re-attributes what was already captured; the
    working-tree churn from before adoption was never observed and cannot come
    back. Saying so here keeps the command from implying a completeness it lacks."""
    lines = [
        f"[tl] adopt{': ' + res.project_id if res.project_id else ''} — "
        f"{len(res.repos)} repo(s), {res.commits_found} commit(s) in range",
        f"     recovered {res.commits_emitted}"
        + (f", skipped {res.commits_skipped} already present" if res.commits_skipped else "")
        + (f", {res.commits_dropped} outside the allowlist" if res.commits_dropped else ""),
    ]
    if res.days:
        lines.append(f"     days touched: {', '.join(res.days)}")
    for e in res.errors:
        lines.append(f"     [!] {e}")
    lines.append("     note: commits and already-captured focus/narration are recovered; "
                 "working-tree file changes from before adoption were never observed "
                 "and cannot be.")
    return "\n".join(lines)
