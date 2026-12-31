# Privacy, trust and deletion

Covers what may reach the disk or a model, what is kept of a change, how agent reports are trusted, and how captured data is removed.
Read before changing `throughlog/privacy/` (all of it), `titles.py`, `forget.py`, `retention.py`, `purged.py`, `sources/agent_ingest.py`, the privacy and retention settings in `appconfig.py`, or any payload key.

Related: [storage-and-config.md](storage-and-config.md) for deletion inside the database, [llm.md](llm.md) for `llm.mode` and key storage.

## The gate (`throughlog/privacy/gate.py`)

`throughlog/bus.py::EventBus.emit` is the **only** path to disk, and it runs the gate on every event before saving. The gate is deterministic, never a model's job. It:

- enforces the **allowlist**: only directories of a tracked project are observable. `config.py::allowlist_roots` derives it from `projects.json` signal paths plus `privacy.allowlist_extra`. `_PATH_GATED` covers `FILE_CHANGE`, `GIT_COMMIT` and `SHELL_COMMAND`;
- refuses clipboard events (`clipboard_removed`), strips raw content fields, recursively redacts secrets, and normalizes home paths to `~`;
- stamps a `Privacy` audit trail.

A second, independent **egress** gate (`privacy/egress.py`) scrubs every prompt again inside `llm/client.py::chat` before any network send, so a gate bug still cannot leak.

**The clipboard is not captured.** The `CLIPBOARD` event type stays in the schema only so days recorded by older versions still load and can be forgotten.

## Sensitive-app denylist, on by default (`throughlog/privacy/app_policy.py`)

Window titles are the widest capture surface: a focus session is not path-gated, so it is saved whatever app produced it. That is deliberate (it is why `tl adopt` can reclaim untracked work), but a banking tab would land in the database scrubbed only for secrets. Gate **step 1b** *anonymizes, never drops*: a denied `FOCUS_SESSION`/`DEEP_WORK` keeps `duration_sec`/`ended`/`mode` plus a `private` marker and loses everything else. The day still adds up to all its hours, and a private stretch reads as "deliberately not recorded" instead of a gap.

- **Two axes, both required.** A bank is a *title* match under an ordinary `chrome.exe`; a password manager is a *process* match whose title says nothing. Process matching is exact on the stem (`.exe`/`.app` stripped), so `whatsapp-bridge.exe` is not caught by `whatsapp`; titles are substring.
- **Keep-list, not drop-list.** `anonymize_focus` lists what *survives* (`ANON_KEEP_KEYS`). A drop-list would fail open the day an adapter adds a new identifying key.
- **A denied *satellite* costs only itself** (`app_denied_satellite`). Anonymizing a whole session because a chat window was glimpsed behind it would destroy an hour of real detail.
- **The default is ON, unlike `DiffPolicy`.** The dataclass default is `enabled=False`, so `DEFAULT_APP_POLICY` does nothing and library callers and tests stay byte-identical, but `config.py::app_policy_from` defaults `privacy.deny_sensitive_apps` to **true**. A diff toggle that defaults off is a guarantee; a denylist that defaults off is a hole.
- **Precision over recall, and it fails open.** The shipped list rejects generic words ("chase", "signal", "credit card") that collide with engineering prose, and omits Slack/Discord/Teams/email as usually work. `privacy.app_denylist` is additive on both axes; a `-entry` removes a shipped term (a payments developer may work in such an app all day). User docs must keep saying **a denylist cannot be complete** and name `tl forget` as the mitigation.

- **A denied `LONG_RUN` is anonymized too** (`p12_denied_long_run`): its command line can say as much as a title.

## Titles outside tracked projects, and privacy mode (`throughlog/titles.py`, `throughlog/privacy/titles.py`)

A window that belongs to no tracked project keeps its title for 7 days (`KEEP_DAYS`), so it can still be linked to a project or suggested. After that only the app and the time remain. With `privacy.privacy_mode` on (off by default) such a title is never stored, and the ones already held are deleted. Neither rule touches `journal/`, and every control or text that promises deletion has to say so.

