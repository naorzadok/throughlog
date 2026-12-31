# Commands, onboarding and launching

Covers what each `tl` command does and the rules behind it, plus how the app is started and scheduled.
Read before changing `throughlog/cli.py`, `onboard.py`, `adopt.py`, `setup_flow.py`, `ask.py`, `report.py`, `hooks.py`, `agent_sdk.py`, `deploy.py`, `lock.py`, `nightly.py`, `tray.py`, `demo.py`, `sources/github_pull.py` or `integrations/`.

`tl` is the installed name of `python -m throughlog.cli`.

## Command reference

```bash
# Unit tests only, one process (scripts/run_tests.py runs these plus the scenarios, in parallel)
python -m unittest discover -s tests -p "test_*.py"

# Scenario simulator: case-matrix rows in sim/scenarios/*.json, replayed through the REAL bus
python -m sim.simulator --all
python -m sim.simulator --scenario sim/scenarios/m1_allowlist_drop.json

# First run with no setup: synthetic demo day + dashboard (no key). --no-serve skips the browser
python -m throughlog.cli demo

# Synthesis. Bare = the last synthesis.run_window_days (3) days, NOT the whole corpus. A day
# already entried at the same hash is skipped, so a re-run costs nothing.
python -m throughlog.cli synthesize                        # the default nightly run
python -m throughlog.cli synthesize --days 22 --redo       # rewrite 22 days, ignoring the watermark
python -m throughlog.cli synthesize --all                  # every day on disk (expensive)
python -m throughlog.cli synthesize --replay --no-llm      # deterministic; uses the demo day if there is no corpus
python -m throughlog.cli synthesize --date 20260506        # data/events/<date>.jsonl
python -m throughlog.cli synthesize --date 20260506 --rebuild-partial   # a day that can only be read in part; asks first
python -m throughlog.cli synthesize --events path/to/log.jsonl
# What the last run did (also in the dashboard control bar):
#   data/synth_status.json and data/synthesize.log

# Questions over the journals (deterministic retrieval, model optional)
python -m throughlog.cli ask --no-llm "what did I ship on checkout this week?"   # prints the matching sections
python -m throughlog.cli ask --project checkout "any open threads?"              # plus one grounded answer with a key

# Live model smokes (need a key). Self-contained and safe to re-run
python -m throughlog.llm.client  --smoke      # connectivity
python -m throughlog.categorize  --smoke      # Phase 1 on an ambiguous event
python -m throughlog.synthesize  --smoke      # Phase 2: archive, overview, executive summary

# Privacy audit: show that a store leaks nothing, and list what it holds
python -m throughlog.cli demo --no-serve && python -m throughlog.privacy.gate --audit data/demo/20260624.jsonl
python -m throughlog.privacy.gate --audit data/events/20260808.jsonl --no-inventory   # leak check only

# Live capture (needs: pip install -e .[capture])
python -m throughlog.cli capture                           # supervisor, Ctrl+C to stop
python -m throughlog.cli tray                              # capture behind a tray icon
python -m throughlog.cli up                                # capture + dashboard + in-process nightly timer
python -m throughlog.cli autostart enable [--tray]         # start at logon (Windows: per-user Startup folder)
python -m throughlog.cli schedule enable --time 22:30      # nightly synthesis (Windows: Task Scheduler, needs admin)

# Adopt a project after the fact
python -m throughlog.cli suggest                           # folders with work but no project
python -m throughlog.cli suggest --min-minutes 1           # lower the floor
python -m throughlog.cli adopt --path ~/dev/newapp         # register + replay commits + re-synthesize
python -m throughlog.cli adopt --project checkout --no-resynth   # backfill only

# Retroactive redaction: previews and asks. A run with no filter is refused, not treated as "all"
python -m throughlog.cli forget --last 1h                  # also --since 14:00 / --until / --date 20260807
python -m throughlog.cli forget --app whatsapp --yes       # --title TEXT / --project ID; repeatable

# Old day files into the database. Previews and asks; deletes nothing
python -m throughlog.cli import --preview                  # writes nothing
python -m throughlog.cli import                            # safe to stop and to repeat
python -m throughlog.cli import --export FOLDER            # the way back: day files for the days data/events cannot give back; exit 1 if one is incomplete
python -m throughlog.cli import --old-files                # old copies still on disk; --delete-old-files asks first
python -m throughlog.cli import --purged-days              # days an older version deleted without noting it
python -m throughlog.cli import --data D --journal J --projects P [--config C]   # a named copy, not the live store

# Retention: the raw store ages out, journal/ never does
python -m throughlog.cli retention --status                # what would go; deletes nothing
python -m throughlog.cli retention --purge --yes           # both flags required
python -m throughlog.cli retention --allow-auto            # agree once to automatic deletion; --stop-auto undoes it

python -m throughlog.cli hook enable|disable|status claude-code [--scope user|project]   # `disable|status cursor`: an old hook
python -m throughlog.cli key status|move|remove            # where the model key is kept (never shows it)
python -m throughlog.cli defaults [status]                 # new defaults your config.json does not use; changes nothing
python -m throughlog.cli defaults apply NAME [NAME ...]    # use the named ones; `defaults dismiss` keeps your settings
python -m throughlog.cli setup                             # guided, one approval per step
python -m throughlog.cli setup --plan                      # read-only: detected state + recommended steps
```

