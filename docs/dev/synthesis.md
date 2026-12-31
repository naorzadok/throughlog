# Pipeline: events, attribution and synthesis

Covers how captured events become journals: the event model, ordering, attribution, the nightly run, and what is written per day.
Read before changing `throughlog/schema.py`, `timeline.py`, `categorize.py`, `intent/ladder.py`, `synthesize.py`, `synthrun.py`, `catchup.py`, `daystatus.py`, or `cli.run_pipeline`/`cmd_synthesize`.

Related: [llm.md](llm.md) for budgets and the client, [derived-meaning.md](derived-meaning.md) for activity/system/generated classification.

## The determinism boundary

The capture-to-synthesize pipeline is deterministic, stdlib-only and testable in the simulator **except in exactly two places**: Phase 1 categorization of *genuinely ambiguous* intent (`categorize.py`), and Phase 2 prose (`synthesize.py`: overview, entries, daily, executive summary). Capture and source adapters **never** touch a model. Keep new logic deterministic unless it provably belongs in one of those two places.

Three further model uses sit **outside** the pipeline: `tl ask`, the period summary (`summarize_period`) and opt-in `tl init --llm`. All are read-only over already-gated output or metadata, never required, never touch the bus and never write events. Each re-runs the egress gate inside `client.chat` and degrades deterministically.

**A model failure is never fatal.** An `LLMError` must degrade, never crash and never drop an event:

- Phase 1: attribution becomes `method="needs_review"` and the project stays unassigned.
- Phase 2: `archive.md` is still written, from event data alone and *first*. Overview, entries, daily and executive summary fall back to deterministic concatenation.
- A period summary falls back to a concat of the period's per-project sections; init enrichment falls back to the deterministic project entry.
- All three writers of a period summary (the run, catch-up, `tl summarize`) go through `refresh_period_summary`: a raw list never replaces a summary a model wrote, and the period goes into `.catch_up.json` as owed, unless a model is there and nothing of the period may be sent to it. `daily.md` has each day once: a later run replaces the paragraphs of its own projects. A run without an event of today leaves today's section alone once it has one. An overview reply with no overview in it keeps the old one.

## Event model (`throughlog/schema.py`)

Every source emits the same `NormalizedEvent` (schema v2): focus sessions, file changes, git commits, narration, idle, deep work, long runs, agent reports, shell commands. Window focus is *just one adapter*: the timeline still works when the OS is blind (opaque apps, remote sessions, autonomous agents via `AGENT_REPORT`). The schema round-trips losslessly to and from JSON, and its rule-based `validate()` is reused by agent ingestion to reject spoofed reports. Adding a signal type means an event type here plus an adapter, not a new pipeline path.

## Ordering (`throughlog/timeline.py`)

Events are saved in *arrival* order. `reconcile()` gives the *real* order: sort by effective wall time (`ts_wall` corrected by `clock_offset_sec`, so late or skewed agent reports land where they belong), de-dup by `event_id` keeping the more trusted, then (for a command) the longest, then the earlier copy, and drop `rejected`-trust events from the timeline while leaving them in the log for audit. Pure functions over dicts; where events are stored is `store.py`'s business.

## Attribution (`throughlog/categorize.py`)

`signal_stack()` scores an event against every project's `projects.json` signals and the strongest wins:

path 0.95 > jira 0.85 > git-remote 0.82 > domain 0.80 > title-keyword ≤0.78 > window-pattern 0.75 > narration-keyword 0.72 > app 0.70

- Title-keyword scales with hits (`0.50 + 0.08·hits`, capped at 0.78), so its rank depends on the data. `app` is the *weakest* signal.
- At or above `THRESHOLD` (0.51) the project is assigned deterministically with **no model call**.
- Only the ambiguous, text-bearing residue is sent. A cloud model gets only events that tie between tracked projects; events matching no project go only to a model on this computer, otherwise they stay `needs_review` (see [privacy-and-deletion.md](privacy-and-deletion.md)). It is batched into **one** call (per-event calls die on rate-limited free models). Hallucinated project ids and sub-threshold answers become `needs_review`.
- **Attribution is never frozen to disk.** `run_pipeline` recategorizes on every run and writes nothing back. `tl adopt` depends on this; `tests/test_adopt.py::LateAttribution` guards it. (`placed`, below, is only compared with, never used to attribute.)
- **A model that gave no usable answer is not an answer.** `categorize_events(failed=...)` collects those events, and `run(unsorted=...)` records their day as failed (`daystatus.NOT_SORTED`), so catch-up asks again. An answer that names no project settles the day. Until there is one the day stays owed, however often the model was asked.

