"""Phase 2 — synthesis. The second (and last) permitted LLM place.

Consumes categorized v2 NormalizedEvents (attribution filled by Phase 1) and,
per project, produces:

  journal/project_<id>/archive.md  — append-across-days, idempotent-within-a-day,
                                     DETERMINISTIC (no LLM). Always written, even
                                     when the model is unreachable; re-synthesizing
                                     a day replaces that day's section (no dupes).
  journal/project_<id>/overview.md    — a living document rewritten by the LLM.
  journal/daily.md                 — newest-at-top per-project daily paragraphs.
  journal/executive_summary.md     — cross-project executive summary (LLM).

Resilience (C5): the archive is built from event data alone and is written first.
Any LLM failure leaves the overview unchanged and the daily/exec text falls back to a
deterministic concatenation — events are never lost and the run never crashes.
The egress gate is re-run inside `client.chat` before every send (see llm/client).
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from throughlog import activity, daystatus, generated, oldtime, purged, sysproc
from throughlog.categorize import title_rule
from throughlog.schema import (
    NormalizedEvent,
    FOCUS_SESSION, DEEP_WORK, LONG_RUN, FILE_CHANGE, GIT_COMMIT,
    NARRATION, CLIPBOARD, IDLE_START, IDLE_END, AGENT_REPORT, SHELL_COMMAND,
)
from throughlog.llm.client import LLMError, leaves_computer
from throughlog.privacy.titles import WINDOW_TYPES, for_cloud
from throughlog.timeline import save_count
from throughlog.llm.prompts import (
    DAILY_SEP, build_overview_prompt, build_chunk_summary_prompt,
    build_exec_summary_prompt, build_entry_prompt, build_batched_entry_prompt,
    build_period_summary_prompt, est_tokens,
)

# A single project's event batch is condensed via the LLM before the overview
# rewrite once it exceeds this, so a huge day never blows the context window.
CHUNK_SIZE = 150


@dataclass(frozen=True)
class SynthesisOptions:
    """Opt-in Phase-2 knobs. The default is OFF/identical-to-before so library callers
    and tests are byte-identical; the shipped config.example.json turns entry-writing ON
    (the product default). See config.py::synthesis_options_from."""
    write_entries: bool = False         # produce the tier-2 detailed entries/<period>.md
    entry_max_tokens: int = 1500
    # How entries (still one per DAY) are grouped into files: "month" ->
    # entries/<YYYY-MM>.md, "week" -> entries/<YYYY-Www>.md. Entry granularity is
    # unchanged; only the file partition changes.
    entry_period: str = "month"
    # The durable cross-project retrospective tier: "off" | "weekly" | "monthly" ->
    # journal/summaries/<period>.md, distilled from the gated entries/archive sections.
    summary_cadence: str = "off"
    # Opt-in re-run economy (default OFF): when a project's event batch is byte-for-byte
    # unchanged since its last synthesis, reuse the already-written overview/entries
    # instead of re-billing the LLM. The deterministic archive is still rewritten. Never
    # skips a project that changed, so it can't drop work the pipeline needs.
    skip_unchanged: bool = False
    # F1/F2 — batched entry calls + chunk-not-condense input budget. All three default to
    # the current per-day, condense-on-overflow behavior so library callers/tests stay
    # byte-identical; config.example.json opts into the product defaults (adaptive/auto/7).
    entry_batch: str = "day"        # "day" | "week" | "adaptive"
    # Per-call INPUT budget in ~4-char tokens (est_tokens). 0 => legacy _activity_block
    # condense path (byte-identical). >0 => chunk-not-condense: whole days are packed into
    # units under this budget and each unit is one call with RAW event lines (no summary).
    max_input_tokens: int = 0
    max_batch_days: int = 7         # hard span cap (calendar days) per unit for week/adaptive
    # Ignore the per-day watermark and re-write every day in the batch. The escape
    # hatch for the two cases where "already written" is the wrong answer: the
    # prompts improved, or the journal on disk is damaged and needs rebuilding.
    redo: bool = False


DEFAULT_SYNTHESIS = SynthesisOptions()

# Attribution ids that mean "no project" — never synthesized. needs_review events
# carry project_id=None and are likewise skipped (they live in the review queue).
SKIP_PROJECT_IDS = frozenset({None, "__unrelated__"})

# Event types that carry no journal-worthy narrative on their own.
_QUIET_TYPES = frozenset({IDLE_START, IDLE_END})


def _as_int(v: Any, default: int = 0) -> int:
    """Coerce a persisted-payload value to int; junk (str/None/list) -> default.
    Synthesis is built from payloads that may carry attacker-influenced numerics
    (the same type-discipline gap as F-01's clock_offset_sec). The deterministic
    archive must never crash on a bad duration_sec — the module's C5 'never
    crashes' contract. Accepts int-ish floats and numeric strings ("12", "12.5")."""
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return default


# --------------------------------------------------------------------------- #
# Result records
# --------------------------------------------------------------------------- #
@dataclass
class ProjectJournal:
    project_id: str
    event_count: int
    archive_section: str           # deterministic markdown appended to archive.md
    overview_md: str                  # full rewritten overview (or unchanged on failure)
    daily_paragraph: str           # "" when the LLM did not produce one
    llm_calls: int = 0
    error: str | None = None
    # tier-2 detailed entries: {"YYYY-MM": merged dated sections} routed to month files.
    entries_by_period: dict[str, str] = field(default_factory=dict)
    entry_calls: int = 0
    entry_error: str | None = None
    # Days this run wrote a REAL entry for — the only days the watermark may record.
    # Positive framing on purpose: a path that forgets to add a day costs one retry,
    # whereas a "degraded days" list that forgets one silently locks the fallback in
    # as if it were the finished article. Empty is therefore always the safe answer,
    # which is what a keyless run (no client -> no entries at all) returns.
    entered_days: set[str] = field(default_factory=set)
    day_errors: dict[str, str] = field(default_factory=dict)   # day -> why it has no entry
    problems: list[str] = field(default_factory=list)          # every failed model step


@dataclass
class SynthesisRun:
    today: str
    projects: list[ProjectJournal] = field(default_factory=list)
    exec_summary: str = ""
    exec_error: str | None = None
    # Period keys (e.g. "2026-W26" / "2026-06") whose summaries/<key>.md this run wrote.
    summaries: list[str] = field(default_factory=list)
    summary_error: str | None = None
    # ISO dates (e.g. "2026-08-08") whose shapes/<date>.json this run wrote.
    shapes: list[str] = field(default_factory=list)
    # (project, day) pairs this run sent to the LLM vs. left alone because the
    # watermark said they were already current. Reported by `tl synthesize` and by
    # the dashboard, because "it ran and wrote nothing" and "it never ran" are the
    # two states the user could not previously tell apart.
    days_written: int = 0
    days_skipped: int = 0
    days_failed: int = 0
    days_facts_only: int = 0
    problems: list[str] = field(default_factory=list)
    # Days (YYYYMMDD) that could not be read completely; each has a line in `problems`.
    partial: list[str] = field(default_factory=list)


# --------------------------------------------------------------------------- #
# Small deterministic helpers
# --------------------------------------------------------------------------- #
def _hhmm(ts: str) -> str:
    return ts[11:16] if len(ts) >= 16 else ts


def _date_key(ts: str) -> str:
    try:
        return datetime.fromisoformat(ts).strftime("%Y%m%d")
    except (ValueError, TypeError):
        return (ts or "")[:10].replace("-", "") or "00000000"


def _date_label(key: str) -> str:
    return f"{key[:4]}-{key[4:6]}-{key[6:]}" if len(key) == 8 and key.isdigit() else key


def _basename(path: str) -> str:
    return path.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]


def project_roots(project: dict[str, Any] | None) -> tuple[str, ...]:
    """A project's ``signals.paths`` in BOTH the raw and home-normalized forms.

    Both are needed because the two sides were written by different code:
    ``projects.json`` holds what the user configured (``C:\\Users\\me\\dev\\app``)
    while a persisted event holds what the gate wrote after
    ``normalize_home_paths`` (``~\\dev\\app``). Normalizing here with the gate's own
    function — rather than a second, weaker copy of the rule — is what guarantees
    the two agree. A failure to import it costs a prefix match, never a crash.
    """
    if not project:
        return ()
    paths = ((project.get("signals") or {}).get("paths")) or []
    out: list[str] = []
    for p in paths:
        s = str(p or "").strip()
        if not s:
            continue
        out.append(s)
        try:
            from throughlog.privacy.redactors import normalize_home_paths
            norm = normalize_home_paths(s)
            if norm and norm != s:
                out.append(norm)
        except Exception:
            pass
    return tuple(out)


def _rel_display(path: str, roots: Sequence[str]) -> str:
    """The project-relative portion of a captured path, else the bare basename.

    Folder is the most useful way to group a day's files ("36 in throughlog/,
    12 in tests/"), and it is the one thing the reader cannot recover once this
    function has reduced the entry to a basename. Discloses strictly *less* than
    the event it comes from: the path was already gated, allowlisted and
    home-normalized, and this keeps only the part below the project root.
    """
    norm = (path or "").replace("\\", "/").rstrip("/")
    if not norm:
        return ""
    best = ""
    for r in roots or ():
        rn = str(r).replace("\\", "/").rstrip("/")
        # Case-insensitive: the roots come from a config file a person typed and
        # the paths from the filesystem, and on Windows those routinely differ.
        if rn and len(rn) > len(best) and norm.lower().startswith(rn.lower() + "/"):
            best = rn
    if best:
        return norm[len(best) + 1:] or _basename(norm)
    return _basename(norm)


def _span(seconds: float) -> str:
    """Seconds as the coarsest unit that still says something ("1h 20m", "6m")."""
    secs = int(max(0.0, float(seconds or 0)))
    if secs >= 3600:
        return f"{secs // 3600}h {(secs % 3600) // 60}m"
    return f"{secs // 60}m" if secs >= 60 else f"{secs}s"


def _as_event(ev: Any) -> NormalizedEvent:
    return ev if isinstance(ev, NormalizedEvent) else NormalizedEvent.from_dict(ev)


def _digest_by_basename(events: list[NormalizedEvent]) -> dict[str, str]:
    """``basename -> "+34/-8: _post, _targets"`` folded across a day's events.

    Keyed by basename to match the archive's existing "Files changed" list rather
    than introduce a second, differently-keyed list of the same files. Counts add
    up and symbol names union across the day, so a file touched in four commits
    reads as everything worked on in it. Guarded for the same reason as
    :func:`_render_digest`.
    """
    try:
        from throughlog.privacy import diff_digest as dd
        payloads = [(e.payload or {}).get("diff_digest") for e in events]
        merged = dd.merge_by_basename([p for p in payloads if p])
        return {base: dd.render_file(fd) for base, fd in merged.items()}
    except Exception:
        return {}


def _render_digest(payload: Any) -> str:
    """``+34/-8: _post, _targets; code`` for a stored ``diff_digest``, else ``""``.

    Imported lazily and guarded because synthesis must survive anything a stored
    payload can be — this reads events off disk, including ones written by older
    versions, and a malformed digest is not a reason to lose a day's journal.
    """
    if not payload:
        return ""
    try:
        from throughlog.privacy import diff_digest as dd
        return dd.render_digest(payload)
    except Exception:
        return ""


# --------------------------------------------------------------------------- #
# Grouping
# --------------------------------------------------------------------------- #
def group_by_project(events: list[NormalizedEvent]) -> dict[str, list[NormalizedEvent]]:
    """Bucket categorized events by project id, skipping unattributed/needs_review."""
    groups: dict[str, list[NormalizedEvent]] = {}
    for ev in events:
        pid = ev.attribution.project_id if ev.attribution else None
        if pid in SKIP_PROJECT_IDS:
            continue
        groups.setdefault(pid, []).append(ev)
    return groups


# --------------------------------------------------------------------------- #
# Compact per-event summary (fed to the overview LLM)
# --------------------------------------------------------------------------- #
# How much of one commit message body the prompt carries. The archive keeps all of it.
_PROMPT_BODY_CHARS = 1000
_TRAILER_RE = re.compile(r"^(?:co-authored-by|signed-off-by):", re.IGNORECASE)


def commit_body_lines(payload: dict[str, Any]) -> list[str]:
    """The stored commit body, without blank lines and sign-off trailers.

    The subject says what changed; the body is where the reason is written down.
    """
    body = payload.get("body")
    if not isinstance(body, str):
        return []
    lines = (ln.strip() for ln in body.splitlines())
    return [ln for ln in lines if ln and not _TRAILER_RE.match(ln)]


def _cap_text(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit].rstrip() + "…"


def summarize_event(ev: NormalizedEvent) -> str:
    """A compact, gated-only, human-readable line (or block) for one event.
    Returns "" for events with nothing to narrate (idle)."""
    p = ev.payload or {}
    tm = _hhmm(ev.ts_wall)
    t = ev.type

    if t in (FOCUS_SESSION, DEEP_WORK, LONG_RUN):
        # Machine activity narrates as poorly as idle does, and worse than idle it
        # invites the model to write a sentence about it: an eight-hour block on the
        # antivirus is the largest number in the prompt, so the prose reaches for it.
        # It stays in the deterministic archive; it does not go to the LLM.
        if sysproc.is_machine_session(p):
            return ""
        dur = _as_int(p.get("duration_sec"))
        mode = p.get("mode", "")
        head = (f"[{tm}] {t}" if oldtime.is_old(p) else f"[{tm}] {t} {dur}s") + (f" ({mode})" if mode else "")
        parts = [head]
        # A denylisted app is anonymized, not dropped (privacy/app_policy.py), so the
        # day still reconstructs to its real hours. Say so explicitly — an unexplained
        # block is exactly the thing a reader wastes time re-investigating.
        if p.get("private"):
            parts.append("  private: app on the denylist — duration only")
            return "\n".join(parts)
        anchor = p.get("anchor") or p.get("process") or ""
        if anchor:
            proc = p.get("process", "")
            parts.append(f"  focus: {anchor}" + (f" [{proc}]" if proc else ""))
        if p.get("active_file"):
            parts.append(f"  file: {p['active_file']}")
        intent = p.get("intent")
        if isinstance(intent, dict) and intent.get("label"):
            parts.append(f'  intent: "{intent["label"]}"')
        # What kind of work this was, and where. Derived from the anchor at read
        # time (throughlog/activity.py) rather than stored, so an hour on a call
        # stops arriving as an unnamed block — including on days already captured.
        act = activity.classify(anchor, str(p.get("process", "")))
        if act.kind:
            parts.append(f"  kind: {act.kind}")
        if act.domain:
            parts.append(f"  site: {act.domain}")
        sats = [s.get("title", "") for s in p.get("satellites", []) or []
                if isinstance(s, dict) and s.get("title")]
        if sats:
            parts.append(f"  also: {', '.join(sats[:5])}")
        cmd = p.get("cmdline") or p.get("command")
        if cmd:
            parts.append(f"  cmd: {cmd}")
        return "\n".join(parts)

    # What changed, structurally. The digest is names + counts derived post-scrub
    # (privacy/diff_digest.py) — no diff text ever reaches this line, and therefore
    # none ever reaches an LLM. The bare "(+diff)" marker remains the fallback for
    # events captured before the digest existed, where all we know is that a
    # sidecar exists.
    digest = _render_digest(p.get("diff_digest"))
    diff_mark = f" ({digest})" if digest else (" (+diff)" if p.get("diff_ref") else "")

    if t == FILE_CHANGE:
        # Gradle wrote 27,922 of this store's 34,588 file events. Spending the
        # prompt on them crowds out the forty files the day was actually about,
        # and the model has no way to tell that `app/build/intermediates/...` is
        # not something a person chose to open (throughlog/generated.py).
        #
        # ``is_noise_event``, not ``is_generated_event``: the other half of the
        # question is the save scratch, whose *name* is the only thing that can
        # identify it. Capture drops those on sight now, but every day captured
        # before it did still holds them, and they reached the prompt looking
        # exactly like work — `sim/scenarios/<hex>.json x34` in a single day.
        if generated.is_noise_event(p):
            return ""
        n = save_count(p)
        many = f" x{n}" if n > 1 else ""
        return f"[{tm}] file {p.get('action', 'changed')}: {p.get('path', '')}{many}{diff_mark}"

    if t == GIT_COMMIT:
        actor = p.get("actor")
        who = f" by {actor}" if actor else ""
        files = p.get("files") or []
        fstr = f" ({len(files)} file{'s' if len(files) != 1 else ''})" if files else ""
        head = f"[{tm}] commit{who}: {p.get('message', '')}{fstr} [{p.get('repo', '')}]{diff_mark}"
        body = _cap_text("\n".join(commit_body_lines(p)), _PROMPT_BODY_CHARS)
        return "\n".join([head, *(f"    {ln}" for ln in body.splitlines())])

    if t == NARRATION:
        return f'[{tm}] narration: "{p.get("note", "")}"'

    if t == CLIPBOARD:
        return f"[{tm}] clipboard {p.get('kind', '')} {p.get('host', '')}".rstrip()

    if t == SHELL_COMMAND:
        dur = _as_int(p.get("duration_sec"))
        reps = _as_int(p.get("repeats"))
        tail = f" ×{reps}" if reps > 1 else ""
        return (f"[{tm}] ran: {p.get('command', '')} ({dur}s{tail})"
                f" in {p.get('cwd', '')}").rstrip()

    if t == AGENT_REPORT:
        import json
        summary = p.get("summary") or p.get("note") or json.dumps(p, ensure_ascii=False)[:160]
        return f"[{tm}] agent report ({ev.source.identity}): {summary}"

    if t in _QUIET_TYPES:
        return ""

    import json
    return f"[{tm}] {t}: {json.dumps(p, ensure_ascii=False)[:160]}"


