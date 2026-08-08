<p align="center">
  <img src="assets/banner_journal.png" alt="ThroughLog - the self-writing interactive journal for your workday, and your AI agents" width="920">
</p>

**The self-writing interactive journal for your work — and your AI agents. Private by construction, local by default.**

A self-writing interactive journal that silently observes your day — *and records what your AI agents did* — and distills it into per-project narrative journals using a local (or cloud) LLM. Zero manual logging. Nothing leaves your machine unless it has passed the privacy gate, and the optional cloud relay is self-hostable.

## Quickstart (30 seconds, no key)

```bash
git clone https://github.com/naorzadok/throughlog && cd throughlog
pip install -e .            # pure stdlib core — no heavy deps
python -m throughlog.cli demo      # builds a synthetic day + opens the dashboard
```

`tl demo` needs no config, no API key, and nothing captured: it generates a small, fully synthetic workday — two projects **plus a Claude Code AI-agent thread** — runs the real pipeline over it, and opens the local dashboard so you can see exactly what the tool produces. Then point it at your own work with `tl init` + `tl capture`.

**Or just run `tl setup`** — one guided, approval-gated command that walks you through the whole thing (install the agent hooks, discover your projects, set an LLM key, turn on nightly synthesis + capture-at-logon, and launch the app), one opt-in step at a time. Installing via an AI agent? It reads [`AGENTS.md`](AGENTS.md) and asks you about each step. `tl setup --plan` prints what it would do and changes nothing.

### The app: `tl up`

For everyday use there's a single command that **starts capture and opens the dashboard together** — the dashboard is the app:

```bash
python -m throughlog.cli up          # start recording + open the control panel at http://127.0.0.1:8799
```

Not a developer? Run the one-step bootstrap instead — it checks Python, sets up a venv, installs everything, seeds your config, and launches the app:

```powershell
powershell -ExecutionPolicy Bypass -File scripts\bootstrap.ps1   # Windows  (add -Shortcut for a desktop icon)
```
```bash
./scripts/bootstrap.sh                                            # macOS / Linux
```

`python -m throughlog.cli shortcut create` adds a double-clickable desktop + Start-menu launcher (Windows). The dashboard is a **local control panel** — everything is on `127.0.0.1`, nothing is exposed to the network:

- **Settings** — paste your LLM API key (write-only — never shown back), pick the model and **reasoning effort** (Default/Low/Medium/High — applied only by models that support thinking, ignored otherwise), flip privacy toggles, and **add projects**: add one folder, or **scan a folder for git repos** and add them all at once. Adding folders widens what's observed, so the UI shows you exactly which directories become observable and asks you to confirm first. Power users can still hand-edit `config.json` / `projects.json`; the UI writes the same files (merge-only, atomic).
- **Automation** — set-and-forget toggles, **no admin rights needed**: **Start capturing at logon** (on Windows this drops a launcher in your Startup folder — *not* a scheduled task, so there's no "Access is denied") and **Synthesize the journal every night** at a time you pick. Nightly runs *inside the always-on app*, so it just needs the app to be running — which it is, once start-at-logon is on.
- **Ask your journal** — a search box over your journal (the `tl ask` Q&A, in the browser). Works without a key (shows the matching journal sections); with a key it answers in prose, grounded strictly in your gated journal.
- **Time per project** — a per-day chart of where your focus time went.
- **Controls** — Pause/Resume capture, "Synthesize now", and **Quit app** (a clean stop even when the app was launched hidden with no console), without leaving the page.

**One engine, three front-ends.** `tl capture` (terminal), `tl tray` (tray icon), and `tl up` (dashboard) all run the *same* recorder and write the *same* status file — so the dashboard's **Recording** badge is always truthful no matter which one started it. You do **not** need the tray to record; if `tl up` shows *Recording*, it's recording. `tl up` is single-instance and won't start a second recorder: launch it twice and the second just opens the browser to the running one; if capture is already running via the tray, `tl up` serves the dashboard over it instead of double-recording.

**Run it detached (no terminal).** Turn on *Start capturing at logon* (or run `tl autostart enable`), or use `tl shortcut create` for a double-click icon. Both launch via `pythonw.exe` (`tl up --no-browser`), so there's no console window — the only window is your browser tab. Stop it any time with **Quit app** on the dashboard (or the tray's Quit). Add `--tray` to autostart if you'd rather have a visible tray icon than a hidden background process.