## Intent (`throughlog/intent/ladder.py`)

A deterministic priority ladder that records which rung produced the answer: UIA text → window title → process cmdline/cwd → saved artifact → human narration → input density → `needs_review`. Narration ranks *above* the weak input-density guess. It never fabricates intent (terse or filler narration falls through). The Phase 1 model may refine a `needs_review` or low-confidence result but is never required to.

## How a run is launched, bounded and reported (`throughlog/synthrun.py`)

The tray's *Synthesize now*, the dashboard button and `nightly.py` all start runs. They used to spawn a bare `tl synthesize` over **every** captured day (42 days of entry calls per press, so the run never finished), under `pythonw` where `sys.stdout is None` and `print()` does nothing, inside `except Exception: pass`. Nothing on disk could say why the journal was empty. This module owns the launch so that cannot return.

- **Bounded by default.** `select_window` takes the last `synthesis.run_window_days` (3) days; `--all`, `--days N` and `--date` are the explicit widenings. Windowing is by the `YYYYMMDD` *filename*, not mtime (mtime says when we last wrote, not which day the events are). A file not named for a day is never windowed out: we cannot place it in time, and dropping it would silently lose a corpus. `window_days` resolves junk and negatives to the default, never to `0`, because `0` is the unbounded run this prevents.
- **This is safe only because of `_merge_dated_sections`**: a narrow window replaces the day sections it covers and cannot erase the ones it skips.
- **The status file is the lock.** A separate lockfile that outlived a crash would leave the button dead. `synth_status.json` records `pid` and `started`; a run is live only while that pid is alive *and* younger than `STALE_AFTER_SEC` (6h), so a killed run frees the button on the next press.
- **`_pid_alive` must never be "simplified" to `os.kill(pid, 0)`.** On Windows CPython maps that to `TerminateProcess`, so the probe kills the run it asks about.
- **Both ends are recorded.** `spawn` redirects the child's stdio to `data/synthesize.log`, and a spawn that cannot start is written to the status file. The *child* owns the success status (it knows what it wrote); the parent steps in only on a non-zero exit, so a run can never show "running" forever. `status_line` renders it in the control bar and returns `""` when nothing has ever run.

## Missed days and true results (`throughlog/catchup.py`, `throughlog/daystatus.py`)

A bounded window never goes back, so a day missed while the machine was off stayed missed. After a **bare** `tl synthesize` (never with `--events/--replay/--date/--redo/--all/--days`), `catchup.run` revisits up to `synthesis.catch_up_days` (3; `0` = off, junk = 3) older days that are owed an entry, newest first.

- **A caught-up day writes only its own records** (`entries_only`): archive section, entry, shape and status, never the overview, `daily.md` or the executive summary. Otherwise old work reads as the current state. Affected period summaries are rebuilt once, and not for a visit that changed no section or entry (`SynthesisRun.changed`). Catch-up and the ordinary run note the period as owed **before** the text changes and take that back when it turns out not to be needed: a run that is killed or raises in between leaves a day in which the next run finds nothing new.
- **It stops asking after two failures in a row** and still saves the remaining days as facts. It can never fail the main run. State: `journal/.catch_up.json`.
- **`journal/day_status.json` holds what happened, not what was attempted**: only written or failed, with `pending`/`outdated` derived on read. A run whose model calls failed must not say "done"; the exit code stays 0. A record with a `database` and no `status` is left by a run that was killed: the day is owed, and clean-up keeps it.
- **A failed retry never replaces prose with a raw list** (`synthesize._keep_written_prose`). The events are in the archive anyway, and the day stays failed so it is retried.

## Every day is entried exactly once (`synthesize.py`)

`journal/.synth_state.json` is always loaded and saved (`use_state = not options.redo`). `entered_days: {day_key: sha}` holds the fingerprint of each day already written. A day is re-entried only when absent or changed, so late events for an old day re-enter it while an untouched day is never re-billed. The legacy `synth_days: [...]` list reads as "done, hash unknown" and is migrated on the next write. This is what makes the bounded window cheap as well as safe.

