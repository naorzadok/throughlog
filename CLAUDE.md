# CLAUDE.md

Guidance for coding agents working in this repository. Detail lives in `docs/dev/`: use the index below and read the matching file **before** changing a module.

## What this is

ThroughLog is a private, local work journal. It observes a workday, including what your AI agents did, and turns it into per-project journals, using a language model where one is configured. The whole product is the `throughlog/` package: a standard-library core plus optional capture adapters and integrations. Python ≥ 3.12.

## Commands

The analysis core (`schema`, `privacy`, `timeline`, `categorize`, `synthesize`, `llm`) and `sim` need no install and no venv.

```bash
python scripts/run_tests.py                          # every test + scenario, in parallel (~1,590 tests, no network)
python scripts/run_tests.py --without-optional       # the same without the optional packages (CI runs both)
python -m unittest tests.test_categorize             # one module; add .ClassName.test_name for one test
python -m sim.simulator --all                        # scenarios only; or --scenario sim/scenarios/<file>.json
python scripts/check_repo.py                         # no keys, home paths or captured data in tracked files

python -m throughlog.cli demo                        # synthetic day + dashboard, no key or setup (--no-serve)
python -m throughlog.cli synthesize                  # last 3 days; --date / --days N / --all / --redo / --no-llm
python -m throughlog.cli ask --no-llm "question"     # search the journals
python -m throughlog.cli up                          # capture + dashboard; also: capture, tray, serve
python -m throughlog.cli forget --last 1h            # erase captured data; previews and asks first
python -m throughlog.cli retention --status          # what would age out; deletes nothing
python -m throughlog.cli setup --plan                # read-only setup state
python -m throughlog.privacy.gate --audit data/demo/20260624.jsonl   # leak check + inventory (run demo first)
```

Live capture needs `pip install -e .[capture]`. The full list is in [docs/dev/commands.md](docs/dev/commands.md). There is no linter or formatter: match the surrounding style (type hints, `from __future__ import annotations`, module docstrings that explain *why*).

## Architecture

```
sources/ (adapters) ─► bus.emit ─► privacy/gate ─► data/events/YYYYMMDD.jsonl + data/throughlog.db
                                                          │  store.py reads both, timeline.reconcile orders
   Phase 1  categorize.py   deterministic signals; model only for ambiguous events
                                                          │
   Phase 2  synthesize.py   deterministic archive first, then model prose
                                                          ▼
   journal/  archive.md (raw) · entries/ (per day) · overview.md (living) · daily, summaries, shapes
                                                          │
   server.py + journal_view.py   dashboard, reorganized at render time
```

`capture` runs all day appending gated events; `synthesize` runs nightly. Attribution scores rank path 0.95 > jira 0.85 > git-remote 0.82 > domain 0.80 > title-keyword ≤0.78 > window-pattern 0.75 > narration-keyword 0.72 > app 0.70. The intent ladder runs UIA → title → process → saved artifact → narration → input density → `needs_review`.

## Read before changing

Paths are inside `throughlog/` unless they say otherwise.

| Changing | Read first |
|---|---|
| `cli.py`, `onboard.py`, `adopt.py`, `setup_flow.py`, `ask.py`, `report.py`, `demo.py`, `hooks.py`, `agent_sdk.py`, `sources/github_pull.py`, the repo-root `integrations/`; starting and scheduling (`deploy.py`, `lock.py`, `nightly.py`, `tray.py`) | [docs/dev/commands.md](docs/dev/commands.md) |
| `schema.py`, `timeline.py`, `categorize.py`, `intent/`, `synthesize.py`, `synthrun.py`, `catchup.py`, `daystatus.py`; entry prompts, watermarks, run windows | [docs/dev/synthesis.md](docs/dev/synthesis.md) |
| `privacy/` (gate, egress, denylist, diff policy and digest, inventory), `forget.py`, `retention.py`, `purged.py`, `sources/agent_ingest.py`, `appconfig.py` (privacy and retention settings); any new payload key | [docs/dev/privacy-and-deletion.md](docs/dev/privacy-and-deletion.md) |
| `store.py`, `bus.py`, `safejson.py`, `ownerfile.py`, `config.py`, `appconfig.py`, `upgrade.py`, the example configs; anything that reads captured events or adds a file or setting | [docs/dev/storage-and-config.md](docs/dev/storage-and-config.md) |
| `capture.py`, `sources/` (focus, files, commits, terminal, long runs), `gitlog.py` | [docs/dev/capture-sources.md](docs/dev/capture-sources.md) |
| `activity.py`, `sysproc.py`, `generated.py`, `blocks.py`; anything that counts hours or files | [docs/dev/derived-meaning.md](docs/dev/derived-meaning.md) |
| `server.py`, `journal_view.py`, Settings pages, the headings of any journal file | [docs/dev/dashboard.md](docs/dev/dashboard.md) |
| `llm/` (client, local, catalog, ratelimit, prompts), `keystore.py`, `diskcrypt.py`; token budgets | [docs/dev/llm.md](docs/dev/llm.md) |