- **One rule, three users.** `privacy/titles.py::trim` is applied by the gate (step 4b, privacy mode), by the clean-up, and before a journal or prompt is built (`cli._drop_outside_titles`). Which windows are inside a project comes from `categorize.title_rule` over the current `projects.json`; it is never stored. `KEEP_KEYS` is a keep-list.
- **Each window is judged alone.** A private window in front of a project window loses its title even when the event is attributed to that project, and so does a private one behind project work.
- **`titles.clean` covers every copy**: old day files, the database and its temporary files (`Database.clean_up`), the overflow file, whether or not the database works, processed agent reports. It changes events and never removes one, so hours still add up. Lines in old day files are overwritten in place at the same length, so a crash halfway leaves the rest of the file as it was.
- **It runs** when capture starts, once a day, when the mode is switched on (`keep_clean`, the `titles` source), and in every `tl synthesize`. A failed run is tried again after 10 minutes.
- **An unreadable or vanished project list deletes no title**, because every title would look like one outside a project. A file whose `projects` key is missing or not a list counts as unreadable (`safejson.read_projects`); an explicit `"projects": []` means no projects. `data/titles_status.json` holds the reason; dashboard, tray and synthesis output show it. In privacy mode a new title is then not stored at all.
- **The switch** is `titles.switch`: one click in the tray and on the Overview (POST `/action/privacy`, CSRF-guarded). Both controls say before the click that saved titles are deleted and that written journals are not changed. `titles.Guard` checks the two files' stamps for every event, so a running recorder follows without a restart.
- **Project suggestions** read only the last 7 days, and nothing in privacy mode (`titles.suggestion_days`).
- **Limits.** Journals already written are not rewritten. Damaged lines are kept and counted. Those of the overflow files keep only their day once that day is over 7 days old (at once in privacy mode); one whose day cannot be told keeps its text. A title that only a model gave to a project still leaves the raw data after 7 days. Removing a project makes its old titles outside ones.

`tests/test_titles.py` plants a title, moves the clock 8 days and searches the raw bytes of every file. Keep it passing.

## Only tracked projects reach a cloud model

`llm/client.py::leaves_computer` decides; what counts as cloud is in [llm.md](llm.md). Every place that builds a prompt must keep to this:

| Prompt | What a cloud model may get |
|---|---|
| Categorization | only events that tie between tracked projects, with outside titles trimmed; the rest is `needs_review` |
| Entry, overview, daily | events attributed to a project, after `cli._drop_outside_titles` |
| Period summary, `tl ask` | sections of projects in `projects.json`; a shared file (daily, summaries) only when every `project_*` folder is tracked. `titles.for_cloud` first removes the "also: ..." lists and, from a raw window list, each title that `categorize.title_rule` does not know: a local model may have given that window to a project. The archive writes a title on one line, so a line break in it cannot look like a heading; in older archives a list ends only at a heading after an empty line. The files keep them |
| Init enrichment | only a project already registered; a dry run sends nothing |

When the project list cannot be read, summaries and `tl ask` send nothing and say so. A model on this computer has none of these limits. `tests/test_cloud_limits.py` looks for a planted title in every prompt.

## What is kept of a change (`diff_policy.py`, `diff_digest.py`)

| Level | Config | Default | What lands |
|---|---|---|---|
| nothing | none | none | path and action only; `diff`/`body` stripped |
| **structure** | `privacy.diff_digest` | **on** (`config.example.json`) | commits and first-party agent reports: `diff_digest` key with per-file `+N/-M`, symbol **names**, coarse kind. Never a code line |

- **A file save is recorded by path and time only.** Capture never reads the working tree's diff and starts no process per save; the digest comes from commits.
- **Diff text is never stored**, and there is no setting for it. `privacy.capture_diffs` from an older config is ignored and named once (`config.removed_settings_notice`). Sidecars an older version wrote under `data/diffs/` still age out and are swept by `tl forget`.
- **`diff_digest` can default on for one reason: it is derived after the scrub**, in the same per-file loop in `gate.py::_capture_diff`, so it can only describe text that survived the secrets denylist, PEM suppression, redactors and size cap. `privacy/diff_digest.py` emits only numbers, fixed kind tags, and identifiers from a name-only regex group; no code path copies a diff line, and a name that *changes* under `redactors.scrub` is dropped rather than emitted as a placeholder.
- `summarize_event` and the archive's "Files changed" both render it (`+34/-8: _post, _targets; code`), with `(+diff)` as the fallback for older events. The **archive** matters most: it is the fallback for every model failure and the permanent record once raw data ages out.
- `commit_body` and `diffstat` are separate switches. With `commit_body` on, full commit messages reach the prompt and the archive. A frozen `DiffPolicy` (`config.py::diff_policy_from`) goes through the one chokepoint (`bus` → `gate`); every field defaults `False` in the dataclass.

