# CLAUDE.md

ThroughLog is a private, local work journal: it observes a workday, AI agents included, and writes per-project journals, with a language model where one is configured. All of it is in `throughlog/` (standard-library core, optional adapters, Python ≥ 3.12). The analysis core and `sim` need no install or venv.

## Commands

```bash
python scripts/run_tests.py                     # all tests + scenarios, offline; CI also runs --without-optional
python -m unittest tests.test_categorize        # one module; add .ClassName.test_name for one test
python scripts/check_repo.py                    # no keys, home paths or captured data in tracked files
python -m throughlog.cli demo                   # synthetic day + dashboard, no key (--no-serve)
```

The rest: `docs/dev/commands.md`. No linter or formatter: match the surrounding style (type hints, `from __future__ import annotations`, docstrings that say *why*).

## Pipeline

`sources/` → `EventBus.emit` + privacy gate → `data/` (day files, database) → `categorize.py` → `synthesize.py` (archive, then model prose) → `journal/` → dashboard. Capture runs all day, synthesis nightly.

## Read before changing a module

Paths are in `throughlog/`; the files to read are in `docs/dev/`.

- `commands.md`: `cli`, `onboard`, `adopt`, `setup_flow`, `ask`, `report`, `demo`, `hooks`, `agent_sdk`, `sources/github_pull`, root `integrations/`, `deploy`, `lock`, `nightly`, `tray`
- `synthesis.md`: `schema`, `timeline`, `categorize`, `intent/`, `synthesize`, `synthrun`, `catchup`, `daystatus`, entry prompts, watermarks, run windows
- `privacy-and-deletion.md`: `privacy/`, `titles`, `forget`, `retention`, `purged`, `sources/agent_ingest`, privacy/retention settings, any new payload key or deletion
- `storage-and-config.md`: `store`, `importer`, `bus`, `safejson`, `ownerfile`, `config`, `appconfig`, `upgrade`, example configs, reading events, new files or settings
- `capture-sources.md`: `capture`, other `sources/`, `gitlog`
- `derived-meaning.md`: `activity`, `sysproc`, `oldtime`, `generated`, `blocks`, counting hours or files
- `dashboard.md`: `server`, `journal_view`, Settings pages, journal headings
- `llm.md`: `llm/`, `keystore`, `diskcrypt`, token budgets

## Rules

- Never drop an event over a downstream failure; an `LLMError` degrades, never crashes.
- Write the archive before any model call; a failed retry never replaces prose with a raw list.
- Read captured events only through `store.py`; write them only through `EventBus.emit` and its gate.
- Never treat an unreadable file as empty or save over it (`safejson`).
- Report before deleting; keep data when in doubt; `journal/` never ages out.
- Keep `archive.md`'s `## YYYY-MM-DD` headings: they decide which raw days are purged.
- Ask `purged.days()` about deleted days; on `Unknown`, delete nothing and import or replace no old day.
- `forget` and retention remove every copy.
- Only the user's explicit action widens the allowlist (`projects.json` paths + `privacy.allowlist_extra`), never a model.
- Only tracked projects reach a cloud model; titles outside projects are kept 7 days, or never in privacy mode.
- Never store diff text, clipboard or raw content. Never print a key.
- `llm.mode=local` opens no non-loopback connection, not even for metadata.
- Trust in an agent report comes from its transport (a `_` transient), never from a sender's field.
- Escape everything before emitting HTML: titles and commit messages are untrusted.
- The live app and nightly run execute from the main checkout: do risky work in a separate worktree.
- Capture never stops because of a config, git, database or single-source failure.
- Never `os.kill(pid, 0)` (it kills on Windows); use `synthrun._pid_alive`.
- Attribution is never frozen to disk, nor are activity or generated-file verdicts on older days.
- Capture and adapters never call a model; keep new logic deterministic (exceptions in `synthesis.md`).
- Tests stay offline (fake `opener`/`sleep` in `LLMClient`), use inline fixtures, not the live config, need no optional package or live driver, and put the repo root on `sys.path`.
- A new pipeline case needs a unit test and a `sim/scenarios/*.json` row named by case id (`a2_*`), asserted through the real bus.
- The repository is public: commit no captured text, real project names, private paths or keys (`config.json`, `projects.json`, `data/`, `journal/` are gitignored).
- Update the matching `docs/dev/` file when behaviour changes. Keep this file short.
