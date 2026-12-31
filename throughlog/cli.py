"""tl — the ThroughLog command-line entry point — the deployable analysis surface.

    python -m throughlog.cli synthesize --replay              # the bundled real day
    python -m throughlog.cli synthesize --date 20260506       # data/events/20260506.jsonl
    python -m throughlog.cli synthesize --events some.jsonl    # an explicit thin-log file
    python -m throughlog.cli synthesize --replay --no-llm      # deterministic only (offline)

Wires the finished pipeline end-to-end: read a persisted thin-log -> reconcile to
real order -> Phase 1 categorize (deterministic signal stack, LLM only for genuine
ambiguity) -> Phase 2 synthesize (overview/archive/daily/executive summary). Live
capture (the source adapters feeding the bus) is a separate concern; this command
runs the analysis over events that have already been captured and gated.

`--no-llm` (or a missing API key) degrades gracefully: the deterministic archive
is still written and events are never dropped — the overview/exec prose is simply
skipped or falls back to a concatenation of the per-project notes.
"""

from __future__ import annotations

import argparse
import os
import sys
from datetime import date, datetime
from pathlib import Path
from typing import Any

from throughlog import catchup, daystatus, diskcrypt, oldtime, store, synthesize
from throughlog.safejson import UnreadableFile
from throughlog.schema import GIT_COMMIT, NormalizedEvent
from throughlog.categorize import categorize_events, title_rule
from throughlog.privacy.titles import trim
from throughlog.config import (
    load_config, load_projects, data_dir, diff_policy_from, synthesis_options_from, BASE_DIR,
)


# --------------------------------------------------------------------------- #
# Event sourcing
# --------------------------------------------------------------------------- #
def gather_events(paths: list[Path],
                  incomplete: set[str] | None = None) -> list[NormalizedEvent]:
    """Load one or more captured days and reconcile to a single ordered, de-duplicated
    timeline of NormalizedEvents. A day nothing holds is skipped. Days of which only a part
    could be read are added to ``incomplete``, for ``run_pipeline``."""
    events, notes = read_days(paths, incomplete)
    for note in notes:
        print(f"[tl] {note}")
    return events


def read_days(paths: list[Path], incomplete: set[str] | None = None
              ) -> tuple[list[NormalizedEvent], list[str]]:
    """``gather_events``, with what there is to say returned instead of printed."""
    from throughlog.timeline import reconcile
    raw: list[dict] = []
    notes: list[str] = []
    problems: list[str] = []
    for p in paths:
        with store.Captured(p.parent) as captured:
            try:
                events, damaged = captured.read(p)
            except FileNotFoundError:
                continue
            finally:
                if captured.problem and captured.problem not in problems:
                    problems.append(captured.problem)
                if incomplete is not None:
                    incomplete |= captured.incomplete
            raw.extend(events)
            if damaged:
                notes.append(f"{p.name}: skipped {damaged} damaged line(s); "
                             f"the other {len(events)} event(s) were read.")
    notes += problems
    events = [NormalizedEvent.from_dict(d) for d in reconcile(raw)]
    for folder in {p.parent.parent for p in paths}:
        oldtime.mark(events, folder)
    return events, notes


def _resolve_sources(args: argparse.Namespace, cfg: dict[str, Any]) -> list[Path]:
    """The day-files this run covers.

    The bare, no-flags case is deliberately NOT "every file on disk" any more. Every
    automatic trigger takes this branch, and globbing the whole corpus meant a
    nightly run re-billed the LLM for a month of already-written days and never
    finished — so the default is the last ``synthesis.run_window_days`` days, and
    the whole corpus is the explicit ``--all``. This is safe because
    ``synthesize._merge_dated_sections`` replaces a day's section in place: a
    narrow window rewrites the days it covers and cannot erase the ones it skips.
    """
    from throughlog import synthrun

    if args.events:
        return [Path(args.events)]
    if args.replay:
        return sorted((BASE_DIR / "data" / "events_replay").glob("*.jsonl"))
    events_dir = data_dir(cfg) / "events"
    if args.date:
        return [events_dir / f"{args.date}.jsonl"]
    if getattr(args, "all", False):
        days = 0
    elif getattr(args, "days", None) is not None:
        days = args.days
    else:
        days = synthrun.window_days(cfg)
    return synthrun.select_window(store.captured_days(events_dir), days)


# --------------------------------------------------------------------------- #
# LLM client
# --------------------------------------------------------------------------- #
def build_client(cfg: dict[str, Any], *, enable: bool):
    """Return an LLMClient, or None when disabled or no key is resolvable (and the
    endpoint is not local). A missing key is a soft failure — the pipeline still runs
    deterministically."""
    if not enable:
        return None
    from throughlog.llm.client import LLMConfig, LLMClient
    llm_cfg = LLMConfig.from_config(cfg)
    if llm_cfg.mode != "cloud":
        _warn_local_preflight(llm_cfg, cfg)
    # A local endpoint needs no key; only the cloud path requires one.
    elif not llm_cfg.resolve_key():
        print("[tl] no API key resolved — running deterministic-only "
              "(save a key in Settings or set $OPENROUTER_API_KEY, or use a local "
              "model — see `tl local`).")
        return None
    else:
        _warn_cloud_window(cfg)
    return LLMClient(llm_cfg, send_log=store.SendLog(data_dir(cfg) / store.DB_NAME))


def _has_model(cfg: dict[str, Any]) -> bool:
    """Whether a run would have a model to ask, without preparing one."""
    from throughlog.llm.client import LLMConfig
    llm_cfg = LLMConfig.from_config(cfg)
    return llm_cfg.mode != "cloud" or bool(llm_cfg.resolve_key())


def _warn_cloud_window(cfg: dict[str, Any]) -> None:
    """Name the cloud model's window and where the number came from.

    The same argument ``_warn_local_preflight`` makes about an *assumed* 2048: a budget
    guessed from the model id is invisible, and the only symptom is thin entries. This is
    also the one deliberate point where the provider catalog is refreshed — before options
    are resolved, so this run gets the benefit — because budget resolution itself must never
    open a socket. A failed fetch prints nothing and changes nothing.
    """
    raw = (cfg.get("synthesis", {}) or {}).get("max_input_tokens", "auto")
    if not (isinstance(raw, str) and raw.strip().lower() == "auto"):
        return                                  # an explicit number is not derived from this
    from throughlog.config import ensure_model_catalog
    try:
        budget, source = ensure_model_catalog(cfg)
    except Exception:
        return
    model = ((cfg.get("llm", {}) or {}).get("model") or "?")
    if source == "tier":
        print(f"[tl] {model}: could not read the provider's context window — budgeting "
              f"{budget} tokens per call from the model id alone. Set llm.context_window "
              f"if that is wrong (a too-small budget splits days that would have fit).")
    else:
        print(f"[tl] {model}: budgeting {budget} input tokens per call "
              f"(half the window, from {source}).")


def _warn_local_preflight(llm_cfg: Any, cfg: dict[str, Any] | None = None) -> None:
    """Say up front when a local-backed run is going to degrade.

    A nightly synthesis at 22:30 against a model server that isn't running produces a
    perfectly valid deterministic journal and no error — the failure is invisible until you
    read the output weeks later and notice there is no prose in it. So we check reachability
    *before* the run and say so plainly. This only warns; the run proceeds and degrades
    exactly as it always would, because refusing to synthesize would lose the day's archive."""
    from throughlog.llm import local as L

    problem = llm_cfg.endpoint_problem()
    if problem:
        print(f"[tl] {problem}")
        return
    host, port = _host_port(llm_cfg.local_endpoint)
    if not L.port_in_use(host, port):
        print(f"[tl] no local model server answering at {llm_cfg.local_endpoint} — "
              f"start one with `tl local serve`. This run will still produce the "
              f"deterministic archive, but without model-written prose"
              + (", unless the cloud fallback picks it up (mode=hybrid)."
                 if llm_cfg.mode == "hybrid" else "."))
        return
    window, source = L.resolve_context_detail(llm_cfg.local_endpoint, llm_cfg.local_model,
                                              override=llm_cfg.local_context)
    if source == "assumed":
        print(f"[tl] local model at {llm_cfg.local_endpoint} — could not discover its context "
              f"window, assuming a conservative {window} tokens. If your server was started "
              f"with more (llama.cpp's API does not report it), set llm.local_context so "
              f"prompts can use the whole window.")
    else:
        print(f"[tl] local model at {llm_cfg.local_endpoint} — context window {window} tokens "
              f"(from {source}); prompts are sized to fit it.")
    _warn_budget_capped(cfg or {})


def _warn_budget_capped(cfg: dict[str, Any]) -> None:
    """Say when a hand-set ``max_input_tokens`` is being held down to the local window.

    ``config.cap_to_local_window`` shrinks it silently because obeying it would make every
    call 400 — but silently overriding a number the user typed is its own small betrayal, and
    the natural reading of a shrunken budget ("why are my entries so thin?") points at the
    wrong thing. So the preflight names the number they set, the number in force, and why."""
    from throughlog.config import cap_to_local_window

    raw = (cfg.get("synthesis", {}) or {}).get("max_input_tokens", "auto")
    if isinstance(raw, str) and raw.strip().lower() == "auto":
        return                                  # derived, not overridden — nothing to report
    try:
        asked = int(str(raw).strip())
    except (TypeError, ValueError):
        return
    capped = cap_to_local_window(asked, cfg)
    if capped < asked:
        print(f"[tl] synthesis.max_input_tokens is {asked}, but this local server can only "
              f"take {capped} — using {capped}. A bigger prompt is rejected outright (the "
              f"day would fall back to the deterministic archive), so raise the window "
              f"instead: `tl local serve --n-ctx` and llm.local_context.")


def _host_port(endpoint: str) -> tuple[str, int]:
    from urllib.parse import urlsplit
    try:
        parts = urlsplit(endpoint)
        return (parts.hostname or "127.0.0.1"), int(parts.port or 80)
    except ValueError:
        return "127.0.0.1", 80


# --------------------------------------------------------------------------- #
# Pipeline
# --------------------------------------------------------------------------- #
def run_pipeline(events: list[NormalizedEvent], projects: list[dict[str, Any]], *,
                 journal_dir: str | Path, client: Any, today: str | None = None,
                 options: synthesize.SynthesisOptions | None = None,
                 use_commit_bodies: bool = True,
                 day_sizes: dict[str, int] | None = None,
                 catch_up: bool = False,
                 incomplete: set[str] | None = None,
                 rebuild: set[str] | None = None
                 ) -> synthesize.SynthesisRun:
    """Phase 0 (mark build output) then Phase 1 (categorize) then Phase 2 (synthesize).

    All three recompute derived facts from the current configuration and write none
    of them back to the event store — which is what lets a `.gitignore` edit, an
    adopted project or an improved rule reach the days already on disk.

    ``use_commit_bodies=False`` (``privacy.commit_body`` is off) leaves bodies out of
    this run, in memory only. The gate stops new ones being stored; this stops the
    ones stored earlier from still being sent to the model.

    ``incomplete`` names the days ``gather_events`` could only read in part, and
    ``rebuild`` those the owner asked to have written again all the same.
    """
    attribute(events, projects, client=client, use_commit_bodies=use_commit_bodies)
    return synthesize.run(events, projects, journal_dir=journal_dir,
                          client=client, today=today, options=options,
                          day_sizes=day_sizes, catch_up=catch_up, incomplete=incomplete,
                          rebuild=rebuild)


def attribute(events: list[NormalizedEvent], projects: list[dict[str, Any]], *,
              client: Any, use_commit_bodies: bool = True) -> None:
    """Everything ``run_pipeline`` does to the events before they are written up. The
    import asks for it too, to tell whether a day's entry is up to date."""
    from throughlog import generated
    if not use_commit_bodies:
        for ev in events:
            if ev.type == GIT_COMMIT:
                ev.payload.pop("body", None)
    generated.mark_generated(events)
    categorize_events(events, projects, client=client)
    _drop_outside_titles(events, projects)


def _drop_outside_titles(events: list[NormalizedEvent],
                         projects: list[dict[str, Any]]) -> None:
    """The journal is kept for good, so it never gets a title that is kept for days. A
    window that a model gave to a project keeps its title. One that got there by a signal is
    judged by its own words: the signal may be a project window that was open behind it."""
    inside = title_rule(projects)
    for ev in events:
        a = ev.attribution
        ev.payload = trim(ev.type, ev.payload, inside, own=bool(
            a and a.project_id and not str(a.method or "").startswith("signal")))


