"""fs/git adapter — deterministic file-change capture with actor attribution.

Two deterministic cores, both clock-injected and simulator-testable (no watchdog,
no git binary, no clock in the core):

  * ``FileChurnFilter`` (case O4) — turns the raw firehose of a save (lock files,
    hex temp scratch, .bak backups, atomic write-then-rename scratch such as
    ``client.py.tmp.<pid>.<nonce>``, plus several write notifications for the real
    file) into exactly ONE FILE_CHANGE per real save: noise paths are dropped and
    rapid repeats of the same real file are coalesced. A rename is attributed to
    where it LANDS, so dropping the scratch name never drops the save itself, and a
    ``deleted`` whose file is still on disk is corrected to ``modified`` (Windows
    reports an atomic replace as delete-then-rename, so a save would otherwise be
    journaled as a deletion).

  * actor attribution (case A1) — splits FILE_CHANGE / GIT_COMMIT events by who
    did the work: git author is the strongest signal; otherwise recent human
    input vs a dense machine burst decides human vs agent. Never guesses an agent
    when a human was clearly typing.

  * ``CommitTracker`` — which local commits have already become events. Watching a
    repo is a poll, not a stream, so "new" is a memory question, and the memory has
    to survive a restart without either re-emitting yesterday or silently importing
    history the user never asked for.

The live driver lazily imports watchdog + shells out to git, so the cores and the
test path stay dependency-free.
"""

from __future__ import annotations

import re
from collections import deque
from dataclasses import dataclass
from datetime import datetime
from pathlib import PureWindowsPath

from throughlog.generated import PAYLOAD_KEY as GEN_KEY
from throughlog.schema import NormalizedEvent, make_event, FILE_CHANGE, GIT_COMMIT

# --------------------------------------------------------------------------- #
# Noise filtering (ported from capture_daemon: ~$ locks, ignore exts, hex temp)
# --------------------------------------------------------------------------- #
_NOISE_EXTS = {
    ".pyc", ".pyo", ".pyd", ".log", ".tmp", ".temp", ".bak", ".swp",
    ".swo", ".swx", ".lock", ".crdownload", ".part", ".partial", ".old", ".orig",
}
# Data files that a running job appends to line by line. `.jsonl` used to sit in the
# ignore list above, which threw away the only record a data project outside git has.
# It is recorded by name and time only: its rows are data, not code, so no diff is ever
# read from one, and a job writing for an hour is one save a minute, not one every 2s.
_DATA_EXTS = {".jsonl"}
_DATA_COALESCE_SEC = 60.0
_NOISE_NAME_PREFIXES = ("~$", ".~", "~")          # Office / editor lock files
_NOISE_DIR_PARTS = {
    "__pycache__", ".git", "node_modules", ".idea", ".vs", "appdata",
    "$recycle.bin", ".cache", ".pytest_cache", ".mypy_cache", "venv", ".venv",
}
_HEX_TEMP_RE = re.compile(r"^[0-9A-Fa-f]{8,}$")   # extensionless hex scratch (CAD/Excel)
_NUMBERED_BAK_RE = re.compile(r"\.\d+\.bak$|~\d+$|\.bak\d+$")

# --- transient scratch from an atomic write-then-rename save ---------------- #
# A safe save is: write `<name>.tmp.<pid>.<nonce>` -> fsync -> rename over the real
# file. The scratch name is NEVER a real edit — it exists for milliseconds and is
# unlinked — but it *does* reach the watcher, and left unfiltered it dominates both
# the deterministic archive and the LLM entry prompt (an editor writing 40 files
# yields 40 phantom "Files changed" rows). The real edit is the rename TARGET, which
# `FileChurnFilter.feed` keeps by judging the destination path.
#
# Matched by shape, not by tool: any `.tmp`/`.temp` segment mid-name followed by a
# machine-generated tail (pid, hex nonce, or both).
_ATOMIC_TMP_RE = re.compile(
    r"\.(?:tmp|temp)\.[0-9A-Za-z]+(?:[.\-_][0-9A-Za-z]+)*$", re.IGNORECASE)