- **The watermark records outcomes, not intentions** (`ProjectJournal.entered_days`, advanced as `entry_only & pd.entered_days`). It marks a day only when an entry was *really* written. A keyless run (`synthesize_project` returns at `if client is None`) and a run whose calls all hit the provider's daily cap both once sealed days as done, which made the fallback permanent. The set is framed **positively**: a path that forgets to add a day costs one retry, while a "degraded days" list that forgets one locks the fallback in. Empty is always the safe answer. Entries switched off is the one case that watermarks without prose, since no per-day artifact is owed.
- **A day that was only partly read is not written over** (`run(incomplete=...)`, from `cli.gather_events`). Decided from the day, not from the projects that still have a readable event (`held_back`): every section, entry and hash the journal has for it stays, also in catch-up and with `--redo`. The day is named in `result.partial` and `problems`, keeps its earlier status and stays owed, model or not (`daystatus.PARTLY_READ`). "No activity" is only recorded for a day that was read completely. A project with nothing written yet gets what there is. A day whose journal was written from another database than the one there now, or one that could not be read, counts as partly read too (`daystatus.lost_days`; every caller of `cli.run_pipeline` with captured days must pass `sources`).
- **A day is not shortened because titles were deleted after 7 days.** A window that only a local model could place loses its project with its title. `.synth_state.json` keeps, per project and day, `placed`: hashes of the ids of the windows a model placed, and of the project's other events (older records have one hash over the latter). When a later run finds some of those windows without a title and nothing else changed (`_titles_removed`), the section, entry, hash and result stay, also with `--redo`, and the day is named (`daystatus.TITLES_GONE`). If its entry was still to come, the archive stays and the entry is written from what is left. If events were added, or removed by `forget`, the day is written again as usual (but see the next rule), and the run says that those windows are no longer in it, once that has happened. If only `archive.md` could be written again, it says the entry is still the earlier one. Days written before `placed` existed have no such protection.
- **Nor because no model sorted it this time.** When a window in `placed` still has its title but the model gave no usable answer for it, or was not asked (`run(unasked=...)`: no model, a cloud model), the project's section and entry stay as written, whatever else changed, also with `--redo` (`_placed_unsorted`, `daystatus.KEPT_UNSORTED`). The run says so, and also when something it was written from was deleted. If the project has events the journal does not have, the run says that too and the project's day stays failed (`NOT_SORTED`): it is owed and clean-up leaves it alone until it is written. Without a model the run names `tl synthesize --date D` for when there is one. If its entry was still to come and nothing is new, the archive stays and the entry is written from what is left. An answer that names no project is followed.
- **A project with no event left on a day is not left with forgotten text.** The loop over the projects never comes to it, so `_left_empty` looks for it. An event whose title aged out is still in the day; one that is missing from a day read completely was deleted. Only when every event in `placed` is missing does a note take the place of the section and the entry (`_take_out`; the heading stays), and the run says so (`daystatus.FORGOTTEN`). If any of them is still there, titled or not (the project was paused, removed or given other keywords, or the model was out), or the cause cannot be told (no `placed`, or an older one), everything stays, and the run says that it may name what was deleted and can be edited by hand (`daystatus.STANDS`). Never report a rewrite that did not happen.
- **Only the user can give that up**: `tl synthesize --date D --rebuild-partial`, for one named day, says what will be lost and asks. It has no `--yes`, and no automatic run may pass `rebuild`. A day deleted by the user is refused. Needed after a `forget` on such a day.
- **Nor may an automatic run finish a rebuild that was killed.** If the day cannot be recorded first, nothing is written (`RebuildRefused`). Before the first archive the day is recorded as failed and not completely read, with size 0, so it stays owed and clean-up leaves it alone. If the database does not know the day's old mark, that mark stays until the end of the run (`run(lost=...)`) and holds the day. Before an entry is replaced, the project's hash for the day is dropped, with the old `synth_days` list, or the old one would call an entry of a part done. So the day is written in full once it can be read completely or its own database is back. Otherwise the owner asks again: every project is then written from what can be read, also those the first try had finished.
- **`skip_unchanged` may not outrank that.** The batch fingerprint answers *did anything new arrive?*, and after a degraded run the answer is no while the prose is still missing. The short-circuit therefore also requires `not entry_only`, which is what makes it safe to default **on** (`config.py::synthesis_options_from`; the dataclass default stays off so callers and tests are byte-identical).
- **`--redo` ignores the watermark entirely**: it forces `skip_unchanged` off and neither reads nor writes state, apart from `placed`. Use it when prompts improve or to repair history. Do not conclude from an empty `entered_days` after `--redo` that the watermark is broken.
- **The archive is written before any model call**, not from the returned `ProjectJournal`. The failure that really happened was a run that hung on the network for 23 minutes, was killed, and wrote nothing despite holding a month of events.