def _attribution_counts(events: list[NormalizedEvent]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for ev in events:
        method = (ev.attribution.method if ev.attribution else None) or "unattributed"
        counts[method] = counts.get(method, 0) + 1
    return counts


def _catch_up(cfg: dict[str, Any], ddir: Path, projects: list[dict[str, Any]],
              done: list[Path], res: synthesize.SynthesisRun, client: Any, say: Any, *,
              journal_dir: Path, today: str, options: Any) -> None:
    """After the default run's window, go back for older days that still owe something.

    Never fails the run it follows: that run's days are already written."""
    from throughlog import synthrun
    limit = synthrun.catch_up_days(cfg)
    if not limit:
        return
    ran = {p.stem for p in done}
    files = {p.stem: p for p in store.captured_days(data_dir(cfg) / "events")
             if p.stem not in ran and len(p.stem) == 8 and p.stem.isdigit()}
    if not files:
        return

    def run_day(path: Path, sizes: dict[str, int], day_client: Any) -> synthesize.SynthesisRun:
        partial: set[str] = set()
        return run_pipeline(gather_events([path], partial), projects, journal_dir=journal_dir,
                            client=day_client, today=today, options=options,
                            use_commit_bodies=diff_policy_from(cfg, projects).commit_body,
                            day_sizes=sizes, catch_up=True, incomplete=partial)

    try:
        report = catchup.run(
            files, journal_dir=journal_dir, client=client, options=options, limit=limit,
            model_ok=not synthrun.model_problems(res, client)[0], run_day=run_day, total=res,
            projects=projects)
    except Exception as exc:                    # noqa: BLE001
        import traceback
        synthrun.append_log(ddir, traceback.format_exc())
        say(f"[tl] going back for missed days stopped: {exc.__class__.__name__}: {exc}")
        res.problems.append(f"missed days: {exc.__class__.__name__}: {exc}")
        return
    if report.days or report.waiting:
        say(f"[tl] missed days: went back for {len(report.days)}, "
            f"{report.waiting} still waiting")


def _keep_day_results(ddir: Path, journal_dir: Path, say: Any) -> None:
    """Copy what became of each day into the database. The journal's own file stays the one
    that is read for now, so a failure here is said and changes nothing else."""
    records = daystatus.load(journal_dir)
    if not records:
        return
    try:
        with store.Database(ddir / store.DB_NAME, log=say) as db:
            db.save_day_results(records)
    except store.StoreError as exc:
        say(f"[tl] day results were not saved to the database: {exc}")


def _label(day: str) -> str:
    return f"{day[:4]}-{day[4:6]}-{day[6:]}"


def _kept_by_journal(events_dir: Path, journal_dir: Path, day: str) -> tuple[list[str], str]:
    """The projects whose journal keeps its section of ``day`` because the day cannot be
    read completely, and what can be read of it, in words. No project when it can."""
    notes: list[str] = []
    count = damaged = 0
    with store.Captured(events_dir) as captured:
        try:
            events, damaged = captured.read(events_dir / f"{day}.jsonl")
            count = len(events)
        except OSError:
            pass
        if day not in captured.incomplete:
            return [], ""
        if captured.problem:
            notes.append(captured.problem)
    held = synthesize.held_back(journal_dir, {day})
    return sorted(held), ". ".join(
        [f"{count} event(s) can be read, {damaged} record(s) are damaged", *notes])


def _may_rebuild(args: argparse.Namespace, cfg: dict[str, Any],
                 journal_dir: Path) -> tuple[set[str], int | None]:
    """``--rebuild-partial``: the day to write again from a part of it, or the exit code to
    stop with. Says what will be lost and asks every time, so there is no ``--yes``."""
    from throughlog import purged
    day = str(args.date or "")
    if not (len(day) == 8 and day.isdigit()):
        print("[tl] --rebuild-partial is for one named day: add --date YYYYMMDD.")
        return set(), 2
    try:
        deleted = day in purged.days(journal_dir)
    except purged.Unknown as exc:
        print(f"[tl] the list of deleted days could not be read, so {_label(day)} is left "
              f"as it is: {exc}")
        return set(), 2
    if deleted:
        print(f"[tl] the captured events of {_label(day)} were deleted. Its journal is the "
              "only record left and is not written again.")
        return set(), 2
    projects, readable = _kept_by_journal(data_dir(cfg) / "events", journal_dir, day)
    if not projects:
        print(f"[tl] nothing the journal has of {_label(day)} would be lost: an ordinary run.")
        return set(), None
    print(f"[tl] {_label(day)} cannot be read completely: {readable}.\n"
          f"[tl] Its section in archive.md will be replaced for: {', '.join(projects)}.\n"
          "[tl] What only the unreadable records held is then lost from the journal too, "
          "for good. If you can restore the database from a backup, do that first.\n"
          "[tl] The day's entries/ are only written again by a working model. The overview, "
          "daily.md and the weekly and monthly summaries are not changed. Any of them may "
          "still mention what you forgot.")
    if not _agreed(f"[tl] write {_label(day)} again from what can be read?", False):
        print("[tl] cancelled: the journal was not changed.")
        return set(), 1
    return {day}, None


def _day_entries(journal_dir: Path, day: str) -> dict[str, str]:
    """``{file: text}`` of the entries the journal has for one day."""
    out = {}
    for path in sorted(journal_dir.glob("project_*/entries/*.md")):
        for label, chunk in synthesize._iter_dated_sections(path.read_text(encoding="utf-8")):
            if label == _label(day):
                out[path.relative_to(journal_dir).as_posix()] = chunk
    return out


def cmd_synthesize(args: argparse.Namespace) -> int:
    from throughlog import synthrun

    cfg = load_config() if (BASE_DIR / "config.json").exists() else {}
    ddir = data_dir(cfg)
    journal_dir = Path(args.journal_dir) if args.journal_dir \
        else BASE_DIR / cfg.get("paths", {}).get("journal_dir", "journal")
    rebuild: set[str] = set()
    if args.rebuild_partial:
        rebuild, stop = _may_rebuild(args, cfg, journal_dir)
        if stop is not None:
            return stop

    # Everything this command says goes to `data/synthesize.log` as well as stdout.
    # Under `pythonw` — which is how all three automatic triggers launch it —
    # `sys.stdout` is None and `print()` is a silent no-op, so without this file a
    # scheduled run leaves no evidence at all of having succeeded or failed.
    def say(msg: str) -> None:
        print(msg)
        synthrun.append_log(ddir, msg)

    started_at = datetime.now().isoformat(timespec="seconds")
    window = ("--events" if args.events else "--replay" if args.replay
              else f"--date {args.date}" if args.date
              else "--all" if getattr(args, "all", False)
              else f"--days {args.days}" if getattr(args, "days", None) is not None
              else f"last {synthrun.window_days(cfg)} day(s)")
    synthrun.write_status(ddir, state="running", started=started_at, finished=None,
                          window=window, pid=os.getpid(), last_error=None,
                          days_written=None, days_skipped=None, days_failed=None,
                          days_facts_only=None, failed_calls=None, last_reason=None)

    def finish(code: int, error: str | None = None, run: Any = None,
               failed_calls: int = 0, reason: str | None = None) -> int:
        synthrun.write_status(
            ddir, state="error" if error else "incomplete" if failed_calls else "done",
            finished=datetime.now().isoformat(timespec="seconds"),
            last_error=error,
            days_written=getattr(run, "days_written", None),
            days_skipped=getattr(run, "days_skipped", None),
            days_failed=getattr(run, "days_failed", None),
            days_facts_only=getattr(run, "days_facts_only", None),
            failed_calls=failed_calls, last_reason=reason)
        return code

    projects = load_projects()
    sources = _resolve_sources(args, cfg)

    # Fresh-clone fallback: `--replay` with no captured corpus on disk (the
    # data/ thin-log is gitignored runtime output) falls back to the built-in
    # demo day, so the documented first command always produces something.
    sizes: dict[str, int] = {}
    partial: set[str] = set()
    if args.replay and not sources:
        from throughlog import demo as demomod
        say("[tl] no corpus in data/events_replay — using the built-in demo "
            "day (run `tl demo` for the guided dashboard).")
        events = demomod.build_demo_events()
        projects = demomod.DEMO_PROJECTS
    else:
        if not sources:
            say("[tl] no event files found for the requested source.")
            return finish(1, "no event files found")
        # Measured before reading: an event landing in between then shows as "outdated",
        # never as a day that silently looks complete.
        sizes = daystatus.day_sizes(sources)
        events = gather_events(sources, partial)

    if not events and not partial:
        say(f"[tl] sources had no events: {[str(s) for s in sources]}")
        return finish(1, "sources had no events")

    today = args.today or date.today().isoformat()
    client = build_client(cfg, enable=not args.no_llm)

    from dataclasses import replace
    options = synthesis_options_from(cfg)
    if args.entries is not None:                # --entries / --no-entries overrides config
        options = replace(options, write_entries=args.entries)
    if args.summary is not None:                # --summary off|weekly|monthly overrides config
        options = replace(options, summary_cadence=args.summary)
    if args.skip_unchanged is not None:         # --skip-unchanged / --no-skip-unchanged
        options = replace(options, skip_unchanged=args.skip_unchanged)
    if getattr(args, "redo", False):            # --redo ignores the per-day watermark
        options = replace(options, redo=True, skip_unchanged=False)
    if rebuild:                                 # that day only, whatever else was asked
        options = replace(options, redo=False, skip_unchanged=False)

    batch = options.entry_batch
    if batch != "day" and options.max_input_tokens > 0:
        batch += f"~{options.max_input_tokens}tok/≤{options.max_batch_days}d"
    say(f"[tl] {len(events)} events from {len(sources)} file(s) [{window}] "
        f"-> journal: {journal_dir}  (llm={'on' if client else 'off'}, "
        f"entries={'on' if options.write_entries else 'off'}/{options.entry_period}, "
        f"batch={batch}, summary={options.summary_cadence}, "
        f"skip_unchanged={'on' if options.skip_unchanged else 'off'}"
        f"{', redo' if options.redo else ''})")
    try:
        entries = {d: _day_entries(journal_dir, d) for d in rebuild}
        res = run_pipeline(events, projects, journal_dir=journal_dir,
                           client=client, today=today, options=options,
                           use_commit_bodies=diff_policy_from(cfg, projects).commit_body,
                           day_sizes=sizes or None, incomplete=partial,
                           rebuild=rebuild, catch_up=bool(rebuild))
    except Exception as exc:                    # noqa: BLE001 — must not vanish silently
        import traceback
        say(f"[tl] FAILED: {exc.__class__.__name__}: {exc}")
        synthrun.append_log(ddir, traceback.format_exc())
        return finish(1, f"{exc.__class__.__name__}: {exc}")

    say(f"[tl] attribution: {_attribution_counts(events)}")
    for pd in res.projects:
        flag = f"  [!] {pd.error or pd.entry_error}" if (pd.error or pd.entry_error) else ""
        jcalls = f" + {pd.entry_calls} entries" if pd.entry_calls else ""
        say(f"  {pd.project_id}: {pd.event_count} events, "
            f"{pd.llm_calls} llm call(s){jcalls}{flag}")
    bare = not (args.events or args.replay or args.date or options.redo
                or getattr(args, "all", False) or getattr(args, "days", None) is not None)
    if bare:
        _catch_up(cfg, ddir, projects, sources, res, client, say, journal_dir=journal_dir,
                  today=today, options=options)
    if not (args.events or args.replay or args.journal_dir):
        _keep_day_results(ddir, journal_dir, say)
    say(f"[tl] days: {res.days_written} written, {res.days_facts_only} saved as facts only, "
        f"{res.days_failed} failed, {res.days_skipped} already current"
        + (f", {len(res.partial)} not read completely" if res.partial else ""))
    for problem in res.problems:
        if daystatus.PARTLY_READ in problem:
            say(f"[tl] {problem}.")
    for day, before in entries.items():
        for name, text in _day_entries(journal_dir, day).items():
            if before.get(name) == text:
                say(f"[tl] {name}: the entry of {_label(day)} was not written again. Change "
                    "it by hand if it holds something you forgot.")
    if res.summaries:
        say(f"[tl] period summaries: {', '.join(res.summaries)}")
    if res.summary_error:
        say(f"[tl] summary: {res.summary_error}")
    if res.exec_error:
        say(f"[tl] exec summary: {res.exec_error}")
    if client is not None:                          # per-run LLM metering (tokens + latency)
        m = client.metrics_summary()
        say(f"[tl] llm: {m['calls']} call(s) "
            f"({m['degraded']} degraded, {m['fallbacks']} via fallback), "
            f"{m['total_tokens']} tokens "
            f"({m['prompt_tokens']} in / {m['completion_tokens']} out), "
            f"{m['latency_sec']}s")

    from throughlog import titles
    problem = titles.clean(ddir, journal_dir).problem
    if problem:
        say(f"[tl] old window titles could not be deleted: {problem}")

    # Clean-up of old raw days. It lives here rather than in nightly.py because every
    # scheduled route (the in-process timer, the admin schtasks job, the tray's
    # "Synthesize now") reaches the world through this one command, and the archive
    # sections that make deleting safe were written seconds ago. Without the recorded
    # consent it only reports, and a narrower or repeated run never deletes.
    try:
        from datetime import date as _date
        from throughlog import config as cfgmod
        from throughlog import retention as retmod
        rpolicy = retmod.policy_from(cfg)
        by_itself = bare and rpolicy.deletes_by_itself
        rplan = retmod.plan_retention(cfgmod.data_dir(cfg), journal_dir, rpolicy,
                                      today=_date.today(),
                                      projects=cfgmod.registered_projects(),
                                      automatic=by_itself,
                                      writes_entries=options.write_entries,
                                      has_model=client is not None or _has_model(cfg))
        waiting = retmod.missing_entries_notice(rplan) if by_itself else None
        if waiting:
            say(waiting)
        if by_itself and not rplan.is_empty:
            say(retmod.format_outcome(retmod.apply_retention(rplan)))
        else:
            notice = retmod.retention_notice(rplan, rpolicy)
            if notice:
                say(notice)
    except Exception as exc:                # never fails a run, and never fails silently
        say(f"[tl] old raw data could not be checked: {type(exc).__name__}: {exc}")

    failed_calls, reason = synthrun.model_problems(res, client)
    if failed_calls:
        say(f"[tl] INCOMPLETE ({res.today}): {failed_calls} failed model call(s), "
            f"last reason: {reason}")
    else:
        say(f"[tl] done ({res.today}).")
    return finish(0, run=res, failed_calls=failed_calls, reason=reason)


def cmd_summarize(args: argparse.Namespace) -> int:
    """(Re)build one weekly/monthly cross-project summary from the journal on disk.

    Reads the already-synthesized entries/archive sections (never the bus) and writes
    journal/summaries/<period>.md. The automatic path is `synthesize` with
    synthesis.summary_cadence on; this is the on-demand/backfill convenience."""
    from throughlog import config as cfgmod
    cfg = load_config() if (BASE_DIR / "config.json").exists() else {}
    journal_dir = Path(args.journal_dir) if args.journal_dir \
        else BASE_DIR / cfg.get("paths", {}).get("journal_dir", "journal")
    period = "week" if args.week else "month"
    anchor = (args.date or date.today().strftime("%Y%m%d")).replace("-", "")
    period_key = synthesize._period_key(anchor, period)
    client = build_client(cfg, enable=not args.no_llm)

    body, err = synthesize.summarize_period(journal_dir, period_key, period, client=client,
                                            projects=cfgmod.registered_projects())
    if not body:
        print(f"[tl] no activity recorded for {period} {period_key} under {journal_dir}.")
        return 0
    synthesize._write_period_summary(journal_dir, period_key, period, body)
    if err:
        print(f"[tl] {err}")
    print(f"[tl] wrote {journal_dir / 'summaries' / (period_key + '.md')} "
          f"(llm={'on' if client else 'off'}).")
    return 0


def cmd_init(args: argparse.Namespace) -> int:
    """Auto-discover git repos under a root into a ready-to-edit projects.json."""
    from throughlog import onboard
    from throughlog.llm.client import leaves_computer
    root = Path(args.root).expanduser()
    if not root.exists():
        print(f"[tl] scan root does not exist: {root}")
        return 1
    out_path = Path(args.out).expanduser() if args.out else (BASE_DIR / "projects.json")
    # Opt-in, metadata-only LLM enrichment of discovered repos (--llm). Best-effort:
    # build_client returns None with no key, so discovery still works deterministically.
    client = None
    if getattr(args, "llm", False):
        cfg = load_config() if (BASE_DIR / "config.json").exists() else {}
        client = build_client(cfg, enable=True)
        if client and args.dry_run and leaves_computer(client):
            print("[tl] dry run: nothing is sent to a cloud model, so keywords and "
                  "descriptions are the plain ones.")
        elif client:
            print("[tl] LLM enrichment on — sending each repo's structure + README "
                  "(never file contents) to refine keywords/description.")
    discovered, existing, path = onboard.init_registry(
        root, out_path, max_depth=args.depth, dry_run=args.dry_run, client=client)

    if not discovered:
        print(f"[tl] no new git repos found under {root} "
              f"({len(existing)} already registered).")
        return 0

    verb = "would add" if args.dry_run else "added"
    print(f"[tl] {verb} {len(discovered)} project(s) (kept {len(existing)} existing):")
    for p in discovered:
        rem = p["signals"]["git_remotes"]
        tag = f"  [{rem[0]}]" if rem else ""
        print(f"  + {p['id']}: {p['signals']['paths'][0]}{tag}")
    if args.dry_run:
        print(f"[tl] dry run — nothing written. Re-run without --dry-run to write {path}.")
    else:
        print(f"[tl] wrote {path}. Review keywords + window_patterns, then run "
              f"`tl capture` or `tl synthesize`.")
    return 0


def _load_raw_events(events_dir: Path, days: list[Path] | None = None) -> list[dict]:
    """Every persisted event dict under `events_dir` (or of `days`), un-reconciled.

    `adopt`'s analysis works on raw dicts (it only reads type/payload/ts_wall) and
    wants every copy, so it deliberately skips the reconcile step `gather_events`
    does — de-duplication would not change any answer here."""
    from throughlog.timeline import load_jsonl
    raw: list[dict] = []
    for p in store.captured_days(events_dir) if days is None else days:
        raw.extend(load_jsonl(p))
    return raw


def cmd_adopt(args: argparse.Namespace) -> int:
    """Adopt a project after the fact and reclaim the history that survives.

    Two halves, because untracked work fails at two different layers. Commits were
    never captured but git still has them, so they are replayed through the bus.
    Focus and narration *were* captured all along (the gate path-checks only
    FILE_CHANGE/GIT_COMMIT) but belonged to no project — and attribution is
    recomputed from projects.json on every synthesize run, so re-running synthesis
    over the affected days is the whole fix. Working-tree churn from before adoption
    was never observed and does not come back; `format_result` says so out loud."""
    from throughlog import adopt as adoptmod
    from throughlog import appconfig
    from throughlog import config as cfgmod
    from throughlog.bus import EventBus
    from throughlog.privacy.allowlist import Allowlist

    cfg = load_config() if (BASE_DIR / "config.json").exists() else {}

    # Register first: adding the folder to projects.json is what puts it in the
    # allowlist, and the backfill below is gated on that. Already-tracked is not an
    # error — re-adopting to pick up newer commits is a normal thing to do.
    if args.path:
        folder = Path(args.path).expanduser()
        try:
            entry = appconfig.add_project(folder)
            print(f"[tl] now tracking {entry['id']} -> {folder}")
        except ValueError as exc:
            if not str(exc).startswith("Already tracked"):
                print(f"[tl] {exc}")
                return 1
            print(f"[tl] {exc} — reclaiming its history anyway.")

    projects = load_projects()                  # re-read: add_project just wrote it
    if args.project:
        targets = [p for p in projects if p.get("id") == args.project]
        if not targets:
            print(f"[tl] no project with id {args.project!r} in projects.json.")
            return 1
    elif args.path:
        want = str(Path(args.path).expanduser().resolve())
        allow = Allowlist([want])
        targets = [p for p in projects
                   if any(allow.allows(str(sp))
                          for sp in (p.get("signals", {}) or {}).get("paths", []) or [])]
    else:
        print("[tl] adopt needs --path <folder> or --project <id>. "
              "Run `tl suggest` to see folders with work but no project.")
        return 1

    paths = [sp for p in targets
             for sp in (p.get("signals", {}) or {}).get("paths", []) or []]
    repos = [r for p in targets for r in adoptmod.repos_for_project(p)]
    ddir = cfgmod.data_dir(cfg)
    events_dir = ddir / "events"

    # Replay the commits through the real bus, so a backfilled commit is gated,
    # scrubbed and stamped exactly like a live one.
    if repos:
        roots = cfgmod.allowlist_roots(cfg, projects)
        bus = EventBus(events_dir, Allowlist([str(r) for r in roots]),
                       diff_policy=cfgmod.diff_policy_from(cfg, projects),
                       store=store.Database(ddir / store.DB_NAME))
        try:
            res = adoptmod.backfill_commits(
                bus.emit, repos, events_dir=events_dir,
                since_days=args.since_days, since=args.since,
                project_id=targets[0].get("id", ""),
                journal_dir=BASE_DIR / cfg.get("paths", {}).get("journal_dir", "journal"))
        finally:
            bus.close()
    else:
        res = adoptmod.AdoptResult(project_id=targets[0].get("id", ""))
        print("[tl] no git repo among this project's paths — nothing to replay. "
              "(Focus time already on disk is still re-attributed below.)")
    print(adoptmod.format_result(res))

    if args.no_resynth:
        print("[tl] --no-resynth: skipping re-attribution. Run "
              "`tl synthesize` to pick up the recovered history.")
        return 0

    days = set(res.days)
    if paths:
        days |= adoptmod.touched_days(
            _load_raw_events(events_dir), Allowlist(paths),
            search_roots=adoptmod.search_roots_from(targets))
    if not days:
        print("[tl] no days to re-synthesize.")
        return 0

    client = build_client(cfg, enable=args.llm)
    if client is not None and len(days) > 30:
        print(f"[tl] warning: --llm over {len(days)} days is a lot of model calls — "
              f"narrow it with --since if that is not what you want.")

    from dataclasses import replace
    options = synthesis_options_from(cfg)
    if client is None:
        # Deterministic re-synthesis is *repair*, not a rebuild: it re-attributes the
        # events and rewrites archive.md, and must not damage prose it cannot
        # regenerate. skip_unchanged off (its reused daily paragraph would re-prepend
        # an old day into daily.md) and summaries off (a keyless period rollup would
        # overwrite an LLM-written retrospective with a deterministic concat).
        options = replace(options, skip_unchanged=False, summary_cadence="off")

    journal_dir = BASE_DIR / cfg.get("paths", {}).get("journal_dir", "journal")
    print(f"[tl] re-synthesizing {len(days)} day(s) (llm={'on' if client else 'off'}) "
          f"-> {journal_dir}")
    reattributed = 0
    for day in sorted(days):
        partial: set[str] = set()
        events = gather_events([events_dir / f"{day}.jsonl"], partial)
        if not events and not partial:
            continue
        today = f"{day[:4]}-{day[4:6]}-{day[6:8]}" if len(day) == 8 else day
        res = run_pipeline(events, projects, journal_dir=journal_dir,
                           client=client, today=today, options=options,
                           use_commit_bodies=diff_policy_from(cfg, projects).commit_body,
                           incomplete=partial)
        for problem in res.problems:
            if daystatus.PARTLY_READ in problem:
                print(f"  {problem}.")
        hit = sum(1 for e in events
                  if e.attribution and e.attribution.project_id in
                  {p.get("id") for p in targets})
        reattributed += hit
        print(f"  {day}: {len(events)} event(s), {hit} attributed to this project")
    print(f"[tl] done — {reattributed} event(s) now belong to "
          f"{', '.join(p.get('id', '?') for p in targets)}.")
    return 0


def cmd_suggest(args: argparse.Namespace) -> int:
    """Name folders with real work but no project, so adoption is prompted.

    Reads only events already on the log — no new capture surface. Today the tool
    silently declines to watch an untracked folder *and* silently fails to mention
    it; this closes that loop."""
    from throughlog import adopt as adoptmod
    from throughlog import config as cfgmod
    from throughlog import titles
    from throughlog.privacy.allowlist import Allowlist

    cfg = load_config() if (BASE_DIR / "config.json").exists() else {}
    projects = load_projects()
    events_dir = cfgmod.data_dir(cfg) / "events"
    if titles.mode_in(cfg):
        print("[tl] no suggestions while privacy mode is on.")
        return 0
    if not events_dir.is_dir():
        print(f"[tl] no captured events under {events_dir} — run `tl up` first.")
        return 0

    allow = Allowlist([str(r) for r in cfgmod.allowlist_roots(cfg, projects)])
    suggestions = adoptmod.suggest_untracked(
        _load_raw_events(events_dir, titles.suggestion_days(events_dir, cfg)), allow,
        min_seconds=max(0.0, args.min_minutes) * 60.0, limit=args.limit,
        search_roots=adoptmod.search_roots_from(projects),
        known_names=adoptmod.tracked_names(projects))
    print(adoptmod.format_suggestions(suggestions))
    return 0


def cmd_forget(args: argparse.Namespace) -> int:
    """Remove already-captured events from the thin log.

    The gate is prospective; this is the only way to change your mind afterwards, and
    it is the stated mitigation for the fact that a sensitive-app denylist fails open.
    Preview first, confirm, then rewrite — deletion here has nothing behind it."""
    from datetime import datetime
    from throughlog import config as cfgmod
    from throughlog import forget as forgetmod

    cfg = load_config() if (BASE_DIR / "config.json").exists() else {}
    now = datetime.now().astimezone()

    try:
        since = None
        if args.last:
            since = now - forgetmod.parse_duration(args.last)
        elif args.since:
            since = forgetmod.parse_when(args.since, now=now)
        until = forgetmod.parse_when(args.until, now=now) if args.until else None
        dates = tuple(forgetmod.parse_date_key(d) for d in (args.date or []))
    except ValueError as exc:
        print(f"[tl] {exc}")
        return 2

    criteria = forgetmod.Criteria(
        since=since, until=until, dates=dates,
        apps=tuple(a.lower() for a in (args.app or [])),
        texts=tuple(t.lower() for t in (args.title or [])),
        projects=tuple(args.project or []))
    if criteria.is_empty:
        # Refusing here is the point: a bare `tl forget` must not be readable as
        # "forget everything". There is no undo tier behind this command.
        print("[tl] forget needs at least one filter (--last/--since/--until/--date/"
              "--app/--title/--project). Refusing to match every event.")
        return 2

    ddir = cfgmod.data_dir(cfg)
    events_dir = ddir / "events"
    plan = forgetmod.plan_forget(events_dir, criteria)
    print(forgetmod.format_plan(plan, criteria))
    if plan.is_empty:
        # An earlier run may have been stopped after the events and before the clean-up.
        done = forgetmod.finish_forget(events_dir, criteria, diffs_dir=ddir / "diffs")
        if done.sidecars_removed:
            print(f"[tl] {done.sidecars_removed} diff sidecar(s) nothing refers to deleted.")
        for error in done.errors:
            print(f"  error: {error}")
        return 0 if not done.errors else 1

    if not args.yes:
        try:
            answer = input("[tl] permanently remove these events? [y/N] ").strip().lower()
        except EOFError:
            answer = ""                     # non-interactive without --yes = decline
        if answer not in ("y", "yes"):
            print("[tl] cancelled — nothing was removed.")
            return 1

    outcome = forgetmod.apply_forget(events_dir, criteria, diffs_dir=ddir / "diffs")
    # Asked after the removal: these days keep their journal section, forgotten text and all.
    journal_dir = BASE_DIR / cfg.get("paths", {}).get("journal_dir", "journal")
    still = [d for d in sorted({p.date for p in plan.days})
             if _kept_by_journal(events_dir, journal_dir, d)[0]]
    print(forgetmod.format_outcome(outcome, plan, still))
    return 0 if not outcome.errors and not still else 1


def _import_setup(args: argparse.Namespace) -> Any:
    """The folders and rules of an import. With ``--data`` only what was named is used, so
    a rehearsal on a copy cannot read or touch the live settings, projects or journal."""
    from throughlog import config as cfgmod
    from throughlog import importer, safejson, titles

    if args.data:
        if not (args.journal and args.projects):
            raise importer.Refused("With --data, name the journal and the project list too: "
                                   "--journal FOLDER --projects FILE.")
        if args.config and not Path(args.config).exists():
            raise importer.Refused(f"There is no file {args.config}.")
        cfg = (safejson.read_object(args.config) or {}) if args.config else {}
        data, journal, listed = Path(args.data), Path(args.journal), Path(args.projects)
    elif args.journal or args.projects or args.config:
        raise importer.Refused("--journal, --projects and --config need --data.")
    else:
        cfg = safejson.read_object(cfgmod.CONFIG_PATH) or {}
        data = cfgmod.data_dir(cfg)
        journal = BASE_DIR / cfg.get("paths", {}).get("journal_dir", "journal")
        listed = Path(cfgmod.PROJECTS_PATH)
    return importer.Setup(data, journal, safejson.read_projects(listed)[1],
                          app_policy=cfgmod.app_policy_from(cfg),
                          privacy_mode=titles.mode_in(cfg))


def _agreed(question: str, yes: bool) -> bool:
    if yes:
        return True
    try:
        return input(f"{question} [y/N] ").strip().lower() in ("y", "yes")
    except EOFError:
        return False


def cmd_import(args: argparse.Namespace) -> int:
    """Bring the old day files into the database. See ``importer.py``."""
    from throughlog import importer
    from throughlog.store import StoreError
    try:
        setup = _import_setup(args)
        if args.export:
            return _import_export(setup, args)
        if args.purged_days:
            return _import_purged_days(setup, args)
        if args.old_files or args.delete_old_files:
            return _import_old_files(setup, args)
        plan = importer.preview(setup)
        print("\n".join(importer.sentences(plan, done=False)))
        if args.preview:
            return 1 if plan.failed else 0
        if all(d.skipped for d in plan.days):
            print("[tl] Nothing to import.")
            return 0
        print("The old files stay where they are, and the journal is not changed. Hours from "
              "before the import are left out of totals: the old recorder also counted the "
              "lock screen and system programs.")
        if not _agreed("Import now?", args.yes):
            print("[tl] Nothing was imported.")
            return 0
        done = importer.run(setup, say=print)
        print("\n".join(importer.sentences(done, done=True)))
        return 1 if done.failed else 0
    except (importer.Refused, StoreError) as exc:
        print(f"[tl] {exc}", file=sys.stderr)
        return 2


def _import_export(setup: Any, args: argparse.Namespace) -> int:
    from throughlog import importer
    done = importer.export(setup, Path(args.export))
    print(f"[tl] {len(done.written)} days written to {args.export}. To go back to an older "
          "version, quit ThroughLog and put these files in data/events in place of the ones "
          "with the same name. Keep the old ones aside.")
    print("[tl] A day not written is complete in data/events already, unless it is named here. "
          "What is recorded from now on is not in this copy, so quit ThroughLog before the "
          "export you use. ThroughLog does not remove old window titles from the copy or delete "
          "it: that is up to you.")
    if done.left_out:
        print(f"[tl] Left out, because you deleted them: "
              f"{', '.join(_label(d) for d in done.left_out)}.")
    for problem in done.problems:
        print(f"[tl] {problem}")
    return 1 if done.problems else 0


def _import_purged_days(setup: Any, args: argparse.Namespace) -> int:
    from throughlog import importer
    days = importer.unrecorded_deleted_days(setup)
    if not days:
        print("[tl] Every day in the journal still has its events or a note that they were "
              "deleted.")
        return 0
    print("In the journal, but with no events and no note that they were deleted:")
    print("  " + ", ".join(days))
    if not _agreed("Did you delete the events of these days? Then they will not be imported "
                   "from any old copy.", args.yes):
        print("[tl] Nothing was noted.")
        return 0
    importer.record_deleted_days(setup, days)
    print(f"[tl] {len(days)} days noted as deleted.")
    return 0


def _import_old_files(setup: Any, args: argparse.Namespace) -> int:
    from throughlog import importer
    found = importer.old_files(setup)
    mb = 1024 * 1024
    print(f"Old day files that are in the database and checked: {len(found.days)} "
          f"({found.size(found.days) / mb:.1f} MB)")
    for day, n in found.damaged.items():
        print(f"  {day}: {n} unreadable lines exist only in the old file")
    for name, why in found.kept.items():
        print(f"  {name}: must stay, {why}")
    print(f"Other old copies in the data folder: {len(found.backups)} "
          f"({found.size(found.backups) / mb:.1f} MB)")
    for path in found.backups:
        print(f"  {path.relative_to(setup.data)}")
    if not args.delete_old_files:
        return 0
    failed = 0
    for paths, what in ((found.days, "old day files"), (found.backups, "other old copies")):
        if not paths:
            continue
        if not _agreed(f"Delete these {len(paths)} {what}? This cannot be undone.", False):
            print(f"[tl] The {what} were kept.")
            continue
        gone, problems = importer.delete_old(setup, paths)
        print(f"[tl] {len(gone)} {what} deleted.")
        for text in problems:
            print(f"  {text}")
        failed += len(problems)
    return 1 if failed else 0


def cmd_retention(args: argparse.Namespace) -> int:
    """Report — and only on an explicit, doubly-flagged run, purge — the aged-out
    raw store. `journal/` is never touched: the deterministic archive is the
    permanent record, which is what makes ageing `data/` a compaction and not a loss.
    `--allow-auto` records the one consent automatic deletion needs; `--stop-auto`
    takes it back.
    """
    from datetime import date as _date
    from throughlog import config as cfgmod
    from throughlog import retention as retmod

    cfg = load_config() if (BASE_DIR / "config.json").exists() else {}
    if (args.allow_auto or args.stop_auto) and not args.status:
        from throughlog import appconfig
        agree = args.allow_auto and not args.stop_auto
        try:
            cfg = appconfig.update_retention({"auto_delete": agree})
        except (OSError, ValueError) as exc:
            print(f"[tl] the choice could not be saved: {exc}")
            return 1
        days = retmod.policy_from(cfg).raw_days
        print(f"[tl] automatic deletion is on. After each full synthesize, captured days "
              f"older than {days} days are deleted once every project's work in them is in "
              f"the journal. The journal is never deleted. Undo: tl retention --stop-auto"
              if agree else
              "[tl] automatic deletion is off. Old days are only reported.")
        if not args.purge:
            return 0
    policy = retmod.policy_from(cfg)
    if args.days is not None:
        policy = retmod.RetentionPolicy(enabled=True, raw_days=max(0, args.days),
                                        sidecar_days=max(0, args.days),
                                        agreed=policy.agreed)

    ddir = cfgmod.data_dir(cfg)
    journal_dir = BASE_DIR / cfg.get("paths", {}).get("journal_dir", "journal")
    plan = retmod.plan_retention(ddir, journal_dir, policy, today=_date.today(),
                                 projects=cfgmod.registered_projects(),
                                 writes_entries=synthesis_options_from(cfg).write_entries,
                                 has_model=_has_model(cfg))

    print(retmod.format_plan(plan, policy))
    # `--status` wins over `--purge` if somebody passes both: between two readings of
    # an ambiguous command, take the one that cannot delete anything.
    if args.status or not args.purge:
        return 0
    if plan.is_empty:
        return 0
    if not args.yes:
        # --purge alone is not enough. Two flags for an irreversible bulk delete is
        # the point, not friction: this removes months of history in one call.
        print("[tl] --purge also needs --yes. Nothing was deleted.")
        return 1

    outcome = retmod.apply_retention(plan)
    print(retmod.format_outcome(outcome))
    return 0 if not outcome.errors else 1


def cmd_serve(args: argparse.Namespace) -> int:
    """Serve the local dashboard over the already-synthesized journal."""
    from throughlog.server import serve, DEFAULT_PORT
    port = args.port if args.port is not None else DEFAULT_PORT
    try:
        serve(host=args.host, port=port,
              journal_dir=args.journal_dir, data_dir_path=args.data,
              open_browser=not args.no_browser)
    except OSError as exc:
        print(f"[tl] cannot open the dashboard on {args.host}:{port} ({exc}). "
              "Is one already running?")
        return 1
    return 0


def _server_running(host: str, port: int, *, timeout: float = 0.4) -> bool:
    """True if something is already serving on host:port — i.e. another `tl up`
    instance. Used to keep the app single-instance: a second launch just opens the
    browser to the running one instead of binding a second supervisor to the port."""
    import socket
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def cmd_up(args: argparse.Namespace) -> int:
    """The one-command app: start live capture (best-effort) AND open the dashboard.

    Coherent across the three launch surfaces — `capture`, `tray`, and `up` all run
    the *same* engine and write the *same* status file:
      * If a dashboard is already up (e.g. autostart launched one), this just opens
        the browser to it and exits — never a second instance.
      * If capture is already recording elsewhere (the tray or `tl capture`), this
        serves the dashboard *only* and shows that live capture — it does not start a
        second engine (which would double-write events).
      * Otherwise it starts capture here. Capture is best-effort: if the `capture`
        extra is missing it still serves the dashboard read-only.
    With `schedule.synthesize_at` set, an in-process timer also synthesizes nightly."""
    import threading

    from throughlog.lock import AlreadyRecording
    from throughlog.server import serve, DEFAULT_PORT, Controller
    host = args.host
    port = args.port if args.port is not None else DEFAULT_PORT
    url = f"http://{host}:{port}/"

    # Single instance: don't stack a second app on top of a running one.
    if _server_running(host, port):
        print(f"[tl] already running at {url} — opening it.")
        if not args.no_browser:
            import webbrowser
            webbrowser.open(url)
        return 0

    cfg = load_config() if (BASE_DIR / "config.json").exists() else {}
    try:
        projects = load_projects()
    except UnreadableFile as exc:       # recording goes on without the project folders
        print(f"[tl] {exc}")
        projects = []

    rt = None
    hb_stop: threading.Event | None = None
    if not args.no_capture:
        try:
            from throughlog.capture import build_runtime
            rt = build_runtime(enable_agents=not args.no_agents,
                               enable_git=not args.no_git,
                               enable_shell=not args.no_shell,
                               heartbeat_sec=args.heartbeat, cfg=cfg,
                               projects=projects, follow_files=True)
            rt.sup.start()
            hb_stop = threading.Event()

            def _heartbeat() -> None:
                while not hb_stop.is_set():
                    try:
                        rt.sup.beat()
                    except Exception:
                        pass
                    hb_stop.wait(args.heartbeat)

            threading.Thread(target=_heartbeat, name="tl-up-heartbeat",
                             daemon=True).start()
            print(f"[tl] capture started — {len(rt.roots)} allowlist root(s), "
                  f"data: {rt.data_dir}")
            if not rt.roots:
                print("[tl] no project folders yet — open Settings in the "
                      "dashboard to add one.")
        except AlreadyRecording:
            print("[tl] capture is already running (tray or `tl capture`) — serving "
                  "the dashboard only; the badge shows that live capture.")
            rt.bus.close()
            rt = None
        except Exception as exc:
            print(f"[tl] capture unavailable ({exc}). Serving read-only.")
            print("[tl] install capture extras with:  pip install -e .[capture]")
            rt = None

    # In-app nightly synthesis (no-admin): runs while this process is alive.
    from throughlog import appconfig, nightly as nightlymod
    nightly = nightlymod.NightlyTimer(appconfig.nightly_time(cfg), base_dir=BASE_DIR)
    nightly.start()
    if nightly.target:
        print(f"[tl] nightly synthesis at {nightly.target} (while the app is open).")

    controller = Controller(supervisor=(rt.sup if rt else None))
    try:
        serve(host=host, port=port, journal_dir=args.journal_dir, data_dir_path=args.data,
              projects=projects, controller=controller,
              open_browser=not args.no_browser)
    except OSError as exc:      # another copy took the port since the check above
        print(f"[tl] cannot open the dashboard at {url} ({exc}).")
        return 1
    finally:
        nightly.stop()
        if rt is not None:
            if hb_stop is not None:
                hb_stop.set()
            rt.sup.stop()
            rt.sup.join()
            try:
                rt.sup.write_status(alive=False)
            except Exception:
                pass
            rt.bus.close()
            print(f"[tl] capture stopped. {rt.bus.stats()}")
    return 0


def cmd_shortcut(args: argparse.Namespace) -> int:
    """Create / remove the double-clickable launcher for `tl up` (Windows)."""
    from throughlog import deploy
    if args.action == "remove":
        ok, out = deploy.remove_shortcut()
    else:
        ok, out = deploy.install_shortcut()
    print(f"[tl] {out}")
    return 0 if ok else 1


def cmd_demo(args: argparse.Namespace) -> int:
    """Zero-config guided tour: generate a built-in demo day, synthesize it
    deterministically (no key), and open the dashboard on it. The one command a
    fresh clone runs to see what the product produces."""
    import shutil
    from throughlog import demo as demomod
    out = BASE_DIR / "data" / "demo"
    # Store under events/ (the shape the bus produces) so the dashboard's Timeline
    # and time-per-project chart discover the demo day via the normal events path.
    store = out / "events" / f"{demomod.DEMO_DAY}.jsonl"
    journal = out / "journal"

    # The archive is append-only, so regenerate from a clean slate each run —
    # the demo must show exactly one day, however many times it is invoked.
    if out.exists():
        shutil.rmtree(out, ignore_errors=True)
    demomod.write_demo_thinlog(store)
    events = gather_events([store])
    print(f"[tl] demo: {len(events)} synthetic events -> {journal}  (no key needed)")
    res = run_pipeline(events, demomod.DEMO_PROJECTS, journal_dir=journal,
                       client=None, today=demomod.DEMO_TODAY)
    # The keyless run can't produce the two LLM tiers; lay down the illustrative
    # living-overview + detailed-entries fixtures so the tour shows all three tiers.
    demomod.seed_demo_journal(journal)
    print(f"[tl] attribution: {_attribution_counts(events)}")
    for pd in res.projects:
        print(f"  {pd.project_id}: {pd.event_count} events")

    if args.no_serve:
        print(f"[tl] demo journal written to {journal}. "
              f"Run `tl serve --journal-dir {journal}` to view, or omit --no-serve.")
        return 0

    from throughlog.server import serve, DEFAULT_PORT
    registry = {p["id"]: p["name"] for p in demomod.DEMO_PROJECTS}
    serve(host=args.host, port=args.port if args.port is not None else DEFAULT_PORT,
          journal_dir=journal, data_dir_path=out, registry=registry,
          projects=demomod.DEMO_PROJECTS, open_browser=not args.no_browser)
    return 0


def cmd_report(args: argparse.Namespace) -> int:
    """Push the daily standup / summary to stdout, Slack, or a GitHub comment."""
    import os
    from throughlog import report as rpt
    cfg = load_config() if (BASE_DIR / "config.json").exists() else {}
    journal_dir = Path(args.journal_dir) if args.journal_dir \
        else BASE_DIR / cfg.get("paths", {}).get("journal_dir", "journal")
    rcfg = cfg.get("report", {}) or {}
    inp = rpt.load_inputs(journal_dir, date=args.date,
                          weekly=args.weekly, monthly=args.monthly)
    rollup = args.weekly or args.monthly       # both pick a multi-day rollup format

    if args.slack:
        webhook = (args.slack_webhook or os.environ.get("TL_SLACK_WEBHOOK")
                   or rcfg.get("slack_webhook"))
        if not webhook:
            print("[tl] no Slack webhook — set --slack-webhook, $TL_SLACK_WEBHOOK, "
                  "or report.slack_webhook in config.json.")
            return 1
        res = rpt.post_slack(webhook, rpt.slack_payload(inp, weekly=rollup))
        print(f"[tl] slack: {'ok' if res.ok else 'FAILED — ' + res.error}")
        return 0 if res.ok else 1

    if args.github:
        token = (args.github_token or os.environ.get("GITHUB_TOKEN")
                 or rcfg.get("github_token"))
        if not token:
            print("[tl] no GitHub token — set --github-token, $GITHUB_TOKEN, "
                  "or report.github_token in config.json.")
            return 1
        try:
            body = rpt.github_markdown(inp, weekly=rollup)
            res = rpt.post_github_comment(args.github, body, token)
        except ValueError as exc:
            print(f"[tl] {exc}")
            return 1
        print(f"[tl] github {args.github}: {'ok' if res.ok else 'FAILED — ' + res.error}")
        return 0 if res.ok else 1

    print(rpt.stdout_text(inp, weekly=rollup))
    return 0


def cmd_ask(args: argparse.Namespace) -> int:
    """Answer a natural-language question grounded in the synthesized journal."""
    from throughlog import ask as askmod
    from throughlog import config as cfgmod
    cfg = load_config() if (BASE_DIR / "config.json").exists() else {}
    journal_dir = Path(args.journal_dir) if args.journal_dir \
        else BASE_DIR / cfg.get("paths", {}).get("journal_dir", "journal")

    question = " ".join(args.question).strip()
    if not question:
        print('[tl] ask needs a question, e.g.  tl ask "what did I ship on checkout?"')
        return 1

    corpus = askmod.load_corpus(journal_dir, project=args.project)
    if not corpus:
        where = f"{journal_dir}" + (f" (project {args.project})" if args.project else "")
        print(f"[tl] no journal found in {where} — run `tl synthesize` or `tl demo` first.")
        return 1

    client = build_client(cfg, enable=not args.no_llm)
    ans = askmod.answer(question, corpus, client, top_k=args.top,
                        projects=cfgmod.registered_projects())
    print(ans.text)
    if ans.note:
        print(f"\n[tl] {ans.note}")
    if ans.error:
        print(f"\n[tl] (llm unavailable: {ans.error} — showed retrieved sections instead)")
    if args.show_sources and ans.sources:
        print("\n— sources: " + ", ".join(dict.fromkeys(ans.sources)))
    return 0


def cmd_pull(args: argparse.Namespace) -> int:
    """Pull tracked remote accounts (GitHub) into the thin-log via the bus/gate."""
    import os
    from throughlog import config as cfgmod
    from throughlog.bus import EventBus
    from throughlog.sources import github_pull

    cfg = load_config() if (BASE_DIR / "config.json").exists() else {}
    projects = load_projects()
    token = (args.token or os.environ.get("GITHUB_TOKEN")
             or cfg.get("integrations", {}).get("github", {}).get("token"))
    if not token:
        print("[tl] no GitHub token — set --token, $GITHUB_TOKEN, or "
              "integrations.github.token in config.json.")
        return 1

    remotes = github_pull.tracked_remotes(projects)
    pullable = [r for r in remotes if github_pull.owner_repo(r)]
    if not pullable:
        print("[tl] no GitHub remotes in projects.json signals.git_remotes — nothing to pull.")
        return 0

    ddir = cfgmod.data_dir(cfg)
    bus = EventBus(ddir / "events", cfgmod.build_allowlist(cfg, projects),
                   store=store.Database(ddir / store.DB_NAME))
    print(f"[tl] pulling {len(pullable)} GitHub repo(s){' (watch)' if args.watch else ''}…")
    try:
        n = github_pull.pull_github_live(bus, token=token, projects=projects,
                                         once=not args.watch, interval_sec=args.interval)
    finally:
        bus.close()
    print(f"[tl] pulled {n} event(s). {bus.stats()}")
    return 0


def cmd_capture(args: argparse.Namespace) -> int:
    """Run the live capture supervisor until Ctrl+C."""
    from throughlog.capture import run_capture
    from throughlog.lock import AlreadyRecording
    try:
        run_capture(enable_agents=not args.no_agents,
                    enable_git=not args.no_git,
                    enable_shell=not args.no_shell,
                    hotkeys=not args.no_hotkeys,
                    heartbeat_sec=args.heartbeat)
    except AlreadyRecording as exc:
        print(f"[tl] {exc}. Nothing was started.")
        return 1
    return 0


def cmd_tray(args: argparse.Namespace) -> int:
    """Run live capture behind a system-tray icon (needs the `capture` extra)."""
    from throughlog.lock import AlreadyRecording
    from throughlog.tray import run_tray
    try:
        run_tray(enable_agents=not args.no_agents,
                 enable_git=not args.no_git,
                 enable_shell=not args.no_shell,
                 heartbeat_sec=args.heartbeat)
    except AlreadyRecording as exc:
        print(f"[tl] {exc}. Nothing was started.")
        return 1
    return 0


def cmd_autostart(args: argparse.Namespace) -> int:
    """Enable / disable capturing at logon (no admin needed — on Windows this is a
    per-user Startup-folder launcher, not a scheduled task)."""
    from throughlog import deploy
    if args.action == "enable":
        ok, out = deploy.enable_autostart(
            tray=args.tray, no_agents=args.no_agents,
            no_git=args.no_git, no_shell=args.no_shell)
        if ok:
            kind = "tray" if args.tray else "headless app"
            run_now = "tray" if args.tray else "up"
            print(f"[tl] autostart enabled ({kind}) — capture starts at your next "
                  f"logon. Start it now with `tl {run_now}`.")
    elif args.action == "disable":
        ok, out = deploy.disable_autostart()
        if ok:
            print("[tl] autostart disabled.")
    else:
        ok, out = deploy.task_status(deploy.CAPTURE_TASK)
    if out:
        print(out)
    return 0 if ok else 1


def cmd_hook(args: argparse.Namespace) -> int:
    """Install/remove/inspect a drop-in AI-agent hook (Claude Code, Cursor)."""
    from throughlog import hooks
    if args.action == "enable":
        ok, out = hooks.install_hook(args.tool, scope=args.scope)
        if ok:
            print(f"[tl] {out}")
            print("[tl] make sure `tl capture` / `tl up` is running (or "
                  "`tl autostart enable`) so reports land immediately — a report "
                  "posted while capture is offline is still queued in the drop "
                  "folder and picked up on the next run.")
        else:
            print(f"[tl] {out}")
        return 0 if ok else 1
    if args.action == "disable":
        ok, out = hooks.uninstall_hook(args.tool, scope=args.scope)
    else:
        ok, out = hooks.hook_status(args.tool, scope=args.scope)
    print(f"[tl] {out}")
    return 0 if ok else 1


def cmd_local(args: argparse.Namespace) -> int:
    """Download & serve a local GGUF model — the no-key, no-egress backend. Composes the pure
    helpers in ``throughlog.llm.local``; the optional dep is only needed to *serve*."""
    from throughlog.config import load_config
    from throughlog.llm import local as L

    if args.action == "list":
        reg = L.load_registry()
        print(f"Curated local models (default: {reg.get('default','')}, quant "
              f"{reg.get('default_quant', L.DEFAULT_QUANT)}):\n")
        for m in reg.get("models", []):
            star = "  ★ recommended" if m.get("recommended") else ""
            print(f"  {m['id']}{star}")
            print(f"      {m.get('name','')} — ~{m.get('approx_gb','?')} GB — {m.get('license','')}")
            if m.get("note"):
                print(f"      {m['note']}")
        print("\nAny GGUF also works:  tl local pull hf.co/<org>/<repo>[:quant]")
        return 0

    if args.action == "status":
        d = L.models_dir()
        print(f"models dir : {d}")
        inst = L.installed_models(d)
        for r in inst:
            print(f"  downloaded: {r['name']}  ({r['size_bytes'] / 1e9:.2f} GB)")
        if not inst:
            print("  (none downloaded — `tl local pull <alias>`)")
        oll = L.ollama_models()
        print(f"ollama     : {'running' if oll else 'not detected'}")
        for r in oll:
            print(f"  ollama: {r['name']}")
        llama = "installed" if L.have_llama_cpp() else 'not installed (pip install "throughlog[local]")'
        print(f"llama-cpp  : {llama}")
        srv = L.server_status()
        if srv["running"]:
            print(f"server     : running (pid {srv['pid']}) at {srv['endpoint']}/v1  "
                  f"n_ctx={srv['n_ctx']}  model={Path(srv['model']).name}")
        elif srv["foreign"]:
            print(f"server     : port {srv['port']} is in use by something we did not start")
        else:
            print("server     : not running (`tl local serve`)")
        llm = (load_config() or {}).get("llm", {})
        from throughlog.llm.client import _derive_mode
        mode = _derive_mode(llm.get("mode"), str(llm.get("provider", "") or ""))
        egress = {"local": "none — local only, enforced",
                  "hybrid": "ALLOWED — falls back to the cloud model when local fails",
                  "cloud": "cloud endpoint"}[mode]
        print(f"config     : mode={mode}  provider={llm.get('provider')}  "
              f"local_model={llm.get('local_model','')}  "
              f"local_endpoint={llm.get('local_endpoint','')}")
        print(f"egress     : {egress}")
        if mode != "cloud":
            window, source = L.resolve_context_detail(
                str(llm.get("local_endpoint", "") or ""),
                str(llm.get("local_model", "") or ""),
                override=int(llm.get("local_context", 0) or 0))
            print(f"context    : {window} tokens ({source}) — prompts are budgeted to fit it")
            if source == "assumed":
                print("             set llm.local_context to your server's real --n_ctx; "
                      "llama.cpp's API does not report it")
        return 0

    if args.action == "pull":
        def _prog(done: int, total: int) -> None:
            gb = done / 1e9
            tg = total / 1e9 if total else 0
            pct = (done / total * 100) if total else 0
            print(f"\r  {gb:.2f}/{tg:.2f} GB ({pct:4.1f}%)", end="", flush=True)
        try:
            path = L.pull(args.model, quant=args.quant, progress=_prog)
        except L.LocalError as exc:
            print(f"\n[tl] {exc}")
            return 1
        print(f"\n[tl] downloaded: {path}")
        if args.use:
            L.configure(endpoint=L.endpoint_url(host=args.host, port=args.port),
                        model=L.DEFAULT_ALIAS)
            print(f"[tl] config now points at the local endpoint. Start it with:\n"
                  f"     tl local serve \"{path}\" --port {args.port}")
        else:
            print(f"[tl] next: tl local serve \"{path}\" --use")
        return 0

    if args.action == "stop":
        if L.stop_server():
            print("[tl] local model server stopped.")
            return 0
        print("[tl] no local model server of ours is running.")
        return 1

    if args.action == "serve":
        model = args.model
        if not model:
            inst = L.installed_models()
            if not inst:
                print("[tl] no model downloaded — run `tl local pull <alias>` first.")
                return 1
            model = inst[0]["file"]
        endpoint = L.endpoint_url(host=args.host, port=args.port)
        if args.use:
            L.configure(endpoint=endpoint, model=L.DEFAULT_ALIAS)
            print(f"[tl] config set to mode=local at {endpoint}/v1 (model id: {L.DEFAULT_ALIAS}) "
                  f"— no prompt will leave this machine.")
        warn = L.ram_warning(args.n_ctx, _approx_gb_for(L, model))
        if warn:
            print(f"[tl] warning: {warn}")
        try:
            threads = f", n_threads={args.n_threads}" if args.n_threads else ""
            print(f"[tl] serving {model} at {endpoint}/v1 with n_ctx={args.n_ctx}{threads} "
                  f"— Ctrl+C to stop.")
            proc = L.serve(model, host=args.host, port=args.port, n_ctx=args.n_ctx,
                           n_threads=args.n_threads)
            try:
                proc.wait()
            finally:                     # foreground exit: don't leave a stale heartbeat
                L.clear_serve_status()
            return proc.returncode or 0
        except KeyboardInterrupt:
            L.clear_serve_status()
            return 0
        except L.LocalError as exc:
            print(f"[tl] {exc}")
            return 1
    return 0


def _approx_gb_for(L: Any, model_file: str) -> float:
    """The on-disk size of the GGUF we're about to serve, in GB — the input to the RAM
    warning. Measured, with the registry's published estimate as the fallback."""
    try:
        return Path(model_file).stat().st_size / (1 << 30)
    except OSError:
        pass
    for m in L.load_registry().get("models", []):
        if m.get("id") and m["id"] in str(model_file):
            return float(m.get("approx_gb") or 0.0)
    return 0.0


def cmd_schedule(args: argparse.Namespace) -> int:
    """Register / remove the nightly-synthesis Windows scheduled task."""
    from throughlog import deploy
    if args.action == "enable":
        ok, out = deploy.enable_nightly(time_hhmm=args.time, no_llm=args.no_llm)
        if ok:
            mode = " (deterministic-only)" if args.no_llm else ""
            print(f"[tl] nightly synthesis scheduled for {args.time}{mode} — "
                  f"task '{deploy.SYNTHESIS_TASK}'.")
    elif args.action == "disable":
        ok, out = deploy.disable_nightly()
        if ok:
            print(f"[tl] nightly synthesis disabled — removed task '{deploy.SYNTHESIS_TASK}'.")
    else:
        ok, out = deploy.task_status(deploy.SYNTHESIS_TASK)
    if out:
        print(out)
    return 0 if ok else 1


def _setup_run_init(root: Path) -> list[str]:
    """Scan ``root`` for git repos and merge them into projects.json (the same
    deterministic discovery as ``tl init``). Returns a one-item recap list on
    success, empty otherwise. Never scans anything the user didn't name."""
    from throughlog import onboard
    root = root.expanduser()
    if not root.exists():
        print(f"[tl] scan root does not exist: {root} — skipping project discovery.")
        return []
    out_path = BASE_DIR / "projects.json"
    discovered, existing, path = onboard.init_registry(
        root, out_path, max_depth=4, dry_run=False, client=None)
    if not discovered:
        print(f"[tl] no new git repos found under {root} "
              f"({len(existing)} already registered).")
        return []
    print(f"[tl] added {len(discovered)} project(s) (kept {len(existing)} existing):")
    for p in discovered:
        print(f"  + {p['id']}: {p['signals']['paths'][0]}")
    print(f"[tl] wrote {path}. Review keywords/window_patterns any time in Settings.")
    return [f"{len(discovered)} project(s)"]


def cmd_key(args: argparse.Namespace) -> int:
    """Say where the model key is kept, move an old one out of config.json, or delete the
    saved one. Moving is a command because nothing rewrites config.json unasked."""
    from throughlog import appconfig, keystore

    if args.action == "move":
        problem = appconfig.move_key()
        print(f"[tl] key not moved: {problem}." if problem else
              f"[tl] key moved to {keystore.CREDENTIALS} and erased from config.json.")
        return 1 if problem else 0
    if args.action == "remove":
        keys = keystore.system_store()
        try:
            if keys is None:
                raise OSError(keystore.UNAVAILABLE)
            print(f"[tl] key deleted from {keystore.CREDENTIALS}." if keys.delete()
                  else f"[tl] there was no key in {keystore.CREDENTIALS}.")
        except OSError as exc:
            print(f"[tl] {exc}.")
            return 1
    source = appconfig.key_source()
    print(f"[tl] The model key in use comes from {source}." if source
          else "[tl] No model key is set.")
    if source == keystore.CONFIG_FILE and args.action == "status":
        print("[tl] It is plain text there. `tl key move` puts it in "
              f"{keystore.CREDENTIALS}.")
    return 0


def cmd_defaults(args: argparse.Namespace) -> int:
    """Show the new defaults this settings file does not use, apply the named ones, or
    keep everything as it is. Only the last two write to config.json."""
    from throughlog import upgrade

    try:
        if args.names and args.action != "apply":
            raise ValueError(f"`tl defaults {args.action}` takes no names. "
                             "Nothing was changed.")
        if args.action == "apply":
            print(f"[tl] {upgrade.applied_message(upgrade.apply(args.names))}")
            return 0
    except ValueError as exc:
        print(f"[tl] {exc}")
        return 1
    if args.action == "dismiss":
        upgrade.dismiss()
        print(f"[tl] {upgrade.DISMISSED}")
        return 0
    try:
        config = load_config()
    except FileNotFoundError:
        config = None
    n = upgrade.current()
    if config is None or not n:
        print("[tl] There are no new defaults to review.")
        return 0
    print("[tl] New in this version. Nothing changes unless you choose it.")
    for line in upgrade.text_lines(n, config):
        print(f"  {line}")
    if n.offers:
        print("[tl] Use some of them: tl defaults apply NAME [NAME ...]")
    print("[tl] Keep your settings and hide this: tl defaults dismiss")
    return 0


def _setup_print_plan(state, steps) -> None:
    """Read-only: print the detected machine state + recommended steps. This is what
    ``tl setup --plan`` emits — the call an agent makes to surface options to the
    user without changing anything."""
    print("[tl] ThroughLog setup — current state (nothing has been changed):")
    print(f"     platform      : {state.platform}")
    print(f"     agent tools   : {', '.join(state.agent_tools) or 'none detected'}")
    for tool in state.agent_tools:
        print(f"       - {tool} hook : {'installed' if state.hooks_installed.get(tool) else 'not installed'}")
    print(f"     projects      : {state.project_count} registered")
    print(f"     LLM key       : {'set' if state.key_set else 'not set'}")
    print(f"     nightly       : {state.nightly_at or 'off'}")
    print(f"     capture@logon : {'on' if state.autostart_on else 'off'}")
    print(f"     recording now : {'yes' if state.capture_live else 'no'}")
    print(f"     disk encryption: {state.disk_encryption}")
    if diskcrypt.ADVICE[state.disk_encryption]:
        print(f"         {diskcrypt.ADVICE[state.disk_encryption]}")
    print("\n[tl] Recommended steps:")
    for s in steps:
        mark = "[done]" if s.done else ("[n/a] " if not s.applicable else "[todo]")
        print(f"  {mark} {s.label}")
        print(f"         why: {s.why}")
        print(f"         run: {' '.join(s.command)}")
    print("\n[tl] Apply interactively with `tl setup`, or non-interactively with flags, "
          "e.g. `tl setup --yes --init <folder>`.")


def cmd_setup(args: argparse.Namespace) -> int:
    """Guided, approval-gated onboarding — walk the user through the whole powerhouse
    one opt-in step at a time (agent hooks, project discovery, the LLM key, nightly
    synthesis, capture-at-logon, launching the app). Composes existing guarded
    building blocks; touches neither the pipeline nor the privacy gate.

    `--plan` prints the detected state + recommendations and changes nothing (the
    read-only call an installing agent makes). A non-interactive run with no explicit
    choice falls back to `--plan` rather than hanging on a prompt."""
    from throughlog import setup_flow as sf

    state = sf.detect_state()
    steps = sf.plan_steps(state)
    interactive = sys.stdin.isatty()

    explicit = any(v is not None and v is not False for v in (
        args.hooks, args.init, args.key, args.nightly, args.autostart, args.start,
    )) or args.no_init or args.no_nightly
    if args.plan or (not interactive and not args.yes and not explicit):
        _setup_print_plan(state, steps)
        return 0

    def want(flag: bool | None, question: str, *, default: bool = True) -> bool:
        if flag is not None:
            return flag
        return sf.confirm(question, default=default, assume_yes=args.yes)

    print("[tl] ThroughLog setup — turning on the powerhouse, one opt-in step at a time.\n")
    enabled: list[str] = []

    # 1. Agent hooks (Claude Code / Cursor) — record what your agents do.
    if args.hooks is not False:
        from throughlog import hooks
        if state.agent_tools:
            for tool in state.agent_tools:
                if state.hooks_installed.get(tool):
                    print(f"[tl] {tool} hook already installed — skipping.")
                    continue
                if want(args.hooks, f"Install the {tool} hook so it records into your journal?"):
                    ok, msg = hooks.install_hook(tool, scope=args.scope)
                    print(f"[tl] {msg}")
                    if ok:
                        enabled.append(f"{tool} hook")
        elif args.hooks:
            print("[tl] no supported agent tool detected (~/.claude, ~/.cursor) — skipping hooks.")

    # 2. Project discovery — ONLY ever on a folder the user explicitly names, because
    #    a project's paths widen the privacy allowlist (what becomes observable).
    if args.no_init:
        print("[tl] skipping project discovery.")
    elif args.init:
        enabled += _setup_run_init(Path(args.init))
    elif interactive and not args.yes:
        if sf.confirm("Scan a folder for your git repos now? (registers them so they're "
                      "observed — you'll name the folder)", default=(state.project_count == 0)):
            default_root = str(Path.home() / "projects")
            root = sf.ask_text(f"Folder to scan [{default_root}]:", default=default_root)
            if root:
                enabled += _setup_run_init(Path(root))
    else:
        print("[tl] project discovery needs an explicit folder (it widens what's observed) "
              "— run `tl setup --init <folder>` when ready.")

    # 3. LLM key — explain what it buys, then offer to paste it (write-only, never echoed).
    if state.key_set:
        print("[tl] LLM key already set — skipping.")
    elif want(args.key, "Set an LLM API key now? (enables the narrative journal)"):
        print("[tl] An API key turns on the overview / detailed entries / executive-summary "
              "prose. Without one, ThroughLog still records and builds the deterministic "
              "archive + timeline — you just don't get the written narrative.")
        print("[tl] Get a free key at https://openrouter.ai/keys "
              "(default model: nvidia/nemotron-3-super-120b-a12b:free).")
        key = sf.ask_text("Paste your API key (blank to skip):", default="", secret=True)
        if key:
            from throughlog import appconfig
            problem = appconfig.save_key(key)
            print(f"[tl] API key saved as plain text in config.json: {problem}." if problem
                  else "[tl] API key saved in Windows Credential Manager.")
            enabled.append("LLM key")
        else:
            print("[tl] no key entered — add one any time in the dashboard Settings.")

    # 4. Nightly synthesis — the no-admin, in-app timer (runs inside `tl up`).
    if state.nightly_at:
        print(f"[tl] nightly synthesis already set for {state.nightly_at} — skipping.")
    elif not args.no_nightly:
        time = args.nightly
        if time is None and sf.confirm(
                "Synthesize your journal every night at 22:30?", default=True, assume_yes=args.yes):
            time = "22:30"
        if time:
            from throughlog import appconfig
            appconfig.update_schedule(time)
            print(f"[tl] nightly synthesis set for {time} — runs while `tl up` is open.")
            enabled.append(f"nightly @ {time}")

    # 5. Capture at logon — record the workday automatically (no admin).
    if state.autostart_on:
        print("[tl] capture-at-logon already enabled — skipping.")
    elif want(args.autostart, "Start capturing automatically at logon?"):
        from throughlog import deploy
        ok, out = deploy.enable_autostart()
        if ok:
            print("[tl] capture-at-logon enabled — starts at your next login.")
            enabled.append("capture at logon")
        if out:
            print(out)

    # Recap before the (possibly blocking) launch.
    if enabled:
        print(f"\n[tl] Setup complete. Enabled: {', '.join(enabled)}.")
    else:
        print("\n[tl] Setup complete — nothing changed.")

    # 6. Start now (blocks: serves capture + dashboard).
    if state.capture_live:
        print("[tl] ThroughLog is already running.")
        return 0
    if want(args.start, "Start ThroughLog now (open the dashboard)?"):
        ns = argparse.Namespace(
            host="127.0.0.1", port=None, journal_dir=None, data=None,
            no_capture=False, no_agents=False, no_git=False,
            no_shell=False, no_browser=False, heartbeat=30.0)
        return cmd_up(ns)
    print("[tl] Start the app any time with `tl up`.")
    return 0


# --------------------------------------------------------------------------- #
# Parser
# --------------------------------------------------------------------------- #
def _accept_removed_flags(parser: argparse.ArgumentParser) -> None:
    """``--no-clipboard`` does nothing now, but autostart launchers written by an
    earlier version still pass it, and they must keep starting."""
    parser.add_argument("--no-clipboard", action="store_true", help=argparse.SUPPRESS)


def _name_new_defaults() -> None:
    """Name new defaults that are not active, and settings of removed features, until the
    user has answered."""
    from throughlog import upgrade
    for line in upgrade.start_lines(upgrade.current()):
        print(f"[tl] {line}", file=sys.stderr)


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="tl", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="command", required=True)

    syn = sub.add_parser("synthesize", help="categorize + synthesize captured events")
    src = syn.add_mutually_exclusive_group()
    src.add_argument("--events", help="explicit thin-log JSONL file")
    src.add_argument("--date", metavar="YYYYMMDD", help="data/events/<date>.jsonl")
    src.add_argument("--replay", action="store_true",
                     help="the bundled real-day corpus in data/events_replay/")
    src.add_argument("--days", type=int, metavar="N",
                     help="the most recent N day-files (default: config "
                          "synthesis.run_window_days)")
    src.add_argument("--all", action="store_true",
                     help="every day-file on disk (the old default; a full backfill)")
    syn.add_argument("--redo", action="store_true",
                     help="re-write days the watermark already covers (use after "
                          "improving prompts, or to repair a journal)")
    syn.add_argument("--rebuild-partial", action="store_true",
                     help="with --date: write that day again although only a part of it can "
                          "be read. Says what is lost and asks first")
    syn.add_argument("--journal-dir", help="output directory (default: config paths.journal_dir)")
    syn.add_argument("--today", metavar="YYYY-MM-DD", help="date label for this run")
    syn.add_argument("--no-llm", action="store_true",
                     help="deterministic only: archive without overview/exec prose")
    syn.add_argument("--entries", action=argparse.BooleanOptionalAction, default=None,
                     help="force the tier-2 detailed entries on/off "
                          "(default: config synthesis.write_entries)")
    syn.add_argument("--summary", choices=("off", "weekly", "monthly"), default=None,
                     help="force the cross-project period summary cadence "
                          "(default: config synthesis.summary_cadence)")
    syn.add_argument("--skip-unchanged", action=argparse.BooleanOptionalAction,
                     default=None,
                     help="reuse a project's existing overview/entries when its events "
                          "are unchanged (saves LLM calls on re-runs; default: config "
                          "synthesis.skip_unchanged)")
    syn.set_defaults(func=cmd_synthesize)

    sm = sub.add_parser("summarize",
                        help="(re)build one weekly/monthly cross-project summary from the journal")
    sm_when = sm.add_mutually_exclusive_group()
    sm_when.add_argument("--week", action="store_true",
                         help="summarize the ISO week containing --date (default: this week)")
    sm_when.add_argument("--month", action="store_true",
                         help="summarize the calendar month containing --date")
    sm.add_argument("--date", metavar="YYYYMMDD",
                    help="a date in the target period (default: today)")
    sm.add_argument("--journal-dir", help="journal directory (default: config paths.journal_dir)")
    sm.add_argument("--no-llm", action="store_true",
                    help="deterministic only: concatenate the period's sections without prose")
    sm.set_defaults(func=cmd_summarize)

    ini = sub.add_parser("init",
                         help="auto-discover git repos under a root into projects.json")
    ini.add_argument("root", nargs="?", default=str(Path.home() / "projects"),
                     help="directory to scan for git repos (default ~/projects)")
    ini.add_argument("--out", metavar="PATH",
                     help="projects.json to write/merge (default: repo projects.json)")
    ini.add_argument("--depth", type=int, default=4, metavar="N",
                     help="max scan depth below the root (default 4)")
    ini.add_argument("--dry-run", action="store_true",
                     help="print what would be added; write nothing")
    ini.add_argument("--llm", action="store_true",
                     help="enrich each discovered repo via one metadata-only LLM call "
                          "(structure + README only; needs a key)")
    ini.set_defaults(func=cmd_init)

    ad = sub.add_parser("adopt",
                        help="track a project after the fact and reclaim its history")
    ad_who = ad.add_mutually_exclusive_group()
    ad_who.add_argument("--path", metavar="FOLDER",
                        help="folder to start tracking (registered if new, then adopted)")
    ad_who.add_argument("--project", metavar="ID",
                        help="an id already in projects.json")
    from throughlog.adopt import DEFAULT_SINCE_DAYS   # stdlib-only; keeps help in sync
    ad.add_argument("--since-days", type=int, default=DEFAULT_SINCE_DAYS, metavar="N",
                    help=f"how far back to replay commits (default {DEFAULT_SINCE_DAYS} days)")
    ad.add_argument("--since", metavar="WHEN",
                    help="explicit git --since window (e.g. '2026-01-01'); overrides --since-days")
    ad.add_argument("--llm", action="store_true",
                    help="write model prose while re-synthesizing. Default is deterministic: "
                         "it re-attributes the events and rebuilds archive.md, and leaves "
                         "existing prose untouched — the next nightly run writes it")
    ad.add_argument("--no-resynth", action="store_true",
                    help="replay commits only; skip re-attributing the affected days")
    ad.set_defaults(func=cmd_adopt)

    sg = sub.add_parser("suggest",
                        help="list folders with recorded work that no project covers")
    sg.add_argument("--min-minutes", type=float, default=10.0, metavar="M",
                    help="ignore folders with less than M minutes of focus (default 10)")
    sg.add_argument("--limit", type=int, default=20, metavar="N",
                    help="max folders to list (default 20)")
    sg.set_defaults(func=cmd_suggest)

    kp = sub.add_parser("key", help="where the model API key is kept (never shows it)")
    kp.add_argument("action", nargs="?", choices=["status", "move", "remove"], default="status",
                    help="move: from config.json to Windows Credential Manager; "
                         "remove: delete it from there")
    kp.set_defaults(func=cmd_key)

    dp = sub.add_parser("defaults", help="new defaults your settings file does not use yet")
    dp.add_argument("action", nargs="?", choices=["status", "apply", "dismiss"],
                    default="status",
                    help="apply: use the named ones; dismiss: keep your settings as they are")
    dp.add_argument("names", nargs="*", metavar="NAME", help="for example llm.reasoning_effort")
    dp.set_defaults(func=cmd_defaults)

    fg = sub.add_parser("forget",
                        help="permanently remove already-captured events from the log")
    fg_when = fg.add_mutually_exclusive_group()
    fg_when.add_argument("--last", metavar="DUR",
                         help="events from the last DUR (e.g. 30m, 2h, 3d)")
    fg_when.add_argument("--since", metavar="WHEN",
                         help="events at or after WHEN (14:00, 2026-08-07, full ISO)")
    fg.add_argument("--until", metavar="WHEN", help="events at or before WHEN")
    fg.add_argument("--date", action="append", metavar="YYYYMMDD",
                    help="restrict to this day file (repeatable)")
    fg.add_argument("--app", action="append", metavar="NAME",
                    help="events whose process (or a background window's) matches NAME")
    fg.add_argument("--title", action="append", metavar="TEXT",
                    help="events with TEXT anywhere in their payload (repeatable)")
    fg.add_argument("--project", action="append", metavar="ID",
                    help="events attributed to this project id (repeatable)")
    fg.add_argument("--yes", action="store_true",
                    help="skip the confirmation prompt (for scripts)")
    fg.set_defaults(func=cmd_forget)

    rt = sub.add_parser("retention",
                        help="report (or purge) raw events + diff sidecars past the "
                             "retention window; journal/ is never touched")
    rt.add_argument("--status", action="store_true",
                    help="report only — the default, and what the nightly path runs")
    rt.add_argument("--purge", action="store_true",
                    help="actually delete the reported files (also needs --yes)")
    rt.add_argument("--yes", action="store_true",
                    help="confirm the purge; without it --purge only reports")
    rt.add_argument("--days", type=int, default=None, metavar="N",
                    help="override the configured window for this run")
    rt.add_argument("--allow-auto", action="store_true",
                    help="agree once: from now on, delete old days that are safely in the "
                         "journal after each full synthesize")
    rt.add_argument("--stop-auto", action="store_true",
                    help="take that agreement back; old days are only reported")
    rt.set_defaults(func=cmd_retention)

    im = sub.add_parser("import",
                        help="bring the old day files into the database; shows what would "
                             "happen and asks first")
    what = im.add_mutually_exclusive_group()
    what.add_argument("--preview", action="store_true", help="only show it, write nothing")
    what.add_argument("--export", metavar="FOLDER",
                      help="go back: write complete day files, from the database and the old "
                           "files together, to put in place of those in data/events")
    what.add_argument("--purged-days", action="store_true",
                      help="list journal days whose events an older version deleted, and ask")
    what.add_argument("--old-files", action="store_true",
                      help="list the old files the database has replaced")
    what.add_argument("--delete-old-files", action="store_true",
                      help="list them, then ask before deleting")
    im.add_argument("--yes", action="store_true",
                    help="import or note deleted days without asking; never deletes files")
    im.add_argument("--data", metavar="FOLDER", help="use this data folder, not the live one")
    im.add_argument("--journal", metavar="FOLDER", help="the journal folder for --data")
    im.add_argument("--projects", metavar="FILE", help="the project list for --data")
    im.add_argument("--config", metavar="FILE",
                    help="privacy settings for --data (default: the built-in ones)")
    im.set_defaults(func=cmd_import)

    sv = sub.add_parser("serve", help="serve the local dashboard over the journal")
    sv.add_argument("--host", default="127.0.0.1", help="bind host (default 127.0.0.1)")
    sv.add_argument("--port", type=int, default=None, metavar="PORT",
                    help="bind port (default 8799)")
    sv.add_argument("--journal-dir", help="journal directory (default: config paths.journal_dir)")
    sv.add_argument("--data", help="data directory (default: config paths.data_dir)")
    sv.add_argument("--no-browser", action="store_true",
                    help="do not auto-open a browser window")
    sv.set_defaults(func=cmd_serve)

    dm = sub.add_parser("demo",
                        help="zero-config guided tour: build a demo day + open the dashboard")
    dm.add_argument("--host", default="127.0.0.1", help="bind host (default 127.0.0.1)")
    dm.add_argument("--port", type=int, default=None, metavar="PORT",
                    help="bind port (default 8799)")
    dm.add_argument("--no-serve", action="store_true",
                    help="synthesize the demo journal but do not start the dashboard")
    dm.add_argument("--no-browser", action="store_true",
                    help="start the dashboard but do not auto-open a browser")
    dm.set_defaults(func=cmd_demo)

    up = sub.add_parser("up",
                        help="the one-command app: start capture + open the dashboard")
    up.add_argument("--host", default="127.0.0.1", help="bind host (default 127.0.0.1)")
    up.add_argument("--port", type=int, default=None, metavar="PORT",
                    help="bind port (default 8799)")
    up.add_argument("--journal-dir", help="journal directory (default: config paths.journal_dir)")
    up.add_argument("--data", help="data directory (default: config paths.data_dir)")
    up.add_argument("--no-capture", action="store_true",
                    help="dashboard only — do not start live capture")
    _accept_removed_flags(up)
    up.add_argument("--no-agents", action="store_true", help="disable the agent drop-folder source")
    up.add_argument("--no-git", action="store_true", help="disable the local commit watcher")
    up.add_argument("--no-shell", action="store_true", help="disable the terminal-command watcher")
    up.add_argument("--no-browser", action="store_true", help="do not auto-open a browser")
    up.add_argument("--heartbeat", type=float, default=30.0, metavar="SEC",
                    help="status-file heartbeat interval (default 30s)")
    up.set_defaults(func=cmd_up)

    sct = sub.add_parser("shortcut",
                         help="create/remove a desktop + Start-menu launcher for `tl up`")
    sct.add_argument("action", nargs="?", choices=["create", "remove"], default="create")
    sct.set_defaults(func=cmd_shortcut)

    rp = sub.add_parser("report",
                        help="push the daily standup/summary to stdout/Slack/GitHub")
    rp.add_argument("--date", metavar="YYYY-MM-DD", help="report a specific day (default: newest)")
    rp_roll = rp.add_mutually_exclusive_group()
    rp_roll.add_argument("--weekly", action="store_true",
                         help="weekly rollup (prefers the synthesized weekly summary)")
    rp_roll.add_argument("--monthly", action="store_true",
                         help="monthly rollup (prefers the synthesized monthly summary)")
    rp.add_argument("--journal-dir", help="journal directory (default: config paths.journal_dir)")
    rp.add_argument("--stdout", action="store_true", help="print to stdout (default)")
    rp.add_argument("--slack", action="store_true", help="post to a Slack incoming webhook")
    rp.add_argument("--slack-webhook", metavar="URL",
                    help="Slack webhook (else $TL_SLACK_WEBHOOK / report.slack_webhook)")
    rp.add_argument("--github", metavar="OWNER/REPO#N",
                    help="post a comment to a GitHub issue/PR")
    rp.add_argument("--github-token", metavar="TOKEN",
                    help="GitHub token (else $GITHUB_TOKEN / report.github_token)")
    rp.set_defaults(func=cmd_report)

    ak = sub.add_parser("ask",
                        help="ask a natural-language question about your journal")
    ak.add_argument("question", nargs="+",
                    help='the question, e.g. "what did I ship on checkout this week?"')
    ak.add_argument("--journal-dir", help="journal directory (default: config paths.journal_dir)")
    ak.add_argument("--project", metavar="ID", help="restrict to one project's journal")
    ak.add_argument("--top", type=int, default=6, metavar="N",
                    help="passages to retrieve (default 6)")
    ak.add_argument("--no-llm", action="store_true",
                    help="deterministic retrieval only — print the matching sections")
    ak.add_argument("--show-sources", action="store_true",
                    help="print which journal sections were used")
    ak.set_defaults(func=cmd_ask)

    pl = sub.add_parser("pull",
                        help="pull tracked GitHub repos (commits/PRs/CI) into the thin-log")
    pl.add_argument("--github", action="store_true", help="pull from GitHub (default)")
    pl.add_argument("--token", metavar="TOKEN",
                    help="GitHub token (else $GITHUB_TOKEN / integrations.github.token)")
    pl.add_argument("--watch", action="store_true", help="keep polling instead of one pass")
    pl.add_argument("--interval", type=float, default=300.0, metavar="SEC",
                    help="poll interval when --watch (default 300s)")
    pl.set_defaults(func=cmd_pull)

    cap = sub.add_parser("capture", help="run the live capture supervisor (Ctrl+C to stop)")
    _accept_removed_flags(cap)
    cap.add_argument("--no-agents", action="store_true", help="disable the agent drop-folder source")
    cap.add_argument("--no-git", action="store_true", help="disable the local commit watcher")
    cap.add_argument("--no-shell", action="store_true", help="disable the terminal-command watcher")
    cap.add_argument("--no-hotkeys", action="store_true", help="disable whisper / pause hotkeys")
    cap.add_argument("--heartbeat", type=float, default=30.0, metavar="SEC",
                     help="status-file heartbeat interval (default 30s)")
    cap.set_defaults(func=cmd_capture)

    tr = sub.add_parser("tray", help="run live capture behind a system-tray icon")
    _accept_removed_flags(tr)
    tr.add_argument("--no-agents", action="store_true", help="disable the agent drop-folder source")
    tr.add_argument("--no-git", action="store_true", help="disable the local commit watcher")
    tr.add_argument("--no-shell", action="store_true", help="disable the terminal-command watcher")
    tr.add_argument("--heartbeat", type=float, default=30.0, metavar="SEC",
                    help="status-file heartbeat interval (default 30s)")
    tr.set_defaults(func=cmd_tray)

    au = sub.add_parser("autostart",
                        help="register/remove capture-on-logon (Windows Task Scheduler)")
    au.add_argument("action", choices=["enable", "disable", "status"])
    au.add_argument("--tray", action="store_true",
                    help="launch the tray UI at logon instead of headless capture")
    _accept_removed_flags(au)
    au.add_argument("--no-agents", action="store_true")
    au.add_argument("--no-git", action="store_true")
    au.add_argument("--no-shell", action="store_true")
    au.set_defaults(func=cmd_autostart)

    sc = sub.add_parser("schedule",
                        help="register/remove nightly synthesis (Windows Task Scheduler)")
    sc.add_argument("action", choices=["enable", "disable", "status"])
    sc.add_argument("--time", default="22:30", metavar="HH:MM",
                    help="daily run time (default 22:30)")
    sc.add_argument("--no-llm", action="store_true",
                    help="schedule deterministic-only synthesis (no API key needed)")
    sc.set_defaults(func=cmd_schedule)

    hk = sub.add_parser("hook",
                        help="install/remove a drop-in AI-agent hook (Claude Code, Cursor)")
    hk.add_argument("action", choices=["enable", "disable", "status"])
    hk.add_argument("tool", choices=["claude-code", "cursor"])
    hk.add_argument("--scope", choices=["user", "project"], default="user",
                    help="user settings (~/.claude, ~/.cursor) or this repo's "
                         "project settings (default: user)")
    hk.set_defaults(func=cmd_hook)

    lo = sub.add_parser(
        "local",
        help="download & serve a small local model (no API key, no egress)")
    lo.add_argument("action", choices=["pull", "serve", "stop", "status", "list"])
    lo.add_argument("model", nargs="?", default="",
                    help="alias (see `tl local list`) or hf.co/<org>/<repo>[:quant]; "
                         "for `serve`, an optional path to a downloaded .gguf")
    lo.add_argument("--quant", default=None,
                    help="quant to fetch, e.g. Q4_K_M (default) / Q5_K_M / Q8_0")
    lo.add_argument("--host", default="127.0.0.1", help="bind host for `serve` (default loopback)")
    lo.add_argument("--port", type=int, default=8080, help="port for `serve` (default 8080)")
    lo.add_argument("--n-ctx", dest="n_ctx", type=int, default=8192,
                    help="context window in tokens (default 8192). Bigger fits more of a day "
                         "in one call but costs RAM; llama.cpp's own default of 2048 is too "
                         "small for this pipeline's prompts")
    lo.add_argument("--n-threads", dest="n_threads", type=int, default=0,
                    help="CPU threads for `serve` (default: llama.cpp's own, half the logical "
                         "cores). On a CPU-only machine this is the main throughput knob — "
                         "try your physical core count if a nightly run is too slow")
    lo.add_argument("--use", action="store_true",
                    help="also point config.json at this local model (mode=local: no egress)")
    lo.set_defaults(func=cmd_local)

    st = sub.add_parser(
        "setup",
        help="guided, approval-gated onboarding (hooks, projects, key, nightly, autostart)")
    st.add_argument("-y", "--yes", action="store_true",
                    help="accept the suggested default for every yes/no step (agent-safe; "
                         "still won't paste a key or scan a folder it wasn't given)")
    st.add_argument("--plan", action="store_true",
                    help="print the detected state + recommended steps and exit — changes nothing")
    st.add_argument("--hooks", action=argparse.BooleanOptionalAction, default=None,
                    help="install/skip the detected agent hooks")
    st.add_argument("--init", metavar="ROOT", default=None,
                    help="scan ROOT for git repos and register them (widens the allowlist)")
    st.add_argument("--no-init", action="store_true", help="skip project discovery")
    st.add_argument("--key", action=argparse.BooleanOptionalAction, default=None,
                    help="offer/skip the LLM API-key step")
    st.add_argument("--nightly", metavar="HH:MM", nargs="?", const="22:30", default=None,
                    help="enable nightly synthesis at HH:MM (default 22:30)")
    st.add_argument("--no-nightly", action="store_true", help="skip nightly synthesis")
    st.add_argument("--autostart", action=argparse.BooleanOptionalAction, default=None,
                    help="enable/skip capture-at-logon")
    st.add_argument("--start", action=argparse.BooleanOptionalAction, default=None,
                    help="start (or don't) the app at the end")
    st.add_argument("--scope", choices=["user", "project"], default="user",
                    help="hook install scope (default: user)")
    st.set_defaults(func=cmd_setup)
    return ap


def main(argv: list[str] | None = None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    args = build_parser().parse_args(argv)
    # `defaults` says it itself; an import of a named folder leaves the live settings alone.
    if args.func is not cmd_defaults and not (args.func is cmd_import and args.data):
        _name_new_defaults()
    try:
        return args.func(args)
    except UnreadableFile as exc:      # a damaged settings file is a message, not a traceback
        print(f"[tl] {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