# A bare nonce tail with no `.tmp` marker: `client.py.99be50a2c890`. Eight-plus
# characters drawn only from [0-9A-Fa-f] is not a real extension.
_HEX_SUFFIX_RE = re.compile(r"^\.[0-9A-Fa-f]{8,}$")

# Well-known editor / installer scratch shapes that carry no `.tmp` marker at all.
_TRANSIENT_NAME_RE = re.compile(
    r"""
      ~$                                  # editor backup:        app.py~
    | ^\.\#                               # Emacs lock:           .#app.py
    | ^\#.*\#$                            # Emacs auto-save:      #app.py#
    | ^\.goutputstream-                   # GTK atomic save
    | \.sb-[0-9A-Za-z]+-[0-9A-Za-z]+$     # npm/macOS safe write: package.json.sb-1a2b-Xy9
    | ___jb_(?:tmp|old)___$               # JetBrains safe write
    | \.vsctmp$                           # VS Code safe write
    | \.tmp[0-9A-Za-z]{3,}$               # glued nonce:          app.py.tmp3f2a
    """,
    re.VERBOSE | re.IGNORECASE,
)


def is_transient_write(path: str) -> bool:
    """True when the BASENAME is scratch produced by a save (atomic write-then-rename,
    editor backup/lock), rather than a file anyone edits.

    Deliberately pattern-shaped rather than a per-tool denylist: the next editor will
    invent its own suffix, but they all reduce to "real name + machine-generated tail".
    Judged from the name alone, so it is pure and works on paths that no longer exist
    by the time the watcher reports them."""
    name = PureWindowsPath(path).name
    if not name:
        return False
    if _ATOMIC_TMP_RE.search(name):
        return True
    if _TRANSIENT_NAME_RE.search(name):
        return True
    return bool(_HEX_SUFFIX_RE.match(PureWindowsPath(name).suffix))


def is_noise(path: str) -> bool:
    p = PureWindowsPath(path)
    name = p.name
    ext = p.suffix.lower()
    if name.startswith(_NOISE_NAME_PREFIXES):
        return True
    if ext in _NOISE_EXTS:
        return True
    if not ext and _HEX_TEMP_RE.match(name):
        return True
    if _NUMBERED_BAK_RE.search(name):
        return True
    if is_transient_write(name):
        return True
    lowered = {part.lower() for part in p.parts}
    return bool(lowered & _NOISE_DIR_PARTS)


def is_data_file(path: str) -> bool:
    return PureWindowsPath(path).suffix.lower() in _DATA_EXTS


def make_excluder(dirs):
    """``excluded(path) -> bool`` for the subtrees in ``dirs``.

    This is what stops the tool recording itself: `data/events/<day>.jsonl` is written
    for every event, so if the watcher saw that write each event would create the next.
    Judged by location, never by file type, and each folder is matched both as written
    and with links resolved, because a watched root may reach it by either name."""
    import os

    def norm(p) -> str:
        return os.path.normcase(os.path.abspath(str(p)))

    roots = {norm(d) for d in dirs or ()} | {norm(os.path.realpath(str(d))) for d in dirs or ()}

    def under(p: str) -> bool:
        return any(p == r or p.startswith(r.rstrip(os.sep) + os.sep) for r in roots)

    def excluded(path) -> bool:
        if under(norm(path)):
            return True
        # Resolving links costs a disk read per event, so only the one type that could
        # feed back into the store pays for it.
        return bool(roots) and is_data_file(str(path)) and under(norm(os.path.realpath(str(path))))

    return excluded


# --------------------------------------------------------------------------- #
# Actor attribution (human vs agent)
# --------------------------------------------------------------------------- #
@dataclass
class ActorConfig:
    human_ids: tuple[str, ...] = ()
    agent_ids: tuple[str, ...] = ("claude", "[bot]", "bot", "agent", "copilot", "cursor")