# --------------------------------------------------------------------------- #
# Deterministic archive section (NO LLM)
# --------------------------------------------------------------------------- #
# How many leading folder segments the "Generated files" rollup keeps. Three is
# where `app/build/tmp` and `graphify-out/cache/ast` both land — deep enough to
# name the tool that wrote them, shallow enough not to reproduce the build tree.
_GEN_ROLLUP_DEPTH = 3


def _one_line(title: Any) -> str:
    """A window title can hold a line break, and what follows it must not read as a heading."""
    return " ".join(str(title).splitlines())


def build_archive_section(date_label: str, events: list[NormalizedEvent], *,
                          rel_to: Sequence[str] | None = None,
                          for_model: bool = False) -> str:
    """The permanent, append-only record for one date — derived purely from event
    data, so it survives any LLM outage.

    ``rel_to`` (a project's :func:`project_roots`) makes "Files changed" carry the
    project-relative path instead of the bare basename, which is what lets the
    dashboard group a day's files by folder. Omitted, the output is byte-identical
    to before that option existed — so every caller that does not care, and every
    archive already on disk, is unaffected.

    ``for_model`` leaves out the hours no total counts (`oldtime.py`). What is written to
    disk keeps them.
    """
    lines: list[str] = ["---", f"## {date_label}", ""]

    # A LONG_RUN owned by the antivirus or by `System Idle Process` is a fact about
    # the threshold, not about the day (throughlog/sysproc.py). It is separated
    # rather than dropped: the archive is the permanent record once retention ages
    # the raw store out, and "the scanner ran all night" is a real thing to be able
    # to look up — it just must not be counted as your hours, which is precisely
    # what one shared `### Sessions` heading made it.
    all_sessions = [e for e in events if e.type in (FOCUS_SESSION, DEEP_WORK, LONG_RUN)]
    sessions = [e for e in all_sessions if not sysproc.is_machine_session(e.payload)]
    machine = [e for e in all_sessions if sysproc.is_machine_session(e.payload)]
    if sessions:
        lines.append("### Sessions")
        for e in sessions:
            p = e.payload or {}
            dur = _as_int(p.get("duration_sec"))
            mode = p.get("mode", "")
            anchor = _one_line(p.get("anchor") or p.get("process") or "session")
            intent = p.get("intent")
            intent_str = ""
            if isinstance(intent, dict) and intent.get("label"):
                intent_str = f" — {_one_line(intent['label'])}"
            sats = [_one_line(s["title"]) for s in p.get("satellites", []) or []
                    if isinstance(s, dict) and s.get("title")]
            sat_str = f" — also: {', '.join(sats[:4])}" if sats else ""
            span = oldtime.NOT_TIMED if for_model and oldtime.is_old(p) else f"{dur}s"
            meta = f"{span}, {mode}" if mode else span
            lines.append(f"- {_hhmm(e.ts_wall)} — {anchor} ({meta}){intent_str}{sat_str}")
        lines.append("")

        # The number the day could never produce. Half of most days is not code, and
        # an hour on a call arrived here as a session on an app with no file and no
        # intent — captured, and unnameable. Derived from the anchor titles already
        # in these events (throughlog/activity.py), which is why it applies to every
        # day already on disk rather than only to days captured from here on.
        # A denylisted session has no anchor and no process, so it contributes to
        # nothing — private time stays private and stays uncounted.
        kinds = activity.rollup([(str((e.payload or {}).get("anchor", "")),
                                  str((e.payload or {}).get("process", "")),
                                  _as_int((e.payload or {}).get("duration_sec")))
                                 for e in sessions
                                 if not (for_model and oldtime.is_old(e.payload))])
        if kinds:
            lines.append("### Time by activity")
            for kind, secs in sorted(kinds.items(), key=lambda kv: -kv[1]):
                lines.append(f"- {kind}: {_span(secs)}")
            lines.append("")

    if machine:
        lines.append("### Machine activity")
        for e in machine:
            p = e.payload or {}
            name = _one_line(p.get("process") or p.get("anchor") or "process")
            span = oldtime.NOT_TIMED if for_model and oldtime.is_old(p) \
                else f"{_as_int(p.get('duration_sec'))}s"
            lines.append(f"- {_hhmm(e.ts_wall)} — {name} ({span})")
        lines.append("")

    commits = [e for e in events if e.type == GIT_COMMIT]
    if commits:
        lines.append("### Commits")
        for e in commits:
            p = e.payload or {}
            actor = p.get("actor")
            who = f" [{actor}]" if actor else ""
            lines.append(f"- {_hhmm(e.ts_wall)} — {p.get('message', '')}{who}")
            # Quoted, so a "## 2026-01-01" inside a message can never be read as a
            # day section (retention trusts those headings to decide what to purge).
            lines.extend(f"  > {ln}" for ln in commit_body_lines(p))
        lines.append("")

    # Agent activity — autonomous/remote reports are first-class in the record:
    # "what my agents did" is the wedge, so it must survive in the LLM-free archive.
    agents = [e for e in events if e.type == AGENT_REPORT]
    if agents:
        lines.append("### Agent activity")
        for e in agents:
            p = e.payload or {}
            who = e.source.identity or p.get("tool", "agent")
            summary = p.get("summary") or p.get("message") or p.get("note", "")
            lines.append(f"- {_hhmm(e.ts_wall)} — {who}: {summary}")
        lines.append("")

    # Deduped on the DISPLAY path, not the basename: two files called ``gate.py``
    # in different packages are two files, and collapsing them lost one outright.
    # With no ``rel_to`` the display path *is* the basename, so this is the old
    # behaviour exactly.
    files: list[str] = []
    gen_folders: dict[str, int] = {}
    seen_gen: set[str] = set()
    # The store keeps build output as a count of saves per folder, not as files.
    by_saves = any((e.payload or {}).get("folder") for e in events if e.type == FILE_CHANGE)
    for e in events:
        if e.type == FILE_CHANGE:
            p = e.payload or {}
            if p.get("folder"):           # the path is the folder, so stand in for a file in it
                p = {**p, "path": f"{p.get('path', '')}/."}
            name = _rel_display(p.get("path", ""), rel_to or ())
            if not name:
                continue
            if generated.is_generated_event(p):
                if by_saves or name not in seen_gen:
                    seen_gen.add(name)
                    # Keyed off the *display* path, so with no ``rel_to`` there is
                    # no folder to report and the rollup says only how many. That
                    # is the right way round: this section must never be the one
                    # place a path leaks into an archive that asked for basenames.
                    #
                    # Cut to the top of the subtree, because a build tree is deep
                    # and self-similar: the real store's worst day spreads 5,399
                    # files over `app/build/tmp/kotlin-classes/{debug,release}/com/
                    # nofrictionlabs/foldio/ui/...`, and twenty lines of that says
                    # less than two lines of "app/build/tmp — 2,318 files". The
                    # count is of the whole subtree, which is why no ellipsis is
                    # appended: the folder named is a real folder.
                    parts = name.replace("\\", "/").split("/")[:-1]
                    folder = "/".join(parts[:_GEN_ROLLUP_DEPTH])
                    gen_folders[folder] = gen_folders.get(folder, 0) + (
                        save_count(p) if by_saves else 1)
            elif name not in files:
                files.append(name)
    for e in commits + agents:
        for f in (e.payload or {}).get("files", []) or []:
            name = _rel_display(str(f), rel_to or ())
            if name and name not in files:
                files.append(name)
    if files:
        # Attach the structural digest where one exists. This is the tier that has
        # to carry it: the archive is the fallback for every LLM failure and, once
        # retention ages the raw store out, the permanent record. A bare list of
        # basenames is the least it could say; +N/-M and the symbols worked on is
        # the difference between "touched client.py" and a record of the work.
        # Digests stay keyed by basename (see _digest_by_basename): they are folded
        # from payloads that only ever knew the basename, so the lookup is keyed off
        # the display path rather than the map being re-keyed.
        digests = _digest_by_basename(events)
        lines.append("### Files changed")
        for n in files:
            frag = digests.get(_basename(n), "")
            lines.append(f"- {n} ({frag})" if frag else f"- {n}")
        lines.append("")

    # Rolled up by folder, not listed. Every other section here names each thing
    # it records, and this is the one place that would be wrong: a single day of
    # Android work contributes ~2,000 build artifacts, and 2,000 lines nobody will
    # read is how a permanent record stops being readable. The folder and the count
    # are the whole content — "Gradle rebuilt app/build 1,842 times" is the fact,
    # and the individual files are in the captured events for as long as retention keeps
    # them, which is exactly the tier that is allowed to age out.
    if gen_folders:
        total = sum(gen_folders.values())
        lines.append(f"### Generated files: {total}")
        unit = "save" if by_saves else "file"
        lines.append("Written by a build or tool, not counted as work."
                     + (" Counted by save, not by file." if by_saves else ""))
        known = sorted(({k: v for k, v in gen_folders.items() if k}).items(),
                       key=lambda kv: (-kv[1], kv[0]))
        for folder, n in known[:20]:
            lines.append(f"- {folder} — {n} {unit}{'s' if n != 1 else ''}")
        if len(known) > 20:
            # Said out loud rather than quietly truncated: the heading total
            # already counts these files, so a list that just stops would be a
            # list that disagrees with the number above it.
            lines.append(f"- …and {len(known) - 20} more folders")
        lines.append("")

    # What was run. Grouped by tool rather than listed one command per line: forty
    # `pytest` invocations are one activity ("tested, a lot"), and the archive is
    # the tier that has to stay readable years later. The exact command lines are
    # still in the timeline for anyone who needs them.
    cmds = [e for e in events if e.type == SHELL_COMMAND]
    if cmds:
        by_tool: dict[str, list[int]] = {}
        for e in cmds:
            p = e.payload or {}
            runs = max(1, _as_int(p.get("repeats")))
            rec = by_tool.setdefault(str(p.get("tool") or "command"), [0, 0])
            rec[0] += runs
            rec[1] += _as_int(p.get("duration_sec"))
        lines.append("### Commands run")
        for tool, (runs, secs) in sorted(by_tool.items(), key=lambda kv: -kv[1][1]):
            span = f", {secs // 60}m" if secs >= 60 else (f", {secs}s" if secs else "")
            lines.append(f"- {tool} ×{runs}{span}")
        lines.append("")

    notes = [e for e in events if e.type == NARRATION]
    if notes:
        lines.append("### Narration")
        for e in notes:
            lines.append(f'- [{_hhmm(e.ts_wall)}] "{(e.payload or {}).get("note", "")}"')
        lines.append("")

    clips = [e for e in events if e.type == CLIPBOARD]
    if clips:
        lines.append(f"### Clipboard captures: {len(clips)}")
        lines.append("")

    lines.append("---")
    lines.append("")
    return "\n".join(lines)


def _iter_dated_sections(text: str):
    """Yield ``(label, chunk)`` for each dated section in a framed markdown document.

    A section starts at a '---' line immediately followed by '## label'; the zero-width
    lookahead splits before each, keeping the frame attached. Shared by the idempotent
    merge and the period-summary collector so both parse archive/entries files identically."""
    import re
    for chunk in re.split(r"(?m)(?=^---\n## )", text or ""):
        if not chunk.strip():
            continue
        m = re.match(r"^---\n## (.+)", chunk)
        label = m.group(1).strip() if m else chunk[:60]
        yield label, chunk


def _merge_dated_sections(existing: str, incoming: str) -> str:
    """Idempotent append: every date section ('## <label>') appears exactly once.

    Shared by the deterministic archive.md and the LLM entries/<period>.md — both are
    append-only ACROSS days, but re-running synthesis for the SAME day must not duplicate
    that day's section: it REPLACES it with the freshly built one (which may now cover
    more events). Sections keep their order of first appearance; a brand-new date is
    appended at the end (risk register #5)."""
    from collections import OrderedDict

    merged: "OrderedDict[str, str]" = OrderedDict()
    for label, chunk in _iter_dated_sections(existing):
        merged[label] = chunk
    for label, chunk in _iter_dated_sections(incoming):
        merged[label] = chunk           # later same-label wins (replace, not append)
    return "".join(merged.values())


_FIRST_HEADING = re.compile(r"^### +(.+?)\s*$", re.M)
# How the deterministic archive section titles its lists (some carry ": N").
_RAW_HEADING = re.compile(
    r"^(Sessions|Files changed|Commits|Commands run|Machine activity|Time by activity|"
    r"Generated files|Narration|Agent activity|Clipboard)\b(: *\d+)?", re.I)


def is_raw_entry(chunk: str) -> bool:
    """Is this entry the deterministic stand-in rather than prose?"""
    first = _FIRST_HEADING.search(chunk)
    return bool(first and _RAW_HEADING.match(first.group(1)))


def _keep_written_prose(existing: str, incoming: str, failed_days: Iterable[str]) -> str:
    """``incoming`` without the raw stand-ins that would replace prose already on disk.

    A retry that fails has nothing better to offer than what an earlier run wrote. The new
    events are still in the archive, and the day stays "failed" so it is tried again."""
    failed = {_date_label(d) for d in failed_days}
    prose = {label for label, chunk in _iter_dated_sections(existing)
             if label in failed and not is_raw_entry(chunk)}
    if not prose:
        return incoming
    return "".join(chunk for label, chunk in _iter_dated_sections(incoming)
                   if label not in prose)


def overview_stub(project_name: str, today: str) -> str:
    return (
        f"# {project_name}\n"
        f"**Status:** active | **Last Updated:** {today}\n\n"
        "## Current State\n(No history yet)\n\n"
        "## Ongoing Threads\n\n"
        "## Chronological Narrative\n\n"
        "## Key Artifacts\n"
    )


# --------------------------------------------------------------------------- #
# Activity block (chunk-condensed when very large)
# --------------------------------------------------------------------------- #
def _activity_block(project: dict[str, Any], events: list[NormalizedEvent],
                    range_label: str, client: Any) -> tuple[str, int]:
    """Render events to the text block fed to the overview prompt. Under CHUNK_SIZE
    (or with no client) returns the rolled-up day block; above it, condenses each
    chunk via one LLM call (falling back to the raw block if a chunk call fails).

    The same block the entry tier gets (``_raw_day_block``), for the same reason: the
    overview is the tier that has to see across a whole project batch, so it is the one
    that could least afford 2,186 lines of file save."""
    roots = project_roots(project)
    if len(events) <= CHUNK_SIZE or client is None:
        return _raw_day_block(events, roots), 0

    chunks = [events[i:i + CHUNK_SIZE] for i in range(0, len(events), CHUNK_SIZE)]
    narratives: list[str] = []
    calls = 0
    for idx, chunk in enumerate(chunks):
        block = _raw_day_block(chunk, roots)
        system, user = build_chunk_summary_prompt(
            project, block, f"chunk {idx + 1}/{len(chunks)} of {range_label}")
        try:
            narratives.append(client.chat(system, user, max_tokens=600, label="chunk").strip())
            calls += 1
        except LLMError:
            narratives.append(block)            # resilient: keep the raw detail
    return "\n\n".join(narratives), calls