---

## Architecture

The whole product lives in one clean package, `throughlog/` — a pure-stdlib analysis core (no runtime deps), with optional capture adapters and integrations layered on top.

### Principles

- **Source-agnostic event timeline.** Every signal source (window focus, fs/git, narration/clipboard, autonomous agents) emits into one normalized v2 schema (`throughlog/schema.py`). Focus is just one adapter — the system keeps working when the OS is blind (opaque apps, remote sessions, AI-agent work).
- **Privacy is a deterministic gate.** `throughlog/privacy/` redacts *before anything is persisted* and re-checks *before any LLM egress*. Redaction never depends on the LLM. Only allow-listed directories are observed; clipboard is typed/summarized, never stored raw, and its optional scrubbed excerpt is kept only for copies made inside a tracked project; home paths are normalized to `~`.
- **You get to know what changed without the tool keeping your code.** These are different questions, so they are different switches. By default the journal records the *structure* of a change — `client.py (+34/-8: _post, _targets; code)`: line counts, the names of the functions you touched, and a coarse kind. Never a line of code, in either the log or a prompt. Keeping the scrubbed diff **text** is separate and stays off (`privacy.capture_diffs`), landing in a purgeable sidecar (`data/diffs/`) that **never** syncs. The summary is safe to have on because it is derived *after* scrubbing, so it can only ever describe text that already survived a three-layer ignore system — your repo's `.gitignore`, a hardcoded secrets-file denylist (`.env`, `*.key`, …) enforced even for tracked files, and your own globs (`signals.ignore_globs` / a repo-root `.tlignore`) — plus the secret redactors. A commit that touches `.env` alongside real source is summarized as the source file alone. `python -m throughlog.privacy.gate --audit <events> --diffs data/diffs` proves nothing would leak.
- **Private apps become anonymous time blocks.** A window title is captured whatever app it came from — that is what makes untracked work recoverable, but it also means a banking tab or a WhatsApp thread would land in the log. A shipped denylist (banking & finance, messaging, password managers, health & private browsing) strips those sessions down to **duration only**: the day still adds up to its real hours, but nothing identifying is kept. Extend it with `privacy.app_denylist` (prefix an entry with `-` to drop a shipped one), or turn it off with `privacy.deny_sensitive_apps: false`. **A denylist fails open** — an app nobody listed is recorded normally, which is why `tl forget` exists.
- **You can change your mind afterwards.** The gate only decides what may reach disk, which is no help once something is already there. `tl forget --last 1h` / `--app whatsapp` / `--title acmecorp` / `--date 20260807` removes captured events for good, sweeping any orphaned diff sidecar with them. It always prints exactly what it matched and waits for a yes; a `tl forget` with no filters is refused rather than read as "everything". It rewrites `data/`, not `journal/` — so it tells you which days to re-synthesize.
- **The raw capture store ages out; the journal does not.** `data/events/` and `data/diffs/` hold the most sensitive and least useful things the tool has — raw window titles, per-file paths — long after `journal/` has distilled them. They expire at 90 days (`retention` in `config.json`); the deterministic `archive.md` keeps the facts forever. Nothing is ever deleted silently: the nightly run only *reports*, `tl retention --status` only reports, and an actual purge needs `--purge --yes`. A day the journal has no archive section for is held back and named rather than purged — so this compacts history, it never loses it.
- **"What do you have on me?" is answerable in one command.** `python -m throughlog.privacy.gate --audit <events>` now prints a **data inventory** beside the leak check: every event type in the store, which payload fields are present, and how often — **field names only, never their values**. It is measured from the store rather than derived from the schema, so it can catch the one thing a documentation-shaped answer never could: a field the gate was supposed to strip. The dashboard's Settings page renders the same inventory, next to editable controls for the denylist and the retention window.
- **A strict determinism boundary.** Everything is deterministic, stdlib-only, and simulator-tested **except two places**: Phase 1 categorization of genuinely ambiguous intent, and Phase 2 overview/exec-summary prose.
- **Robust to weak/free models.** The LLM client (`throughlog/llm/client.py`) is a stdlib-`urllib` OpenAI-compatible client (OpenRouter free model by default) with retries, tolerant JSON recovery, and a hard rule: any LLM failure becomes `needs_review` — events are never dropped or the run crashed.