Invariants on this path:

- **First-party only.** `FILE_CHANGE`/`GIT_COMMIT` (`gate.py::_DIFF_AWARE_TYPES`) are first-party by construction: a local adapter produced them. For agent reports see below.
- **Three-layer ignore** (`diff_policy.py`): git's own `.gitignore` (free, since diffs come from commits); a hardcoded secrets-file denylist (`is_secret_file`, by basename, enforced even for *tracked* files); and user globs (`path_ignored`) from per-project `signals.ignore_globs` and `privacy.ignore_globs`. A multi-file diff is split per file (`split_diff_by_file`) and each part gated on its own, so a committed `.env` cannot ride along.
- **Transients are process-local.** `_`-prefixed payload keys are dropped by `schema.py::to_dict`/`to_json` **and** by `from_dict`, so a transient never serializes and an ingested report cannot inject one. That symmetry is what makes the namespace usable as a trust channel.
- **Never crash, never drop.** `scrub_diff` is fully guarded and degrades to "no diff" (binary, PEM block, oversized, non-string). `digest_diff`/`digest_file`/`render_digest` degrade to an empty digest, including on a malformed payload from an older store. The event itself is always saved.

## Agent reports: trust is split by transport (`sources/agent_ingest.py`, `gate.py`)

**A report is stored only when every folder it names is tracked** (gate step 1a, `_report_outside`; a remote address is compared with the projects' `git_remotes`). One that names no folder is judged by its absolute file paths. A refused report leaves nothing in the database, its overflow file or the processed reports, and listed files outside every project are removed from an accepted one. A malformed report that names no folder leaves only a stub with the reasons, never its text.

- **What is kept of a delivered file is what was stored, as the gate left it** (`_processed/`), with the event's id, so `forget` and retention find it. The delivered file is deleted. Copies kept by older versions are as the agent sent them; `titles.clean` takes each through today's gate (`gate.clean_report`) and never deletes one. One it cannot read is named and left. An id from a sender that is not usable as one (`gate.usable_id`), or holds a secret, is replaced.
- **A file is claimed before it is read** (renamed to `X.json.reading`). A claimed file that is still there was cut off, and the next pass reads it again. Nothing is stored twice, because a report without a usable id gets one worked out from the file's name, time and bytes.
- **One bad or locked file never holds up the others.** It is tried again on each pass. One that stays unreadable for `GIVE_UP_SEC` leaves one stub and moves to `agent_drop/_unreadable/`, unchanged: nothing cleans, searches or deletes it, so `tl forget` and `tl retention` name it. Only a file that cannot be read or parsed goes there (UTF-8 with or without a mark, UTF-16 and UTF-32 are read). When the copy cannot be kept, the file waits as `.reading`, and both commands name it too (`agent_ingest.left_over`); `_processed/` is made again when it is missing.
- **The gate also redacts key names and the source fields** (`_scrub_source`). In a session id only known kinds of secret are removed: it is random by design, and two sessions must stay two (`a12_secret_in_sender`).

`AGENT_REPORT` is the spoof surface, so the gate strips it. But a hook writing to a folder on this machine is not an anonymous stranger, and overseeing agents is one of the journal's three purposes. Transport is the only trust boundary here that can actually be observed.

- **The local drop folder is first-party** and gets the same body and digest retention as a local commit (`ingest_drop_folder(..., first_party=True)`, the default). It stays a parameter because the folder is configurable and a network share is a different transport behind a filesystem path. **Anything else is untrusted** and fully stripped: `ingest_report` defaults to `False`, so a caller that never thought about transport gets the safe answer. There is no network ingest.
- **The flag rides a transient, and that is the whole safety argument.** `gate.FIRST_PARTY_KEY` (`_first_party`) is set by ingest *after* `from_dict`, which drops every `_` key, so a sender cannot ship one; the gate pops it at step 0, so it is never saved. Never re-implement this with an ordinary payload field, a `source.adapter` string or a client IP: all three are controlled by the sender.
- **Both halves are required.** A report demoted to `low_trust` (unknown identity, far-future timestamp, wrong source kind) is *not* upgraded even from the drop folder. Being wrong here costs retained content; being cautious costs a digest.
- **The gate's own claims are never the sender's** (`_GATE_DERIVED_KEYS`, step 2b). `diff_digest`/`diff_ref`/`diff_lines`/`diff_truncated` are discarded from every agent report *before* step 3a, first-party or not. A first-party report gets a genuine digest derived from a diff this gate scrubbed; an untrusted one gets none. It is unconditional and up front because a digest sent with no `diff` would otherwise pass untouched (this was a real gap).
- **`first_party` is permission, not a bypass.** It only widens `_DIFF_AWARE_TYPES`; everything still runs under `policy.diff_aware`, so with `DEFAULT_POLICY` a local report is stripped like a remote one. Audit codes `agent_local_transport` and `agent_claim_discarded` show both decisions in `--audit`; the first is deliberately *not* named after the transient, or grepping the store for the marker would match every upgraded report. `tests/test_agent_trust.py` and `sim/scenarios/p6_*`/`p7_*` are the same report, trusted and untrusted.

## `tl forget` (`throughlog/forget.py`)

The gate only looks forward; `forget` is the only way to change your mind afterwards. Selection is pure (`matches`/`select_events` over saved dicts). A thin driver plans (`plan_forget`, reads only), previews (`format_plan`), then rewrites (`apply_forget`, temp file + `replace`).

- **Empty criteria select nothing, at three layers.** `matches` returns False, and `plan_forget`/`apply_forget` return early; `cmd_forget` also exits 2. A bare `tl forget` must never mean "delete everything", and there is no undo.
- **Never widen the match by accident.** An event whose timestamp will not parse is *not* matched by a time window; an unparseable JSON line is kept. `--title` deliberately searches **every** string in the payload, because someone erasing a client name wants it gone from titles, paths, commit messages and narration: over-matching costs detail, under-matching leaves it on disk. `--app` walks process-like keys at any depth, so a denied *satellite* is reachable.
- **`--date` is a file filter, not an event predicate** (`Criteria.has_event_predicate`). Date only means the whole day; a date plus anything else means the matching events within it.
- **Criteria are re-evaluated at apply time, not replayed as ids.** Ids are not unique in the log (de-dup happens at `reconcile()`), so the plan's ids could name the wrong copy.
- **It removes from every copy**: an old day file, the database, the overflow file (also when the database is damaged), processed agent reports and old sidecars. A match in one copy of an event removes the other. Forgetting a period removes every save span that touches it, and `saves`/`last_event` follow. `tests/test_forget_store.py::NothingLeftBehind` searches the raw bytes of every file for a planted phrase; keep it passing.
- **`_referenced_diffs` returns `None`, not `set()`, when a day file or the database is unreadable, or there is nothing at all to look in** (a database that went missing). An empty set reads as "nothing is referenced" and would delete every sidecar. The caller skips the sweep and records it.
- **Damaged lines that waited for the database cannot be searched** (`data/throughlog.db.waiting.damaged`). `forget` says so and names the file, for the owner to delete. Forgetting whole days, with nothing else asked, removes the lines that name such a day.
- **While the database cannot be used, nothing is marked as forgotten**: the marks live there. The event goes from every file that can be read, but the same event delivered once more would be accepted. The error names the database; run `forget` again when it works, for what is in it.
- **Running it again finishes an interrupted one.** Processed agent reports are counted in the preview, and with any filter the clean-up and sweeps run even when nothing matches (`finish_forget`). Capture may write while it runs, so each day is read again until nothing matches; a day where that never happens (after `_MAX_ROUNDS`) is reported as an error.
- **`journal/` is not rewritten**, and `format_outcome` says so with the exact `synthesize --date` follow-up. Silently leaving the text in `archive.md` would be a false assurance. A day that can only be read in part is not written again by an ordinary run, so for such a day the output says the text is **not** forgotten in the journal, gives the `synthesize --date D --rebuild-partial` command, and `tl forget` exits 1.
- **Files it never opens are named** (`_not_searched`): reports nobody could read, and old copies of events in the data folder (`importer.old_copies`, such as `*.jsonl.bak`).
- **A save made in the moment `forget` ends can still arrive up to 2 seconds later**: capture writes saves in groups (`GROUP_SEC`). It is new work, not something `forget` missed.

## Retention: `data/` ages out, `journal/` never does (`throughlog/retention.py`)

Captured events and old sidecars are the most sensitive data held and the least valuable to keep, because everything durable is already in `journal/`. Config block `retention`: `enabled`, `raw_days` (90), `sidecar_days` (90).

- **Report first, always.** `plan_retention` reads; `apply_retention` deletes *the plan it is handed* and never re-derives it, because the user confirmed that printed list. `tl retention` reports by default, `--purge` alone refuses, `--status` wins if both are passed. A day whose size changed after the plan was made is left alone. A day whose deletion was cut off is smaller than its journal section says; that alone does not hold it back (`purged.same_attempt`).
- **Automatic deletion needs one recorded consent**: `retention.auto_delete_agreed` holds the time it was given (`--allow-auto`, or the box in Settings). Only a real time counts; `true` or junk is not consent. With it, a bare `tl synthesize` deletes; a narrower run never does; without it the run only reports.
- **Never purge a day the journal has not absorbed.** Every project with work that day must have its `## YYYY-MM-DD` section in its *own* `archive.md`; which project an event belongs to is recomputed from `projects.json`. Work in no project is counted per type in `journal/unassigned.md` (no captured text) before the day is deleted. A day is **held back with its reason** when a section is missing, no run covered it, it changed since the journal was written, this is not the database the journal was written from, a record is damaged, or a file, the database or the project list could not be read.
- **The archive is the right oracle and `.synth_state.json` is not.** The archive is written on every run before any model call and is what retention protects. The state file only records which days were *entried*, is discarded by `--redo`, and says nothing about what the journal on disk holds.
- **A missing written entry holds a day back from automatic deletion**, with the projects named: failed, pending, not recorded, or never asked for while a model is configured. `tl retention --purge` may still take such a day, but its report warns first that the entry can then never be written. With entries switched off none is owed. An unreadable `day_status.json` holds every day, in both modes.
- **Deleted days are written down before anything is deleted** (`throughlog/purged.py`): two copies, `journal/purged_days.json` and `journal/purged_days.copy.json`, with no captured text. Ask only through `purged.days(journal_dir)`. It raises `Unknown` when a list exists but no copy can be read: then nothing is deleted, and no old day may be imported or replaced.
- **After deletion the journal is that day's only record.** For each project that had a section then, a run keeps its archive section, entry and shape, adds what arrives later under `### Records that arrived later`, and asks for no entry. `tl adopt` skips commits the journal already lists for such a day.
- **Every ambiguity resolves toward keeping data.** `raw_days` of `0`, negative or junk disables ageing; a filename that is not `YYYYMMDD` is never a candidate; an unreadable day is held; `_referenced_diffs` returning `None` suppresses orphan collection.
- **Sidecars go on age or orphanhood**, whichever comes first, but never one that a held day still names.
- **A processed report goes with its day**, found by its event's id or, for a copy without one, by its own time in `purged.days()`. A copy left from a day deleted earlier goes on the next run that may delete. It stays when its day cannot be told, when the list of deleted days cannot be read, or when its day holds events again.
- **It removes from every copy**, like `forget`: database first, then an old day file, then the day's processed agent reports. The overflow file is held while a day goes and lets go of the day's events only when the deletion ended well. After a crash in between they come back as records that arrived later.
- **The nightly clean-up lives in `cli.cmd_synthesize`, not `nightly.py`.** Every scheduled route (in-process timer, schtasks, tray) goes through that command, seconds after the archive sections that make ageing safe were written. `retention_notice` returns `None` on a quiet day on purpose: a line printed every night is not read on the night it matters. When every old day is held back, it is one line with the reason (`held_notice`): one damaged line can hold back all of them.

## Importing old days

`tl import` (`throughlog/importer.py`) reads files written under older rules, so today's rules apply to every line again.

- **Scrubbed again** (`gate.rescrub`): secrets, home paths, stored content, the app denylist; clipboard events are refused. Today's allowlist is not applied, so a folder no longer tracked keeps its past.
- **Titles outside projects** older than 7 days, or any age in privacy mode, are not imported (`titles.py`, the same rule as the daily clean-up). The time and the app are.
- **Forgotten events do not come back.** `forget` on an imported day empties the lines in the old file without moving the others, because readers continue from a position in it. An event without an id is found by the id the import gave it (`store.line_id`).
- **Deleted days are skipped** (`purged.days`). On `Unknown` nothing is imported. Days an older version deleted without noting it are listed by `tl import --purged-days` and noted only after a yes. It refuses while the database is missing or lost days the journal was written from (`daystatus.lost_days`): a lost day would look like a deleted one.
- **The way back follows the same rules.** `tl import --export` takes lines from old files too: they are scrubbed again, old titles outside projects stay out, and forgotten events and deleted days do not return. File saves that were counted but are no longer in the database are left out too, because they may have been forgotten. A day whose old file still holds such saves, or that was deleted while its old file is still there, is named with the advice to take that file out of `data/events` before starting the older version. The files it writes are the owner's copy: no clean-up reaches them.
- **A day that could not be read in full is kept by retention**, and `forget` says that it saw only part of it (`Captured.incomplete`, `problem`).
- **Old day files and old backups under `data/` stay** until the owner asks: `tl import --old-files` lists them, `--delete-old-files` asks for a typed yes, which `--yes` does not replace. Each file is compared with the database again right before it goes, and a file with lines nobody could read is named as such in the question. Until then the old files still hold the older titles and text.

## The data inventory (`throughlog/privacy/inventory.py`)

`gate.py --audit` answers "would any of this leak?"; the inventory answers "what is in there at all?". `observe`/`scan_events_dir` fold saved events into an `Inventory` (events, days, per-type counts, **which payload keys are present and how often**, redaction histogram). `render_text` (the `--audit` tail) and `rows` (`server.capture_inventory_html`, the Settings card) render it. `KEY_MEANING` explains each key in plain words, because "`anchor: 412`" answers nobody's question.

- **Key names only, never values.** No code path here can emit a title, path or commit message, so the disclosure page cannot itself leak. `tests/test_inventory.py::test_no_value_is_ever_recorded` and `::SettingsCard.test_the_card_shows_field_names_and_never_values` assert it; keep them passing. The leak check follows the same rule: it names the kind of problem, the event type and the key, never a sample (`tests/test_store_readers.py`).
- **Presence, not schema.** Counting what is *really* on disk is the point: a schema-derived list would miss both a key the gate failed to strip and a documented key nothing emits. `SHOULD_NEVER_PERSIST` names the red flags (`diff`, `content`, `text`, …), so a hit is surfaced as a bug.
- **Empty is not collection.** A key that is `None`/`""`/`[]`/`{}` is not counted, or every optional field reads as always captured. Zero and `False` *do* count: `duration_sec: 0` is a recorded fact.
- **An unexplained key is shown, never hidden**, with an empty meaning column. Omitting it is exactly the failure this feature exists to prevent.

## Privacy settings on the Settings page (`throughlog/appconfig.py`)

`update_privacy` also writes `deny_sensitive_apps`/`app_denylist`; `update_retention` (`ALLOWED_RETENTION`) writes the retention window.

- **`update_retention` validates; `retention.policy_from` forgives.** They are not redundant. `policy_from` reads whatever is on disk unattended and resolves junk *toward keeping data*. A settings write is a person stating an intention, so `"ninety"` or a negative is refused with a message instead of silently disabling ageing. `0` is accepted and means off, as on disk.
- **An empty denylist box is a real edit.** `update_config_section` skips `None` (a blank API-key box means "leave it"), but the form always sends a list, so clearing the box means "just the shipped defaults".
