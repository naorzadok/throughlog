# Dashboard and journal views

Covers the local web pages, how journal files are parsed and rendered, and the Settings page's write path.
Read before changing `throughlog/server.py`, `throughlog/journal_view.py`, `throughlog/appconfig.py`, or the heading format of any journal file.

Related: [derived-meaning.md](derived-meaning.md) (`blocks.py` and what counts as work), [storage-and-config.md](storage-and-config.md) (config keys).

## The server (`throughlog/server.py`)

A stdlib `http.server` over the journal (board, per-project page, reconciled timeline, period summaries, live-capture badge), default port 8799. Pure view builders plus injection-safe markdown behind a thin HTTP driver.

- **The journal views are read-only.** The CSRF-guarded **Settings page** writes `config.json`/`projects.json` only through `appconfig.py` (guarded, atomic, known keys only, enums validated server-side, one `update_*` per section): LLM, privacy, automation, entries and summary cadence, add/scan projects, opt-in init enrichment.
- **Privacy mode** has a badge and a one-click button on the Overview (POST `/action/privacy`, CSRF token). The button says beforehand that saved titles are deleted and that journals already written are not changed. It is hidden when the page shows a data folder other than the configured one (the demo), because the click would act on the owner's settings. Details in [privacy-and-deletion.md](privacy-and-deletion.md).
- **New defaults** (`upgrade.py`): one line on the Overview and a card in Settings that posts to `/settings/defaults`. Showing it writes nothing, nothing is ticked in advance, and `_new_defaults` keeps a failure off the page. Details in [storage-and-config.md](storage-and-config.md).
- **A Settings form offers a value it has no name for** (an input budget that is no preset, an unknown reasoning level) as its own selected option, so saving the form keeps it.
- **Settings shows an untracked-work card** (`untracked_work`, a bounded reader, → `untracked_card_html`). Its one-click adopt posts to the *same* `/settings/project` endpoint, so discovery never becomes a shortcut around the confirm-before-widening page.
- **Adding a project runs `backfill_project` inline** (one bounded `git log`) but deliberately **does not** re-synthesize in the request, which can take minutes with a model. The banner says the recovered commits land at the next synthesis.

## The journal is reorganized at render time, never on disk (`throughlog/journal_view.py`)

On a real corpus a flat rendering is unreadable: an `archive.md` reaches about 1,800 lines, one day's "Files changed" 250 bullets, and days sit in *append* order (`2026-05-06` between `06-22` and `06-25`). `journal_view.py` is the pure, I/O-free core: parse (`parse_document`/`Section`), group (weeks → days → sections, files by folder or else extension), count, render. `server.py` is a thin driver that re-imports `md_to_html` from it.

- **Derived at render time, like `activity.py`.** `retention.archived_days` looks for a `## YYYY-MM-DD` section in archive files to decide which raw days are safe to purge. That heading shape is a **safety oracle**, not a display detail; restructuring it makes a purge hold back, or release, the wrong days. The archive is also the fallback for every model failure and the permanent record after retention, so presentation logic does not belong in it. In return the grouping applies to everything *already* written and can improve later.
- **No JavaScript.** Collapsing is native `<details>`. Browsers cannot be relied on to open one when Ctrl+F matches inside it, so the escape hatch is a server-rendered **`?expand=1`** that emits `open` throughout, including the transient group, or find-in-page silently misses whatever stayed shut.
- **A collapsed day must still say what happened.** `day_stats` counts sessions, files, commits and commands plus the headline `Time by activity` line from the day's own subsections; otherwise collapsing merely *hides* the day. Open by default: newest week and its newest day. **Every "Files changed" block starts closed**; that block is the wall.
- **Transient churn is grouped, never dropped.** `.tmp.<pid>.<hex>`, numeric extensions (`.24836`), `__pycache__`, `~$…` are out of the headline count (a day claiming 253 files touched 121) but rendered in their own collapsed group. They are evidence of *something*, and this module does not decide what the user may look at.
- **One parser, three file shapes.** `parse_day_key` returns `None` for a non-date heading, so the same code serves `archive.md` (level 2 = a day), `summaries/<period>.md` (level 2 = a *project*, with days as flat siblings that `render_summary_page` re-parents) and `overview.md` (neither).
- **Everything is escaped before a tag is emitted.** The journal is written from captured window titles and commit messages, so a renderer that trusts its input is stored XSS in a local web server. `tests/test_journal_view.py::InjectionSafety` covers every entry point, including the `base` URL.
- **Dates use fixed English month/day tuples, not `strftime`**: labels and tests must not depend on the machine's locale.

**Relative paths in the archive.** Render time cannot recover what was never written: `build_archive_section` once reduced every file to its basename. It takes an optional `rel_to` (a project's `project_roots`, which returns `signals.paths` in **both** the raw and `normalize_home_paths` forms, because `projects.json` holds what the user typed and a gated event holds what the gate wrote), emits the project-relative path and de-dups on it, so `throughlog/privacy/gate.py` and `tests/gate.py` do not collapse into one. **No new capture surface**: the full path was already in the gated payload, and the archive keeps strictly less of it. Without it the output is byte-identical to before the option (`tests/test_journal_view.py::ArchiveRelativePaths`).

## What each page is for

Each page is a thin driver over `journal_view.py` and `blocks.py`; none of them writes anything.

- **`/` is a board, not a document.** One card per project: time this week (a 7-day sparkline), up to three open threads, and buttons. It is opened many times a day, so the prose lives one click away at `/summaries`.
- **`/project/<id>` opens on *where you left off*, then the prose.** `overview.md` says what the project *is*; the question you open with is what state you left it in. `build_leftoff` answers from the two files the page already reads (`archive.md`, `overview.md`): the last five days one line each, the areas you were in, and open threads or next steps. A day headline has four rungs (longest session → first commit subject → a narration line → largest file group) and is **allowed to reach none of them**: `""` is a real answer, and inventing one is a sentence the archive never said.
- **`/timeline` draws the day's shape**, folding 2,686 rows into about 9 blocks, with a raw list at `?raw=1`.
- **`/archive`, `/entries`, `/summaries`** are weeks → days → sections with `?expand=1`.

**Time this week is read through, not recomputed.** `server.week_shapes` takes the saved `journal/shapes/` day first and folds the raw day only for the gap since the last synthesis. Folding 7 typical days takes 0.29s but the 7 heaviest take 2.69s (one 16MB day), which a GET cannot afford. A GET never *writes* a shape; synthesis does, above the `skip_unchanged` short-circuit and before any model call, so a reused run and a keyless run both refresh it.

**A view must never 500 the page.** The board and the left-off panel guard their derivation with `try`: the fallback is a card without a number, or no panel, with the prose untouched. An empty panel is worse than none, so `render_leftoff` returns `""` rather than a heading with nothing under it.