### Pipeline

```
sources/ (adapters) ─► privacy/gate ─► timeline (reconcile) ─► data/events/*.jsonl
                                                                      │
   Phase 1  throughlog/categorize.py  signal stack (deterministic), LLM only for ambiguity
                                                                      │
   Phase 2  throughlog/synthesize.py  archive (deterministic) + overview + entries + daily + exec summary (LLM)
```

### The product surface

| Command | What it does |
| --- | --- |
| `tl setup` | **Guided, approval-gated onboarding**: hooks → projects → LLM key → nightly → capture-at-logon → launch, one opt-in step at a time. `--plan` previews it read-only; the flow an AI agent follows via [`AGENTS.md`](AGENTS.md). |
| `tl up` | **The app**: start live capture *and* open the dashboard/control panel in one command. Settings, Ask, time-per-project chart, pause/synthesize controls — all in the browser. |
| `tl demo` | Zero-config guided tour: generate a synthetic demo day (no key) and open the dashboard on it. The fastest way to see what the tool produces. |
| `tl init [root]` | Auto-discover git repos under a root into a ready-to-edit `projects.json` (paths, git remotes, inferred keywords) — clone to first journal in under 2 minutes. |
| `tl suggest` | Name folders you clearly worked in that no project covers — read from events already on disk, so untracked work gets noticed instead of silently dropped. |
| `tl adopt --path DIR` | **Track a project after the fact and get its history back**: replay its git commits, then re-synthesize the affected days so focus time already captured gets attributed. |
| `tl retention` | Report what raw capture data has aged past the 90-day window (and what it would free). Reports by default; deleting needs `--purge --yes`. `journal/` is never purged. |
| `tl forget` | **Change your mind after the fact**: permanently remove already-captured events by time window (`--last 1h`, `--since 14:00`, `--date`), by app, by any text in the payload, or by project. Always previews what it will delete and asks before touching anything. |
| `tl serve` | A stdlib local **dashboard** over the journal: overview, per-project pages, reconciled timeline, live-capture status. (`tl up` = this + capture + write access.) |
| `tl shortcut create` | Create a double-clickable desktop + Start-menu launcher for `tl up` (Windows). |
| `tl capture` / `tray` | Live capture supervisor (Windows/macOS/Linux), optionally behind a tray icon. |
| `tl synthesize` | Turn a captured thin-log into per-project journals + daily + executive summary. |
| `tl report [--slack\|--github OWNER/REPO#N]` | Push the daily standup / weekly summary to stdout, a Slack webhook, or a GitHub issue/PR comment. |
| `tl pull --github` | Pull tracked repos' commits / PRs / CI — including **bot/agent-authored** PRs — as events, so cloud work that never touched this machine shows up. |
| `tl relay` / `tl sync` | Run a self-hostable, multi-account **cloud relay** (cloud agents report in) and opt-in, gated-only **sync** across devices. |
| `tl autostart` / `schedule` | Capture at login (no admin — Startup folder on Windows; launchd/cron elsewhere) + nightly synthesis. |