Everything here stays on the deterministic side and adds no core dependency. The only model uses outside
categorize/synthesize are `ask`, `summarize` and opt-in `init --llm` (see [synthesis.md](synthesis.md)).

## `tl init` (`throughlog/onboard.py`)

- Finds git repos under a root and adds them to `projects.json` (paths, normalized git remotes, inferred keywords and window patterns). Merge-only; it never clobbers an existing project.
- **A project does not require git.** A path-only entry works: path is the strongest categorization signal and drives the allowlist. The dashboard's "Add project" and `appconfig.add_project` accept any folder.
- **`--llm` (default off)** makes one *metadata-only* call per discovered entry (`build_repo_digest`: README excerpt, names-only file tree, language markers, **never file contents**). It may propose `description`, `keywords`, `window_patterns`, `entry_extract`, `domains` and `jira_prefixes`. It **never** sets `signals.paths` or `git_remotes`, so the model cannot widen the privacy allowlist. No key, `LLMError` or bad JSON leaves the deterministic entry (`onboard.enrich_project`). The project is registered before the call (`enrich_registered`), so only tracked projects reach a cloud model; `--dry-run` asks only a local one.

## `tl adopt` and `tl suggest` (`throughlog/adopt.py`)

Track a project after the work happened and reclaim what survives. This adds **no capture surface**: it re-reads events already on disk, or reads a git repo the user has just explicitly adopted. Untracked work fails at two layers, so there are two halves:

- **Commits were never captured, but git keeps them.** `git log` is replayed through `bus.emit`, so a backfilled commit is gated, scrubbed and stamped like a live one. The event id is deterministic (`gitc-<sha>`), which is the *only* reason a second run de-dups in `reconcile()` instead of duplicating history.
- **Focus and narration were captured all along** (`gate._PATH_GATED` covers only `FILE_CHANGE`, `GIT_COMMIT` and `SHELL_COMMAND`) but belonged to no project. `cli.run_pipeline` recomputes attribution from `projects.json` on every run and never writes it back, so re-synthesizing the affected days is the whole fix.
- **Working-tree churn from before adoption is lost.** `format_result` says so rather than implying completeness.

Traps:

- The `--pretty` format must use git's `%x00`/`%x1f` escapes, never literal control bytes. An argv string is NUL-terminated by the OS, so a literal `\x00` truncates the argument, git falls back to its default format, and zero commits are parsed with no error anywhere.
- Keyless re-synthesis forces `skip_unchanged=False, summary_cadence="off"`: a repair must not overwrite model prose it cannot regenerate.

`suggest` looks at the last 7 days only, and at nothing in privacy mode, because titles outside projects are not kept longer. It rolls focus events up to folder roots via `active_file`. That resolves barely 0.3% of real focus events, so it falls back to the **editor workspace name** in the window title, resolved to a path only when exactly one candidate exists under a tracked project's parent. Unresolved names are reported but never offered as an adopt target, and never count toward `touched_days`.

## Other commands

