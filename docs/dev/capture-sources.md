# Capture sources

Covers how signals are read from the machine: the adapter pattern, live reload, the commit watcher and the terminal watcher.
Read before changing `throughlog/capture.py`, `throughlog/sources/`, or `throughlog/gitlog.py`.

Related: [privacy-and-deletion.md](privacy-and-deletion.md) (the gate every event passes, agent report trust), [derived-meaning.md](derived-meaning.md) (`sysproc.py` and `generated.py`, shared with capture), [commands.md](commands.md) (starting capture, `lock.py`).

## Rules

- Shared rules have one home (`gitlog.py`, `sysproc.py`, `generated.py`, `activity.py`). Never copy their lists, and keep the commit id `gitc-<sha>` deterministic.

## Adapter pattern: pure core, thin live driver

Each adapter splits its deterministic *logic* (a clock-injected, dependency-free core: `os_focus.FocusSessionizer`, `proc_monitor.LongRunTracker`, `fs_git.FileChurnFilter`, `intent/ladder.py`) from a thin live *driver* (`*_live(emitter, stop)`) that reads real OS state and is the only part importing optional dependencies (`psutil`, `watchdog`, `keyboard`, `uiautomation`). The same core runs live and under `sim/simulator.py`. **Test the core directly; never require the live driver in a test.**

The supervisor (`throughlog/capture.py`) runs every driver in its own thread feeding one thread-safe emitter, so the gate runs per event and one failing source cannot take the others down. `os_focus.py` focus and idle probes are dispatched by platform (Windows/macOS/Linux) behind one `capture_live` driver; `FocusSessionizer` is OS-agnostic.

## The allowlist changes while capture runs

Without this, adding a project from the dashboard changed nothing until a restart, and adoption looked broken.

- Each `SourceSpec` holds its *own* stop `Event` beside the shared one, so `Supervisor.cycle_source` can restart one adapter alone.
- On each heartbeat a `RegistryWatcher` compares `(mtime_ns, size)` of `config.json`/`projects.json`. On change, `_reload_registry` recomputes `allowlist_roots`, swaps `bus.allowlist`, `bus.diff_policy` and `bus.app_policy`, and cycles `fs_git`, **`git` and `shell`** onto the new roots.
- The commit and terminal watchers are cycled on whether they are *enabled*, not on whether they are running. The first adopted project is exactly the case where they are enabled and idle (no roots at startup meant `git_spec` returned `None`).
- `Allowlist` is rebuilt, never mutated, so "the allowlist is exactly `projects.json`" is true at every instant. With a damaged `projects.json` recording starts without project folders, and `tl capture` and `tl up` say so.
- Privacy mode does not wait for the heartbeat: `bus.title_rule` is a `titles.Guard`, asked for every event. The `titles` source cleans old titles; see [privacy-and-deletion.md](privacy-and-deletion.md).
- A reload failure is logged and swallowed: a config edit must never stop capture.

## The local commit watcher (`throughlog/gitlog.py`, `fs_git.watch_commits_live`)

`.git` is in `_NOISE_DIR_PARTS`, so without the watcher a repo you never push would produce file churn and no history. It polls each discovered repo (`capture.git_spec`, `capture.enable_git` / `--no-git`, `capture.git_poll_sec` 30s) and files real commits. It **adds no privacy surface**: `GIT_COMMIT` is `_PATH_GATED` on `repo`, so a commit outside the allowlist drops whole (`sim/scenarios/p4_watched_commit_digest.json`). The patch is read only when a switch uses it, then handed to the gate *unfiltered*: a second, weaker copy of the gate's judgement in the adapter is the thing that drifts.