def classify_author(author: str, cfg: ActorConfig) -> str | None:
    """Decisive actor from a git author string, or None if it matches neither."""
    a = (author or "").lower()
    if not a:
        return None
    if any(tok.lower() in a for tok in cfg.agent_ids):
        return "agent"
    if any(tok.lower() in a for tok in cfg.human_ids):
        return "human"
    return None


def attribute_actor(author: str, human_active: bool, burst_size: int,
                    cfg: ActorConfig, burst_threshold: int) -> tuple[str, str, float]:
    """(actor, method, confidence). Priority: git author > live human input >
    machine burst / no-human."""
    decided = classify_author(author, cfg)
    if decided is not None:
        return decided, "git_author", 0.95
    if human_active:
        return "human", "input", 0.7
    # No author and no human at the keyboard -> machine-driven work.
    if burst_size >= burst_threshold:
        return "agent", "burst", 0.8
    return "agent", "no_human", 0.5


# --------------------------------------------------------------------------- #
# O4 — churn filter / coalescer
# --------------------------------------------------------------------------- #
@dataclass
class RawFsEvent:
    ts: str
    path: str
    action: str = "modified"     # created | modified | moved | deleted
    author: str = ""             # git author, when resolvable
    human_active: bool = False   # human key/mouse input within the last few seconds
    dest_path: str = ""          # rename target, for action="moved" (the real edit)


def _elapsed(start: str, end: str) -> float:
    return (datetime.fromisoformat(end) - datetime.fromisoformat(start)).total_seconds()


def should_capture_diff(rel_path: str, policy) -> bool:
    """True if a diff may be generated for this file under the policy. False when
    capture is off, the file is on the secrets denylist, or it matches an ignore
    glob. Best-effort capture-side filter (the gate re-checks authoritatively from
    the real per-file diff headers)."""
    if policy is None or not getattr(policy, "capture_diffs", False):
        return False
    from throughlog.privacy.diff_policy import is_secret_file, path_ignored
    if is_data_file(rel_path) or is_secret_file(rel_path):
        return False
    if path_ignored(rel_path, getattr(policy, "ignore_globs", ())):
        return False
    return True