- **`tl serve`** (`throughlog/server.py`): the dashboard, default port 8799. See [dashboard.md](dashboard.md).
- **`tl ask`** (`throughlog/ask.py`): read-only questions over the journals. Keyword retrieval over already-gated markdown picks passages; one **optional** model call answers strictly from them (scrubbed again in `client.chat`). With no key, `--no-llm` or `LLMError` it prints the passages. A cloud model gets only passages of tracked projects; when none may be sent, the passages are printed with a note. It never touches the bus and never writes. Prompt: `llm/prompts.py::build_ask_prompt`.
- **`tl summarize`** (`synthesize.py::summarize_period`): builds or rebuilds one **cross-project weekly/monthly summary** (`journal/summaries/<period>.md`) from the written entries and archive sections. Read-only over other journal output, one model call, degrades to a deterministic concat of the per-project sections. The automatic path is `synthesize` with `synthesis.summary_cadence` on; this command is for on-demand use and backfill.
- **`tl report`** (`throughlog/report.py`): sends the daily, weekly or **monthly** summary to stdout, a Slack webhook, or a GitHub issue/PR comment. Pure parsers and formatters over `daily.md` and `executive_summary.md`; `--weekly`/`--monthly` **prefer `summaries/<period>.md`** when it exists, else re-join the daily paragraphs. Thin transports with an injectable opener.
- **`tl pull --github`** (`throughlog/sources/github_pull.py`): pulls tracked repos' commits, PRs and CI as events. **All of it becomes `AGENT_REPORT`** (not path-gated, unlike `GIT_COMMIT`). Bot/app author gives `kind=agent`, human gives `kind=remote`. Only repos in `projects.json` `git_remotes` are pulled.
- **`tl hook`** (`throughlog/hooks.py`): safe, idempotent installer that merges into each tool's own settings file (`~/.claude/settings.json`, nested shape; `~/.cursor/hooks.json`, flat shape) without disturbing unrelated hooks.
- **Agent SDK** (`throughlog/agent_sdk.py`, `integrations/`): `build_report()` makes the schema-v2 `AGENT_REPORT` that ingest validates; `AgentReporter` writes it to the drop folder `capture` watches (`integrations/_common.py`). There is no network address. The Claude Code hook (`integrations/claude_code/`) wraps this one contract. A Cursor hook is no longer installed; `hooks.py` can still find and remove one (`RETIRED_TOOLS`). `categorize.py::_event_signals` has an `AGENT_REPORT` branch, so `repo`/`files`/`summary` attribute through the normal signal stack.
- **`tl demo`** (`throughlog/demo.py`): generates a small, deterministic, synthetic corpus (two projects and a Claude Code agent thread), synthesizes it without a key and serves the dashboard. A keyless run produces no model tiers, so `seed_demo_journal()` also writes hand-authored, clearly labelled `overview.md` and `entries/<YYYY-MM>.md` samples to show all three tiers. Nothing personal or large is committed. `synthesize --replay` falls back to this day when there is no corpus.

## `tl setup` (`throughlog/setup_flow.py` + `cli.cmd_setup`)

Guided onboarding, one approval per step. It only *composes existing guarded functions*: `hooks.install_hook`, `onboard.init_registry`, `appconfig.update_llm` (write-only key) / `update_schedule` (no-admin nightly), `deploy.enable_autostart`, then `tl up`. No new pipeline path, and it never touches the gate.

- `detect_state()`/`plan_steps()` are pure, so `--plan` is read-only. That is the call an installing agent makes.
- **A non-interactive or EOF run declines every step**; a default is never applied without consent.
- **Project discovery only scans a folder the user explicitly names**, because it widens the allowlist.
- The agent-facing entry point is the repo-root `AGENTS.md`, which tells an installing agent to run this flow with the user's approval per step and to explain the model-key trade-off.

## Starting and scheduling (`deploy.py`, `lock.py`, `nightly.py`, `tray.py`)

`deploy.py` holds pure builders dispatched by platform: macOS launchd plist, Linux crontab, and, for *nightly synthesis* only, Windows Task Scheduler XML.

- **Capture at logon on Windows uses the per-user Startup folder, not Task Scheduler**, because `schtasks /Create` requires elevation and a non-admin user gets "Access is denied". `enable_autostart` writes a `.lnk` to `pythonw -m throughlog.cli up --no-browser`, which needs no admin and runs with no window.
- **The no-admin nightly path is the in-process timer** `throughlog/nightly.py` (`schedule.synthesize_at`), which runs while `tl up` is open. It is separate from the admin `tl schedule` (schtasks) path. `tray.py` also constructs a `NightlyTimer`, as `cmd_up` does: autostart can launch the **tray**, and without it `schedule.synthesize_at` was dead config in the one process running at 22:30.
- **Every way of starting capture takes `lock.CaptureLock` on the data folder.** The operating system holds it and frees it when the process dies, so a crash never blocks the next start. The `daemon_status.json` heartbeat is for display only; never use it to decide whether to start.
- `tl up` is single-instance: it will not open a second dashboard on a port, or record while another process does.
- **The live app runs from the checkout.** The nightly timer spawns `tl synthesize` from this folder, so half-finished code on disk is what runs at `schedule.synthesize_at`. Build risky changes in a separate worktree.