- **`gitlog.py` is a leaf module** (imports nothing from the package) holding `Commit`, `parse_git_log`, `commit_event_id`, `since_arg` and `run_git`, because **`tl adopt` and the watcher must agree**: both mint `gitc-<sha>`, so a commit watched live and later adopted collapses to one event in `reconcile()`. `adopt.py` re-exports them. In `adopt.py` they would make a source adapter import a CLI-level module; in `fs_git.py` they would make `adopt` import an adapter with optional dependencies.
- **First sight of a repo starts at *now* and emits nothing.** `CommitTracker.bootstrap` records the watermark and returns. Importing months of history as if it happened today would silently corrupt every day it landed in. Retroactive import is `tl adopt`, an explicit user action.
- **The poll window is overlapped and capped** (`since_arg`): overlapped by 5 minutes because commit times come from a committer clock this process does not own; capped at 30 days so a daemon that was off for a year does not import a year. An unparseable or naive watermark takes the cap rather than raising.
- **Re-emission is waste, not corruption.** The per-repo sha memory is bounded (`SEEN_PER_REPO` 200), so a forgotten sha can be emitted twice. That is safe *only* because the id is derived from the sha and `reconcile` de-dups it; do not make the id non-deterministic.
- **Detail follows the privacy switches** (`commit_wants` → `DiffPolicy.commit_body`/`diffstat`/`diff_digest`). The digest switch alone is enough to read the patch: the digest is *derived* from it, and the gate discards the text.
- Watermarks live in `data/git_watermarks.json` (temp file + `replace`; unreadable means start fresh). Failures in the poll loop are swallowed per repo: one broken repo must not stop the sweep, and git or config problems must never stop capture.

## Terminal capture (`throughlog/sources/shell.py`, `SHELL_COMMAND`)

`LONG_RUN` needs 30 minutes at 50% CPU unattended, so on its own a day of debugging read as a day of editing files. `CommandTracker` (pure, fed by ticks) and `watch_commands_live` (thin psutil driver) file each command started by a shell **inside an allowlist root**. Config: `capture.enable_shell` (**true**) / `shell_poll_sec` (2) / `shell_coalesce_sec` (120); `--no-shell` on all four capture subparsers.

- **Processes, not shell history, and that is the privacy decision.** A history file (PSReadLine, `.bash_history`) has the command but **no cwd**, and cwd is the entire boundary; gating it would mean capturing everything and sorting it out later. A process carries cwd, start, parent and end, so `SHELL_COMMAND: "cwd"` fits the existing `_PATH_GATED` map. **The adapter enforces nothing**: it limits its reads to the allowlist only to avoid reading every process's cwd.
- **The cost:** a command shorter than one poll is never seen. That is fine for `ls` and `cd`, and `pytest` or a build are long enough.
- **Emit on completion, and save long commands while they run** (after 60 s, then at doubling intervals, always under the same `command_event_id`), so a restart mid-command leaves one record: `timeline._prefer` keeps the longest. `duration_sec` is measured: from the process's creation time to the last tick it was *seen alive*, never to the tick that noticed it gone (a lower bound, never inflated). `close()` flushes what is still running, because an interrupted three-hour build is what you would notice missing. `(pid, started)` is the identity, since a recycled pid is a different command.
- **A loop is one activity.** Identical `(cwd, command)` within `coalesce_sec` folds into one event with `repeats` and the summed duration. The window starts when a command *finishes*, or a long build would swallow whatever ran after it.
- **`tool_of` takes the OS's argv, not a re-split string.** Joining and re-splitting turns `C:\Program Files\nodejs\npm.cmd` into the tool `program`. Only `python -m X` → `X` is special-cased: one clear rule beats per-tool heuristics that each fail differently.
- **Two narrow filters.** `DEFAULT_TRIVIAL` is navigation only (`ls`, `cd`, `clear`); a longer list eats signal (`cat` of a config while debugging is a clue). A shell whose parent is a shell is a nested prompt, not a command; its children arrive on their own. Matching is exact on the stem, so `bash-language-server` is not `bash`.
- `forget._PROCESS_KEYS` includes `shell`/`tool`, so `tl forget --app psql` reaches a command. The archive groups commands **by tool** (`### Commands run`): forty `pytest` runs are one fact, and the exact lines stay in the timeline.

## File changes

`fs_git.FileChurnFilter` drops atomic-save scratch files (`client.py.tmp.19992.27f0a4208`) on sight, because they record only *how* a save works. Build output is **marked, not dropped**; see `generated.py` in [derived-meaning.md](derived-meaning.md). Capture never reads the working tree's diff and starts no process per save to read one.