**Agent-native.** Any AI agent — local or in the cloud — writes itself into your journal with one POST. See [`integrations/`](integrations/) for the documented report contract, a Python/JS SDK (`throughlog.agent_sdk`), and a drop-in **Claude Code hook**: "add one hook and Claude Code writes itself into your work journal," trust-classified and attributed to the right project.

### Run the analysis pipeline

The core pipeline (categorize + synthesize) is **pure stdlib** — no install needed to run it over already-captured events:

```bash
# The built-in demo day (synthetic, ships in-source) — no key, no capture needed:
python -m throughlog.cli synthesize --replay --no-llm     # deterministic only (offline); falls back to the demo day
python -m throughlog.cli demo                             # same data, but also opens the dashboard

# A specific captured day or an explicit thin-log file:
python -m throughlog.cli synthesize --date 20260506
python -m throughlog.cli synthesize --events path/to/log.jsonl
```

Output lands in `journal/` (override with `--journal-dir DIR`) as a three-tier per-project journal: `archive.md` (deterministic, always written) → `entries/<period>.md` (LLM, append-by-day, detail-preserving — the opt-in detailed entries, on by default; `--no-entries` to skip; grouped monthly `<YYYY-MM>` or weekly `<YYYY-Www>` per `synthesis.entry_period`) → `overview.md` (LLM living doc, high-level), plus `daily.md`, `executive_summary.md`, and an optional cross-project weekly/monthly retrospective in `summaries/<period>.md` (`synthesis.summary_cadence`, or build one on demand with `tl summarize --week|--month`).

### Capture a real workday (live)

Live capture needs the OS adapters' optional dependencies:

```bash
pip install -e .[capture]        # psutil, watchdog, pyperclip, keyboard, uiautomation
python -m throughlog.cli capture        # start the supervisor; Ctrl+C to stop
python -m throughlog.cli capture --no-clipboard --no-agents --no-git --no-shell
```

The **supervisor** (`throughlog/capture.py`) runs every source adapter concurrently — focus sessionization, process/`LONG_RUN` monitoring, the allowlist-scoped fs/git watcher, the local commit watcher, the terminal-command watcher, clipboard, and the agent drop-folder — each in its own thread, all feeding **one thread-safe emitter** so the privacy gate still runs on every event before it is persisted to `data/events/YYYYMMDD.jsonl`. It writes a heartbeat to `data/daemon_status.json`, shuts down cleanly on Ctrl+C/SIGTERM (each source flushes its in-flight session), and never lets one failing source take the others down. Optional hotkeys: `ctrl+shift+m` whisper note, `ctrl+shift+p` privacy pause. Only allow-listed project directories are watched, and the tool's own `data/`/`journal/` are excluded so it never captures itself.

**Your local commits are part of the record.** Every 30 seconds the watcher polls the tracked repos for commits you have actually made and files each one as a `GIT_COMMIT` — subject, author, files, and the same structural digest of the patch that file changes get. It needs no remote: a repo you have never pushed is recorded exactly like one you have. Turning it on widens nothing — the commit goes through the same gate, so a repo outside the allowlist is dropped whole — and it is not a backfill either: a repo the watcher meets for the first time starts at *now*, because importing history you did not ask for would scatter old work across today. Reclaiming history is `tl adopt`'s job, and a commit found both ways is one entry, not two. `--no-git` (or `capture.enable_git: false`) turns it off; `capture.git_poll_sec` changes the interval.

**And so is what you ran in the terminal.** A day spent chasing a failing test used to read as a day of editing files, because the edits were the only part that left a trace — the sole command the journal ever recorded was a `LONG_RUN` (30+ minutes at 50% CPU with nobody at the keyboard). Now every command started from a shell **in a tracked project folder** is filed as a `SHELL_COMMAND` with its tool, its measured duration, and how many times you repeated it: `pytest ×23, 14m`, `alembic upgrade head`, `npm run build, 6m`.