class FileChurnFilter:
    def __init__(self, *, coalesce_sec: float = 2.0, burst_window_sec: float = 5.0,
                 burst_threshold: int = 5, actor_config: ActorConfig | None = None,
                 diff_fn=None, policy=None, exists_fn=None,
                 generated_fn=None) -> None:
        self.coalesce_sec = float(coalesce_sec)
        self.burst_window = float(burst_window_sec)
        self.burst_threshold = int(burst_threshold)
        self.actor_cfg = actor_config or ActorConfig()
        # Opt-in diff capture: `diff_fn(abs_path) -> str|None` (the live git shell-out)
        # and `policy` (the DiffPolicy). Both default None -> no diff is ever attached,
        # so the deterministic core and existing tests are unchanged.
        self.diff_fn = diff_fn
        self.policy = policy
        # `exists_fn(path) -> bool` reports whether a path is still on disk (the live
        # driver passes os.path.exists). Injected rather than imported so the core stays
        # dependency-free; None -> actions are never corrected, byte-identical to before.
        self.exists_fn = exists_fn
        # `generated_fn(path) -> bool` reports whether the machine wrote this file
        # rather than the user (throughlog/generated.py — the repo's own .gitignore,
        # plus a small folder fallback). Injected for the same reason exists_fn is:
        # the core stays dependency-free and shells out to nothing. None -> nothing
        # is ever marked, so the emitted payload is byte-identical to before.
        self.generated_fn = generated_fn
        self._last_emit: dict[str, str] = {}     # path -> ts of last emitted change
        self._recent: deque[str] = deque()       # ts of recent emitted changes (burst window)

    def _resolve_action(self, action: str, path: str) -> str:
        """Correct a reported action against real OS state.

        Windows reports an atomic replace as delete-then-rename on the SAME target, and
        the delete lands first — so the save is recorded as ``deleted`` and the rename is
        coalesced away behind it. A ``deleted`` whose path is still on disk was an
        overwrite, not a removal; journaling it as a deletion is worse than useless.
        A genuine deletion (path really gone) is left alone, so real removals still read
        as deletions."""
        if action != "deleted" or self.exists_fn is None:
            return action
        try:
            return "modified" if self.exists_fn(path) else action
        except Exception:
            return action              # a stat failure must never rewrite the record

    def feed(self, ev: RawFsEvent) -> list[NormalizedEvent]:
        # A rename is an edit of where it LANDS, so a move is judged and reported by
        # its destination. This is what keeps the transient-write filter from
        # swallowing the save it belongs to: `client.py.tmp.<pid>.<nonce>` is dropped
        # on sight, but the rename that puts it at `client.py` still emits one
        # FILE_CHANGE for `client.py` (and the scratch name never reaches the bus).
        path = ev.dest_path or ev.path
        if is_noise(path):
            return []                              # drop lock / temp / backup churn
        last = self._last_emit.get(path)
        window = self.coalesce_sec
        if ev.action == "modified" and is_data_file(path):
            window = max(window, _DATA_COALESCE_SEC)   # an append loop, not many edits
        if last is not None and _elapsed(last, ev.ts) < window:
            return []                              # coalesce repeats of the same real file
        self._last_emit[path] = ev.ts

        self._recent.append(ev.ts)
        while self._recent and _elapsed(self._recent[0], ev.ts) > self.burst_window:
            self._recent.popleft()
        burst_size = len(self._recent)

        actor, method, conf = attribute_actor(
            ev.author, ev.human_active, burst_size, self.actor_cfg, self.burst_threshold)
        e = make_event(FILE_CHANGE, kind="fs", adapter="fs_git",
                       payload={"path": path,
                                "action": self._resolve_action(ev.action, path),
                                "actor": actor},
                       ts_wall=ev.ts)
        e.attribution.method = method
        e.attribution.confidence = conf

        # Marked, not dropped — the build really did run, and that is occasionally
        # the thing you came looking for. The key is only ever *added*, so an
        # ordinary source file's payload is exactly what it was before this existed.
        if self.generated_fn is not None:
            try:
                if self.generated_fn(path):
                    e.payload[GEN_KEY] = True
            except Exception:
                pass                               # a git hiccup must not drop the event

        if self.diff_fn is not None and should_capture_diff(path, self.policy):
            try:
                diff = self.diff_fn(path)
            except Exception:
                diff = None                        # never let a diff failure drop the event
            if diff:
                e.payload["diff"] = diff           # the gate scrubs + sidecars this
        return [e]


def make_git_commit(repo: str, author: str, message: str, ts: str,
                    files: list[str] | None = None,
                    actor_config: ActorConfig | None = None,
                    event_id: str | None = None) -> NormalizedEvent:
    """Build a GIT_COMMIT event with the actor resolved from the author. ``repo``
    is the path the gate allowlist-checks.

    ``event_id`` overrides the schema's uuid4 default. Live capture leaves it None
    (every observation is genuinely new), but a *replay* of history — ``tl adopt``
    backfilling from ``git log`` — must key on the commit sha instead, so that
    adopting the same range twice de-dups in ``timeline.reconcile`` rather than
    importing the whole history again."""
    cfg = actor_config or ActorConfig()
    actor = classify_author(author, cfg) or "human"   # commits default to human
    e = make_event(GIT_COMMIT, kind="git", adapter="fs_git", ts_wall=ts,
                   payload={"repo": repo, "author": author, "message": message,
                            "actor": actor, "files": files or []})
    e.attribution.method = "git_author"
    e.attribution.confidence = 0.95 if classify_author(author, cfg) else 0.5
    if event_id:
        e.event_id = event_id
    return e