# --------------------------------------------------------------------------- #
# Tier-2 detailed entries (append-only, day-by-day, LLM)
# --------------------------------------------------------------------------- #
def _period_key(date_key: str, period: str = "month") -> str:
    """Map '20260621' to the file/period stem: '2026-06' (month) or ISO '2026-W26' (week).

    Junk -> '0000-00' / '0000-W00'. The ISO week-year (not the calendar year) is used so a
    date in early January correctly lands in the adjacent year's last/first week."""
    if len(date_key) == 8 and date_key.isdigit():
        if period == "week":
            try:
                y, w, _ = date(int(date_key[:4]), int(date_key[4:6]),
                               int(date_key[6:])).isocalendar()
                return f"{y:04d}-W{w:02d}"
            except ValueError:
                pass
        else:
            return f"{date_key[:4]}-{date_key[4:6]}"
    return "0000-W00" if period == "week" else "0000-00"


def _entry_section_wrap(date_label: str, entry: str) -> str:
    """Frame one day's narrated entry the same way archive sections are framed, so the
    idempotent-by-date merge (_merge_dated_sections) treats entries and archive alike."""
    return f"---\n## {date_label}\n\n{entry.strip()}\n\n---\n"


def _entry_hints(project: dict[str, Any]) -> list[str]:
    """Per-project 'be sure to capture' directives: explicit signals.entry_extract,
    else fall back to the project description + keywords so extraction is still steered."""
    sig = project.get("signals", {}) or {}
    explicit = [str(h) for h in (sig.get("entry_extract") or []) if str(h).strip()]
    if explicit:
        return explicit
    out: list[str] = []
    if project.get("description"):
        out.append(str(project["description"]))
    kws = sig.get("keywords") or []
    if kws:
        out.append("keywords: " + ", ".join(str(k) for k in kws))
    return out


# How many already-written days to carry into the next day's entry prompt. Two,
# because the question a continuing entry has to answer is "is this the same thread
# as yesterday?" — and one day is often a Sunday with nothing in it.
_CONTEXT_PRIOR_DAYS = 2

# Share of the input budget the context block may occupy. Context is the cheap part
# and the day's events are the expensive, irreplaceable part, so context yields:
# crowding out real events to make room for background would trade the record for a
# nicety.
_CONTEXT_BUDGET_FRACTION = 0.15

# `overview_stub`'s placeholder body. A first run has no history to carry, and saying so
# in the prompt is worse than saying nothing — it spends budget to assert an absence.
_STUB_NO_HISTORY = "(No history yet)"