It watches *processes*, not shell history, and that is the privacy decision rather than an implementation detail: a history file has the command but no working directory, so gating it would mean capturing everything first and sorting it out afterwards. A process knows where it started, so a command is judged by the same allowlist boundary that governs file changes — one run in a personal folder is dropped by the same code that drops a file there. The command line goes through the secret redactors like everything else, so a token in an argument does not reach disk. Navigation (`ls`, `cd`, `clear`) never becomes an event at all, and an edit→test loop folds into one entry with a count instead of forty. The honest cost: a command that finishes faster than the 2-second poll is never seen. `--no-shell` (or `capture.enable_shell: false`) turns it off; `capture.shell_poll_sec` and `capture.shell_coalesce_sec` tune the resolution and the fold window.

**Your own agents get more credit than strangers do.** An agent report is the one signal that arrives from *outside*, so it is the one thing a stranger could forge — which is why every report used to be stripped down to its own summary. But that punished the wrong sender: a Claude Code hook writing to a folder on your machine is not a stranger, and treating it like one is what made agent work the thinnest part of the journal. The trust boundary is now the **transport**. A report read from the local drop folder can keep a commit body and a structural digest, exactly like a commit you made yourself. A report that arrived over the network — the HTTP endpoint, the relay, device sync — is stripped as before.

The line is drawn where a sender cannot reach it. Nothing in the report decides which side it lands on: the ingest path marks the transport in a channel that provably cannot survive being written to JSON, so a report that *claims* to be local simply is not. And a digest is a claim the gate makes about text it scrubbed itself, never one it accepts: whatever a report arrives with is discarded either way, and only a first-party one gets a real digest back.

**What you copy, only where you work.** Every other signal here has a boundary built into it — a file has a path, a commit has a repo, a command has a directory, and each one is checked against your tracked folders. The clipboard has none: it is one global buffer that every app on the machine writes to. So the scrubbed excerpt of what you copied is kept **only when the copy was made with a tracked project in front of you**. A snippet copied out of your editor is recorded; the account number you copied from a banking tab is not — that one is still counted as "some text was copied", and nothing else. This is the gap the denylist could not close on its own: it anonymizes the bank window's *title*, and the copy would have sailed straight past it.

Where you were is worked out from the focused window — a path in its title, or the folder name of a project you track — and if that cannot be answered confidently, the answer is *no preview*, never *any preview*. Nothing about the guess grants anything either: the window is only ever asked where you were, and the same allowlist that gates your files decides whether that counts. Turn it off entirely with `privacy.clipboard_preview: false`, and `privacy.clipboard_preview_chars` caps how much is ever kept.

**Half your day is not code, and the journal now says so.** An hour on a call used to arrive as an unnamed block — a window belonging to `zoom.exe` with no file in it and nothing to say about it — and an afternoon of reviewing someone else's pull requests looked exactly like an afternoon of idle browsing. Both were captured the whole time; neither could be named. Meetings, code review and document work are now recognized for what they are, and the archive can finally answer *"how much of Tuesday was actually meetings?"* with a number: `meeting: 3h 10m, review: 25m`.

None of that is new collection — it is read out of the window titles already on disk, at the moment the journal is written. Which means it costs nothing at capture, it applies to **every day you have already recorded** rather than only to days from here on, and when the rules get better your old days get better with them. It also means it can see only what the gate already allowed: a stretch you spent in a denylisted app has no title left to read, so it stays anonymous *and* stays out of every total. Where you were is recorded as a **site, never an address** — `github.com`, not the page you had open — because the host says which tool you were in and the rest of the URL says which invoice, which ticket, which search.

A typical day is then: `capture` runs all day → `synthesize` (e.g. nightly) turns the captured thin-log into journals.

### Worked somewhere you never set up? Adopt it later

Only tracked project folders are observable, so work in a folder you never registered looks lost. Most of it is not — the privacy allowlist gates *file* signals, not the whole timeline, so the record of your attention survives with nothing to attribute it to.