# --------------------------------------------------------------------------- #
# Local commit capture — the pure core
# --------------------------------------------------------------------------- #
#: How many shas to remember per repo. The sha memory only exists to keep the
#: append-only thin-log from growing with lines ``reconcile`` would discard anyway
#: (``gitc-<sha>`` makes re-emission harmless, just wasteful), so it can be small.
SEEN_PER_REPO = 200

#: Look back this far on a poll, measured from the last poll rather than a fixed
#: window — see ``gitlog.since_arg`` for why the window is both overlapped and capped.
COMMIT_POLL_OVERLAP_SEC = 300.0
COMMIT_BACKLOG_CAP_DAYS = 30


class CommitTracker:
    """Which commits a repo has already contributed, across restarts.

    Pure and dict-shaped: ``state()`` round-trips through JSON, so the live driver
    is the only thing that touches a file. Two rules make the behaviour predictable:

    * **A repo seen for the first time starts at now.** ``bootstrap`` records the
      timestamp and emits nothing. Turning capture on must not retroactively import
      months of commits as if they happened today — that is ``tl adopt``'s job, and
      it is an explicit, user-initiated act with its own ``--since``.
    * **Re-emission is a waste, not a bug.** The sha memory is bounded, so a very
      busy repo can forget. That is safe because the event id is ``gitc-<sha>``:
      ``reconcile`` collapses the duplicate. The bound is there so the state file
      cannot grow without limit, and nothing downstream depends on it.
    """

    def __init__(self, state: dict | None = None, *, remember: int = SEEN_PER_REPO) -> None:
        self.remember = max(1, int(remember))
        self._repos: dict[str, dict] = {}
        for repo, entry in ((state or {}).get("repos") or {}).items():
            if isinstance(entry, dict):
                self._repos[str(repo)] = {
                    "last_seen": str(entry.get("last_seen") or ""),
                    "shas": [str(s) for s in (entry.get("shas") or [])][:self.remember],
                }

    def knows(self, repo: str) -> bool:
        return str(repo) in self._repos

    def last_seen(self, repo: str) -> str:
        return self._repos.get(str(repo), {}).get("last_seen", "")

    def bootstrap(self, repo: str, now: str) -> None:
        """Start watching `repo` from `now`, with no history. Idempotent."""
        self._repos.setdefault(str(repo), {"last_seen": str(now), "shas": []})

    def new_commits(self, repo: str, commits, now: str) -> list:
        """The commits in `commits` this repo has not contributed yet, newest first.

        Advances the watermark as a side effect, because the two must move together:
        a caller that recorded the commits but not the time would re-read the same
        window forever, and one that recorded the time but not the commits would lose
        anything that arrived mid-poll."""
        entry = self._repos.setdefault(str(repo), {"last_seen": "", "shas": []})
        seen = set(entry["shas"])
        fresh = []
        for c in commits:
            sha = getattr(c, "sha", "") or ""
            if not sha or sha in seen:
                continue
            seen.add(sha)
            fresh.append(c)
        if fresh:
            entry["shas"] = ([c.sha for c in fresh] + entry["shas"])[:self.remember]
        entry["last_seen"] = str(now)
        return fresh

    def state(self) -> dict:
        return {"version": 1, "repos": {r: dict(e) for r, e in self._repos.items()}}


def discover_repos(roots) -> list[str]:
    """The git repos among `roots` (each root itself, or its nearest repo ancestor).

    A project's signal path is usually the repo root, but it is legitimately
    sometimes a subdirectory of one — and in that case the commits belong to the
    enclosing repo. De-duplicated, because two tracked paths in one repo must not
    make it poll twice."""
    import os
    out: list[str] = []
    for root in roots or ():
        r = str(root)
        if not r:
            continue
        if os.path.isdir(os.path.join(r, ".git")):
            out.append(os.path.abspath(r))
            continue
        # `_find_repo_root` takes a *file* path (it starts from the dirname), so
        # give it one inside the folder rather than the folder itself.
        found = _find_repo_root(os.path.join(r, "_"))
        if found:
            out.append(os.path.abspath(found))
    return list(dict.fromkeys(out))


