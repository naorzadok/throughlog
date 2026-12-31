# Storage, files on disk and configuration

Covers the database and its overflow file, the old day files, safe file handling, where everything lives on disk, and every config block.
Read before changing `throughlog/store.py`, `waiting.py`, `bus.py`, `safejson.py`, `ownerfile.py`, `config.py`, `appconfig.py`, `config.example.json` or `projects.example.json`, or before adding code that reads captured events.

## Rules

- Library defaults stay off so callers and tests are byte-identical; product defaults go in `config.example.json`. The app denylist is the exception: it is on by default.

## Reading and saving files safely

- **Read captured events only through `store.py`**: `store.Captured` for a folder, `store.read_captured` for one day (rule below). `store.read_day` reads one plain file and returns `(events, damaged)`, so one bad line costs one line, never a day, a page or a run.
- **An event is on disk when `EventBus.emit` returns** (`synchronous = FULL`). File saves are the exception: they are written in groups, so a hard stop without `close()` can lose up to 2 seconds of them (`GROUP_SEC`).
- **`safejson` refuses to save over a file it could not read** (`config.json`, `projects.json`, and the host tool's settings in `hooks.py`). Missing is not the same as unreadable: never treat a parse failure as `{}` before a write. A `projects.json` without a `projects` list is unreadable too. Capture still starts then, with no project folders, and the dashboard and tray show why.
- **`.jsonl` files are recorded as file changes, `.log` files are not.** ThroughLog's own data folder is excluded, or it would record itself recording.

## The database (`throughlog/store.py`, `data/throughlog.db`)

The only place captured events are saved. Older versions wrote one day file a day (`data/events/YYYYMMDD.jsonl`); nothing writes those any more, and they are read until the owner has imported and deleted them. A day is still named by that path, whether or not there is a file or even a folder. Only `store.py` opens it, and only `bus.py` hands it captured events (`importer.py` hands it old day files); `tests/test_database.py::OneWayIn` fails otherwise.

- **One reader rule** (`store.Captured`, used by synthesis, the pages, `adopt`, `forget`, retention and the audit): a day is what the database holds for it, plus every line of its day file the database does not know, minus everything forgotten. A day in only one place, or half in the database, is read whole and never counted twice. If the database is there but gives no answer, the day files are still read, `Captured.problem` says so, and every day is in `Captured.incomplete`: what is recorded now is in the database only, so a whole file proves nothing. The same goes for the days since the first import when the database was lost.
- **A lost database is noticed by its marks** (`daystatus.before_writing`, table `journal_marks`). A run that writes days first puts a random mark in the database, after reading the days, and `day_status.json` keeps it as the day's `database`. A database that does not know a day's mark is missing, was started again or is an older copy, so the day is treated as read in part: its section stays and it is named (`docs/dev/synthesis.md`). A size could not tell, because a day can grow back to the same number. `forget`, an import and retention change a day but no mark. A day without a mark is never held: it was written from its old file, or before there were marks, when the file had everything. If the events of a marked day come back from old files into a new database, the day still waits for the owner. If `day_status.json` is damaged, the database's copy (`day_results`) is used; without one, every day with a section is kept until the owner decides. If it is missing, nothing is held, because an old journal looks the same.
- **Readers get spans and counts, not one event per save.** A `FILE_CHANGE` they receive stands for one file on one day (`saves`, spans, actions). Count with `timeline.save_count`, never with `len(events)`.
- **`forgotten` holds fingerprints of what was forgotten**, never its text. The database, the bus and the reader all check it, so a repeated delivery or a later import cannot bring it back.
- **Deleting really deletes**: `secure_delete` is on, and `Database.clean_up` empties the `-wal` file afterwards or says what is in the way.
- **A database problem never stops capture and never costs an event.** A locked, full or damaged database does not make `Database.add_event` raise, and the bus hands an event over (`Database.set_aside`) when anything else goes wrong. What could not be written goes to the overflow file (below); only when that fails too does it wait in memory, bounded by `MAX_PENDING`, and what falls out is counted as lost. The problem shows in `daemon_status.json` under `errors.database`, on the dashboard and in the tray.
- **File saves are not events here.** Each file has one row per day with a count and the spans it was being changed; a span ends after 15 quiet minutes (`SPAN_GAP_SEC`, the same number as `blocks.GAP_SEC`). Build output is a count per folder. Saves are written in groups at most 2 seconds apart; everything else at once.
- **The same event twice is one event** (`timeline._prefer` picks the copy). A repeated save is counted once, because its id is remembered in `save_ids`.
- **A file it cannot understand is refused, never replaced**: damaged (`DamagedStore`), a newer format (`NewerFormat`), or another program's database.
- **Only the owner's account can open it**, side files included (`ownerfile.py`). When that cannot be set it warns and keeps recording.
- **`model_sends` records what left for a model**: when, why, which model and host, how much, and the result, never the text. The row is written before the send. `LLMClient(send_log=...)` is optional; the app supplies it, library callers and tests do not.

### The overflow file (`throughlog/waiting.py`, `data/throughlog.db.waiting`)

Events the database could not take, one per line, exactly as they came out of the privacy gate. Normally empty or missing. `Database` alone adds to it and moves it over.

- **Moved over on the next good save**, by any program that opens the database to write. All of it goes in one transaction, and only then does the file let go of it. A crash in between leaves the events in both places, and their ids make them one. An event without an id gets one before it is set aside.
- **Emptied, never deleted**: on Windows another program could add an event between closing and deleting it. Every change holds a lock on the file that the operating system releases when the program ends.
- **One event the database cannot store stays** and does not hold up the others; `errors.database` goes on saying so.
- **A line nobody can read is never erased.** When the rest moves over, it goes to `data/throughlog.db.waiting.damaged` as it was, with the date in front: it is of no later day. The database warning on the dashboard and in the tray names that file, also after a restart, until the owner deletes it. A day the line names, or every day up to that date when it names none, is `incomplete`: its journal section stays and retention keeps it (`Captured._lacks_damaged`).
- **Everything that reads or removes captured data must reach it.** `Captured` includes it in a day, its size and `texts`; `store.WaitingDays` gives its lines by day. Forgetting, retention and the title rule: [privacy-and-deletion.md](privacy-and-deletion.md).
- **Read it before the database**, never after: an event moved in between is then seen twice and counted once, not missed.

## Importing old day files (`throughlog/importer.py`, `tl import`)

Copies `data/events/*.jsonl` into the database. It never deletes a day file, never changes a journal page and never uses a model.

- **One transaction per day.** The day is stored, read back and compared (`verify`) before it becomes real. A failed check undoes the day, names it, and leaves its day file in use. Stop it at any point and run it again: finished days are skipped and nothing is doubled.
- **It may run while the app records.** What capture cannot store for the moment a day takes waits in the overflow file. A second import is refused (`import.lock`), and so is an import during a synthesis run.
- **An imported day is read from the database.** `Captured` reads only what was added to its file after the import (`read` in the record). That needs both the import record and the database's own mark for the day; without either, the whole file is read again.
- **A damaged import record only touches days it could be about.** The copy in the other folder stands in (`oldtime.read_record`; found when `journal/` lies beside or inside `data/`). With both damaged, a day with a whole file works as if never imported, unless the database holds its mark or does not answer. Importing itself refuses, because it would write the record again. If both copies and the database are gone, nothing can tell that an old file was deleted.
- **A database that cannot be read is said, never hidden.** `Captured` then reads the whole old file, makes up for single damaged records from it, and reports the problem. A day that neither can give in full is in `Captured.incomplete`: nothing already written about it is replaced (see [synthesis.md](synthesis.md)) and clean-up keeps it.
- **A day does not look changed.** A day's size (`Captured.size`) is its size in the database, plus events that wait, plus an old file or the part of it that was not imported. So a day nobody imported keeps the size `day_status.json` has for it, and when the import moves the day, `_settle_size` converts that number. Only a number that equals the whole day's size right before the import (`was` in the record) is converted: a day that changed since it was written is still looked at. Cut off in between, the next import converts it. Where titles or secrets were left out, the day's hash in `.synth_state.json` would no longer match, so it is emptied ("written, whatever it looks like"). That happens only for a project whose entry was up to date with the old file (`_finished`). A day still owed an entry stays owed. The old hash comes back if the day is not stored after all.
- **An event without an id gets one** from its day, its text and its place among equal lines (`store.line_id`), so a second import finds it.
- **Every difference is counted and named**: titles left out, text scrubbed, clipboard refused, forgotten events, repeats, damaged lines by number, saves turned into spans, and saves counted before that no record accounts for any more (`gone`: forgotten or lost, left out, no clash).
- **Events are compared whole**, by the import before a day counts and again before a file is deleted (`_is_held`). The only differences allowed are the ones the import or the clean-up makes, worked out with their own code: secrets and private programs through `gate.rescrub` on both sides, titles through `titles.trim`. A title that belongs to a project today may not be missing. File records must count every save, at its time and by its action, and keep the last one whole.
- **Two different events with one id are a clash**, in one file or two: the database keeps one, the result names the day and line, and that old file is never offered for deletion. Another delivery of the same event (`_copy_of`) is only a repeat. File saves are compared by file, time and action (`_compare_saves`), because no more is kept of them: a different save of the same file, by the same action and within one stretch of saves, cannot be told apart. The preview cannot see a clash between two files when neither is stored yet; the import can.
- **One odd line costs only itself.** A line of an unexpected shape counts as damaged and stays in its old file; the other lines and days go on. What must not come back is in [privacy-and-deletion.md](privacy-and-deletion.md#importing-old-days).
- **An unreadable or empty `projects.json` stops the import**, because every old title would look like one outside a project.
- **The way back** is `tl import --export FOLDER` (`importer.export`). Every file it writes is the complete day: what the database holds, plus every readable line of the old file that it does not, so the file takes the place of the old one and nothing is combined by hand. Lines from an old file pass the rules of an import. A day is not written only when its old file alone gives back all the database has: it was imported (or the database has nothing of it), no id clashes, nothing in it was forgotten or left out, and the saves per file and folder are the same. Today is a day like any other. In doubt something is given twice and named, with one exception: **a save that was counted (its id is in `save_ids`) but that no record accounts for is left out**, as the import does (`_settle_saves`). `forget` marks only the last save of a file when the old file is away, so such a save may have been forgotten, and nothing can tell that from a lost record. The day is named with the number of files; the old file is not touched and still holds those saves, so it has to leave `data/events` before an older version starts. A damaged record with fewer saves than the file has of it is treated the same. An id clash between saves is only said when the database or the old file shows the other save; one that cannot be shown counts as left out. An old file can itself be a copy from an earlier export, whose lines stand for whole stretches; `forget` therefore marks every stretch and build folder it removes by the id an export gives it, also when the day is partly or only in the old file. Not covered: a stretch that got an earlier save after the copy was made (it then has another id, so after a `forget` it still returns from that copy), and a database built from such a copy whose original day file is put back later (its single saves were never counted there). Named, with exit code 1: a line that cannot be read (it stays only in the old file), an id used for two different events (both are written), save counts that do not fit (some may be counted twice), damaged records the file does not make up for, a file that cannot be used, and a day whose old file is gone when it failed its import or had something only that file held. Any other day without an old file and without an import is only listed (`no_old_file`, exit code 0): usually it was recorded in the database alone, and a day whose old file somebody deleted looks the same, so neither is claimed. A deleted day is left out, and named when its old file is still in `data/events`, because the older version would show it. An unreadable list of deleted days stops the export. It writes only into a folder without day files and never into `data/events`. The database is only written to when events wait in the overflow file: they are stored first, and named when that fails. File saves become one line per span; the importer recognises those lines (`store.summary_of`), so copying them back and importing gives the same counts. Where it cannot, the day is refused (`CountsDiffer`), in the preview too.
- **An old file is offered for deletion only when the database gives back every line of it** (`_not_held`), compared when listing and again right before each file goes. An unchanged size proves nothing: a record can be damaged or lost later. Importing again repairs a damaged record from the file, or names the day. A readable record that says something else than the file is not overwritten; the file stays. A forgotten save is no reason to keep a file, where the mark of its stretch shows that it was forgotten; otherwise the reason given is "forgotten or lost".

`data/import_record.json` and `journal/import_record.json` hold when the first import began, and per day its sizes, counts, differences and damaged lines. No captured text. A record that cannot be saved is reported and the day counts as not imported. The start time also decides which hours count (`oldtime.py`, see [derived-meaning.md](derived-meaning.md)).

## Files on disk

`data/` and `journal/` are gitignored runtime output, so nothing captured lands in the repo.

| Path | What it is |
|---|---|
| `data/throughlog.db` | the database above: everything captured |
| `data/events/YYYYMMDD.jsonl` | day files older versions wrote; a new install has none |
| `data/throughlog.db.waiting` | events the database could not take yet |
| `data/throughlog.db.waiting.damaged` | lines from there that nobody can read; the owner may delete it |
| `data/import_record.json`, `journal/import_record.json` | when old day files were first imported and what became of each day, no captured text |
| `data/diffs/<sha256>.patch` | exists only in stores written by older versions; still purgeable |
| `data/demo/` | the regenerated demo store and journal |
| `data/synth_status.json`, `data/synthesize.log` | the last run's status and output |
| `data/titles_status.json` | the last clean-up of old window titles: time, counts and any problem, no captured text |
| `data/daemon_status.json` | capture heartbeat, for display only |
| `data/git_watermarks.json`, `data/model_catalog.json` | commit watcher state; provider model cache |
| `journal/project_<id>/archive.md` | tier 1: deterministic, raw, one section per day, append-only across days |
| `journal/project_<id>/entries/<period>.md` | tier 2: model-written, detail-preserving; one file per `<YYYY-MM>` (default) or `<YYYY-Www>` (`synthesis.entry_period`), always one section per day |
| `journal/project_<id>/overview.md` | tier 3: model-written living document, rewritten each run |
| `journal/daily.md`, `journal/executive_summary.md` | cross-project |
| `journal/summaries/<period>.md` | cross-project weekly/monthly summary (`2026-W26.md`, `2026-06.md`), overwritten idempotently |
| `journal/shapes/<YYYY-MM-DD>.json` | one `blocks.DayShape` per day: numbers and enums only, no title, path or anchor (a 2,686-event day is about 5KB). Written on every synthesis, so the timeline and board still draw a day after its events have aged out |
| `journal/unassigned.md` | counts of work in no project, written before a day is purged |
| `journal/purged_days.json`, `journal/purged_days.copy.json` | the days clean-up has deleted, in two copies, no captured text; read only through `purged.days()`, see [privacy-and-deletion.md](privacy-and-deletion.md) |
| `journal/day_status.json`, `journal/.synth_state.json`, `journal/.catch_up.json` | run state, see [synthesis.md](synthesis.md) |

## `projects.json`

The project registry. `signals.*` drive both categorization *and* the privacy allowlist, so it is security-relevant. It is **gitignored and user-specific**. `projects.example.json` is the template, and `load_projects()` falls back to it when `projects.json` is absent. That fails closed: the example's paths do not exist, so nothing is observed until the user configures it or runs `tl init`.

Per-project extras: `signals.entry_extract` (optional list) tunes what the entry call must capture; without it the project description and keywords are used. `signals.ignore_globs` adds diff-ignore globs.

## `config.json`

Gitignored; copy from `config.example.json`. Settings of removed features (`capture_diffs`, `clipboard_preview*`, `enable_clipboard`, relay/sync blocks, `integrations.github`) are ignored and named once, never errors. Several product defaults live in `config.example.json` while the dataclass/function default is off, so library callers and tests stay byte-identical.

The dashboard writes through `appconfig.py` only: guarded, atomic, known keys only, one `update_*` per section, enums validated server-side.

### New defaults and `settings_version` (`throughlog/upgrade.py`)

A default added to `config.example.json` never reaches an existing `config.json`, so the app names it and offers it.

- **`settings_version` means "the user has answered every notice up to this version".** Missing or junk counts as the oldest. A newer one loads, shows nothing and is never lowered. Loading never writes it.
- **What is offered**: a default whose key is missing (when the code then does something else), or whose value is one that an earlier `config.example.json` shipped. Any other value is the user's own and is never offered or overwritten. `only_with` narrows an offer to a file that also holds another value: the old `local_endpoint` only beside `local_model: "local"`. An identical value the user chose by hand cannot be told apart, so it is offered, never changed.
- **Where**: the Overview (one line), a card in Settings, a tray menu line, stderr of every command, and `tl defaults`. The removed-settings notice is shown in the same places, and so is the line for a Cursor hook that is still installed. That line is read from Cursor's own file (never written here), and stays until the hook is removed: dismissing does not hide it.
- **Only `upgrade.apply` and `upgrade.dismiss` write**, both through `appconfig.apply_defaults`. It refuses a model key, where prompts go (`mode`, `provider`, `base_url`), `allowlist_extra` and `auto_delete_agreed`: an offer must never grant those.
- **To add a default**: one `Default(...)` entry in `upgrade.DEFAULTS`, the same value in `config.example.json`, and the key in the matching `ALLOWED_*` set. If the current `VERSION` was already released, give the entry the next number in `since` and raise `settings_version` in the example. Write `warning` when it sends more out or deletes anything, and `limit` when it is only safe together with another default. If a Settings form has the key, add it to `appconfig.WITHOUT_KEY`. When a setting is removed, raise `REMOVED_SINCE` the same way.
- **`synthesis.entry_batch` is never applied without a size limit.** Batching skips the step that shortens busy days, and with no `max_input_tokens` nothing limits a request. So applying it also applies `max_input_tokens` when that is still waiting (`Default.limit`), and it is not offered to someone who set the limit to `0`.
- **A Settings form shows what the code does when a key is missing**, not the shipped default. Otherwise saving the form would turn a default on without a word. This includes a file that is just `{}`.
- **Saving a form leaves a missing key missing when its value is what the code does anyway** (`appconfig.WITHOUT_KEY`, applied in `update_config_section`). A form sends every field, so writing them all would withdraw the open offers as if the user had answered. Any other value, and any key already in the file, is saved as sent.
- **With no file, the forms show `config.example.json`** (`appconfig.settings_to_show`), because the first save starts from it.

### Sections

- **`llm`**: the key resolves as inline `llm.api_key`, then Windows Credential Manager, then `$OPENROUTER_API_KEY` (`keystore.find_key`). Default model `nvidia/nemotron-3-super-120b-a12b:free`. With no key the pipeline runs deterministically, prints a notice and behaves like `--no-llm`. Other keys are covered in [llm.md](llm.md).
- **`synthesis`** (all toggles editable in Settings, `appconfig.update_synthesis`):
  - `run_window_days` (**3**): bounds a bare `tl synthesize`. The most important number here, because every automatic trigger takes it (`synthrun.window_days`). `0` means the whole corpus; junk resolves to the default, never to `0`.
  - `catch_up_days` (3): older missed days revisited after a bare run; `0` = off.
  - `write_entries`: **on** in `config.example.json`, off in `SynthesisOptions`.
  - `entry_max_tokens`: 1500 in code, **4000** in `config.example.json` (the default model reasons first, see [llm.md](llm.md)).
  - `entry_period` (`month` | `week`, default `month`): file grouping only; entries stay per day.
  - `summary_cadence` (`off` | `weekly` | `monthly`): `weekly` in `config.example.json`, `off` in code. Drives `journal/summaries/<period>.md`.
  - `entry_batch`, `max_input_tokens`, `max_batch_days` (7): packing. `"auto"` is half the model's window (`llm.context_window` if set, else the provider catalog, else a guess from the model id). A day over budget is split by `chunk_day_by_budget`, never sent whole.
  - `skip_unchanged`: **on** in `config.example.json`, off in `SynthesisOptions`. A *project-level* shortcut on top of the per-day watermark. `synthesize.run` fingerprints each project's whole batch (sha256 over the gated event dicts) into `journal/.synth_state.json`; when it is identical to the last run **and no day is still owed an entry**, the project's model tiers are skipped (the archive is still rewritten, and the stored daily paragraph is reused so the executive summary stays complete). It is not what keeps days from being re-entried (`entered_days` does that), so turning it off costs one overview call per project, not a re-run of history. Also `--skip-unchanged/--no-skip-unchanged`; forced off by `--redo`.
- **`init`**: `llm_enrich` (default **off**), the opt-in metadata-only enrichment for newly added projects. Editable in Settings (`appconfig.update_init`). The server builds a client only when this is on **and** a key resolves.
- **`privacy`** (editable in Settings, `appconfig.update_privacy`): `diff_max_lines` (400), `diff_max_bytes` (65536), `ignore_globs`, `allowlist_extra`, `deny_sensitive_apps` (**on**), `app_denylist` (additive; `-term` removes a shipped default), `privacy_mode` (**off**; only a real `true` counts; switched in the tray or on the Overview, not in the Settings form, and never offered after an upgrade because it deletes), and `diff_digest`/`commit_body`/`diffstat` (**on in `config.example.json`, `False` in the dataclass**).
- **`capture`**: `enable_git` (**true**) / `git_poll_sec` (30); `enable_shell` (**true**) / `shell_poll_sec` (2) / `shell_coalesce_sec` (120); sessionizer knobs `idle_threshold_sec` / `heartbeat_sec`. Each CLI `--no-*` flag ANDs with its config key, so either can turn a source off. This block is *not* in Settings: it switches the capture surface, so it stays a deliberate file edit.
- **`retention`**: `enabled` (true), `raw_days` (90), `sidecar_days` (90), `auto_delete_agreed` (empty; the time consent was given). Governs the captured events (database, overflow file, old day files) and `data/diffs/`; `journal/` is never covered. Editable in Settings (`appconfig.update_retention`, which *rejects* a junk or negative window, unlike `retention.policy_from`).
- **`schedule`**: `synthesize_at`, the in-process nightly time.