```bash
python -m throughlog.cli suggest                      # folders with real work but no project
python -m throughlog.cli adopt --path ~/dev/newapp    # register it, then reclaim what survives
```

`suggest` reads only events already on disk — it surfaces work, it never widens capture. `adopt` registers the folder (the same guarded write the dashboard does), replays that repo's git commits from the last 90 days through the real privacy gate, and re-synthesizes the days it touched. Attribution is recomputed from `projects.json` on **every** synthesize run and never frozen to disk, which is why yesterday's focus sessions simply attribute themselves once the project exists.

The dashboard does the same thing: Settings shows a **"Worked on, but not tracked"** card with a one-click adopt, which still goes through the confirm-before-widening step.

What comes back, and what does not:

| Signal | Recoverable after adoption? |
| --- | --- |
| Focus sessions, deep work, active file, narration, clipboard, long-runs | **Yes, fully** — captured all along, just unattributed |
| Git commits | **Yes, fully** — git is the durable store; they are replayed (and captured live from here on) |
| Working-tree file changes | **No** — never observed, because the folder was outside the allowlist |
| Uncommitted diffs | **No** (committed ones return with the commits) |

Re-running `adopt` is safe: commits carry a deterministic id, so a second run recovers nothing new instead of duplicating history. Adding a project while capture is running takes effect on the next heartbeat — no restart needed.

### Run it hands-free (tray + autostart + nightly schedule)

```bash
python -m throughlog.cli tray               # capture behind a tray icon (pause/whisper/synthesize/quit)
python -m throughlog.cli autostart enable   # start capture automatically at every logon  (add --tray)
python -m throughlog.cli schedule  enable --time 22:30   # run synthesis nightly at 22:30
python -m throughlog.cli autostart disable  # remove the logon task
python -m throughlog.cli schedule  disable  # remove the nightly task
```

On Windows, **`autostart`** installs a per-user **Startup-folder launcher** (no admin rights — `schtasks /Create` needs elevation, which is why the old Task-Scheduler path failed with "Access is denied"); on macOS/Linux it uses launchd/cron (also per-user). **`schedule`** still registers a Task Scheduler / launchd / cron job for synthesis-while-nothing-is-open *(needs admin on Windows)* — the no-admin alternative is the in-app nightly timer (the Automation toggle in the dashboard, or `schedule.synthesize_at` in `config.json`), which `tl up` runs while it's open. The tray icon is green while recording, amber while paused. See [`instructions.md`](instructions.md) for a full from-scratch walkthrough.

### Configure the LLM