def commit_wants(policy) -> tuple[bool, bool, bool]:
    """``(body, diffstat, diff)`` — which extra reads this policy justifies.

    The diff is fetched when *either* switch that consumes it is on: ``diff_digest``
    (which keeps only the derived structure) or ``capture_diffs`` (which keeps the
    scrubbed text). With both off nothing asks for it, so no patch is ever read —
    the default costs one ``git log`` per poll and nothing else."""
    if policy is None:
        return (False, False, False)
    return (bool(getattr(policy, "wants_body", False)),
            bool(getattr(policy, "wants_diffstat", False)),
            bool(getattr(policy, "diff_digest", False)
                 or getattr(policy, "capture_diffs", False)))


def build_commit_event(commit, repo: str, *, body: str = "", diffstat: str = "",
                       diff: str = "", actor_config: ActorConfig | None = None
                       ) -> NormalizedEvent:
    """A live-observed commit as an event, with whatever detail the policy allowed.

    Built by ``make_git_commit`` with the shared ``gitc-<sha>`` id, so a commit seen
    here and later replayed by ``tl adopt`` is the *same* event rather than two.
    The extra fields are attached raw and unfiltered on purpose: the gate is the one
    place that decides what survives, and duplicating that judgement here would give
    it a second, weaker implementation to drift from."""
    from throughlog.gitlog import commit_event_id

    e = make_git_commit(repo, commit.author, commit.subject, commit.ts,
                        files=list(commit.files), actor_config=actor_config,
                        event_id=commit_event_id(commit.sha))
    e.payload["sha"] = commit.sha[:12]
    if body:
        e.payload["body"] = body
    if diffstat:
        e.payload["diffstat"] = diffstat
    if diff:
        e.payload["diff"] = diff
    return e


# --------------------------------------------------------------------------- #
# Local commit capture — the thin driver
# --------------------------------------------------------------------------- #
def _load_tracker_state(path) -> dict:
    import json
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}                              # unreadable state -> start fresh


def _save_tracker_state(path, state: dict) -> None:
    """Atomic tmp+replace, the idiom used by ``capture.write_status``. A crash must
    never leave a half-written watermark that reads as "this repo is unknown"."""
    import json
    from pathlib import Path as _Path
    p = _Path(path)
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(p)
    except OSError:
        pass                                   # losing a watermark costs a re-read, not data


def poll_commits_once(emitter, repos, tracker: CommitTracker, *, policy=None,
                      actor_config: ActorConfig | None = None,
                      runner=None, now: str | None = None,
                      max_commits: int = 200, fingerprints: dict | None = None) -> int:
    """One sweep over `repos`. Returns how many commit events were emitted.

    Separate from the loop so the whole behaviour is testable with a fake runner and
    no threads. One unreadable repo never aborts the others — the same discipline as
    ``adopt.backfill_commits``, for the same reason."""
    from throughlog.gitlog import (read_commits, read_commit_detail, repo_fingerprint,
                                   since_arg)
    from throughlog.schema import now_iso

    ts = now or now_iso()
    want_body, want_stat, want_diff = commit_wants(policy)
    max_bytes = int(getattr(policy, "max_bytes", 65536) or 65536) if policy else 65536
    emitted = 0

    for repo in repos:
        if not tracker.knows(repo):
            tracker.bootstrap(repo, ts)        # first sight: start at now, import nothing
            continue
        # Nothing moved in .git since the last sweep -> no commit can be new, so
        # skip the ``git log`` spawn. An unreadable fingerprint (None) never skips.
        fp = repo_fingerprint(repo) if fingerprints is not None else None
        if fp is not None and fingerprints.get(repo) == fp:
            continue
        window = since_arg(tracker.last_seen(repo), ts,
                           overlap_sec=COMMIT_POLL_OVERLAP_SEC,
                           cap_days=COMMIT_BACKLOG_CAP_DAYS)
        try:
            commits = read_commits(repo, since=window, max_count=max_commits,
                                   runner=runner)
        except Exception:
            continue
        if fingerprints is not None and fp is not None:
            fingerprints[repo] = fp
        for c in tracker.new_commits(repo, commits, ts):
            detail = {}
            for what, wanted in (("body", want_body), ("diffstat", want_stat),
                                 ("diff", want_diff)):
                detail[what] = read_commit_detail(
                    repo, c.sha, what, max_bytes=max_bytes * 4, runner=runner
                ) if wanted else ""
            try:
                if emitter.emit(build_commit_event(
                        c, repo, actor_config=actor_config, **detail)):
                    emitted += 1
            except Exception:
                continue                       # a bad commit never stops the sweep
    return emitted