## An entry continues the story

`entry_context(overview_md, prior_entries, budget=…)` (pure; parses via `journal_view`) gives the entry prompt the overview's **Current State** / **Ongoing Threads** plus the previous 1–2 day entries, as a `PROJECT CONTEXT SO FAR` block. Without it the tier that records the work could not follow intent across days. Entries just written are carried forward *in memory* within a run, so a multi-day backfill does not read stale disk state.

- **`CONTINUITY_RULES` is appended to `ENTRY_SYSTEM`/`BATCHED_ENTRY_SYSTEM` unconditionally**, phrased "you *may* be given PROJECT CONTEXT SO FAR". A conditional system prompt gives a tier two system strings, which breaks exact-match routing (test fakes) and prompt caching. Only the user message varies.
- **The context is background, and the prompt says so twice**: never restate it as today's work, never report anything as done, tried or decided unless *this* day's events show it. Continuity must not become fabrication.
- **`is_echoed_prompt` is scored against a context-free prompt.** With prior prose included, a legitimately continuous entry looks echoed and is discarded as an `LLMError`. `_entry_for_day`/`_entry_for_unit` build a second, context-free `echo_ref` only for that comparison.
- **Context is reserved out of the budget only when it will exist** (`context_reserve`, 15% of `max_input_tokens`). An unconditional reserve can split a day that used to fit one call. `overview_stub`'s `"(No history yet)"` placeholder is filtered (`_STUB_NO_HISTORY`), so a first run has empty context.

## What the entry prompt may condense (`_day_segments`, `_file_run_lines`)

**"Chunk, don't condense" is the packer's rule**: `pack_days_by_budget` cuts only between days and `chunk_day_by_budget` only between segments, so no event is summarized away to make a prompt fit. What follows is about *rendering*: one line per file save is a bad rendering of a run of saves at any budget.

Measured on the worst real day: 2,186 `FILE_CHANGE` events behind 163 paths (13.4 saves per file) made **97.9% of the prompt**, and near-identical lines bias the model toward "a lot of file editing" and bury the one commit that says why. The changes below took the eight heaviest days **188,018 → 33,156 estimated tokens (5.7×)** and the worst day 60,035 → 5,941 (10.1×).

- **Noise is not rendered.** `summarize_event` returns `""` for `generated.is_noise_event`, **not `is_generated_event`**: noise also covers atomic-save scratch (`client.py.tmp.19992.27f0a4208`), which only its *name* identifies. Capture drops those now, but older days still hold them.
- **A run of saves is one segment**: a span header plus one line per folder (`[02:08-02:41] 214 file changes:` / `  throughlog/: synthesize.py x115, config.py x12`). Kept: which files, how many times, which folder, what span, what happened to them. Given up: each save's own timestamp *within a run*. A run breaks on an event of any other type and on a `_FILE_RUN_GAP_SEC` gap (900s, the same number as `blocks.GAP_SEC` for the same reason), so *edited these, ran the tests, edited those* still reads in order.
- **Paths are project-relative** (`_raw_day_block(events, roots)` with `project_roots(project)`). Bucketing without this measured about 3×, with it 10× on the same day.
- **Nothing leaves the system.** `archive.md` still lists every file and the raw store still holds every event. The denser view also discloses strictly *less* than the events it reads.
- **The segments partition the input exactly.** An event that renders to nothing (idle, system run, build output, save scratch) is *carried* into the next segment, not dropped, because `chunk_day_by_budget` reassembles its chunks from `_day_segments`. A trailing carry becomes a final segment with empty text. `tests/test_synthesize.py::RolledFileRuns` asserts the partition; breaking it is how a chunked day starts losing events.