Copy `config.example.json` to `config.json` (gitignored) and set your key — either inline in `llm.api_key`, or via the `OPENROUTER_API_KEY` environment variable (the inline key wins if both are set). Get a free key at [openrouter.ai](https://openrouter.ai/). The default model `nvidia/nemotron-3-super-120b-a12b:free` is free-tier. Optionally set `llm.reasoning_effort` (`low`/`medium`/`high`; empty = provider default) to turn up thinking on models that support it — it's sent as OpenRouter's unified `reasoning` param and safely ignored by models that don't.

### Run it fully locally (no key, no egress)

The LLM client is OpenAI-compatible, so it can point at a model running **on your own machine** — closing the last egress path (nothing leaves the box) and removing keys and rate limits. Two on-ramps, both configured from the dashboard **Settings → Local model** card (pick a detected model, download one, test the connection) or the CLI:

```bash
# Option A — Ollama (easiest): install Ollama, then
ollama pull qwen2.5:3b
# then set llm.mode="local", llm.local_endpoint="http://127.0.0.1:11434", llm.local_model="qwen2.5:3b"

# Option B — bundled, self-contained (no extra app)
pip install -e ".[local]"                       # llama-cpp-python[server] + a stdlib GGUF downloader
#   No C/C++ compiler (e.g. stock Windows)? Grab a prebuilt CPU wheel instead of compiling:
#   pip install -e ".[local]" --extra-index-url https://abetlen.github.io/llama-cpp-python/whl/cpu
#   (CUDA/Metal wheels: swap `cpu` for `cu124` / `metal` — see the llama-cpp-python install docs.)
tl local list                                   # the curated shortlist (★ = recommended)
tl local pull                                   # the default pick, ~1.1 GB into ~/.throughlog/models
tl local serve --use                            # serve it + point config at it
tl local status                                 # is it up, on what port, with what context window
python -m throughlog.llm.client --smoke         # a realistically-sized prompt, not a "pong"
```

**`llm.mode` decides where prompts may go, and it is enforced, not advisory:**

| mode | behaviour |
|---|---|
| `cloud` (default) | cloud only — unchanged from before local existed |
| `local` | **only** a loopback endpoint is ever contacted. A resolvable API key and a `model_fallback` in your config are deliberately ignored, a non-loopback `local_endpoint` is rejected at config load, and the client refuses the send even if a routing bug produced one. No prompt leaves the machine. |
| `hybrid` | local primary, cloud fallback — you have to *ask* for it, because it means prompts can reach your cloud provider whenever the local model is down |

Any GGUF works, including models released later: `tl local pull hf.co/<org>/<repo>[:Q4_K_M]`.

**On model choice, honestly:** for this workload the bottleneck is *prompt* throughput, not generation, and the prebuilt no-compiler CPU wheel is an untuned generic build. Measured on a 12-thread AVX2 laptop with no GPU, one detailed-entry call takes **~3.8 min with qwen2.5-1.5b** and **~12.7 min with Nemotron-3-Nano-4B** (whose hybrid Mamba/SSM layers that build handles worst). So the default is the small one, and local synthesis is realistic as a **nightly batch** job rather than something you sit and wait for — `tl ask` in particular stays much nicer on cloud. With a GPU or a compiled llama.cpp, take the biggest model that fits and ignore that ordering.

Set expectations on *quality* too. At Q4 on a CPU, a 1.5B model frequently declines to narrate: on a real 440-event day it handed back a reformatted list of the event lines instead of a journal entry. ThroughLog detects that specific failure and falls back to the deterministic archive rather than passing it off as writing, but detection is not authorship — **the honest summary is that a small local model buys you privacy and costs you prose.** Nothing crashes either way: a local model that fumbles JSON or prose degrades exactly as the cloud path does. If the narrative tiers are what you came for, `mode="hybrid"` (or plain cloud) is the setup that delivers them; `mode="local"` is the setup that guarantees nothing leaves the machine.

### Verify

The first two commands run on a **fresh clone with zero setup** — no API key, no `pip install`, no `config.json` (Python ≥ 3.12 only); they're fully deterministic and offline. The `--smoke` checks below are optional and need a key.

```bash
python -m unittest discover -s tests -p "test_*.py"   # deterministic unit suite (633 tests)
python -m sim.simulator --all                          # case-matrix scenarios (O1–O4, A1–A7, C1–C7, M1)
python -m throughlog.llm.client  --smoke                      # live: connectivity
python -m throughlog.categorize  --smoke                      # live: Phase 1 on an ambiguous event
python -m throughlog.synthesize  --smoke                      # live: Phase 2 archive + overview + exec summary
```

---

## What It Does

The system watches your machine all day — active window titles, file saves, clipboard content, keyboard activity density — and every night automatically groups those raw signals into project-specific journal entries written in plain prose. The end result is an `overview.md` per project that reads like a coherent technical journal: what you worked on, what changed, what decisions were made.

---

## Full walkthrough

`README.md` is the tour; [`instructions.md`](instructions.md) is the complete from-scratch guide — install, configure, capture, synthesize, serve, report, pull, relay/sync, autostart, and troubleshooting.

## License

[Apache 2.0](LICENSE) © Naor Zadok