def watch_commits_live(emitter, roots, *, stop=None, poll_sec: float = 30.0,
                       policy=None, state_path=None, runner=None,
                       actor_config: ActorConfig | None = None) -> None:
    """Poll the repos under `roots` and emit each new local commit.

    Commits were the one first-party signal the tool never saw live: nothing called
    ``make_git_commit``, and ``.git`` is in ``_NOISE_DIR_PARTS``, so a local-only
    repo produced file churn and no history at all. ``repo`` is a local path, so the
    existing ``gate._PATH_GATED`` allowlist check applies unchanged — this widens
    what is *observed* about folders the user already tracks, not which folders are
    observable.

    Runs until `stop` is set. Poll failures are swallowed: a missing git binary or a
    corrupt repo must degrade to "no commits", never take down capture."""
    import threading

    stop = stop or threading.Event()
    repos = discover_repos(roots)
    if not repos:
        return
    tracker = CommitTracker(_load_tracker_state(state_path) if state_path else None)
    fingerprints: dict = {}
    try:
        while not stop.is_set():
            try:
                poll_commits_once(emitter, repos, tracker, policy=policy,
                                  actor_config=actor_config, runner=runner,
                                  fingerprints=fingerprints)
            except Exception:
                pass
            if state_path:
                _save_tracker_state(state_path, tracker.state())
            stop.wait(max(1.0, float(poll_sec)))
    except KeyboardInterrupt:
        pass


# --------------------------------------------------------------------------- #
# Live git diff shell-out (only reached when diff capture is enabled)
# --------------------------------------------------------------------------- #
def _find_repo_root(path: str, _cache: dict[str, str | None] = {}) -> str | None:
    """Nearest ancestor directory containing a ``.git`` entry, or None. Memoized by
    the file's directory so a busy repo isn't walked on every save."""
    import os
    d = os.path.dirname(os.path.abspath(path))
    if d in _cache:
        return _cache[d]
    cur = d
    root: str | None = None
    while True:
        if os.path.exists(os.path.join(cur, ".git")):
            root = cur
            break
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent
    _cache[d] = root
    return root


def _tlignore_globs(repo: str, _cache: dict[str, tuple[str, ...]] = {}) -> tuple[str, ...]:
    """Read + cache a repo-root ``.tlignore`` (gitignore-style globs). Additive
    ignore rules specific to the logger, without touching the repo's ``.gitignore``."""
    import os
    if repo in _cache:
        return _cache[repo]
    from throughlog.privacy.diff_policy import parse_tlignore
    globs: tuple[str, ...] = ()
    p = os.path.join(repo, ".tlignore")
    try:
        if os.path.isfile(p):
            with open(p, encoding="utf-8", errors="replace") as f:
                globs = parse_tlignore(f.read())
    except OSError:
        globs = ()
    _cache[repo] = globs
    return globs