## Hard rules

Losing data:

- Events are **never dropped** by a downstream failure. They become `needs_review` (Phase 1) or survive in the archive (Phase 2). Any `LLMError` degrades; it never crashes a run.
- The archive is written **before** any model call. A failed retry never replaces written prose with a raw list.
- A day is marked as entried only when an entry was really written. Never record an attempt as an outcome.
- Read captured events only through `store.py`. Only `store.py` opens the database, and only `bus.py` gives it events. Count saves with `timeline.save_count`, not `len(events)`.
- Never treat an unreadable file as empty, and never save over one (`safejson`).
- `## YYYY-MM-DD` headings in `archive.md` decide which raw days may be purged. Do not change that format; reorganize at render time.
- Deletion keeps data when in doubt: empty criteria select nothing, junk settings disable ageing, "could not read" is `None` and never an empty set. `journal/` never ages out.
- Always report before deleting. Never purge a day until every project with work that day has its section in its own `archive.md`.
- Deleted days are written down first; ask only through `purged.days()`. If it raises `Unknown`, delete nothing and import or replace no old day.
- Automatic deletion needs the recorded consent `retention.auto_delete_agreed`, and only a real time counts.

Leaking private text:

- `EventBus.emit` is the only path to disk, and the gate runs on every event. Every prompt is scrubbed again in `client.chat`.
- The allowlist is exactly the `projects.json` paths plus `privacy.allowlist_extra`. Nothing widens it without the user's explicit action, and a model never does.
- Diff text, clipboard and raw content are never stored. A denied app is anonymized with a **keep-list**, never a drop-list.
- Trust in an agent report comes from its transport, carried by a `_`-prefixed transient. Never read trust from a field the sender controls.
- `forget` and retention must remove **every** copy: day file, database, processed reports, old sidecars.
- `llm.mode=local` must never open a non-loopback connection, not even for metadata.
- The inventory, audit, `model_sends` and `DayShape` hold names and counts, never captured text. Never print a key.
- Escape everything before emitting HTML: titles and commit messages are untrusted input.

Breaking the live app:

- The live app and its nightly run execute from the checkout, so half-finished code runs at `schedule.synthesize_at`. Build risky changes in a separate worktree.
- Capture must never stop because of a config, git, database or single-source failure.
- `lock.CaptureLock` decides whether capture may start. `daemon_status.json` is for display only.
- Never probe a process with `os.kill(pid, 0)`: on Windows it kills it. Use `synthrun._pid_alive`.
- Automatic runs stay bounded: junk in `run_window_days` means the default (3), never the whole corpus.
- A journal page never writes anything, and a failing panel never breaks the page.

## Conventions

- **Capture and adapters never touch a model.** The pipeline is deterministic except ambiguous categorization (Phase 1) and prose (Phase 2). `ask`, `summarize` and `init --llm` are optional model uses outside the pipeline. Keep new logic deterministic unless it belongs in one of those.
- **Attribution is never frozen to disk.** `run_pipeline` recategorizes from `projects.json` on every run and writes nothing back. `tl adopt` depends on this, so caching attribution would silently break it; `tests/test_adopt.py::LateAttribution` guards it. Activity and generated-file verdicts on older days follow the same rule.
- Adapters are a pure, clock-injected core plus a thin live driver. Test the core; never require the live driver or an optional package in a test.
- Shared rules have one home (`gitlog.py`, `sysproc.py`, `generated.py`, `activity.py`). Never copy their lists, and keep the commit id `gitc-<sha>` deterministic.
- Library defaults stay off so callers and tests are byte-identical; product defaults go in `config.example.json`. The app denylist is the exception: it is on by default.
- A new pipeline case needs a `sim/scenarios/*.json` row named after its case id (`a2_*`, `c4_*`), asserted through the real bus, plus a unit test.
- Tests insert the repo root on `sys.path`, use inline fixtures independent of the live `config.json`/`projects.json`, and stay offline (inject a fake `opener`/`sleep` into `LLMClient`).
- `config.json`, `projects.json`, `data/` and `journal/` are gitignored and private. The repository is public: commit no captured text, real project names, private paths or keys.
- When behaviour changes, update the matching `docs/dev/` file. Keep this file short: add a line here only if every session needs it.