def _clip(text: str, budget_tokens: int) -> str:
    """Trim ``text`` to roughly ``budget_tokens``, cutting at a line boundary. A
    budget of 0 or less means unbounded (the cloud path)."""
    if budget_tokens <= 0:
        return text
    limit = budget_tokens * 4                      # est_tokens is len//4
    if len(text) <= limit:
        return text
    cut = text[:limit]
    nl = cut.rfind("\n")
    return (cut[:nl] if nl > limit // 2 else cut).rstrip() + "\n…"


def entry_context(overview_md: str, prior_entries: Sequence[tuple[str, str]], *,
                  budget: int = 0) -> str:
    """The project's standing state, as background for writing ONE more day's entry.

    Tier 3 (``overview.md``) has always been written with continuity — its prompt is
    handed the current overview and told to absorb the new activity. Tier 2, the tier
    that actually records what happened, was written blind: project name, date, and
    that day's raw events. So every day re-introduced its own subject, and a thread
    running Tuesday through Thursday read as three unrelated days of work.

    Two ingredients, both already gated (this reads the journal, never the bus):

    * **Current State** and **Ongoing Threads** from the overview — the standing
      intent, in the model's own earlier words. Not the Chronological Narrative,
      which grows without bound and would dominate the budget it shares with the
      day's events.
    * the **most recent entries**, newest last, as the near-term thread state.

    Returns ``""`` when there is nothing to say, so the caller's prompt is
    byte-identical to the context-free one — which is what keeps every existing
    test and the no-journal first run unchanged.
    """
    from throughlog import journal_view

    blocks: list[str] = []
    try:
        doc = journal_view.parse_document(overview_md or "")
    except Exception:                              # a malformed journal costs context, not a run
        doc = None
    if doc is not None:
        for sec in doc.sections:
            for want in ("Current State", "Ongoing Threads"):
                child = sec.child(want)
                body = "\n".join(child.lines).strip() if child else ""
                if body and body != _STUB_NO_HISTORY:
                    blocks.append(f"### {want}\n{body}")
    for label, text in prior_entries:
        body = (text or "").strip()
        if body:
            blocks.append(f"### Entry for {label}\n{body}")
    if not blocks:
        return ""
    return _clip("\n\n".join(blocks), int(budget * _CONTEXT_BUDGET_FRACTION))


def read_prior_entries(project_dir: Path | None, before_key: str, options: SynthesisOptions,
                       *, limit: int = _CONTEXT_PRIOR_DAYS) -> list[tuple[str, str]]:
    """The last ``limit`` day-entries already on disk before ``before_key``, oldest first.

    Reads the entries file(s) the run would itself write into. Scans the day's own
    period file and the one before it, since the first day of a month has its
    predecessor in the previous file — the case where continuity is most likely to
    be dropped and least likely to be noticed.

    Any failure returns ``[]``: missing continuity is a worse entry, a raised
    exception is a lost day.
    """
    from throughlog import journal_view

    if project_dir is None:
        return []
    found: list[tuple[str, str]] = []
    try:
        edir = Path(project_dir) / "entries"
        if not edir.is_dir():
            return []
        want = _period_key(before_key, options.entry_period)
        # Sorted period stems are chronological for both shapes ("2026-07" < "2026-08",
        # "2026-W26" < "2026-W27"), so "this period and the one before" is a slice.
        stems = sorted(p.stem for p in edir.glob("*.md"))
        recent = [s for s in stems if s <= want][-2:]
        for stem in recent:
            for sec in journal_view.parse_sections((edir / f"{stem}.md").read_text(
                    encoding="utf-8", errors="replace")):
                day = journal_view.parse_day_key(sec.title)
                if day is None or day.strftime("%Y%m%d") >= before_key:
                    continue
                body = "\n".join(sec.lines).strip()
                if body:
                    found.append((day.isoformat(), body))
    except (OSError, ValueError):
        return []
    found.sort(key=lambda pair: pair[0])
    return found[-limit:]


def _entry_for_day(project: dict[str, Any], day_events: list[NormalizedEvent],
                     date_label: str, client: Any, options: SynthesisOptions,
                     context: str = "") -> tuple[str, str, int, str | None]:
    """One detailed entry for one day. Returns (section_for_file,
    feed_text_for_living_doc, llm_calls, error). On LLMError the day is NEVER lost — it
    falls back to the deterministic archive section (raw but complete)."""
    block, calls = _activity_block(project, day_events, date_label, client)
    system, user = build_entry_prompt(project, block, date_label, _entry_hints(project),
                                      journal_context=context)
    # The echo check must NOT see the context block. Its whole job is to notice a reply
    # that reproduces its input, and we have just deliberately put prior journal prose
    # into that input — so a genuinely continuous entry, which is the thing this feature
    # exists to produce, would score as an echo and be thrown away as an LLMError. Score
    # against the task and the day's events only: the parts a real entry still must not
    # be a copy of.
    _, echo_ref = build_entry_prompt(project, block, date_label, _entry_hints(project))
    try:
        raw = client.chat(system, user, max_tokens=options.entry_max_tokens, label="entry")
        entry = raw.strip()
        if not entry:                                   # empty reply -> deterministic fallback
            raise LLMError("empty entry reply")
        if is_echoed_prompt(entry, echo_ref):           # regurgitated prompt -> same
            raise LLMError("model echoed the prompt instead of writing an entry")
        return (_entry_section_wrap(date_label, entry),
                f"## {date_label}\n{entry}", calls + 1, None)
    except LLMError as exc:
        fallback = build_archive_section(date_label, day_events,   # already a framed section
                                         rel_to=project_roots(project))
        feed = build_archive_section(date_label, day_events,
                                     rel_to=project_roots(project), for_model=True)
        return (fallback, feed, calls, f"entry LLM failed ({date_label}): {exc}")


# --------------------------------------------------------------------------- #
# F1/F2 — whole-day budget packer + batched entry (chunk-not-condense)
# --------------------------------------------------------------------------- #
#: A run of file saves ends when the next one is more than this much later. Same number as
#: ``blocks.GAP_SEC`` and for the same reason: past a quarter hour, "still going" has stopped
#: being a believable description of the same sitting.
_FILE_RUN_GAP_SEC = 900.0


def _last_save(ev: NormalizedEvent) -> str:
    """When the last save an event stands for happened."""
    return str((ev.payload or {}).get("until") or ev.ts_wall)


def _instant(ts: str) -> float:
    try:
        return datetime.fromisoformat(ts).timestamp()
    except ValueError:
        return 0.0


def _actions(payload: dict[str, Any]) -> dict[str, int]:
    """``{"modified": 12, "deleted": 1}`` for a stretch of saves, or for the one save."""
    actions = payload.get("actions")
    if isinstance(actions, dict) and actions:
        return {str(a): _as_int(n) for a, n in actions.items()}
    return {str(payload.get("action", "") or "changed"): save_count(payload)}


def _file_run_lines(run: list[NormalizedEvent], roots: Sequence[str]) -> str:
    """One contiguous run of file changes, as a time-stamped header plus one line per folder.

    The reduction this function exists for, measured on the real store's worst day: 2,186
    ``FILE_CHANGE`` events, 163 distinct paths — **13.4 saves per file** — rendered as 2,186
    lines of ``[02:08] file modified: ~\\Desktop\\naor_projects\\...\\throughlog\\synthesize.py``,
    97.9% of everything the model was given for that day. Two costs, and the second is the
    one that matters: it is expensive, and it is *worse input*. A hundred and fifteen
    identical lines bias the model toward "a lot of file editing" and bury the one commit
    that says why.

    What survives: which files, how many times each, in which folder, over what span, and
    what happened to them (a delete and a rename are not a save). What is given up: the
    individual timestamp of each save within the run. Nothing is given up *anywhere else* —
    ``archive.md`` still lists every file and the raw store still holds every event, so this
    is one consumer getting a denser view, not information leaving the system.
    """
    if not run:
        return ""
    folders: dict[str, dict[str, dict[str, int]]] = {}
    for e in run:
        p = e.payload or {}
        name = _rel_display(p.get("path", ""), roots)
        if not name:
            continue
        norm = name.replace("\\", "/")
        folder, _, base = norm.rpartition("/")
        acts = folders.setdefault(folder or ".", {}).setdefault(base or norm, {})
        for act, n in _actions(p).items():
            acts[act] = acts.get(act, 0) + n
    if not folders:
        return ""

    first, last = _hhmm(run[0].ts_wall), _hhmm(max(map(_last_save, run), key=_instant))
    span = first if first == last else f"{first}-{last}"
    total = sum(sum(a.values()) for f in folders.values() for a in f.values())
    head = f"[{span}] {total} file change{'s' if total != 1 else ''}:"

    lines = [head]
    for folder in sorted(folders):
        items = []
        # Most-touched first: the file a run was really about should not be the
        # twentieth name on the line.
        for base, acts in sorted(folders[folder].items(),
                                 key=lambda kv: (-sum(kv[1].values()), kv[0])):
            n = sum(acts.values())
            # "modified" is the overwhelming default and says nothing; the others
            # are events in their own right and must not be flattened into a count.
            flags = sorted(a for a in acts if a not in ("modified", "changed"))
            item = base + (f" x{n}" if n > 1 else "")
            items.append(item + (f" ({', '.join(flags)})" if flags else ""))
        lines.append(f"  {folder}/: {', '.join(items)}")
    return "\n".join(lines)


def _day_segments(events: list[NormalizedEvent],
                  roots: Sequence[str] = ()) -> list[tuple[list[NormalizedEvent], str]]:
    """The day as ``(events, rendered_text)`` segments, in time order.

    A segment is either one non-file event rendered verbatim, or one run of file changes
    rolled up by :func:`_file_run_lines`. Runs break on an intervening event of any other
    type and on a ``_FILE_RUN_GAP_SEC`` gap, which is what keeps the day's narrative intact
    at the only granularity that carries it: *edited these files, ran the tests, edited
    these others* survives, and only the second-by-second save order is lost.

    Segments rather than a bare string because the chunker packs by rendered size and must
    still be able to hand back the events it packed — and because a rolled run's size is a
    property of the group, not a sum over its members.

    The segments **partition the input exactly**. An event that renders to nothing (idle, a
    machine session, build output, save scratch) is carried into the next segment rather
    than dropped, because :func:`chunk_day_by_budget` reassembles its chunks from this and
    events are never lost (C5) — even the ones the prompt does not mention.
    """
    segs: list[tuple[list[NormalizedEvent], str]] = []
    run: list[NormalizedEvent] = []
    carry: list[NormalizedEvent] = []

    def flush() -> None:
        if run:
            segs.append((carry + list(run), _file_run_lines(run, roots)))
            carry.clear()
            run.clear()

    for e in events:
        if e.type == FILE_CHANGE:
            if generated.is_noise_event(e.payload or {}):
                carry.append(e)                 # never opens or extends a run
                continue
            if run and _gap_after(run, e) > _FILE_RUN_GAP_SEC:
                flush()
            run.append(e)
            continue
        rendered = summarize_event(e)
        if not rendered:
            carry.append(e)                     # idle/machine — not a break, not a line
            continue
        flush()
        segs.append((carry + [e], rendered))
        carry.clear()
    flush()
    if carry:
        segs.append((list(carry), ""))
    return segs


def _gap_after(run: list[NormalizedEvent], ev: NormalizedEvent) -> float:
    """Quiet time between the run's last save and ``ev``; none while a stretch still runs."""
    return max(0.0, _gap_sec(max(map(_last_save, run), key=_instant), ev.ts_wall))


def _gap_sec(a: str, b: str) -> float:
    """Seconds from one wall timestamp to the next; unparseable means "no gap".

    Refusing to guess is the same call ``blocks.py`` and ``forget.py`` make about a
    timestamp they cannot read — but here the safe answer is 0, because splitting a run
    on an unknown gap would scatter a day into fragments on the strength of nothing.
    """
    try:
        return (datetime.fromisoformat(str(b))
                - datetime.fromisoformat(str(a))).total_seconds()
    except (TypeError, ValueError):
        return 0.0


def _raw_day_block(events: list[NormalizedEvent], roots: Sequence[str] = ()) -> str:
    """A day's events as the text fed to the entry prompt.

    Every event that narrates anything is here — commits, commands, focus sessions,
    narration and agent reports verbatim, file saves rolled up per run and folder (see
    :func:`_file_run_lines`). ``roots`` renders paths project-relative, the same option
    ``build_archive_section`` already takes; omitted, paths fall back to bare basenames.
    """
    return "\n\n".join(text for _, text in _day_segments(events, roots) if text)


def _span_days(first_key: str, last_key: str) -> int:
    """Inclusive calendar span in days between two 'YYYYMMDD' keys (junk -> 1)."""
    try:
        a = date(int(first_key[:4]), int(first_key[4:6]), int(first_key[6:8]))
        b = date(int(last_key[:4]), int(last_key[4:6]), int(last_key[6:8]))
        return (b - a).days + 1
    except (ValueError, TypeError):
        return 1


def pack_days_by_budget(dates: list[str], by_date: dict[str, list[NormalizedEvent]],
                        options: SynthesisOptions,
                        roots: Sequence[str] = ()) -> list[list[str]]:
    """Group WHOLE days (date keys, ascending) into batched-call "units". A day is atomic —
    the packer only ever cuts BETWEEN days, never within one:

    * ``entry_batch='day'``      -> one unit per day.
    * ``entry_batch='week'``     -> break at ISO-week boundaries, and also on budget/span.
    * ``entry_batch='adaptive'`` -> greedy: flush the current unit when the NEXT day would
      push it over ``max_input_tokens`` OR it already spans ``max_batch_days`` calendar
      days — whichever first. A single day whose own rendered input exceeds the budget
      still forms its own (over-budget) unit here; ``_entry_for_unit`` then splits that day
      across calls via ``chunk_day_by_budget``, because a small local context window makes
      an over-budget single day the common case rather than a curiosity.
    """
    if options.entry_batch == "day":
        return [[d] for d in dates]

    budget = options.max_input_tokens
    span_cap = max(1, options.max_batch_days)
    tok = {d: est_tokens(_raw_day_block(by_date[d], roots)) for d in dates}

    units: list[list[str]] = []
    unit: list[str] = []
    unit_tok = 0
    for d in dates:
        if unit:
            over_budget = budget > 0 and (unit_tok + tok[d]) > budget
            over_span = _span_days(unit[0], d) > span_cap
            new_week = (options.entry_batch == "week"
                        and _period_key(d, "week") != _period_key(unit[0], "week"))
            if over_budget or over_span or new_week:
                units.append(unit)
                unit, unit_tok = [], 0
        unit.append(d)
        unit_tok += tok[d]
    if unit:
        units.append(unit)
    return units


def entry_prompt_overhead(project: dict[str, Any], context: str = "") -> int:
    """Tokens the entry prompt costs *before* a single event goes in it.

    ``max_input_tokens`` is a budget for the whole request, but the packer and the chunker
    were both measuring only the rendered event block, so the system prompt, project
    description, keyword list and entry hints rode along unbudgeted. On a real project that
    is ~480 tokens — modest next to an 8k window, but it is real, and it is the part a
    caller can never see. Measured by building the real prompt with an empty block, so it
    can never drift from the actual template.

    Note this is the *smaller* of the two reasons a budgeted batch can still overflow. The
    larger one is that the budget is denominated in ``est_tokens`` (``len//4``), which
    under-counts our path-heavy event lines by ~43%; that bias is absorbed by
    ``config.LOCAL_BUDGET_FRACTION``, not here."""
    system, user = build_entry_prompt(project, "", "0000-00-00", _entry_hints(project),
                                      journal_context=context)
    return est_tokens(system) + est_tokens(user)


def context_reserve(options: SynthesisOptions) -> int:
    """Tokens set aside for the journal-context block (0 when unbounded).

    A fixed *upper bound*, not the measured size of any one day's context — the block
    grows as a run carries entries forward, and a budget that shrank day by day would
    make the packing decisions taken on day one wrong by day three. ``entry_context``
    clips to this same ceiling, so the reserve is never under-stated."""
    if options.max_input_tokens <= 0:
        return 0
    return int(options.max_input_tokens * _CONTEXT_BUDGET_FRACTION)


def budget_for_events(project: dict[str, Any], options: SynthesisOptions,
                      *, reserve: int = 0) -> SynthesisOptions:
    """``options`` with ``max_input_tokens`` reduced to what is actually left for EVENTS.

    Returned as options (not a bare int) so the packer and the chunker cannot accidentally
    be handed different budgets. Unbounded stays unbounded — the cloud path is unchanged.
    ``reserve`` is the journal-context ceiling (see ``context_reserve``); it defaults to 0
    so a caller that passes no context budgets exactly as it did before."""
    if options.max_input_tokens <= 0:
        return options
    return replace(options,
                   max_input_tokens=max(1, options.max_input_tokens
                                        - entry_prompt_overhead(project) - max(0, reserve)))


def chunk_day_by_budget(events: list[NormalizedEvent], budget: int,
                        roots: Sequence[str] = ()) -> list[list[NormalizedEvent]]:
    """Split ONE day's events into chunks whose rendered raw block fits ``budget`` tokens.

    The packer treats a day as atomic and lets an over-budget day form its own oversized
    unit. Against a 128k cloud window that is free — a day never gets that big. Against an
    8k local window a single ordinary day (370 events ≈ 13.4k tokens) is 2.5x the window,
    the call is rejected outright, and the detailed-entries tier silently degrades to the
    deterministic archive for every busy day. So when — and only when — one day cannot fit,
    cut it into time-ordered chunks and spend one call each. Still chunk-not-condense: no
    event is summarized away, the cut is just finer than a day boundary.

    ``budget <= 0`` (unbounded) or a day that already fits returns a single chunk, so the
    cloud path is byte-identical.
    """
    if budget <= 0 or not events:
        return [list(events)]
    if est_tokens(_raw_day_block(events, roots)) <= budget:
        return [list(events)]

    # Pack SEGMENTS, not events. A rolled run's rendered size is a property of the group
    # (163 paths behind 2,186 saves), so a per-event sum would over-count it several-fold
    # and split days that comfortably fit. Count CHARACTERS and convert once, exactly as
    # ``est_tokens`` does — summing per-segment token estimates instead under-counts (it
    # loses both the "\n\n" joiner and every floor division), which is how a chunk lands
    # one token over the budget it was built to respect.
    chunks: list[list[NormalizedEvent]] = []
    cur: list[NormalizedEvent] = []
    cur_chars = 0
    for seg_events, rendered in _day_segments(events, roots):
        add = len(rendered) + (2 if cur_chars and rendered else 0)   # the "\n\n" joiner
        # A segment bigger than the whole budget still has to go somewhere: give it its own
        # chunk rather than dropping it (C5 — events are never lost).
        if cur and rendered and max(1, (cur_chars + add) // 4) > budget:   # == est_tokens
            chunks.append(cur)
            cur, cur_chars = [], 0
            add = len(rendered)
        cur.extend(seg_events)
        cur_chars += add
    if cur:
        chunks.append(cur)
    return chunks


#: Leading list decoration a model adds when it "reformats" rather than writes: "- ", "* ",
#: "+ ", "1. ", "2) ", and blockquote "> ".
_ECHO_MARKER = re.compile(r"^(?:[-*+>]\s+|\d+[.)]\s+)+")


def _echo_norm(line: str) -> str:
    """A line reduced to its text, so a re-decorated echo still matches its source.

    Strips leading list/quote markers and surrounding markdown emphasis. Nothing inside the
    line is touched — this recognizes reformatting, not paraphrase."""
    s = _ECHO_MARKER.sub("", (line or "").strip())
    while len(s) > 4 and s[:2] in ("**", "__") and s.endswith(s[:2]):
        s = s[2:-2].strip()
    while len(s) > 2 and s[0] in "*_" and s.endswith(s[0]):
        s = s[1:-1].strip()
    return s


def is_echoed_prompt(reply: str, user_prompt: str, *, threshold: float = 0.6) -> bool:
    """True when ``reply`` is mostly the prompt handed back verbatim.

    A small quantized model asked for prose will sometimes just re-emit its input — the
    project description, the hint list and the raw ``[22:33] file modified: ...`` lines,
    wrapped in a code fence. Observed live from qwen2.5-1.5b-Q4. That is a *failure*, but
    it is a non-empty one, so the existing empty-reply check waves it through and the
    scaffolding lands in the journal looking like a real entry — strictly worse than the
    deterministic archive, which is at least honest about being raw.

    Deliberately generic (line-overlap, not a search for known template strings) so it does
    not rot when the prompts change. Genuine prose paraphrases; it does not reproduce whole
    input lines, so an occasional quoted filename stays well under the threshold.

    ``threshold`` is not a guess. Scored against 30 real entry sections on a live journal,
    each versus its own day's archive block, the distribution is strictly bimodal: **17 at
    0.0** (model-written prose — not one whole input line reproduced) and **13 at 1.00**
    (deterministic archive fallbacks already written into ``entries/`` by earlier failed
    runs). Nothing landed in between, so 0.6 sits in an empty band with wide margin either
    side. If a future change starts putting real prose near the boundary, that is a signal
    the *prompt* changed shape, not a reason to nudge the number.

    Lines are compared after ``_echo_norm`` strips list markers and markdown emphasis,
    because the observed failures do not always echo *cleanly*: one live reply handed the
    task instruction back wrapped in ``**...**``, which exact matching missed — enough to
    drop that chunk just under the threshold and let it through. Normalizing the decoration
    is not a quality judgement (the line still has to be the prompt's own text); it just
    stops a reformatted echo from counting as original writing."""
    substantive = [n for n in (_echo_norm(ln) for ln in (reply or "").splitlines())
                   if len(n) > 20]
    if len(substantive) < 3:                       # too short to judge — let it through
        return False
    source = {n for n in (_echo_norm(ln) for ln in (user_prompt or "").splitlines())
              if len(n) > 20}
    if not source:
        return False
    echoed = sum(1 for ln in substantive if ln in source)
    return echoed / len(substantive) >= threshold


def _split_batched_reply(text: str) -> dict[str, str]:
    """Split a batched entry reply into ``{date_label: body}`` on its ``## YYYY-MM-DD``
    headers. Anything before the first header (preamble) is dropped; a day the model
    omitted simply won't appear (the caller falls back to that day's archive section)."""
    import re
    out: dict[str, str] = {}
    parts = re.split(r"(?m)^\s{0,3}#{1,3}\s*(\d{4}-\d{2}-\d{2})\s*$", text or "")
    for i in range(1, len(parts) - 1, 2):          # [preamble, date, body, date, body, ...]
        label = parts[i].strip()
        body = parts[i + 1].strip()
        if label and body:
            out[label] = body
    return out


def _entry_for_unit(project: dict[str, Any], unit: list[str],
                    by_date: dict[str, list[NormalizedEvent]], client: Any,
                    options: SynthesisOptions, context: str = "",
                    ) -> tuple[dict[str, str], list[str], int, list[str]]:
    """Detailed entries for one packer unit (one-or-more WHOLE days) in a single LLM call,
    RAW (chunk-not-condense). Returns ``(sections_by_datekey, feeds, llm_calls, errors)``.
    On LLMError/empty (or a day the model drops) that day falls back to its deterministic
    archive section — never lost (C5)."""
    labels = {d: _date_label(d) for d in unit}
    roots = project_roots(project)

    if len(unit) == 1:                                     # single day — raw, no condense
        d = unit[0]
        # One call per chunk. A day that fits the budget yields exactly one chunk, so this
        # is the same single call it always was; only an over-budget day splits further.
        chunks = chunk_day_by_budget(by_date[d], options.max_input_tokens, roots)
        parts: list[str] = []
        calls = 0
        errs: list[str] = []
        for i, chunk in enumerate(chunks):
            block = _raw_day_block(chunk, roots)
            label = labels[d] if len(chunks) == 1 else f"{labels[d]} (part {i + 1}/{len(chunks)})"
            system, user = build_entry_prompt(project, block, label, _entry_hints(project),
                                              journal_context=context)
            # Echo is scored without the context block — see _entry_for_day.
            _, echo_ref = build_entry_prompt(project, block, label, _entry_hints(project))
            try:
                entry = client.chat(system, user, max_tokens=options.entry_max_tokens,
                                     label="entry").strip()
                if not entry:
                    raise LLMError("empty entry reply")
                if is_echoed_prompt(entry, echo_ref):
                    raise LLMError("model echoed the prompt instead of writing an entry")
                parts.append(entry)
                calls += 1
            except LLMError as exc:
                errs.append(f"entry LLM failed ({label}): {exc}")
        if not parts:                                      # every chunk failed -> archive (C5)
            fb = build_archive_section(labels[d], by_date[d],
                                       rel_to=project_roots(project))
            return ({d: fb}, [build_archive_section(
                labels[d], by_date[d], rel_to=roots, for_model=True)], calls, errs)
        entry = "\n\n".join(parts)
        return ({d: _entry_section_wrap(labels[d], entry)},
                [f"## {labels[d]}\n{entry}"], calls, errs)

    # Multi-day batch — one call emitting per-day sections.
    days_block = "\n\n".join(f"## {labels[d]}\n{_raw_day_block(by_date[d], roots)}" for d in unit)
    date_labels = [labels[d] for d in unit]
    system, user = build_batched_entry_prompt(
        project, days_block, date_labels, _entry_hints(project), journal_context=context)
    max_tokens = min(8000, max(options.entry_max_tokens,
                               options.entry_max_tokens * len(unit)))
    try:
        bodies = _split_batched_reply(
            client.chat(system, user, max_tokens=max_tokens, label="entry"))
        calls = 1
    except LLMError as exc:
        bodies, calls = {}, 0
        prefix = f"batched entry LLM failed ({date_labels[0]}..{date_labels[-1]}): {exc}"
    else:
        prefix = ""

    sections: dict[str, str] = {}
    feeds: list[str] = []
    errs: list[str] = [prefix] if prefix else []
    for d in unit:
        body = (bodies.get(labels[d]) or "").strip()
        if body:
            sections[d] = _entry_section_wrap(labels[d], body)
            feeds.append(f"## {labels[d]}\n{body}")
        else:                                              # dropped/failed -> archive fallback
            fb = build_archive_section(labels[d], by_date[d],
                                       rel_to=project_roots(project))
            sections[d] = fb
            feeds.append(build_archive_section(labels[d], by_date[d], rel_to=roots,
                                               for_model=True))
            if not prefix:
                errs.append(f"batched entry missing day {labels[d]}")
    return sections, feeds, calls, errs


# --------------------------------------------------------------------------- #
# Per-project synthesis
# --------------------------------------------------------------------------- #
def synthesize_project(project: dict[str, Any], events: list[NormalizedEvent],
                       current_overview: str, *, today: str, client: Any,
                       options: SynthesisOptions | None = None,
                       entry_only: set[str] | None = None,
                       journal_dir: Path | None = None,
                       entries_only: bool = False) -> ProjectJournal:
    """Build the deterministic archive (always), the optional tier-2 detailed entries,
    and the LLM living overview (best-effort). On any LLM failure the overview is left
    unchanged and the archive is preserved; an entry-call failure degrades that day to
    its deterministic archive section. ``options`` defaults to entry-writing OFF, so the
    behavior is byte-identical to before the entries feature when not enabled.

    ``journal_dir`` is the project's own journal folder, read (never written) to recover
    the entries already on disk that precede this run's first day. Omitting it costs
    continuity across runs, not correctness — the in-run carry still works."""
    options = options or DEFAULT_SYNTHESIS
    pid = project["id"]
    events = sorted(events, key=lambda e: e.ts_wall)

    by_date: dict[str, list[NormalizedEvent]] = {}
    for e in events:
        by_date.setdefault(_date_key(e.ts_wall), []).append(e)
    dates = sorted(by_date)
    roots = project_roots(project)
    archive_section = "".join(
        build_archive_section(_date_label(d), by_date[d], rel_to=roots) for d in dates)
    date_range = _date_label(dates[0]) if len(dates) == 1 else \
        f"{_date_label(dates[0])} to {_date_label(dates[-1])}"

    if client is None:
        return ProjectJournal(pid, len(events), archive_section, current_overview, "", 0, None)

    # Tier 2 — detailed entries, one focused call per day, routed to period files
    # (month or week per options.entry_period; the entry stays per-day either way).
    entries_by_period: dict[str, list[str]] = {}
    entry_feed: list[str] = []
    entry_calls = 0
    entry_errs: list[str] = []
    entered: set[str] = set()
    day_errors: dict[str, str] = {}
    if options.write_entries:
        entry_dates = [d for d in dates if entry_only is None or d in entry_only]
        # Continuity (tier 2 used to be written blind, one disconnected day at a time).
        # `carried` is the rolling thread state: seeded from the entries already on disk
        # that precede this run, then extended with each entry as it is written, so a
        # multi-day backfill builds its own continuity in order instead of reading a
        # disk state that is stale by construction mid-run.
        carried = read_prior_entries(journal_dir, entry_dates[0], options) if entry_dates else []
        # Reserve budget for the context block only when there will BE one: a seeded
        # context now, or a second day that will inherit the first day's entry. A first
        # run of a single day has no continuity to carry, and a reserve taken there would
        # quietly shrink the events budget — turning continuity into a tax on the one
        # case it cannot help.
        seeded = bool(entry_context(current_overview, carried,
                                    budget=options.max_input_tokens))
        reserve = context_reserve(options) if (seeded or len(entry_dates) > 1) else 0

        def remember(label: str, feed: str, failed: bool) -> None:
            # Only real entries carry forward. A day that fell back to its archive is raw
            # event text; handing that to the next day as "the story so far" would teach
            # the model to write archives.
            body = feed.split("\n", 1)[1].strip() if "\n" in feed else ""
            if body and not failed:
                carried.append((label, body))
                del carried[:-_CONTEXT_PRIOR_DAYS]

        # Legacy per-day path (byte-identical): day-batching AND no input budget set.
        if options.entry_batch == "day" and options.max_input_tokens <= 0:
            for d in entry_dates:
                label = _date_label(d)
                section, feed, calls, err = _entry_for_day(
                    project, by_date[d], label, client, options,
                    entry_context(current_overview, carried, budget=options.max_input_tokens))
                entry_calls += calls
                entries_by_period.setdefault(
                    _period_key(d, options.entry_period), []).append(section)
                entry_feed.append(feed)
                remember(label, feed, failed=bool(err))
                if err:
                    entry_errs.append(err)
                    day_errors[d] = err
                else:
                    entered.add(d)
        else:                                              # F1/F2 — budget-packed batches
            # The budget has to pay for the prompt scaffolding and the context block too,
            # not just the events.
            ev_options = budget_for_events(project, options, reserve=reserve)
            for unit in pack_days_by_budget(entry_dates, by_date, ev_options,
                                            project_roots(project)):
                sections, feeds, calls, errs = _entry_for_unit(
                    project, unit, by_date, client, ev_options,
                    entry_context(current_overview, carried,
                                  budget=options.max_input_tokens))
                entry_calls += calls
                for d in unit:
                    entries_by_period.setdefault(
                        _period_key(d, options.entry_period), []).append(sections[d])
                entry_feed.extend(feeds)
                entry_errs.extend(errs)
                failed_here = _unit_day_errors(unit, errs)
                day_errors.update(failed_here)
                entered.update(d for d in unit if d not in failed_here)
                for d, feed in zip(unit, feeds):
                    remember(_date_label(d), feed, failed=d in failed_here)
    else:
        # Entries are switched off, so there is no per-day artifact to owe: the day is
        # as done as this configuration will ever make it, and the watermark goes on
        # guarding the one tier that does run (the overview) exactly as before.
        entered = {d for d in dates if entry_only is None or d in entry_only}

    if entries_only:
        # A day caught up on later: the overview says where the project is *now*.
        return ProjectJournal(
            pid, len(events), archive_section, current_overview, "", 0, None,
            entries_by_period={m: "".join(parts) for m, parts in entries_by_period.items()},
            entry_calls=entry_calls,
            entry_error="; ".join(entry_errs) if entry_errs else None,
            entered_days=entered, day_errors=day_errors, problems=list(entry_errs))

    # Tier 3 — living overview. When entry-writing is on it ROLLS UP the (already-summarized)
    # entries and is told to stay high-level; otherwise it summarizes raw events.
    if options.write_entries:
        block, llm_calls = "\n\n".join(entry_feed), 0
        system, user = build_overview_prompt(project, current_overview, block, date_range,
                                          today, high_level=True)
    else:
        block, llm_calls = _activity_block(project, events, date_range, client)
        system, user = build_overview_prompt(project, current_overview, block, date_range, today)

    overview_md, daily_paragraph, error = current_overview, "", None
    try:
        raw = client.chat(system, user, max_tokens=2000, label="overview")
        llm_calls += 1
        if DAILY_SEP in raw:
            head, tail = raw.split(DAILY_SEP, 1)
            daily_paragraph = tail.strip()
        else:
            head = raw
        if head.strip():
            overview_md = head.strip() + "\n"
        else:
            error = "the overview reply held no overview, so the earlier one was kept"
    except LLMError as exc:
        error = f"overview LLM failed: {exc}"

    return ProjectJournal(
        pid, len(events), archive_section, overview_md, daily_paragraph, llm_calls, error,
        entries_by_period={m: "".join(parts) for m, parts in entries_by_period.items()},
        entry_calls=entry_calls,
        entry_error="; ".join(entry_errs) if entry_errs else None,
        entered_days=entered, day_errors=day_errors,
        problems=entry_errs + ([error] if error else []))


# --------------------------------------------------------------------------- #
# Cross-project executive summary
# --------------------------------------------------------------------------- #
def _fallback_exec_body(paragraphs: dict[str, str]) -> str:
    out: list[str] = []
    for pid, para in paragraphs.items():
        out.append(f"## {pid}")
        out.append(para or "(no daily summary produced)")
        out.append("")
    return "\n".join(out).rstrip() + "\n"


def synthesize_exec_summary(paragraphs: dict[str, str], day: str,
                            *, client: Any) -> tuple[str, str | None]:
    """Return (body_markdown, error). Falls back to a deterministic concatenation
    of the per-project paragraphs if the LLM is unavailable or fails (C5)."""
    if not paragraphs:
        return "", None
    if client is None:
        return _fallback_exec_body(paragraphs), None
    system, user = build_exec_summary_prompt(paragraphs, day)
    try:
        body = client.chat(system, user, max_tokens=1200, label="exec")
    except LLMError as exc:
        return _fallback_exec_body(paragraphs), f"exec summary LLM failed: {exc}"
    return body.strip() + "\n", None


# --------------------------------------------------------------------------- #
# Output writers
# --------------------------------------------------------------------------- #
def _prepend_daily(journal_dir: Path, today: str, paragraphs: dict[str, str], *,
                   has_today: bool = True) -> None:
    """Put today's paragraphs first in ``daily.md``. Without an event of today in the batch
    (``has_today``) they are about older days, and what is said of today already stays."""
    if not paragraphs:
        return
    daily_path = journal_dir / "daily.md"
    existing = daily_path.read_text(encoding="utf-8") if daily_path.exists() else ""
    # A second run on the same day replaces what the first one said of its projects. A
    # project only the first run had keeps its paragraph.
    said, rest = dict(paragraphs), []
    for part in re.split(r"(?m)^(?=## \d{4}-\d\d-\d\d[ \t]*$)", existing):
        if part.split("\n", 1)[0].strip() != f"## {today}":
            rest.append(part)
            continue
        earlier = _daily_paragraphs(journal_dir, part)
        if earlier and not has_today:
            return
        for pid, para in earlier.items():
            said.setdefault(pid, para)
    lines = [f"## {today}", ""]
    for pid, para in said.items():
        lines.append(f"**{pid}** — {para}")
        lines.append("")
    lines.append("---")
    lines.append("")
    daily_path.write_text("\n".join(lines) + "".join(rest), encoding="utf-8")


def _daily_paragraphs(journal_dir: Path, section: str) -> dict[str, str]:
    """``{project: text}`` of one day in ``daily.md``. Bold text at the start of a line
    begins a project only when the journal has a folder for it."""
    found: dict[str, str] = {}
    pid = ""
    for line in re.sub(r"\n---\s*\Z", "\n", section).splitlines()[1:]:
        start = re.match(r"\*\*(.+?)\*\* — ?(.*)", line)
        if start and (journal_dir / f"project_{start[1]}").is_dir():
            pid = start[1]
            found[pid] = start[2]
        elif pid:
            found[pid] += "\n" + line
    return {p: text.strip() for p, text in found.items()}


def _write_exec_summary(journal_dir: Path, today: str, body: str) -> None:
    doc = f"# Executive Summary — {today}\n\n{body.rstrip()}\n"
    (journal_dir / "executive_summary.md").write_text(doc, encoding="utf-8")


# --------------------------------------------------------------------------- #
# Period summary — the durable weekly/monthly cross-project retrospective.
# Read-only over the already-gated entries/archive sections (same posture as
# `tl ask`); writes journal/summaries/<period>.md. Idempotent (overwrites).
# --------------------------------------------------------------------------- #
def _read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8") if path.exists() else ""
    except OSError:
        return ""


def _sections_in_period(text: str, period_key: str, period: str) -> str:
    """Keep only the dated sections of ``text`` (archive/entries markdown) whose date falls
    in ``period_key`` (the section's '## YYYY-MM-DD' label mapped through _period_key)."""
    keep = [chunk for label, chunk in _iter_dated_sections(text)
            if _period_key(label.replace("-", ""), period) == period_key]
    return "".join(keep)


def _collect_period_sections(journal_dir: Path, period_key: str,
                             period: str) -> dict[str, str]:
    """Per project, the already-recorded text for one period: the richer entries
    when present, else the deterministic archive sections (so a summary works even with
    entry-writing off). Returns ``{project_id: text}`` for projects with activity that period."""
    out: dict[str, str] = {}
    for pdir in sorted(Path(journal_dir).glob("project_*")):
        pid = pdir.name[len("project_"):]
        text = ""
        edir = pdir / "entries"
        if edir.is_dir():
            for jf in sorted(edir.glob("*.md")):
                text += _sections_in_period(_read_text(jf), period_key, period)
        if not text.strip():                       # fall back to the deterministic archive
            text = _sections_in_period(_read_text(pdir / "archive.md"), period_key, period)
        if text.strip():
            out[pid] = text.strip()
    return out


def _period_label(period_key: str, period: str) -> str:
    return f"week {period_key}" if period == "week" else f"month {period_key}"


def _fallback_period_body(project_sections: dict[str, str]) -> str:
    out: list[str] = []
    for pid, text in project_sections.items():
        out.append(f"## {pid}")
        out.append(text)
        out.append("")
    return "\n".join(out).rstrip() + "\n"


def summarize_period(journal_dir: str | Path, period_key: str, period: str,
                     *, client: Any, projects: list[dict[str, Any]] | None = None
                     ) -> tuple[str, str | None]:
    """Distil one period (week/month) of work across all projects into a retrospective.
    Returns ``(body_markdown, error)`` — ``("", None)`` when the period has no activity.
    Falls back to a deterministic concatenation of the per-project sections when the LLM
    is unavailable or fails (C5). Reads only already-gated journal output; never the bus.

    ``projects`` is the current project list, None when it is unknown. A cloud model gets
    only their sections; those of a project no longer tracked are added as they are."""
    sections = _collect_period_sections(Path(journal_dir), period_key, period)
    if not sections:
        return "", None
    if client is None:
        return _fallback_period_body(sections), None
    kept_here: dict[str, str] = {}
    sent = {pid: oldtime.without_hours(text, journal_dir) for pid, text in sections.items()}
    if leaves_computer(client):
        if projects is None:
            return (_fallback_period_body(sections),
                    f"period summary ({period_key}): the project list could not be read, "
                    "so nothing was sent to the model")
        tracked = {p.get("id") for p in projects}
        kept_here = {pid: text for pid, text in sections.items() if pid not in tracked}
        inside = title_rule(projects)
        sent = {pid: for_cloud(text, inside) for pid, text in sent.items() if pid in tracked}
        if not sent:
            return _fallback_period_body(sections), None
    system, user = build_period_summary_prompt(_period_label(period_key, period), sent)
    try:
        body = client.chat(system, user, max_tokens=1500, label="period")
    except LLMError as exc:
        return (_fallback_period_body(sections),
                f"period summary LLM failed ({period_key}): {exc}")
    body = body.strip() + "\n"
    if kept_here:
        body += "\n" + _fallback_period_body(kept_here)
    return body, None


def _write_period_summary(journal_dir: Path, period_key: str, period: str, body: str) -> None:
    sdir = journal_dir / "summaries"
    sdir.mkdir(parents=True, exist_ok=True)
    heading = "Weekly summary" if period == "week" else "Monthly summary"
    doc = f"# {heading} — {period_key}\n\n{body.rstrip()}\n"
    (sdir / f"{period_key}.md").write_text(doc, encoding="utf-8")


# A summary no model wrote: right under its title come a project's dated sections.
_RAW_SUMMARY = re.compile(r"\A(?:# [^\n]*\n+)?## [^\n]+\n---\n## \d{4}-\d\d-\d\d")


def _has_written_summary(path: Path) -> bool:
    try:
        return path.exists() and not _RAW_SUMMARY.match(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError):
        return True                      # not known to be a raw list, so not replaced by one


@dataclass
class PeriodResult:
    body: str                            # "" when the period has no activity
    error: str | None = None
    kept: bool = False                   # an earlier summary stands, nothing was written
    owed: bool = False                   # a model still has to write it. Not when one is
                                         # there and nothing of the period may be sent to it


def refresh_period_summary(journal_dir: Path, period_key: str, period: str, *, client: Any,
                           projects: list[dict[str, Any]] | None) -> PeriodResult:
    """Write one period's summary. One a model wrote is replaced only by another; a raw list
    in its place would be a loss no later run repairs, because nothing would look undone."""
    body, error = summarize_period(journal_dir, period_key, period, client=client,
                                   projects=projects)
    if not body:
        return PeriodResult("", error)
    raw = client is None or bool(error) or bool(_RAW_SUMMARY.match(body))
    kept = raw and _has_written_summary(journal_dir / "summaries" / f"{period_key}.md")
    if not kept:
        _write_period_summary(journal_dir, period_key, period, body)
    return PeriodResult(body, error, kept, owed=bool(error) or (kept and client is None))


# --------------------------------------------------------------------------- #
# Skip-unchanged guard (opt-in, default OFF) — reuse a project's already-written
# LLM output when its event batch is unchanged since the last synthesis, so a
# re-run does not re-bill the model. State lives in journal/.synth_state.json
# (under gitignored journal/); the deterministic archive is still rewritten.
# --------------------------------------------------------------------------- #
SYNTH_STATE_FILE = ".synth_state.json"

_LATE_TITLE = "### Records that arrived later"


def _merge_archive(existing: str, incoming: str, late: dict[str, str]) -> str:
    """:func:`_merge_dated_sections`, except for days whose captured events were deleted.

    ``late`` is ``{label: block title}`` for those. Their section is the only record of the
    day and ``incoming`` holds just what arrived since, so it goes in a block of its own at
    the end. Running again rewrites that block, never the rest."""
    kept = dict(_iter_dated_sections(existing))
    out = [_with_late_records(kept[label], chunk, late[label])
           if label in late and label in kept else chunk
           for label, chunk in _iter_dated_sections(incoming)]
    return _merge_dated_sections(existing, "".join(out))


def _late_mark(deleted: dict[str, dict[str, Any]] | None, day: str) -> str:
    """Sets apart what arrived between one deletion of the day and the next."""
    if deleted is None:
        return " (the list of deleted days could not be read)"
    times = deleted[day].get("times")
    return f" ({times})" if isinstance(times, int) and times > 1 else ""


def _with_late_records(section: str, fresh: str, title: str) -> str:
    import re

    def body(chunk: str) -> str:
        return re.sub(r"\n---\s*\Z", "\n", chunk).rstrip()

    old = body(section)
    if body(fresh) == body(old.split(_LATE_TITLE)[0]):
        return section                    # the deletion never finished: nothing is new
    old = re.sub(rf"(?ms)^{re.escape(title)}\n.*?(?=^### |\Z)", "", old).rstrip()
    new = re.sub(r"\A---\n## [^\n]*\n", "", body(fresh))
    new = re.sub(r"(?m)^(#{3,5} )", r"#\1", new).strip()
    return f"{old}\n\n{title}\n\n{new}\n\n---\n"


# The day's shape, kept in the tier that never ages out.
SHAPES_DIR = "shapes"


def _write_day_shapes(journal_dir: Path, evs: Sequence[Any],
                      kept: Iterable[str] = ()) -> list[str]:
    """Fold each day in the batch and park its shape in ``journal/shapes/``.

    The captured events are purged at ninety days (:mod:`throughlog.retention`) and
    ``journal/`` never is, so without this the Timeline goes blank exactly as far
    back as the raw store reaches and a year-old day has prose about it but no
    shape at all. A :class:`~throughlog.blocks.DayShape` is a few dozen numbers —
    start, end, duration, project, kind, counts — so keeping every day of it
    costs about a kilobyte a day against the megabytes it is derived from.

    Safe to write here for the reason it is safe to persist at all: a shape
    carries no title, no path and no anchor by construction (``blocks.DayShape``,
    and ``test_blocks.py::Persistence`` asserts it), so this adds nothing to
    ``journal/`` that has not already been through the gate.

    Deterministic and written *before* any LLM, the same posture as
    ``archive.md``: an LLM failure must never cost the shape. A day is rewritten
    whole rather than merged, so re-synthesizing after ``tl forget`` shrinks it
    instead of leaving the removed hours behind. The exception is ``kept``: days whose
    captured events were deleted, whose saved shape is the only one there will ever be.
    """
    from throughlog import blocks

    by_date: dict[str, list[Any]] = {}
    for e in evs:
        by_date.setdefault(_date_key(getattr(e, "ts_wall", "")), []).append(e)

    written: list[str] = []
    sdir = journal_dir / SHAPES_DIR
    for key in sorted(by_date):
        label = _date_label(key)
        if label == key:                  # an unparseable date is not a day
            continue
        if key in kept and (sdir / f"{label}.json").exists():
            continue
        try:
            shape = blocks.day_shape(label, by_date[key])
            sdir.mkdir(parents=True, exist_ok=True)
            _write_json_atomic(sdir / f"{label}.json", shape.to_dict())
        except OSError:                   # a full disk must not lose the journal
            continue
        written.append(label)
    return written


def _write_json_atomic(path: Path, data: Any) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp.replace(path)


def load_day_shape(journal_dir: str | Path, date_key: str) -> Any | None:
    """Read back one persisted shape, or ``None`` when there is not one.

    ``date_key`` is either ``20260808`` or ``2026-08-08``; the store names days
    the first way and the journal the second, and a reader should not have to
    care which side it came from.
    """
    from throughlog import blocks

    label = _date_label(str(date_key or "").replace("-", ""))
    path = Path(journal_dir) / SHAPES_DIR / f"{label}.json"
    try:
        shape = blocks.DayShape.from_dict(json.loads(path.read_text(encoding="utf-8")))
        return oldtime.shape(shape, journal_dir)
    except (OSError, ValueError, TypeError):
        return None


def _project_fingerprint(events: list[NormalizedEvent]) -> str:
    """A stable, order-independent content hash of a project's event batch. Two runs
    over the same (gated) events produce the same digest; any added/changed/removed
    event changes it — so the guard reuses old output only when nothing moved."""
    digests = sorted(
        hashlib.sha256(
            json.dumps(e.to_dict(), sort_keys=True, ensure_ascii=False).encode("utf-8")
        ).hexdigest()
        for e in events)
    h = hashlib.sha256()
    for d in digests:
        h.update(d.encode("ascii"))
    return h.hexdigest()


def _day_fingerprints(events: list[NormalizedEvent]) -> dict[str, str]:
    """``{"20260808": sha}`` — one content hash per day in a project's batch.

    The per-*project* fingerprint above answers "did anything change?", which is
    the right question for `skip_unchanged` and the wrong one for deciding what to
    re-bill: one event arriving today invalidates the whole project, so a daily
    project re-wrote every day of its history on every run. A per-day hash makes
    the unit of work the day, which is also the unit the journal is written in.

    Same construction as :func:`_project_fingerprint` (sorted sha256 over the
    gated dicts) so the two agree about what "unchanged" means.
    """
    by_day: dict[str, list[NormalizedEvent]] = {}
    for e in events:
        by_day.setdefault(_date_key(e.ts_wall), []).append(e)
    return {day: _project_fingerprint(evs) for day, evs in by_day.items()}


def _unit_day_errors(unit: list[str], errs: list[str]) -> dict[str, str]:
    """Which days of one model call have no entry, and why.

    A call covering several days can lose one of them; the others were written and must
    not be paid for again. Anything not recognised as "this one day is missing" is
    charged to the whole unit — a needless retry is cheaper than a lost day."""
    if not errs:
        return {}
    by_day = {d: e for d in unit for e in errs
              if e == f"batched entry missing day {_date_label(d)}"}
    if len(set(by_day.values())) == len(set(errs)):
        return by_day
    return {d: by_day.get(d) or errs[0] for d in unit}


def _record_day_statuses(journal_dir: Path, prior: dict[str, dict[str, Any]],
                         outcomes: dict[str, dict[str, tuple[str, str]]],
                         worked: set[str], tried: set[str], seen: set[str],
                         sizes: dict[str, int] | None, result: "SynthesisRun",
                         deleted: Iterable[str] = (), unsure: Iterable[str] = (),
                         partial: Iterable[str] = (), rebuild: Iterable[str] = (),
                         marks: dict[str, str] | None = None,
                         unanswered: dict[str, dict[str, Any]] | None = None) -> None:
    """Save what became of each day, and count the run from those records.

    With ``sizes`` (a run over real day files) only those days are recorded: a stray
    event timestamped the day before must not make that whole day look handled.

    A day in ``deleted`` keeps what is recorded for projects this batch no longer shows.
    A day in ``unsure`` keeps its whole record. So does one in ``partial``, except for the
    number of attempts, unless it has none or something was written of it: then it is
    failed, and owed until it can be read completely. ``marks`` is what
    ``daystatus.before_writing`` gave; a kept record keeps its own, unless the owner had the
    day written again (``rebuild``)."""
    records: dict[str, dict[str, Any]] = {}
    for day in sorted(seen.union(sizes or (), partial)):
        if sizes is not None and day not in sizes:
            continue
        old = prior.get(day)
        if day in unsure:
            continue
        got = outcomes.get(day, {})
        before = (old or {}).get("projects")
        before = {pid: rec for pid, rec in before.items() if pid} \
            if isinstance(before, dict) else {}
        if day in partial:
            if old and old.get("status") and not got:
                tries = old.get("attempts")
                records[day] = {**old, "attempts": 1 + (tries if isinstance(tries, int) else 0)}
                if day in rebuild and marks and day in marks:
                    records[day]["database"] = marks[day]
                continue
            states = {pid: daystatus.project_status(old, pid) for pid in before}
            got = {**{pid: (rec.get("status", daystatus.PENDING), rec.get("reason", ""))
                      for pid, rec in states.items()}, **got,
                   "": (daystatus.FAILED, daystatus.PARTLY_READ)}
        elif day in deleted:
            got = {**{pid: _after_deletion(rec) for pid, rec in before.items()}, **got} \
                or {"": (daystatus.FACTS_ONLY, daystatus.DELETED_RAW)}
        rec = daystatus.updated(old, got, tried=day in tried,
                                size=(sizes or {}).get(day), database=(marks or {}).get(day),
                                unanswered=(unanswered or {}).get(day))
        if old and all(old.get(k) == rec.get(k) for k in {*old, *rec} if k != "updated"):
            continue
        records[day] = rec
    if records and not daystatus.save(journal_dir, records):
        result.problems.append(daystatus.NOT_SAVED)

    for day, got in outcomes.items():
        states = {s for s, _ in got.values()}
        if day not in worked:
            result.days_skipped += 1
        elif daystatus.FAILED in states:
            result.days_failed += 1
        elif daystatus.WRITTEN in states:
            result.days_written += 1
        else:
            result.days_facts_only += 1


def _after_deletion(record: Any) -> tuple[str, str]:
    """A project's status once the day's events are gone: an entry that was still to come
    can no longer be written, so it must stop being asked for."""
    record = record if isinstance(record, dict) else {}
    status, reason = record.get("status"), str(record.get("reason") or "")
    if status == daystatus.WRITTEN or (status == daystatus.FACTS_ONLY and reason not in (
            daystatus.NO_MODEL, daystatus.ENTRIES_OFF)):
        return status, reason
    return daystatus.FACTS_ONLY, daystatus.DELETED_RAW


def _days_to_enter(current: dict[str, str], prior: dict[str, Any]) -> set[str]:
    """Which of this batch's days still need an entry written.

    A day qualifies when the watermark has never seen it, or when its events have
    changed since it was written — so a late-arriving event for an old day *does*
    re-enter that day, while an untouched day is never paid for twice.

    ``prior`` accepts both shapes the state file has had: the current
    ``{"entered_days": {day: sha}}`` and the legacy ``{"synth_days": [day, ...]}``.
    A legacy day carries no hash, so it is recorded with an empty one and read here
    as "done, hash unknown" — unknown resolves to **done**, because those days
    really were written, and re-billing a month of them to learn a hash we will
    record anyway the next time the day changes is the expensive way to be right.
    """
    entered = prior.get("entered_days")
    if isinstance(entered, dict):
        return {d for d, sha in current.items()
                if d not in entered or (entered[d] and entered[d] != sha)}
    legacy = set(prior.get("synth_days") or [])
    return {d for d in current if d not in legacy}


def _entered(prior: dict[str, Any]) -> dict[str, str]:
    """The watermark, with the days of its older shape as done, hash unknown."""
    return {**dict.fromkeys(prior.get("synth_days") or [], ""),
            **(prior.get("entered_days") or {})}


def _load_synth_state(journal_dir: Path) -> dict[str, dict[str, Any]]:
    p = journal_dir / SYNTH_STATE_FILE
    try:
        data = json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _save_synth_state(journal_dir: Path, state: dict[str, dict[str, Any]]) -> None:
    p = journal_dir / SYNTH_STATE_FILE
    tmp = p.with_suffix(p.suffix + ".tmp")
    try:
        tmp.write_text(json.dumps(state, indent=2, ensure_ascii=False) + "\n",
                       encoding="utf-8")
        tmp.replace(p)
    except OSError:
        pass


def _note_placed(state: dict[str, dict[str, Any]], now: dict[str, dict[str, Any]],
                 drop: set[str]) -> bool:
    """Put into ``state`` which windows the archive has because a model placed them (see
    ``_titles_removed``), and take out the days in ``drop``. True when that changed it."""
    changed = False
    for pid in {*state, *now}:
        entry = state.get(pid) or {}
        old = entry.get("placed") if isinstance(entry.get("placed"), dict) else {}
        new = {d: rec for d, rec in {**old, **now.get(pid, {})}.items() if rec and d not in drop}
        if new == old:
            continue
        changed = True
        state[pid] = {k: v for k, v in entry.items() if k != "placed"}
        if new:
            state[pid]["placed"] = new
    return changed


def _project_archive(events: list[NormalizedEvent],
                     project: dict[str, Any] | None = None) -> str:
    """The deterministic archive markdown for a project's whole batch (all its dates).
    Extracted so the skip path can rebuild the archive with no LLM work."""
    ordered = sorted(events, key=lambda e: e.ts_wall)
    by_date: dict[str, list[NormalizedEvent]] = {}
    for e in ordered:
        by_date.setdefault(_date_key(e.ts_wall), []).append(e)
    roots = project_roots(project)
    return "".join(build_archive_section(_date_label(d), by_date[d], rel_to=roots)
                   for d in sorted(by_date))


# --------------------------------------------------------------------------- #
# F3 — per-project spread scheduling (which weekday a project's LLM tiers run)
# --------------------------------------------------------------------------- #
_WEEKDAYS = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6}


def project_synthesis_day(project: dict[str, Any]) -> str:
    """The weekday a project's expensive LLM tiers run on: ``"daily"`` (default — every
    run) or ``"mon".."sun"``. Read from per-project ``synthesis.day``; anything
    unrecognized -> ``"daily"`` (so a typo never silently mutes a project)."""
    day = str(((project or {}).get("synthesis") or {}).get("day", "daily")).strip().lower()
    return day if day in _WEEKDAYS else "daily"


def is_due(project: dict[str, Any], today: date) -> bool:
    """Whether a project's LLM tiers should run today: ``"daily"`` -> always; a weekday ->
    only when it matches. Pure. The deterministic archive is written regardless of this —
    only the entry/overview calls are gated, so nothing is captured late."""
    day = project_synthesis_day(project)
    return day == "daily" or today.weekday() == _WEEKDAYS[day]


# --------------------------------------------------------------------------- #
# Driver
# --------------------------------------------------------------------------- #
def _written_days(project_dir: Path, prior: dict[str, Any]) -> set[str]:
    """The days a project's journal says anything about."""
    days = set(prior.get("entered_days") or {}) | set(prior.get("synth_days") or [])
    for path in (project_dir / "archive.md", *(project_dir / "entries").glob("*.md")):
        if path.exists():
            days |= {label.replace("-", "") for label, _ in
                     _iter_dated_sections(path.read_text(encoding="utf-8"))}
    return days


def held_back(journal_dir: Path, days: set[str],
              state: dict[str, dict[str, Any]] | None = None) -> dict[str, set[str]]:
    """``{project: days}`` for those of ``days`` a project's journal has something of. It
    looks at the journal and not at the events, because a project whose every record of the
    day is damaged has none left to be found by. A journal that cannot be read may have any
    of the days."""
    out: dict[str, set[str]] = {}
    if not days:
        return out
    state = _load_synth_state(journal_dir) if state is None else state
    for folder in sorted(journal_dir.glob("project_*")):
        pid = folder.name[len("project_"):]
        try:
            has = _written_days(folder, state.get(pid) or {}) & days
        except (OSError, ValueError):
            has = set(days)
        if has:
            out[pid] = has
    return out


_NOTHING_LEFT = ("*Written again from a part of the day, as the owner asked. Nothing that "
                 "could be read belongs to this project.*")


_TAKEN_OUT = "*Taken out, because events this was written from were deleted.*"


class RebuildRefused(RuntimeError):
    """The day the owner asked to have written again could not be recorded as unfinished."""


def _event_mark(event_id: str) -> str:
    return hashlib.sha256(event_id.encode("utf-8")).hexdigest()[:12]


def _placed(day_events: list[NormalizedEvent], untitled: set[str]
            ) -> tuple[set[str], set[str]]:
    """Marks of the windows a model gave to this project by their title, and of the
    project's other events. A window without a title that a model placed all the same is in
    neither: it says nothing in the journal, and a model may not place it twice."""
    windows, others = set(), set()
    for ev in day_events:
        by_model = ev.type in WINDOW_TYPES and ev.attribution is not None \
            and ev.attribution.method == "llm"
        if not by_model:
            others.add(_event_mark(ev.event_id))
        elif ev.event_id not in untitled:
            windows.add(_event_mark(ev.event_id))
    return windows, others


def _same_others(recorded: Any, others: set[str]) -> bool:
    """Whether the project's other events are those of the record. Older records have one
    hash over the marks."""
    if isinstance(recorded, list):
        return set(recorded) == others
    return hashlib.sha256("".join(sorted(others)).encode("ascii")).hexdigest() == recorded


def _titles_removed(state: dict[str, dict[str, Any]], evs: Sequence[NormalizedEvent],
                    groups: dict[str, list[NormalizedEvent]], untitled: set[str],
                    skip: set[str]) -> dict[tuple[str, str], tuple[set[str], bool]]:
    """``{(project, day): (event ids, only that)}``: windows the journal has for the project
    because a model knew them by a title that has been deleted since. ``only that`` is
    True when nothing else about the project's day changed.

    The record this compares with holds hashes of event ids. It never decides whose an event
    is: that is worked out again on every run."""
    out: dict[tuple[str, str], tuple[set[str], bool]] = {}
    if not untitled:
        return out
    bare: dict[str, dict[str, str]] = {}
    for ev in evs:
        if ev.event_id in untitled:
            bare.setdefault(_date_key(ev.ts_wall), {})[_event_mark(ev.event_id)] = ev.event_id
    for pid, entry in state.items():
        placed = entry.get("placed") if isinstance(entry, dict) else None
        for day, record in (placed if isinstance(placed, dict) else {}).items():
            if day in skip or day not in bare or not isinstance(record, dict):
                continue
            had = set(record.get("windows") or ())
            gone = had & bare[day].keys()
            if not gone:
                continue
            windows, others = _placed([e for e in groups.get(pid, [])
                                       if _date_key(e.ts_wall) == day], untitled)
            out[pid, day] = ({bare[day][m] for m in gone},
                             windows == had - gone
                             and _same_others(record.get("others"), others))
    return out


def _placed_unsorted(state: dict[str, dict[str, Any]], evs: Sequence[NormalizedEvent],
                     groups: dict[str, list[NormalizedEvent]], untitled: set[str],
                     unsorted: set[str], skip: set[str]
                     ) -> dict[tuple[str, str], tuple[set[str], bool, bool]]:
    """``{(project, day): (event ids, new, gone)}``: windows the journal has for the project
    because a model placed them, that are still there, and that no model sorted in this run
    (``unsorted``). Written now, the day would lose them. ``new`` is True when the project
    has events the journal does not have yet, ``gone`` when one it was written from may have
    been deleted."""
    there: dict[str, dict[str, str]] = {}
    for ev in evs:
        there.setdefault(_date_key(ev.ts_wall), {})[_event_mark(ev.event_id)] = ev.event_id
    out: dict[tuple[str, str], tuple[set[str], bool, bool]] = {}
    for pid, entry in state.items() if unsorted else ():
        placed = entry.get("placed") if isinstance(entry, dict) else None
        for day, record in (placed if isinstance(placed, dict) else {}).items():
            if day in skip or day not in there or not isinstance(record, dict):
                continue
            had = set(record.get("windows") or ())
            ids = {there[day][m] for m in had & there[day].keys()} & unsorted
            if not ids:
                continue
            windows, others = _placed([e for e in groups.get(pid, [])
                                       if _date_key(e.ts_wall) == day], untitled)
            before = record.get("others")
            if isinstance(before, list):
                known = had.union(before)
                new, gone = bool((windows | others) - known), bool(known - there[day].keys())
            else:                       # an older record cannot tell which of the two it is
                new = not _same_others(before, others)
                gone = new or bool(had - there[day].keys())
            out[pid, day] = ids, new, gone
    return out


def _left_empty(journal_dir: Path, state: dict[str, dict[str, Any]],
                statuses: dict[str, dict[str, Any]], evs: Sequence[NormalizedEvent],
                groups: dict[str, list[NormalizedEvent]], skip: set[str],
                whole: set[str], silent: set[str]) -> dict[tuple[str, str], bool]:
    """``{(project, day): forgotten}``: days a project's journal has a section of although
    none of the day's events belongs to it now, and all it was written from were deleted
    (True), or some were or may have been (False). The loop over the projects never comes to
    these.

    An event whose title aged out is still there, and so is one that another project has
    now, or that nobody has since the project was paused. Only when every event of the record
    is missing from a day in ``whole``, a day read completely, is nothing left of what the
    section tells. Without a record nothing tells, and in a day in ``silent`` a model may
    still be to say what belongs to whom."""
    there: dict[str, set[str]] = {}
    for ev in evs:
        there.setdefault(_date_key(ev.ts_wall), set()).add(_event_mark(ev.event_id))
    has = {(pid, _date_key(e.ts_wall)) for pid, got in groups.items() for e in got}
    found: dict[tuple[str, str], bool] = {}
    for day in there.keys() - skip:
        projects = (statuses.get(day) or {}).get("projects")
        for pid in {*state, *(projects if isinstance(projects, dict) else ())} - {""}:
            if (pid, day) in has:
                continue
            placed = (state.get(pid) or {}).get("placed")
            record = placed.get(day) if isinstance(placed, dict) else None
            if isinstance(record, dict):
                others = record.get("others")
                all_known = isinstance(others, list) or _same_others(others, set())
                known = set(record.get("windows") or ()).union(
                    others if isinstance(others, list) else ())
                if known - there[day] or not all_known:
                    found[pid, day] = all_known and day in whole and not known & there[day]
            elif day in whole and day not in silent and daystatus.project_status(
                    statuses.get(day), pid).get("status") in (daystatus.WRITTEN,
                                                              daystatus.FACTS_ONLY):
                found[pid, day] = False
    held = held_back(journal_dir, {day for _, day in found}, {}) if found else {}
    return {(pid, day): sure for (pid, day), sure in found.items()
            if day in held.get(pid, ())}


def _take_out(journal_dir: Path, pid: str, day: str) -> None:
    """Put a note where the project's archive and entry had the day. The heading stays, or
    clean-up would count the day as never written."""
    folder = journal_dir / f"project_{pid}"
    label = _date_label(day)
    for path in (folder / "archive.md", *sorted((folder / "entries").glob("*.md"))):
        text = path.read_text(encoding="utf-8") if path.exists() else ""
        if label in {found for found, _ in _iter_dated_sections(text)}:
            path.write_text(_merge_dated_sections(
                text, f"---\n## {label}\n\n{_TAKEN_OUT}\n\n---\n"), encoding="utf-8")


def _entry_text(journal_dir: Path, pid: str, day: str) -> str:
    return "".join(chunk for path in (journal_dir / f"project_{pid}" / "entries").glob("*.md")
                   for label, chunk in _iter_dated_sections(path.read_text(encoding="utf-8"))
                   if label == _date_label(day))


def _empty_sections(journal_dir: Path, days: set[str],
                    groups: dict[str, list[NormalizedEvent]]) -> None:
    """In the archives of projects without a readable event on ``days``, put a note where
    the section was. The heading stays, or clean-up would count the day as never written."""
    for pid, held in held_back(journal_dir, days, {}).items():
        path = journal_dir / f"project_{pid}" / "archive.md"
        gone = held - {_date_key(e.ts_wall) for e in groups.get(pid, [])}
        if not gone or not path.exists():
            continue
        text = path.read_text(encoding="utf-8")
        labels = {label for label, _ in _iter_dated_sections(text)}
        path.write_text(_merge_dated_sections(text, "".join(
            f"---\n## {_date_label(d)}\n\n{_NOTHING_LEFT}\n\n---\n"
            for d in sorted(gone) if _date_label(d) in labels)), encoding="utf-8")


def run(events: list[Any], projects: list[dict[str, Any]], *, journal_dir: str | Path,
        client: Any = None, today: str | None = None,
        options: SynthesisOptions | None = None,
        day_sizes: dict[str, int] | None = None,
        catch_up: bool = False, incomplete: set[str] | None = None,
        rebuild: set[str] | None = None,
        marks: dict[str, str] | None = None, lost: set[str] | None = None,
        untitled: set[str] | None = None,
        unsorted: set[str] | None = None, unparsed: set[str] | None = None,
        given_up: set[str] | None = None, unasked: set[str] | None = None) -> SynthesisRun:
    """Synthesize a batch of CATEGORIZED events into overview/archive/entries/daily/exec
    files.

    Events must already carry attribution (run Phase 1 first). The archive is
    written for every project with activity regardless of LLM availability; the
    overview, daily paragraph, executive summary, and (opt-in) detailed monthly entries
    use the LLM when `client` is given and degrade gracefully otherwise. ``options``
    defaults to entry-writing OFF — byte-identical to before the feature.

    ``incomplete`` names days of which only a part could be read. What the journal already
    says of such a day was written from more, so it stays, even with ``redo``. A project
    that has nothing of the day yet gets what could be read. Either way the day is named in
    ``problems`` and ``partial``, and none is recorded as a day without activity.

    ``rebuild`` names incomplete days whose sections are replaced all the same, which loses
    what only the unreadable records held. Only the owner's own command may ask for it.

    ``marks`` says which database each day was written from, and ``lost`` names the days
    whose journal came from another one (``daystatus.before_writing``).

    ``untitled`` are the ids of windows whose title is no longer stored. When that is all
    that changed about a project's day, what the journal has of it stays. ``unsorted`` are
    the ids of events the model was asked about without a usable answer: their day is owed.
    ``unparsed`` are those of them it did reply about, which counts as a night
    (``daystatus.count_night``), and ``given_up`` the days it was not asked about any more.
    ``unasked`` are the ids of events without a project that no model was asked about. A
    project's day that was written with such a window, or an ``unsorted`` one, stays as it is.

    Raises ``RebuildRefused``, with the journal unchanged, when a ``rebuild`` could not be
    recorded first: killed halfway, nothing would show that the day is not finished.
    """
    options = options or DEFAULT_SYNTHESIS
    today = today or date.today().isoformat()
    try:
        today_date = date.fromisoformat(today[:10])
    except ValueError:
        today_date = date.today()
    journal_dir = Path(journal_dir)
    journal_dir.mkdir(parents=True, exist_ok=True)

    evs = [_as_event(e) for e in events]
    groups = group_by_project(evs)
    by_id = {p["id"]: p for p in projects}

    result = SynthesisRun(today=today)
    paragraphs: dict[str, str] = {}

    # Persistent per-project state (journal/.synth_state.json). It is ALWAYS loaded and
    # saved now, because the per-day watermark below is the pipeline's contract rather
    # than a feature: a day that has been written is not written again unless its events
    # changed. Two opt-ins still ride on the same file:
    #   * skip_unchanged — skip a project wholesale when its batch is byte-identical;
    #   * F3 scheduling  — a per-project weekday, so a project's tiers run on its day.
    skip = options.skip_unchanged
    use_state = not options.redo
    stored_state = _load_synth_state(journal_dir)
    prior_state = stored_state if use_state else {}
    new_state: dict[str, dict[str, Any]] = dict(prior_state)
    any_changed = False

    statuses = daystatus.load(journal_dir)
    outcomes: dict[str, dict[str, tuple[str, str]]] = {}
    worked: set[str] = set()          # days this run did something about
    tried: set[str] = set()           # ... and asked the model for
    writes_entries = client is not None and options.write_entries

    # Days clean-up has deleted: their journal is the only record left, and this batch has
    # at most what arrived since. When the list cannot be read, every day old enough to
    # have been deleted is treated that way.
    purged.repair(journal_dir)
    deleted: dict[str, dict[str, Any]] | None
    try:
        deleted = purged.days(journal_dir)
    except purged.Unknown:
        deleted = None
    recent = (min(today_date, date.today()) - timedelta(days=1)).strftime("%Y%m%d")
    unsure: set[str] = set()

    # Decided from the days and the journal, before looking at who has a readable event.
    partial = set(incomplete or ()) - set(deleted or ())
    rebuild = set(rebuild or ()) & partial
    not_written = held_back(journal_dir, partial - rebuild, stored_state)
    for pid, days in not_written.items():
        if pid in groups:
            groups[pid] = [e for e in groups[pid] if _date_key(e.ts_wall) not in days]
        if not groups.get(pid):
            groups.pop(pid, None)
            if daily := (stored_state.get(pid) or {}).get("daily"):
                paragraphs[pid] = daily
    # Titles go after 7 days, and with them what a model on this computer knew a window by.
    untitled = set(untitled or ())
    removed = _titles_removed(stored_state, evs, groups, untitled,
                              partial | set(deleted or ()))
    unsorted_days = _placed_unsorted(stored_state, evs, groups, untitled,
                                     {*(unsorted or ()), *(unasked or ())},
                                     partial | set(deleted or ()))
    waiting = {_date_key(e.ts_wall) for e in evs if e.event_id in (unsorted or ())}
    unplaced = {_date_key(e.ts_wall) for e in evs
                if e.event_id not in untitled and e.attribution is not None
                and e.attribution.method == "needs_review"} if client is None else set()
    empty = _left_empty(journal_dir, stored_state, statuses, evs, groups,
                        partial | set(deleted or ()),
                        set() if deleted is None else set(day_sizes or ()),
                        waiting | unplaced)
    placed_now: dict[str, dict[str, Any]] = {}
    for (pid, day), forgotten in sorted(empty.items()):
        removed.pop((pid, day), None)
        unsorted_days.pop((pid, day), None)
        said = f"{_date_label(day)}, {(by_id.get(pid) or {}).get('name', pid)}: "
        entry = stored_state.get(pid) or {}
        record = daystatus.project_status(statuses.get(day), pid)
        if not forgotten:
            result.problems.append(
                f"{said}{daystatus.STANDS}. What the journal has of it was kept, and may name "
                f"what was deleted. You can edit it by hand: archive.md and entries in "
                f"project_{pid}")
            placed = entry.get("placed")
            windows = set(placed[day].get("windows") or ()) \
                if isinstance(placed, dict) and isinstance(placed.get(day), dict) else None
            if windows is not None and day in (day_sizes or {}):
                # The record stays: it protects the section when the project is back.
                to_ask = client is None and any(
                    _event_mark(e.event_id) in windows for e in evs
                    if e.event_id not in untitled)
                outcomes.setdefault(day, {})[pid] = (
                    (daystatus.FACTS_ONLY, daystatus.NO_MODEL) if to_ask
                    else (daystatus.WRITTEN, "")
                    if record.get("status") == daystatus.WRITTEN
                    else (daystatus.FACTS_ONLY, daystatus.STANDS))
            elif record.get("status") and (deleted is None or day not in (day_sizes or {})):
                # Else it is said once: the day's record has no such project from now on.
                outcomes.setdefault(day, {})[pid] = (record["status"],
                                                     str(record.get("reason") or ""))
            continue
        _take_out(journal_dir, pid, day)
        placed_now.setdefault(pid, {})[day] = None
        # Its daily paragraph would be shown again, and may be about what is gone.
        entry = {k: v for k, v in entry.items() if k not in ("synth_days", "daily")} | {
            "entered_days": {d: sha for d, sha in _entered(entry).items() if d != day}}
        stored_state[pid] = entry
        if use_state:
            new_state[pid] = entry
        result.problems.append(
            f"{said}{daystatus.FORGOTTEN}. What archive.md and any daily entry had of it "
            "was taken out. overview.md, daily.md and the summaries may still name it")
    held_days = {key for key, (_, only) in removed.items() if only} | unsorted_days.keys()
    changed_days: dict[tuple[str, str], tuple[str, int, str]] = {}
    archive_stays: dict[str, set[str]] = {}     # an entry is still to come, but no section
    for pid, day in sorted({*removed, *unsorted_days}):
        ids, only = removed.get((pid, day), (set(), True))
        unsorted_ids, new, gone = unsorted_days.get((pid, day), (set(), False, False))
        why = daystatus.KEPT_UNSORTED if unsorted_ids else daystatus.TITLES_GONE
        said = f"{_date_label(day)}, {(by_id.get(pid) or {}).get('name', pid)}: {why}. "
        if not unsorted_ids and not only and any(
                _date_key(e.ts_wall) == day for e in groups.get(pid, [])):
            # What is said of it waits until it has happened.
            changed_days[pid, day] = (said, len(ids), _entry_text(journal_dir, pid, day))
            continue
        record = daystatus.project_status(statuses.get(day), pid)
        entered_before = _entered(stored_state.get(pid) or {})
        if writes_entries and not new and (
                day not in entered_before
                or record.get("reason") == daystatus.ENTRIES_OFF):
            archive_stays.setdefault(pid, set()).add(day)
            result.problems.append(said + "Its section in archive.md was kept as it is, and "
                                   "its entry can only be written from what is left")
            if not any(_date_key(e.ts_wall) == day for e in groups.get(pid, [])):
                outcomes.setdefault(day, {})[pid] = (daystatus.FACTS_ONLY, why)
            continue
        result.problems.append(
            said + "What the journal has of it was kept as "
            + ("written" if unsorted_ids else "it is")
            + (", and may name what was deleted" if gone else "")
            + (". What came since is not in it yet" if new else ""))
        outcomes.setdefault(day, {})[pid] = (
            (record["status"], str(record.get("reason") or "")) if record.get("status")
            else (daystatus.WRITTEN, ""))
        if new:         # owed until it is in there, so that its events are not cleaned up
            outcomes[day][pid] = (daystatus.FAILED, daystatus.NOT_SORTED)
            if client is not None:
                worked.add(day)
                tried.add(day)
        if pid in groups:
            groups[pid] = [e for e in groups[pid] if _date_key(e.ts_wall) != day]
            if not groups[pid]:
                del groups[pid]
        if pid not in groups and (daily := (stored_state.get(pid) or {}).get("daily")):
            paragraphs[pid] = daily
    # Before the first archive: a run killed from here on leaves a journal whose days say
    # which database they came from. A rebuilt day from another database keeps its old mark
    # until the end: it holds the day back, and only the owner may finish what they began.
    being_written = rebuild.union(_date_key(e.ts_wall) for evlist in groups.values()
                                  for e in evlist)
    new_marks = {d: marks[d] for d in being_written - (rebuild & set(lost or ()))
                 if (marks or {}).get(d)
                 and marks[d] != (statuses.get(d) or {}).get("database")}
    if new_marks or rebuild:
        if daystatus.change(journal_dir,
                            lambda there: daystatus.begin(there, new_marks, rebuild)):
            daystatus.begin(statuses, new_marks, rebuild)
        elif rebuild:
            raise RebuildRefused(
                f"{', '.join(map(_date_label, sorted(rebuild)))} was not written again: "
                "day_status.json could not be saved, and it has to say first that the day "
                "is not finished. The journal was not changed. Try again")
    if rebuild and _note_placed(stored_state, {}, rebuild):
        _save_synth_state(journal_dir, stored_state)     # their section is about to go
        new_state = dict(stored_state) if use_state else {}
    _empty_sections(journal_dir, rebuild, groups)

    for pid in sorted(groups):
        project = by_id.get(pid, {"id": pid, "name": pid})
        name = project.get("name", pid)
        project_dir = journal_dir / f"project_{pid}"
        project_dir.mkdir(parents=True, exist_ok=True)
        overview_path = project_dir / "overview.md"
        archive_path = project_dir / "archive.md"

        prior = prior_state.get(pid) or {}
        fp = _project_fingerprint(groups[pid]) if use_state else ""
        scheduled = project_synthesis_day(project) != "daily"
        day_fps = _day_fingerprints(groups[pid])
        # `--redo` means "this batch is the answer" — every day in it is rewritten.
        entry_only = set(day_fps) if options.redo else (
            _days_to_enter(day_fps, prior) | (rebuild & set(day_fps)))
        was = {d: daystatus.project_status(statuses.get(d), pid) for d in day_fps}
        existing_archive = archive_path.read_text(encoding="utf-8") \
            if archive_path.exists() else ""
        if deleted is None:
            held = {label.replace("-", "") for label, _ in
                    _iter_dated_sections(existing_archive)}
            kept = {d for d in day_fps if d < recent and d in held}
            unsure |= kept
        else:
            kept = {d for d in day_fps if d in deleted and purged.protects(deleted[d], pid)}
        if writes_entries:
            # A day finished while entries were off is owed one now that they are on.
            entry_only |= {d for d in day_fps
                           if was[d].get("reason") == daystatus.ENTRIES_OFF}
        entry_only -= kept                        # nothing may replace their entry
        for d in kept:
            outcomes.setdefault(d, {})[pid] = _after_deletion(was[d])
        for d in set(day_fps) - entry_only - kept:       # already current: the record stands
            settled = was[d].get("status") in (daystatus.WRITTEN, daystatus.FACTS_ONLY)
            outcomes.setdefault(d, {})[pid] = (
                (was[d]["status"], was[d].get("reason", "")) if settled
                else (daystatus.WRITTEN, ""))

        # The deterministic archive, written BEFORE any LLM work rather than after it.
        # The old ordering wrote it from the returned ProjectJournal, which is fine for
        # an `LLMError` (that degrades and still returns) but not for the failure that
        # actually happened here: a run that hung on the network for 23 minutes and was
        # killed had captured a month of events and written nothing at all. The section
        # is byte-identical to the one `synthesize_project` derives, so this is purely a
        # question of when it reaches disk. Merged idempotently, so re-synthesizing a day
        # replaces its section rather than appending a second copy.
        archive_section = _project_archive(
            [e for e in groups[pid]
             if _date_key(e.ts_wall) not in archive_stays.get(pid, ())], project)
        late = {_date_label(d): _LATE_TITLE + _late_mark(deleted, d) for d in kept}
        archive_path.write_text(
            _merge_archive(existing_archive, archive_section, late), encoding="utf-8")
        for d in set(day_fps) - kept - partial - archive_stays.get(pid, set()):
            windows, others = _placed([e for e in groups[pid]
                                       if _date_key(e.ts_wall) == d], untitled)
            placed_now.setdefault(pid, {})[d] = {
                "windows": sorted(windows), "others": sorted(others)} \
                if windows else None

        # Reuse (no LLM) when there is nothing new to say. Three ways that happens:
        #   * every day in this batch is already at its recorded hash (the default —
        #     this is what makes a nightly run cost one day instead of the corpus);
        #   * the project isn't due today (F3 scheduling);
        #   * its whole batch is byte-identical (skip_unchanged).
        # The archive above was refreshed regardless, and the stored daily paragraph is
        # replayed so the project still appears in today's daily/exec. Bootstraps on
        # first sighting: no overview yet means synthesize, whatever the watermark says.
        nothing_new = (bool(kept) and kept == set(day_fps)) or (
            use_state and not entry_only and (catch_up or overview_path.exists()))
        not_due = (scheduled and not catch_up and not is_due(project, today_date)
                   and overview_path.exists())
        # `skip_unchanged` may not swallow a day that is still owed an entry. The batch
        # fingerprint answers "did anything arrive?", and after a run that degraded (no
        # key, or the provider's daily cap) the answer is no while the prose is still
        # missing — so the cheapest run and the one that never recovers were the same run.
        unchanged = (skip and prior.get("fingerprint") == fp
                     and overview_path.exists() and not entry_only)
        if nothing_new or not_due or unchanged:
            for d in entry_only:
                outcomes.setdefault(d, {})[pid] = (daystatus.PENDING, daystatus.NOT_DUE)
            daily = prior.get("daily", "")
            if daily:
                paragraphs[pid] = daily
            if use_state:
                new_state[pid] = prior          # keep the fingerprint/day watermark
            result.projects.append(ProjectJournal(
                pid, len(groups[pid]), archive_section,
                overview_path.read_text(encoding="utf-8") if overview_path.exists() else "",
                daily, 0, None))
            continue
        any_changed = True

        # A caught-up day is older than the overview, which must not colour its entry.
        current = overview_path.read_text(encoding="utf-8") \
            if overview_path.exists() and not catch_up else overview_stub(name, today)

        pd = synthesize_project(project, groups[pid], current, today=today,
                                client=client, options=options, entry_only=entry_only,
                                journal_dir=project_dir, entries_only=catch_up)

        if not catch_up:
            overview_path.write_text(pd.overview_md, encoding="utf-8")

        result.problems.extend(pd.problems)
        worked |= entry_only
        if writes_entries:
            tried |= entry_only
        for d in entry_only:
            if client is None:
                # A keyless --redo leaves the entry already on disk untouched.
                kept = options.redo and was[d].get("status") == daystatus.WRITTEN
                got = (daystatus.WRITTEN, "") if kept \
                    else (daystatus.FACTS_ONLY, daystatus.NO_MODEL)
            elif not options.write_entries:
                got = (daystatus.FACTS_ONLY, daystatus.ENTRIES_OFF)
            elif d in pd.entered_days:
                got = (daystatus.WRITTEN, "")
            else:
                got = (daystatus.FAILED, pd.day_errors.get(d) or "no entry was written")
            outcomes.setdefault(d, {})[pid] = got

        # Tier-2 detailed entries: one append-only file per month, same idempotent
        # by-date merge as the archive. Only written when entry-writing is enabled.
        if pd.entries_by_period:
            if rebuild and use_state:
                # Killed from here on, the entry is of a part, but the hash of the whole day
                # would still call it done when the day can be read again.
                new_state[pid] = {k: v for k, v in prior.items() if k != "synth_days"}
                new_state[pid]["entered_days"] = {
                    d: sha for d, sha in _entered(prior).items() if d not in rebuild}
                _save_synth_state(journal_dir, new_state)
            entries_dir = project_dir / "entries"
            entries_dir.mkdir(parents=True, exist_ok=True)
            for month, section in pd.entries_by_period.items():
                epath = entries_dir / f"{month}.md"
                existing_entries = epath.read_text(encoding="utf-8") \
                    if epath.exists() else ""
                section = _keep_written_prose(existing_entries, section, pd.day_errors)
                epath.write_text(
                    _merge_dated_sections(existing_entries, section), encoding="utf-8")

        if pd.daily_paragraph:
            paragraphs[pid] = pd.daily_paragraph
        if use_state:
            # Advance the watermark for the days this run actually entried, keeping
            # every day it has ever recorded — the batch is a window, so a day outside
            # it is not "not done", it is simply not in front of us.
            #
            # "Actually entried" is `pd.entered_days`, NOT the days we set out to write.
            # A day whose entry call failed still lands in the journal — it degrades to
            # its deterministic archive section (C5) — and recording that as done would
            # make the degrade permanent: the fallback satisfies the watermark forever
            # and the day can never be written properly without `--redo`. Which is
            # exactly what a keyless sweep, or a night against a spent free-tier quota,
            # would have quietly done to a month of history.
            entered = {d: sha for d, sha in _entered(prior).items()
                       if not (writes_entries and d in rebuild)}
            for day in entry_only & pd.entered_days:
                entered[day] = day_fps[day]
            # A caught-up day is not the batch the fingerprint and paragraph describe.
            new_state[pid] = {
                "fingerprint": prior.get("fingerprint") if catch_up else fp,
                "daily": prior.get("daily", "") if catch_up else pd.daily_paragraph,
                "entered_days": entered,
                **({"placed": prior["placed"]} if prior.get("placed") else {})}
        result.projects.append(pd)

    for (pid, day), (said, count, before) in changed_days.items():
        if day not in placed_now.get(pid, {}):
            result.problems.append(said + "What the journal has of it was kept as it is")
            continue
        stale = before and _entry_text(journal_dir, pid, day) == before
        result.problems.append(
            said + "It was written again because its events changed, "
            f"and {count} such window(s) are no longer in it" + (
                ". Only archive.md was: its entry is still the earlier one, and may name what "
                "was deleted" if stale else ""))

    # The day's shape, before anything that can fail. Deliberately outside the
    # per-project loop and above the reuse short-circuit below: a shape is
    # cross-project by nature (its blocks carry the attribution), it is cheap and
    # deterministic, and it must land on a run that re-bills nothing.
    faded = {event_id: pid for (pid, day) in held_days for found in (removed, unsorted_days)
             if (pid, day) in found for event_id in found[pid, day][0]}
    shaped = [replace(e, attribution=replace(e.attribution, project_id=faded[e.event_id]))
              if e.event_id in faded and e.attribution else e for e in evs]
    result.shapes = _write_day_shapes(journal_dir, shaped, unsure | set(deleted or ())
                                      | (set(incomplete or ()) - rebuild))
    result.partial = sorted(partial)
    kept_days = set().union(*not_written.values())
    result.problems += [
        f"{_date_label(d)}: {daystatus.PARTLY_READ}. " + (
            "It was written again from what could be read, as you asked" if d in rebuild
            else "What the journal has of that day was kept" if d in kept_days
            else "The part that could be read was written" if outcomes.get(d)
            else "Nothing was written of it")
        for d in result.partial]

    # With `--redo` as well, which has just written these windows into the archive.
    state = new_state if use_state else stored_state
    if _note_placed(state, placed_now, set(deleted or ()) | rebuild) or use_state:
        _save_synth_state(journal_dir, state)

    # A day some windows of which the model did not sort may be missing work, whatever else
    # was written of it. Without a model that stays as it is.
    given_up = {_date_key(e.ts_wall) for e in evs} & set(given_up or ())
    waiting |= {d for d in unplaced - given_up
                if daystatus.project_status(statuses.get(d), "").get("reason") in (
                    daystatus.NOT_SORTED, daystatus.NEEDS_REVIEW)}
    for d in given_up - partial - unsure - set(deleted or ()):
        outcomes.setdefault(d, {})[""] = (daystatus.FACTS_ONLY, daystatus.NEEDS_REVIEW)
    # A model that replies without an answer is asked on a few nights and then left alone. An
    # outage says nothing about the day, so it counts for nothing.
    replied = {_date_key(e.ts_wall) for e in evs if e.event_id in (unparsed or ())}
    unanswered = {d: daystatus.count_night(statuses.get(d), today) for d in replied}
    if client is not None:
        unanswered.update({_date_key(e.ts_wall): {} for e in evs
                           if _date_key(e.ts_wall) not in waiting | given_up})
    for d in sorted(waiting - partial - unsure - set(deleted or ())):
        if (unanswered.get(d) or {}).get("nights", 0) >= daystatus.NIGHTS:
            outcomes.setdefault(d, {})[""] = (daystatus.FACTS_ONLY, daystatus.NEEDS_REVIEW)
            worked.add(d)
            tried.add(d)
            result.problems.append(f"{_date_label(d)}: {daystatus.NEEDS_REVIEW}. To ask it "
                                   f"again: tl synthesize --date {d} --redo")
            continue
        outcomes.setdefault(d, {})[""] = (daystatus.FAILED, daystatus.NOT_SORTED)
        if client is not None:
            worked.add(d)
            tried.add(d)
            result.problems.append(f"{_date_label(d)}: {daystatus.NOT_SORTED}")
    _record_day_statuses(journal_dir, statuses, outcomes, worked, tried,
                         {_date_key(e.ts_wall) for e in evs}, day_sizes, result,
                         deleted or (), unsure, partial, rebuild, marks, unanswered)

    # Nothing changed this run (all projects reused/not-due): the daily/exec/period files
    # on disk are still correct, so don't re-bill the model rebuilding them (and don't
    # prepend a duplicate daily).
    if catch_up or (not any_changed and (use_state or partial or held_days)):
        return result

    _prepend_daily(journal_dir, today, paragraphs, has_today=any(
        _date_key(e.ts_wall) == today_date.strftime("%Y%m%d") for e in evs))
    body, exec_error = synthesize_exec_summary(paragraphs, today, client=client)
    if body:
        _write_exec_summary(journal_dir, today, body)
    result.exec_summary = body
    result.exec_error = exec_error
    if exec_error:
        result.problems.append(exec_error)

    # Period summary tier — (re)build the weekly/monthly retrospective(s) the run's dates
    # fall into, distilled from the just-written entries/archive sections. Idempotent;
    # off by default (function-level), enabled via config synthesis.summary_cadence.
    if options.summary_cadence in ("weekly", "monthly"):
        gran = "week" if options.summary_cadence == "weekly" else "month"
        run_dates = {_date_key(e.ts_wall) for evlist in groups.values() for e in evlist}
        errs: list[str] = []
        from throughlog import catchup               # it imports this module
        for pk in sorted({_period_key(d, gran) for d in run_dates}):
            got = refresh_period_summary(journal_dir, pk, gran, client=client,
                                         projects=projects)
            try:
                catchup.note_period(journal_dir, pk, gran, owed=got.owed)
            except OSError as exc:
                errs.append(f"period summary ({pk}): not noted for a later run: {exc}")
            if got.body and not got.kept:
                result.summaries.append(pk)
            if got.error:
                errs.append(got.error)
        result.summary_error = "; ".join(errs) if errs else None
        result.problems.extend(errs)
    return result


def load_events(path: str | Path) -> list[NormalizedEvent]:
    """Read one captured day, reconcile to real order, return events."""
    from throughlog.timeline import load_jsonl, reconcile
    return oldtime.mark([NormalizedEvent.from_dict(d) for d in reconcile(load_jsonl(path))],
                        Path(path).parent.parent)


# --------------------------------------------------------------------------- #
# Live smoke — `python -m throughlog.synthesize --smoke`
# --------------------------------------------------------------------------- #
def _smoke(argv: list[str] | None = None) -> int:
    import argparse
    import shutil
    import sys
    import tempfile
    from throughlog.config import load_config, load_projects
    from throughlog.llm.client import LLMConfig, LLMClient
    from throughlog.schema import make_event

    ap = argparse.ArgumentParser(description="Live Phase-2 smoke: synthesize a tiny day.")
    ap.add_argument("--smoke", action="store_true")
    ap.parse_args(argv)

    # The LLM may emit unicode the local console codepage can't encode (e.g. a
    # non-breaking hyphen on a Windows cp125x terminal). Don't let printing crash
    # the smoke — the files on disk are UTF-8 regardless.
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    projects = load_projects()
    cfg = LLMConfig.from_config(load_config())
    client = LLMClient(cfg)
    print(f"model={cfg.model}  key={'present' if cfg.resolve_key() else 'MISSING'}")

    pid = projects[0]["id"] if projects else "demo"

    # Pre-attributed (we are testing Phase 2 in isolation, not Phase 1).
    def ev(t, payload, ts):
        e = make_event(t, kind="os", adapter="os_focus", payload=payload, ts_wall=ts)
        e.attribution.project_id = pid
        e.attribution.confidence = 0.95
        e.attribution.method = "signal_path"
        return e

    events = [
        ev(FOCUS_SESSION, {"anchor": "overview design - editor", "process": "Code.exe",
                           "active_file": "throughlog/synthesize.py", "duration_sec": 1800,
                           "mode": "producing",
                           "intent": {"label": "writing the Phase 2 synthesizer",
                                      "method": "title", "confidence": 0.8}},
           "2026-06-21T10:00:00+03:00"),
        ev(GIT_COMMIT, {"repo": "throughlog", "actor": "human",
                        "message": "feat: M8 phase 2 synthesis",
                        "files": ["throughlog/synthesize.py"]},
           "2026-06-21T11:30:00+03:00"),
        ev(NARRATION, {"note": "wired the deterministic archive so it survives an LLM outage",
                       "meaningful": True}, "2026-06-21T11:45:00+03:00"),
    ]

    out = Path(tempfile.mkdtemp(prefix="sal_synth_smoke_"))
    try:
        res = run(events, projects, journal_dir=out, client=client, today="2026-06-21")
        overview_file = out / f"project_{pid}" / "overview.md"
        archive_file = out / f"project_{pid}" / "archive.md"
        overview = overview_file.read_text(encoding="utf-8") if overview_file.exists() else ""
        archive = archive_file.read_text(encoding="utf-8") if archive_file.exists() else ""
        print(f"\narchive.md ({len(archive)} chars) — deterministic, head:")
        print("\n".join(archive.splitlines()[:8]))
        pd = res.projects[0] if res.projects else None
        if pd and pd.error:
            print(f"\n[!] overview LLM error: {pd.error}")
        print(f"\noverview.md ({len(overview)} chars) — head:")
        print("\n".join(overview.splitlines()[:6]))
        print(f"\nexecutive_summary.md ({len(res.exec_summary)} chars), "
              f"exec_error={res.exec_error}")
        ok_archive = "### Sessions" in archive and "M8" in archive
        ok_overview = bool(pd) and pd.error is None and "## " in overview and len(overview) > 200
        if ok_archive and ok_overview:
            print("\nRESULT: live Phase-2 synthesis works (archive + LLM overview).")
            return 0
        if ok_archive and pd and pd.error:
            print("\nRESULT: archive written; LLM overview failed but pipeline stayed safe "
                  "(consider the fallback model).")
            return 0
        print("\nRESULT: unexpected synthesis state.")
        return 1
    finally:
        shutil.rmtree(out, ignore_errors=True)


if __name__ == "__main__":
    import sys
    sys.exit(_smoke())