def _git_diff_worktree(repo: str, rel: str, max_bytes: int, timeout: float = 5.0) -> str | None:
    """Working-tree unified diff of one file vs HEAD/index, via ``git diff``.

    V-03 — the read is BOUNDED at the subprocess boundary (read at most max_bytes+1,
    then kill), so a multi-GB regenerated/minified file can't OOM the capture process
    before the cap is applied. argv list + ``--`` before the path => no shell, no
    injection, flag-like paths treated as pathspec. Any failure (no git, non-repo,
    decode error) degrades to None."""
    import subprocess
    from throughlog.proc import NO_WINDOW
    try:
        proc = subprocess.Popen(
            ["git", "-C", repo, "--no-pager", "diff", "--no-color", "--", rel],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            creationflags=NO_WINDOW)
    except Exception:
        return None
    try:
        data = proc.stdout.read(max_bytes + 1) if proc.stdout else b""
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
    if not data:
        return None
    return data.decode("utf-8", "replace")


def _make_diff_fn(policy):
    """Build the `diff_fn(abs_path)->str|None` closure for live capture, or None when
    capture is off. Enforces the secrets denylist, config ignore globs, and the repo's
    ``.tlignore`` capture-side before shelling out to git."""
    if policy is None or not getattr(policy, "capture_diffs", False):
        return None
    import os
    from throughlog.privacy.diff_policy import is_secret_file, path_ignored

    def _diff_fn(abs_path: str) -> str | None:
        repo = _find_repo_root(abs_path)
        if not repo:
            return None                            # not under a git repo -> v1 skip
        rel = os.path.relpath(abs_path, repo).replace("\\", "/")
        globs = tuple(policy.ignore_globs) + _tlignore_globs(repo)
        if is_secret_file(rel) or path_ignored(rel, globs):
            return None
        return _git_diff_worktree(repo, rel, policy.max_bytes)

    return _diff_fn


# --------------------------------------------------------------------------- #
# Live driver — lazy watchdog + git; deterministic cores above stay dep-free.
# --------------------------------------------------------------------------- #
def watch_live(emitter, roots, *, stop=None, human_active_fn=lambda: False,
               exclude=(), policy=None, **cfg) -> None:
    """Watch allowlisted roots, run the churn filter, push FILE_CHANGE events.
    ``human_active_fn`` should report whether a human input happened recently
    (wired to the focus adapter's input signal). ``exclude`` is a list of
    directories whose subtrees are ignored — used to skip the tool's own
    ``data/`` and ``journal/`` so its status/log writes don't self-pollute
    capture. Runs until ``stop`` (a threading.Event) is set or KeyboardInterrupt,
    then stops the observer. Roots that do not exist are skipped so a partial
    allowlist still watches."""
    import os
    import threading
    from watchdog.observers import Observer
    from watchdog.events import FileSystemEventHandler
    from throughlog.schema import now_iso

    stop = stop or threading.Event()
    from throughlog.generated import GitIgnoreOracle
    churn = FileChurnFilter(diff_fn=_make_diff_fn(policy), policy=policy,
                            exists_fn=os.path.exists,
                            generated_fn=GitIgnoreOracle(), **cfg)
    _excluded = make_excluder(exclude)

    class _Handler(FileSystemEventHandler):
        def on_any_event(self, event):
            # watchdog reports a rename as one moved event: src_path is the (usually
            # transient) source, dest_path is where it landed. Hand both to the core
            # and let it decide — including which one the exclude list applies to.
            dest = getattr(event, "dest_path", "") or ""
            if event.is_directory or _excluded(dest or event.src_path):
                return
            raw = RawFsEvent(ts=now_iso(), path=event.src_path, dest_path=dest,
                             action=event.event_type, human_active=human_active_fn())
            for ev in churn.feed(raw):
                emitter.emit(ev)

    from pathlib import Path
    observer = Observer()
    handler = _Handler()
    watched = 0
    for root in roots:
        if Path(root).is_dir():
            observer.schedule(handler, str(root), recursive=True)
            watched += 1
    if watched == 0:
        return                         # nothing to watch -> exit cleanly
    observer.start()
    try:
        while not stop.is_set():
            stop.wait(1.0)
    except KeyboardInterrupt:
        pass
    finally:
        observer.stop()
        observer.join()
