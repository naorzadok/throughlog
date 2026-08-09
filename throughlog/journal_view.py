"""Presentation layer for the journal markdown — grouping, collapsing, counting.

The dashboard used to pipe a whole journal file through one flat, line-by-line
converter into a single ``<article>``. On a real corpus that is unreadable: a
project ``archive.md`` reaches ~1,800 lines, a single day's "Files changed" runs
to 250 bullets, and days render in *append* order rather than date order because
the archive is append-only. This module turns that same markdown into a
navigable document — weeks -> days -> sections — without touching the file.

**Why this is derived at render time and never written to disk.** The same
argument that puts :mod:`throughlog.activity` at synthesis time rather than in
the event:

* ``retention.archived_days`` greps archive files for a ``## YYYY-MM-DD`` section
  to decide which raw days are safe to purge. That heading shape is a *safety
  oracle*, not a display detail — restructuring it is how a purge starts holding
  back, or releasing, the wrong days.
* The archive is the fallback for every LLM failure and, once retention has aged
  the raw store out, the permanent record. Presentation logic does not belong in
  a permanent record.
* Derived here, the grouping applies to every day already on disk instead of only
  to days synthesized from now on, and the rules can be improved later with all
  of history improving with them.

**No JavaScript.** Collapsing is native ``<details>``, which is already the
established idiom in this dashboard (the diff blocks in ``server._diff_details``).
The escape hatch for find-in-page is a server-rendered ``?expand=1`` that emits
``open`` throughout, because browsers cannot be relied on to auto-expand a
``<details>`` when Ctrl+F matches inside it.

Pure and stdlib-only: every function here is a total function of its arguments,
with no I/O, so ``server.py`` stays a thin driver and all of this is unit-testable
without a socket. Everything is HTML-escaped before a tag is emitted — the same
injection-safety contract :func:`md_to_html` has always carried.
"""

from __future__ import annotations

import html
import math
import re
from dataclasses import dataclass, field
from datetime import date, datetime

from throughlog import generated, sysproc

# --------------------------------------------------------------------------- #
# Markdown — a tiny, safe converter for the journal subset (NO third-party dep).
# Everything is HTML-escaped first; only a known set of constructs is re-marked.
# Moved here from server.py so the view layer owns its own rendering primitive;
# server.py re-imports the name, so its public surface is unchanged.
# --------------------------------------------------------------------------- #
_BOLD = re.compile(r"\*\*([^*]+)\*\*")
_CODE = re.compile(r"`([^`]+)`")
_HEADING = re.compile(r"^(#{1,6})\s+(.*)$")


def _inline(escaped: str) -> str:
    """Apply inline **bold** and `code` to already-HTML-escaped text."""
    escaped = _BOLD.sub(r"<strong>\1</strong>", escaped)
    escaped = _CODE.sub(r"<code>\1</code>", escaped)
    return escaped


def md_to_html(md: str) -> str:
    """Render the markdown subset our journal uses: # / ## / ### headings, bullet
    lists (``-`` ``*`` ``•``), ``---`` rules, **bold**, `code`, and paragraphs.
    Input is fully escaped before any tag is emitted, so it is injection-safe."""
    out: list[str] = []
    para: list[str] = []
    in_list = False

    def flush_para() -> None:
        nonlocal para
        if para:
            out.append("<p>" + "<br>".join(para) + "</p>")
            para = []

    def close_list() -> None:
        nonlocal in_list
        if in_list:
            out.append("</ul>")
            in_list = False

    for raw in (md or "").splitlines():
        s = raw.strip()
        if not s:
            flush_para()
            close_list()
            continue
        if len(s) >= 3 and set(s) == {"-"}:                 # --- horizontal rule
            flush_para()
            close_list()
            out.append("<hr>")
            continue
        m = _HEADING.match(s)
        if m:
            flush_para()
            close_list()
            level = len(m.group(1))
            out.append(f"<h{level}>{_inline(html.escape(m.group(2)))}</h{level}>")
            continue
        if s[0] in "-*•" and (len(s) == 1 or s[1] == " "):  # bullet list item
            flush_para()
            if not in_list:
                out.append("<ul>")
                in_list = True
            out.append(f"<li>{_inline(html.escape(s[1:].strip()))}</li>")
            continue
        close_list()
        para.append(_inline(html.escape(s)))
    flush_para()
    close_list()
    return "\n".join(out)


# --------------------------------------------------------------------------- #
# Document model
# --------------------------------------------------------------------------- #
@dataclass
class Section:
    """One ``#``/``##``/``###`` heading with its body lines and nested children."""
    level: int
    title: str
    lines: list[str] = field(default_factory=list)
    children: list["Section"] = field(default_factory=list)

    def child(self, title: str) -> "Section | None":
        """First child whose title matches case-insensitively (exact, then prefix).

        Prefix is needed because the archive writes a count into the heading
        itself for one section ("### Clipboard captures: 4").
        """
        want = title.strip().lower()
        for c in self.children:
            if c.title.strip().lower() == want:
                return c
        for c in self.children:
            if c.title.strip().lower().startswith(want):
                return c
        return None


@dataclass
class Document:
    """A parsed journal file: lines before the first heading, then its sections."""
    preamble: list[str] = field(default_factory=list)
    sections: list[Section] = field(default_factory=list)


def parse_document(md: str) -> Document:
    """Parse journal markdown into a nested section tree.

    ``---`` rules are dropped rather than kept as body: the archive uses them as
    day *delimiters* (and ``summaries/`` ends up with doubled ones), so they carry
    no meaning once the structure they were separating is explicit.
    """
    doc = Document()
    stack: list[Section] = []

    for raw in (md or "").splitlines():
        s = raw.strip()
        if len(s) >= 3 and set(s) == {"-"}:
            continue
        m = _HEADING.match(s) if s else None
        if m:
            sec = Section(level=len(m.group(1)), title=m.group(2).strip())
            while stack and stack[-1].level >= sec.level:
                stack.pop()
            (stack[-1].children if stack else doc.sections).append(sec)
            stack.append(sec)
            continue
        (stack[-1].lines if stack else doc.preamble).append(raw)
    return doc


def parse_sections(md: str) -> list[Section]:
    """Top-level sections of ``md`` (convenience over :func:`parse_document`)."""
    return parse_document(md).sections


_DAY_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})\b")


def parse_day_key(title: str) -> date | None:
    """``"2026-07-12"`` -> that date; anything else -> ``None``.

    Returning ``None`` for a non-date heading is what lets one parser serve all
    three journal shapes: in ``summaries/`` a level-2 heading is a *project* name,
    in ``archive.md`` it is a day, and ``overview.md`` has neither.
    """
    m = _DAY_RE.match((title or "").strip())
    if not m:
        return None
    try:
        return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None


# --------------------------------------------------------------------------- #
# Dates — fixed English abbreviations rather than strftime.
# strftime is locale-dependent, and this product runs on machines whose locale is
# not English (the developer's own Windows install is Hebrew), which would make
# the rendered labels — and the tests asserting them — machine-dependent.
# --------------------------------------------------------------------------- #
_MON = ("Jan", "Feb", "Mar", "Apr", "May", "Jun",
        "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
_DOW = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


def day_label(d: date) -> str:
    return f"{_DOW[d.weekday()]} {_MON[d.month - 1]} {d.day:02d}"


def week_span_label(year: int, week: int) -> str:
    """``"Jun 29 – Jul 05"`` for an ISO week — the full Monday..Sunday span.

    Derived from the ISO week itself rather than from the days that happen to have
    data, so the label does not change as a week fills in.
    """
    try:
        mon = date.fromisocalendar(year, week, 1)
    except ValueError:
        return f"{year}-W{week:02d}"
    sun = date.fromordinal(mon.toordinal() + 6)
    return (f"{_MON[mon.month - 1]} {mon.day:02d} – "
            f"{_MON[sun.month - 1]} {sun.day:02d}")


# --------------------------------------------------------------------------- #
# "Files changed" — the list that made these pages unreadable
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class FileEntry:
    name: str        # basename, as displayed
    folder: str      # "throughlog/privacy", or "" when the line carried no path
    ext: str         # ".py", ".gitignore", or "" when there is none
    digest: str      # "+34/-8: _post, _targets; code", or ""
    transient: bool  # editor/build churn rather than work


# Both halves of the question — the build tree and the atomic-save scratch — live
# in `throughlog/generated.py`, which capture also consults. One list, so a file
# cannot be build output on the archive page and real work on the timeline.
# Bucketed here, never dropped: they are evidence of *something*, and this module
# does not get to decide what the user is allowed to look at.

# Additive, never authoritative and never a filter: an unknown extension renders
# bare. This only ever changes a label.
EXT_LABEL = {
    ".py": "Python", ".pyi": "Python", ".js": "JavaScript", ".mjs": "JavaScript",
    ".cjs": "JavaScript", ".ts": "TypeScript", ".tsx": "TypeScript",
    ".jsx": "JavaScript", ".json": "JSON", ".md": "Markdown", ".rst": "reST",
    ".txt": "Text", ".yml": "YAML", ".yaml": "YAML", ".toml": "TOML",
    ".ini": "Config", ".cfg": "Config", ".env": "Config", ".gitignore": "Config",
    ".html": "HTML", ".htm": "HTML", ".css": "CSS", ".scss": "CSS",
    ".sql": "SQL", ".sh": "Shell", ".ps1": "PowerShell", ".bat": "Batch",
    ".go": "Go", ".rs": "Rust", ".java": "Java", ".kt": "Kotlin",
    ".c": "C", ".h": "C", ".cpp": "C++", ".hpp": "C++", ".cs": "C#",
    ".rb": "Ruby", ".php": "PHP", ".swift": "Swift", ".xml": "XML",
    ".png": "Image", ".jpg": "Image", ".jpeg": "Image", ".gif": "Image",
    ".svg": "Image", ".webp": "Image", ".ico": "Image", ".ttf": "Font",
    ".woff": "Font", ".woff2": "Font", ".pdf": "PDF", ".csv": "CSV",
    ".jsonl": "JSONL", ".lock": "Lockfile", ".spec": "Spec",
}


def _split_ext(base: str) -> str:
    """Extension of a basename. A dotfile with no second dot *is* its own kind
    (``.gitignore``), which groups the 49 of them in the corpus together instead
    of scattering them into "no extension"."""
    if base.startswith("."):
        rest = base[1:]
        if "." not in rest:
            return base.lower()
        base = rest
    i = base.rfind(".")
    return base[i:].lower() if i > 0 else ""


def is_transient(name: str, folder: str = "") -> bool:
    if generated.is_transient_name(name):
        return True
    return generated.is_generated_path(f"{folder}/{name}" if folder else name)


def ext_label(ext: str) -> str:
    if not ext:
        return "no extension"
    return EXT_LABEL.get(ext, ext)


_DIGEST_TAIL = re.compile(r"^(.*?)\s*\((.+)\)$")


def parse_file_line(line: str) -> FileEntry | None:
    """One ``- path/to/file.py (+34/-8: sym; code)`` bullet -> a :class:`FileEntry`.

    Accepts both the historical shape (bare basename) and the path-carrying shape,
    so an archive written before and after that change renders identically.
    """
    s = (line or "").strip()
    if not s or s[0] not in "-*•":
        return None
    s = s[1:].strip()
    if not s:
        return None

    digest = ""
    m = _DIGEST_TAIL.match(s)
    if m:
        s, digest = m.group(1).strip(), m.group(2).strip()
    if not s:
        return None

    norm = s.replace("\\", "/").rstrip("/")
    folder, _, base = norm.rpartition("/")
    if not base:
        return None
    return FileEntry(name=base, folder=folder, ext=_split_ext(base),
                     digest=digest, transient=is_transient(base, folder))


def parse_file_lines(lines: list[str]) -> list[FileEntry]:
    out: list[FileEntry] = []
    for line in lines or []:
        e = parse_file_line(line)
        if e is not None:
            out.append(e)
    return out


def partition_transient(
    entries: list[FileEntry],
) -> tuple[list[FileEntry], list[FileEntry]]:
    """``(real_work, churn)`` — the churn is shown, but never counted."""
    real = [e for e in entries if not e.transient]
    churn = [e for e in entries if e.transient]
    return real, churn


@dataclass(frozen=True)
class FileGroup:
    key: str
    label: str
    entries: tuple[FileEntry, ...]

    @property
    def count(self) -> int:
        return len(self.entries)


def ext_breakdown(entries: list[FileEntry] | tuple[FileEntry, ...]
                  ) -> list[tuple[str, int]]:
    """``[(".py", 84), (".json", 12)]`` — most-common first, then alphabetical."""
    counts: dict[str, int] = {}
    for e in entries:
        counts[e.ext] = counts.get(e.ext, 0) + 1
    return sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))


def group_files(entries: list[FileEntry], by: str = "auto") -> list[FileGroup]:
    """Bucket files for display, biggest bucket first.

    ``auto`` groups by folder when any line carried one and falls back to
    extension otherwise — which is exactly what a pre-existing archive of bare
    basenames needs, and why the user's original "group by file ending" idea
    remains the behaviour for every day already on disk.
    """
    if by == "auto":
        by = "folder" if any(e.folder for e in entries) else "ext"

    buckets: dict[str, list[FileEntry]] = {}
    for e in entries:
        key = (e.folder or "(project root)") if by == "folder" else e.ext
        buckets.setdefault(key, []).append(e)

    groups = [
        FileGroup(key=k,
                  label=(k if by == "folder" else ext_label(k)),
                  entries=tuple(sorted(v, key=lambda e: e.name.lower())))
        for k, v in buckets.items()
    ]
    groups.sort(key=lambda g: (-g.count, g.label.lower()))
    return groups


# --------------------------------------------------------------------------- #
# Sessions — separating the machine's hours from yours, on days already written
# --------------------------------------------------------------------------- #
# `- 09:14 — throughlog/gate.py - Cursor (1820s, PRODUCING) — fixing the gate`.
# The anchor is everything between the em-dash and the metadata parenthesis. For a
# LONG_RUN there is no anchor and `build_archive_section` writes the process name
# in its place, which is precisely the row this needs to recognize.
_SESSION_LINE = re.compile(r"^\s*[-*•]\s*(?:\d{1,2}:\d{2}\s*[—–-]\s*)?(.*?)\s*\(")


def session_anchor(line: str) -> str:
    """The anchor (or process name) from one ``### Sessions`` bullet, else ``""``."""
    m = _SESSION_LINE.match(line or "")
    return m.group(1).strip() if m else ""


def partition_machine(lines: list[str]) -> tuple[list[str], list[str]]:
    """``(your_sessions, machine_sessions)`` over raw ``### Sessions`` bullets.

    Days synthesized from now on arrive already split — ``build_archive_section``
    writes machine runs under their own heading. This exists for the archive
    already on disk, where 151 hours of ``System Idle Process`` sit inside
    ``### Sessions`` and would otherwise go on being counted as work in the one
    place a collapsed day states a number.

    Bucketed, never hidden: the same rule this module applies to build churn.
    """
    mine: list[str] = []
    machine: list[str] = []
    for line in lines or []:
        if line.strip()[:1] in ("-", "*", "•") and sysproc.is_system_process(
                session_anchor(line)):
            machine.append(line)
        else:
            mine.append(line)
    return mine, machine


# --------------------------------------------------------------------------- #
# Weeks and per-day stats
# --------------------------------------------------------------------------- #
@dataclass
class WeekGroup:
    year: int
    week: int
    days: list[tuple[date, Section]] = field(default_factory=list)

    @property
    def label(self) -> str:
        return week_span_label(self.year, self.week)

    @property
    def tag(self) -> str:
        return f"{self.year}-W{self.week:02d}"


def group_days_by_week(sections: list[Section]
                       ) -> tuple[list[WeekGroup], list[Section]]:
    """``(weeks_newest_first, non_day_sections)``.

    Sorting here is the fix for days rendering out of order: the archive is
    append-only in *run* order, so a backfilled day lands wherever the run that
    wrote it happened to fall (the real corpus has 2026-05-06 sitting between
    06-22 and 06-25).
    """
    dated: list[tuple[date, Section]] = []
    orphans: list[Section] = []
    for s in sections:
        d = parse_day_key(s.title)
        (dated.append((d, s)) if d is not None else orphans.append(s))

    dated.sort(key=lambda ds: ds[0], reverse=True)
    weeks: list[WeekGroup] = []
    for d, sec in dated:
        iso = d.isocalendar()
        if not weeks or (weeks[-1].year, weeks[-1].week) != (iso[0], iso[1]):
            weeks.append(WeekGroup(year=iso[0], week=iso[1]))
        weeks[-1].days.append((d, sec))
    return weeks, orphans


def _count_bullets(lines: list[str]) -> int:
    return sum(1 for line in lines or [] if line.strip()[:1] in ("-", "*", "•"))


def _bullets(sec: Section | None) -> int:
    return 0 if sec is None else _count_bullets(sec.lines)


def day_stats(day: Section) -> list[tuple[str, str]]:
    """``[("3", "sessions"), ("217", "files")]`` — what a *collapsed* day still says.

    Counted from the day's own already-parsed subsections. Without this,
    collapsing would merely hide the day; the point is to summarize it.
    """
    out: list[tuple[str, str]] = []

    sess = day.child("Sessions")
    if sess is not None:
        n = _count_bullets(partition_machine(sess.lines)[0])
        if n:
            out.append((str(n), "session" if n == 1 else "sessions"))

    files = day.child("Files changed")
    if files is not None:
        real, churn = partition_transient(parse_file_lines(files.lines))
        if real:
            out.append((str(len(real)), "file" if len(real) == 1 else "files"))
        if churn and not real:
            out.append((str(len(churn)), "transient"))

    for title, one, many in (("Commits", "commit", "commits"),
                             ("Agent activity", "agent report", "agent reports"),
                             ("Commands run", "command", "commands"),
                             ("Narration", "note", "notes")):
        n = _bullets(day.child(title))
        if n:
            out.append((str(n), one if n == 1 else many))

    # The headline from "### Time by activity" — the one number that says what
    # the non-code half of the day was.
    act = day.child("Time by activity")
    if act is not None:
        for line in act.lines:
            s = line.strip()
            if s[:1] in ("-", "*", "•") and ":" in s:
                kind, _, span = s[1:].partition(":")
                out.append((span.strip(), kind.strip()))
                break
    return out


def week_stats(week: WeekGroup) -> list[tuple[str, str]]:
    n = len(week.days)
    out = [(str(n), "day" if n == 1 else "days")]
    files = 0
    for _, sec in week.days:
        sub = sec.child("Files changed")
        if sub is not None:
            files += len(partition_transient(parse_file_lines(sub.lines))[0])
    if files:
        out.append((str(files), "file" if files == 1 else "files"))
    return out


# --------------------------------------------------------------------------- #
# Rendering — every string that reaches the page goes through html.escape here
# or through md_to_html, which escapes before it emits a tag.
# --------------------------------------------------------------------------- #
def _chips(stats: list[tuple[str, str]]) -> str:
    return "".join(
        f'<span class="chip"><b>{html.escape(v)}</b> {html.escape(l)}</span>'
        for v, l in stats
    )


def _details(summary: str, body: str, *, open_: bool, cls: str) -> str:
    return (f'<details class="{cls}"{" open" if open_ else ""}>'
            f"<summary>{summary}</summary>"
            f'<div class="dbody">{body}</div></details>')


def render_files_section(lines: list[str], *, open_: bool = False) -> str:
    """The "Files changed" list, grouped and counted behind a summary line."""
    entries = parse_file_lines(lines)
    if not entries:
        return ""
    real, churn = partition_transient(entries)
    groups = group_files(real)

    head = [f'<span class="gtitle">Files changed</span>',
            _chips([(str(len(real)), "file" if len(real) == 1 else "files")])]
    for g in groups[:4]:
        head.append(f'<span class="chip sub">{html.escape(g.label)} '
                    f"<b>{g.count}</b></span>")
    if len(groups) > 4:
        head.append(f'<span class="chip sub">+{len(groups) - 4} more</span>')
    if churn:
        head.append(f'<span class="chip mut">{len(churn)} transient</span>')

    body: list[str] = []
    for g in groups:
        exts = ", ".join(f"{ext_label(e)} {c}" for e, c in ext_breakdown(g.entries)[:5])
        gsum = (f'<span class="gtitle">{html.escape(g.label)}</span>'
                f'<span class="chip"><b>{g.count}</b></span>'
                + (f'<span class="chip mut">{html.escape(exts)}</span>' if exts else ""))
        items = "".join(
            f"<li>{html.escape(e.name)}"
            + (f' <span class="dg">{html.escape(e.digest)}</span>' if e.digest else "")
            + "</li>"
            for e in g.entries
        )
        body.append(_details(gsum, f'<ul class="files">{items}</ul>',
                             open_=open_, cls="grp lvl3"))

    if churn:
        items = "".join(f"<li>{html.escape(e.name)}</li>"
                        for e in sorted(churn, key=lambda e: e.name.lower()))
        csum = ('<span class="gtitle mut">transient / build noise</span>'
                f'<span class="chip mut"><b>{len(churn)}</b></span>')
        # Follows `open_` like every other group: it is only ever set by the
        # page-wide ?expand=1, which has to reach *everything* or Ctrl+F silently
        # misses whatever it skipped.
        body.append(_details(csum, f'<ul class="files">{items}</ul>',
                             open_=open_, cls="grp lvl3 mutgrp"))

    return _details("".join(head), "".join(body), open_=open_, cls="grp lvl2")


def render_sessions_section(lines: list[str], *, open_: bool = False) -> str:
    """The ``### Sessions`` list, with the machine's own runs moved out of it."""
    mine, machine = partition_machine(lines)
    out: list[str] = []
    if any(l.strip() for l in mine):
        out.append('<h4 class="sub">Sessions</h4>' + md_to_html("\n".join(mine)))
    if machine:
        items = md_to_html("\n".join(machine))
        msum = ('<span class="gtitle mut">machine activity</span>'
                f'<span class="chip mut"><b>{_count_bullets(machine)}</b></span>'
                '<span class="chip mut">not counted as work</span>')
        out.append(_details(msum, items, open_=open_, cls="grp lvl3 mutgrp"))
    return "".join(out)


_COLLAPSE_SECTIONS = ("files changed",)

# Written by `build_archive_section` for days synthesized after the machine/work
# split; rendered muted for the same reason the bucket above is. Matched on the
# part before any ``:`` so a heading that carries its own count ("Generated
# files: 1842") is still recognized — the count is in the heading precisely
# because that section rolls up rather than listing, and it should not have to
# be repeated as a chip.
_MUTED_SECTIONS = ("machine activity", "generated files")


def render_day(day: Section, *, open_: bool = False, expand: bool = False) -> str:
    """One day: a heading that summarizes itself, and its subsections."""
    d = parse_day_key(day.title)
    title = (f'<span class="gtitle">{html.escape(day.title)}</span>'
             f'<span class="dow">{html.escape(day_label(d))}</span>'
             if d else f'<span class="gtitle">{html.escape(day.title)}</span>')
    summary = title + _chips(day_stats(day))

    body: list[str] = []
    if any(line.strip() for line in day.lines):
        body.append(md_to_html("\n".join(day.lines)))
    for sub in day.children:
        name = sub.title.strip().lower().split(":")[0].strip()
        if name in _COLLAPSE_SECTIONS:
            body.append(render_files_section(sub.lines, open_=expand))
            continue
        if name == "sessions":
            body.append(render_sessions_section(sub.lines, open_=expand))
            continue
        if name in _MUTED_SECTIONS:
            # A section that rolls up carries its own total in the heading; a
            # bullet count beside it would be the number of *folders*, which
            # reads as a smaller, wronger version of the same number.
            tally = ("" if ":" in sub.title
                     else f'<span class="chip mut"><b>{_bullets(sub)}</b></span>')
            msum = (f'<span class="gtitle mut">{html.escape(sub.title)}</span>'
                    + tally
                    + '<span class="chip mut">not counted as work</span>')
            body.append(_details(msum, md_to_html("\n".join(sub.lines)),
                                 open_=expand, cls="grp lvl3 mutgrp"))
            continue
        inner = md_to_html("\n".join(sub.lines))
        body.append(f'<h4 class="sub">{html.escape(sub.title)}</h4>{inner}')
    if not body:
        body.append('<p class="empty">Nothing recorded.</p>')
    return _details(summary, "".join(body), open_=open_ or expand, cls="grp lvl1 day")


def render_weeks(sections: list[Section], *, expand: bool = False) -> str:
    """Day sections grouped into ISO weeks, newest first.

    Open policy: the newest week and its newest day. Enough to land on real
    content instead of a wall of closed boxes, without expanding the wall itself
    — the "Files changed" block inside stays collapsed regardless.
    """
    weeks, orphans = group_days_by_week(sections)
    parts: list[str] = []

    for sec in orphans:
        inner = md_to_html("\n".join(sec.lines))
        subs = "".join(f'<h4 class="sub">{html.escape(c.title)}</h4>'
                       + md_to_html("\n".join(c.lines)) for c in sec.children)
        parts.append(f'<h3 class="sech">{html.escape(sec.title)}</h3>{inner}{subs}')

    for wi, wk in enumerate(weeks):
        summary = (f'<span class="gtitle">{html.escape(wk.label)}</span>'
                   f'<span class="tag">{html.escape(wk.tag)}</span>'
                   + _chips(week_stats(wk)))
        days = "".join(
            render_day(sec, open_=(wi == 0 and di == 0), expand=expand)
            for di, (_, sec) in enumerate(wk.days)
        )
        parts.append(_details(summary, days, open_=(wi == 0 or expand),
                              cls="grp lvl0 week"))
    return "".join(parts)


def _toolbar(expand: bool, *, base: str) -> str:
    """The JS-free expand/collapse switch. ``base`` already carries any other query."""
    sep = "&" if "?" in base else "?"
    if expand:
        return (f'<p class="tools"><a href="{html.escape(base, quote=True)}">'
                "↕ Collapse to weeks</a></p>")
    return (f'<p class="tools"><a href="{html.escape(base + sep, quote=True)}expand=1">'
            "↔ Expand everything</a> "
            '<span class="mut">— needed for Ctrl+F inside collapsed sections</span></p>')


def render_day_page(md: str, *, expand: bool = False, base: str = "",
                    empty: str = "Nothing here yet.") -> str:
    """``archive.md`` / ``entries/<period>.md`` as weeks -> days -> sections."""
    doc = parse_document(md)
    if not doc.sections and not any(l.strip() for l in doc.preamble):
        return f'<section class="card"><p class="empty">{html.escape(empty)}</p></section>'

    parts: list[str] = []
    if any(line.strip() for line in doc.preamble):
        parts.append(md_to_html("\n".join(doc.preamble)))

    # A level-1 title (entries files carry one) is the page heading, not a group.
    sections = doc.sections
    if len(sections) == 1 and sections[0].level == 1 and sections[0].children:
        parts.append(f"<h2>{html.escape(sections[0].title)}</h2>")
        sections = sections[0].children

    if base:
        parts.append(_toolbar(expand, base=base))
    parts.append(render_weeks(sections, expand=expand))
    return f'<article class="card jv">{"".join(parts)}</article>'


def render_summary_page(md: str, *, expand: bool = False, base: str = "") -> str:
    """``summaries/<period>.md``.

    The file emits ``## foldio`` and ``## 2026-07-07`` at the *same* heading level,
    so a project and a date read as siblings and the hierarchy is visually flat.
    Days are re-parented onto the project heading that precedes them.
    """
    doc = parse_document(md)
    parts: list[str] = []
    if any(line.strip() for line in doc.preamble):
        parts.append(md_to_html("\n".join(doc.preamble)))

    sections = doc.sections
    if sections and sections[0].level == 1:
        head = sections[0]
        parts.append(f"<h2>{html.escape(head.title)}</h2>")
        if any(line.strip() for line in head.lines):
            parts.append(md_to_html("\n".join(head.lines)))
        sections = head.children + sections[1:]

    if base:
        parts.append(_toolbar(expand, base=base))

    # (project name | None, its day sections, its own prose lines). A non-date
    # heading opens a new group; every dated heading that follows belongs to it.
    groups: list[tuple[str | None, list[Section], list[str]]] = []
    for sec in sections:
        if parse_day_key(sec.title) is None:
            groups.append((sec.title, list(sec.children), list(sec.lines)))
            continue
        if not groups:
            groups.append((None, [], []))
        groups[-1][1].append(sec)

    if not groups:
        return (f'<article class="card jv">{"".join(parts)}'
                f"{render_weeks(sections, expand=expand)}</article>")

    for name, days, prose in groups:
        if name:
            parts.append(f'<h3 class="proj-head">{html.escape(name)}</h3>')
        if any(line.strip() for line in prose):
            parts.append(md_to_html("\n".join(prose)))
        parts.append(render_weeks(days, expand=expand)
                     or ('' if any(l.strip() for l in prose)
                         else '<p class="empty">No days recorded.</p>'))
    return f'<article class="card jv">{"".join(parts)}</article>'


_STATUS_LINE = re.compile(r"^\s*\*\*")


def render_overview(md: str, *, extra_html: str = "") -> str:
    """``overview.md`` — short LLM prose, so this only shapes it, never collapses it.

    A "**Status:** active | **Last Updated:** …" line becomes a header strip and
    each ``##`` becomes its own panel, which is all 38 lines of prose needs.
    """
    doc = parse_document(md)
    if not doc.sections and not any(l.strip() for l in doc.preamble):
        return ('<section class="card"><p class="empty">No overview for this '
                'project yet.</p></section>')

    sections = doc.sections
    head_title, head_lines = "", list(doc.preamble)
    if sections and sections[0].level == 1:
        head_title = sections[0].title
        head_lines += sections[0].lines
        sections = sections[0].children + sections[1:]

    parts: list[str] = ['<article class="card overview jv">']
    if head_title:
        parts.append(f"<h1>{html.escape(head_title)}</h1>")
    status = [l for l in head_lines if _STATUS_LINE.match(l)]
    rest = [l for l in head_lines if not _STATUS_LINE.match(l)]
    if status:
        parts.append(f'<div class="statusbar">{md_to_html(chr(10).join(status))}</div>')
    if any(l.strip() for l in rest):
        parts.append(md_to_html("\n".join(rest)))

    for sec in sections:
        inner = md_to_html("\n".join(sec.lines))
        subs = "".join(f'<h4 class="sub">{html.escape(c.title)}</h4>'
                       + md_to_html("\n".join(c.lines)) for c in sec.children)
        parts.append(f'<section class="panel"><h2>{html.escape(sec.title)}</h2>'
                     f"{inner}{subs}</section>")
    parts.append(extra_html)
    parts.append("</article>")
    return "".join(parts)


# --------------------------------------------------------------------------- #
# The day's shape — a ribbon over `blocks.py`, then one row per block
#
# The Timeline used to be the day's raw event list: 2,686 rows on a real day, in
# arrival order, every one of them true and none of them showing what the day was.
# This renders the same events as the shape they make (`throughlog/blocks.py`),
# with the raw list one click away for the case it was actually right for — an
# audit, where you want to see every row and none of them summarized.
# --------------------------------------------------------------------------- #
# The words on the page. Colour is a `.k-<kind>` class in the stylesheet and lives
# only there — a colour map here as well would be a second place to change and a
# second place to forget. `run`/`idle` are relabelled because "run" and "idle" are
# implementation words: what the user sees is "machine run" and "away".
KIND_LABEL = {
    "work": "work", "meeting": "meeting", "review": "review", "docs": "docs",
    "agent": "agent", "run": "machine run", "idle": "away", "private": "private",
}
# A commit is an instant. Without a floor it renders as nothing at all, and the
# one row on the ribbon that says "you shipped something" is the one that
# disappears. 0.35% of a 16-hour axis is about three pixels.
MIN_BAR_PCT = 0.35

# Above this span, a block with no measured session time is described as such
# rather than left to read as time someone spent. Five minutes: long enough that
# "nobody was here" is the interesting reading, short enough to still catch a
# burst of generated work.
NO_SESSION_SEC = 300


def fmt_dur(secs: int) -> str:
    """``95m`` -> ``1h35m``; under a minute keeps its seconds rather than reading 0m."""
    s = max(0, int(secs))
    if s < 60:
        return f"{s}s"
    h, m = divmod(s // 60, 60)
    return f"{h}h{m:02d}m" if h else f"{m}m"


def _hhmm(iso: str) -> str:
    return iso[11:16] if len(iso) >= 16 else str(iso)


@dataclass(frozen=True)
class Bar:
    """One block, placed on the ribbon: percentages, so the CSS needs no units."""
    block: object
    lane: int
    left: float
    width: float


@dataclass(frozen=True)
class Ribbon:
    bars: tuple[Bar, ...] = ()
    start_hour: int = 0
    end_hour: int = 24

    @property
    def lanes(self) -> int:
        return 1 + max((b.lane for b in self.bars), default=0)

    def ticks(self) -> list[tuple[float, str]]:
        """``(left%, "14:00")`` marks. Thinned so the labels never collide."""
        span = max(1, self.end_hour - self.start_hour)
        step = 1 if span <= 8 else (2 if span <= 16 else 3)
        return [((h - self.start_hour) * 100.0 / span, f"{h:02d}:00")
                for h in range(self.start_hour, self.end_hour + 1, step)]


def _hour_of(iso: str, base_day: str) -> float | None:
    """Hours since local midnight of ``base_day``, read in the block's own offset.

    The offset is the one the events carried, not this machine's — a day file is
    named for the local date it was lived in, and rendering it in the viewer's
    zone would slide every bar sideways on a laptop that has since travelled.
    """
    try:
        dt = datetime.fromisoformat(str(iso))
        base = datetime.fromisoformat(f"{base_day}T00:00:00").replace(tzinfo=dt.tzinfo)
    except (ValueError, TypeError):
        return None
    return (dt - base).total_seconds() / 3600.0


def build_ribbon(blocks: list, *, base_day: str) -> Ribbon:
    """Lay blocks out on an hour axis, in as many lanes as their overlaps need.

    Overlap is the interesting case, not the edge case: an agent report inside an
    idle stretch is the whole point of the product, so bars are *packed* into
    lanes rather than merged. Greedy first-fit by start time, which for a day's
    handful of blocks is both optimal and obvious.
    """
    placed: list[tuple[float, float, object]] = []
    for b in blocks or ():
        lo = _hour_of(getattr(b, "start", ""), base_day)
        hi = _hour_of(getattr(b, "end", ""), base_day)
        if lo is None or hi is None:
            continue                          # unplaceable; the row below still shows it
        placed.append((max(0.0, lo), max(lo, min(24.0, hi)), b))
    if not placed:
        return Ribbon()
    placed.sort(key=lambda r: (r[0], r[1]))

    start_hour = max(0, math.floor(min(p[0] for p in placed)))
    end_hour = min(24, math.ceil(max(p[1] for p in placed)))
    end_hour = max(start_hour + 1, end_hour)
    span = float(end_hour - start_hour)

    lane_end: list[float] = []
    bars: list[Bar] = []
    for lo, hi, b in placed:
        lane = next((i for i, e in enumerate(lane_end) if e <= lo), len(lane_end))
        if lane == len(lane_end):
            lane_end.append(hi)
        else:
            lane_end[lane] = hi
        left = (lo - start_hour) * 100.0 / span
        width = max(MIN_BAR_PCT, (hi - lo) * 100.0 / span)
        bars.append(Bar(block=b, lane=lane, left=round(left, 3),
                        width=round(min(width, 100.0 - left), 3)))
    return Ribbon(bars=tuple(bars), start_hour=start_hour, end_hour=end_hour)


def _block_title(b: object, names: dict[str, str] | None) -> str:
    """The project, or nothing.

    An away block has no project *by nature*, so labelling it "unattributed"
    states a failure that did not happen — and the word then appears on most of
    the rows of a normal day, which is how a real one stops being noticed.
    """
    pid = getattr(b, "project_id", None)
    if pid:
        return (names or {}).get(str(pid), str(pid))
    kind = str(getattr(b, "kind", ""))
    return "" if kind in ("idle", "private") else "unattributed"


def render_ribbon(ribbon: Ribbon, *, names: dict[str, str] | None = None) -> str:
    """The bar itself: hour ticks, then one absolutely-positioned div per block."""
    if not ribbon.bars:
        return ""
    ticks = "".join(
        f'<span class="tick" style="left:{left:.3f}%"><i></i>'
        f"<em>{html.escape(lbl)}</em></span>"
        for left, lbl in ribbon.ticks()
    )
    rows: list[str] = []
    for lane in range(ribbon.lanes):
        cells = "".join(
            f'<span class="bar k-{html.escape(str(getattr(bar.block, "kind", "work")))}"'
            f' style="left:{bar.left:.3f}%;width:{bar.width:.3f}%"'
            f' title="{html.escape(_hhmm(getattr(bar.block, "start", "")))}'
            f'–{html.escape(_hhmm(getattr(bar.block, "end", "")))}'
            f' · {html.escape(KIND_LABEL.get(str(getattr(bar.block, "kind", "")), "work"))}'
            f' · {html.escape(_block_title(bar.block, names))}"></span>'
            for bar in ribbon.bars if bar.lane == lane
        )
        rows.append(f'<div class="lane">{cells}</div>')
    legend = "".join(
        f'<span class="lg"><i class="k-{html.escape(k)}"></i>'
        f"{html.escape(KIND_LABEL.get(k, k))}</span>"
        for k in dict.fromkeys(str(getattr(b.block, "kind", "work")) for b in ribbon.bars)
    )
    return (f'<div class="ribbon"><div class="axis">{ticks}</div>'
            f'{"".join(rows)}</div><div class="legend">{legend}</div>')


def block_stats(b: object) -> list[tuple[str, str]]:
    """The chips on a block row — only the counts that are non-zero.

    ``duration`` is the span the bar draws; ``active`` is time actually recorded
    inside it, and it is shown only when the two disagree, because "2h05m, 1h10m
    active" is worth saying and "2h05m, 2h05m active" is noise.

    Zero active seconds over a long span is the case worth naming out loud. It
    means no session joined the block at all — the files appeared, and nothing
    was measuring anybody sitting there. On a real day that is an agent writing
    381 files across an hour the user was away, and without the chip it renders
    identically to an hour they spent. ``no session`` states the measurement and
    stops short of concluding who did it, which is not knowable from here.
    Only over :data:`NO_SESSION_SEC`, because a commit and two saves is a point
    in time and captioning it "no session" would put the words on most rows.
    """
    out: list[tuple[str, str]] = []
    dur = int(getattr(b, "duration_sec", 0) or 0)
    act = int(getattr(b, "active_sec", 0) or 0)
    out.append((fmt_dur(dur), ""))
    if act and abs(act - dur) > 60:
        out.append((fmt_dur(act), "active"))
    elif not act and dur >= NO_SESSION_SEC and \
            str(getattr(b, "kind", "")) not in ("idle", "private"):
        out.append(("no session", ""))
    for attr, one, many in (("files", "file", "files"),
                            ("commits", "commit", "commits"),
                            ("commands", "command", "commands")):
        n = int(getattr(b, attr, 0) or 0)
        if n:
            out.append((str(n), one if n == 1 else many))
    return out


def render_blocks(groups, *, row_fn, names: dict[str, str] | None = None,
                  expand: bool = False,
                  empty_note: str = "Nothing recorded.") -> str:
    """One collapsed ``<details>`` per block; ``row_fn(event) -> html`` fills it.

    The rows are the driver's business — they need ``summarize_event`` and the
    diff sidecars, which are I/O — so they arrive as a callable and this stays a
    pure function of its arguments.

    ``empty_note`` is what a block with no rows says. It is a parameter because a
    day replayed from its saved shape has *every* block empty for a reason worth
    naming — the raw events aged out — and "Nothing recorded" would read as the
    capture having failed.
    """
    out: list[str] = []
    for g in groups or ():
        b = getattr(g, "block", g)
        kind = str(getattr(b, "kind", "work"))
        summary = (
            f'<span class="btime">{html.escape(_hhmm(getattr(b, "start", "")))}'
            f'–{html.escape(_hhmm(getattr(b, "end", "")))}</span>'
            f'<span class="bkind k-{html.escape(kind)}">'
            f'{html.escape(KIND_LABEL.get(kind, kind))}</span>'
            f'<span class="gtitle">{html.escape(_block_title(b, names))}</span>'
            + _chips(block_stats(b))
        )
        rows = "".join(row_fn(ev) for ev in getattr(g, "events", ()) or ())
        body = rows or f'<p class="empty">{html.escape(empty_note)}</p>'
        out.append(_details(summary, f'<div class="timeline">{body}</div>',
                            open_=expand, cls="grp lvl1 blk"))
    return "".join(out)


# One Gradle day excludes 23,109 events. Rendered in full that is a 3 MB page the
# browser has to lay out before it can show the eight blocks the page is *for* —
# so the bucket is capped and says how many it is not showing, with the raw list
# (which is allowed to be enormous, because that is what it is) one link away.
EXCLUDED_ROW_CAP = 200


def render_day_shape(fold, *, row_fn, base_day: str,
                     names: dict[str, str] | None = None,
                     expand: bool = False, nav_html: str = "",
                     head_html: str = "", raw_href: str = "",
                     empty_note: str = "Nothing recorded.") -> str:
    """The whole Timeline page body: ribbon, blocks, and the events left out.

    ``fold.excluded`` is rendered too — muted, collapsed and labelled. The
    antivirus, the build output and any event whose timestamp would not parse are
    exactly what someone opens this page to check on, and a view that quietly
    dropped them would be worse than the wall of rows it replaced.
    """
    groups = list(getattr(fold, "groups", ()) or ())
    excluded = list(getattr(fold, "excluded", ()) or ())
    if not groups and not excluded:
        return (f'{nav_html}<section class="card"><p class="empty">No captured '
                "events for this day.</p></section>")

    ribbon = build_ribbon([g.block for g in groups], base_day=base_day)
    parts = [nav_html, '<section class="card jv">', head_html,
             render_ribbon(ribbon, names=names),
             render_blocks(groups, row_fn=row_fn, names=names, expand=expand,
                           empty_note=empty_note)]
    if excluded:
        shown = excluded[:EXCLUDED_ROW_CAP]
        rows = "".join(row_fn(ev) for ev in shown)
        if len(excluded) > len(shown):
            more = len(excluded) - len(shown)
            link = (f' — <a href="{html.escape(raw_href, quote=True)}">see them all</a>'
                    if raw_href else "")
            rows += (f'<p class="empty">…and {more} more{link}</p>')
        summary = ('<span class="gtitle mut">not part of the day&#39;s shape</span>'
                   f'<span class="chip mut"><b>{len(excluded)}</b></span>'
                   '<span class="chip mut">machine activity, build output, '
                   'no usable time</span>')
        parts.append(_details(summary, f'<div class="timeline">{rows}</div>',
                              open_=expand, cls="grp lvl1 mutgrp"))
    parts.append("</section>")
    return "".join(parts)


# --------------------------------------------------------------------------- #
# The board — what `/` shows instead of prose
#
# `/` used to be three walls of text (the executive summary, the latest period
# summary, and the whole daily feed) above a row of cards carrying a truncated
# paragraph each. Every one of those is a *reading* surface, and they all still
# exist at /summaries; what the home page is actually opened for is to pick up
# where you left off. So it is a board now: per project, what is still open, how
# much time it has had this week, and the buttons to go read the rest.
# --------------------------------------------------------------------------- #
# The headings an LLM overview uses for "what is still open". Matched as a
# substring against a lowercased heading title, so "Ongoing Threads (carried
# over)" still resolves. The first heading that matches wins, so a document with
# several of them contributes its threads once rather than merging all of them.
THREAD_HEADINGS = ("ongoing threads", "open threads", "in flight", "next steps")

# Three fits a card at every width without turning it into a scroll, and a card
# listing nine threads is a document again — which is the thing being fixed.
MAX_THREADS = 3

# The sparkline's axis. A week, so "this week" is literally what it shows.
SPARK_DAYS = 7
_SPARK_W, _SPARK_H, _SPARK_GAP = 8.0, 26.0, 3.0
# A day with real but tiny time still gets a visible stub, for the same reason
# `MIN_BAR_PCT` exists: the days you did *something* are the signal.
_SPARK_MIN = 2.0


def section_bullets(md: str, headings: tuple[str, ...], limit: int) -> list[str]:
    """Bullets under the first heading whose title contains one of ``headings``.

    Plain text, not markdown: these land one per line in a card, so emphasis and
    code ticks are stripped rather than rendered. Returns ``[]`` — never a
    guess — when the document has no such section, which is the honest state for
    a project synthesized without an LLM.
    """
    out: list[str] = []
    capturing = False
    for line in (md or "").splitlines():
        if line.startswith("#"):
            if capturing:
                break
            title = line.lstrip("#").strip().lower()
            capturing = any(h in title for h in headings)
            continue
        stripped = line.strip()
        if not capturing or not stripped:
            continue
        if stripped[0] in "-*•":
            text = re.sub(r"[*`]", "", stripped[1:]).strip()
            if text:
                out.append(text)
        if len(out) >= limit:
            break
    return out


def parse_threads(overview_md: str, limit: int = MAX_THREADS) -> list[str]:
    """The open-thread bullets from an ``overview.md``, as plain text.

    Falls back from "open threads" to "next steps" because a board card has room
    for one list and either one is better than none — the project page, which has
    room for both, keeps them apart (:func:`build_leftoff`).
    """
    return section_bullets(overview_md, THREAD_HEADINGS, limit)


def project_day_seconds(shapes: list) -> dict[str, dict[str, int]]:
    """``{project_id: {"2026-08-08": active_sec}}`` folded out of saved day shapes.

    ``active_sec`` and not ``duration_sec``: a block's span closes over gaps and
    blocks may overlap, so the span is the only one of the two that cannot be
    summed. Blocks with no project (idle, machine runs, private stretches) are
    not a project's time, so they are skipped rather than bucketed under a blank
    id — the board would otherwise show a project called "" with the day's away
    time in it.
    """
    out: dict[str, dict[str, int]] = {}
    for shape in shapes or ():
        day = str(getattr(shape, "date", "") or "")
        for b in getattr(shape, "blocks", ()) or ():
            pid = getattr(b, "project_id", None)
            secs = int(getattr(b, "active_sec", 0) or 0)
            if not pid or secs <= 0:
                continue
            per = out.setdefault(str(pid), {})
            per[day] = per.get(day, 0) + secs
    return out


def render_sparkline(values: list[int], labels: list[str] | None = None) -> str:
    """A fixed-axis bar sparkline as inline SVG — no JS, no image, no dependency.

    Scaled to the largest day *in this series*, so the shape of one project's
    week is readable even when another project dwarfs it; the hours printed next
    to it are what makes two cards comparable in absolute terms.
    """
    vals = [max(0, int(v or 0)) for v in values]
    if not vals:
        return ""
    peak = max(vals) or 1
    width = len(vals) * _SPARK_W + (len(vals) - 1) * _SPARK_GAP
    bars: list[str] = []
    for i, v in enumerate(vals):
        h = 0.0 if v <= 0 else max(_SPARK_MIN, _SPARK_H * v / peak)
        x = i * (_SPARK_W + _SPARK_GAP)
        tip = ""
        if labels and i < len(labels):
            tip = (f"<title>{html.escape(labels[i])}: "
                   f"{html.escape(fmt_dur(v))}</title>")
        bars.append(f'<rect class="sb{"" if v > 0 else " z"}" x="{x:.1f}" '
                    f'y="{_SPARK_H - h:.1f}" width="{_SPARK_W:.1f}" '
                    f'height="{h:.1f}" rx="1.5">{tip}</rect>')
    return (f'<svg class="spark" viewBox="0 0 {width:.1f} {_SPARK_H:.1f}" '
            f'width="{width:.0f}" height="{_SPARK_H:.0f}" role="img" '
            f'aria-label="time per day over the last {len(vals)} days">'
            f'{"".join(bars)}</svg>')


@dataclass(frozen=True)
class BoardCard:
    """One project as the board shows it: state, not content."""
    pid: str
    name: str
    threads: tuple[str, ...] = ()
    week: tuple[int, ...] = ()          # active seconds per day, oldest first
    day_labels: tuple[str, ...] = ()
    has_entries: bool = False
    has_archive: bool = False

    @property
    def week_sec(self) -> int:
        return sum(self.week)


def render_board(cards: list[BoardCard], *, measured: bool = True) -> str:
    """The project board. Every card is time, then threads, then buttons.

    ``measured`` is False when no day shape exists to read — the time line then
    says so instead of drawing a flat week, because an unmeasured week and a
    week genuinely spent elsewhere look identical and only one of them means the
    tool has nothing to show yet.
    """
    if not cards:
        return ('<section class="card"><p class="empty">No projects yet. Run '
                '<code>python -m throughlog.cli init</code>, or add one in '
                'Settings.</p></section>')
    out: list[str] = ['<div class="board">']
    for c in cards:
        pid_q = html.escape(c.pid, quote=True)
        if not measured:
            time_html = '<p class="mut small">No day shape written yet.</p>'
        elif c.week_sec:
            time_html = ('<div class="ptime">'
                         f"<b>{html.escape(fmt_dur(c.week_sec))}</b>"
                         '<span class="mut small">this week</span>'
                         f"{render_sparkline(list(c.week), list(c.day_labels))}"
                         "</div>")
        else:
            time_html = '<p class="mut small">No time this week.</p>'
        if c.threads:
            items = "".join(f"<li>{html.escape(t)}</li>" for t in c.threads)
            threads_html = f'<ul class="threads">{items}</ul>'
        else:
            threads_html = '<p class="mut small">No open threads recorded.</p>'
        btns = [f'<a class="btn" href="/project/{pid_q}">Overview</a>']
        if c.has_entries:
            btns.append(f'<a class="btn" href="/entries/{pid_q}">Entries</a>')
        if c.has_archive:
            btns.append(f'<a class="btn" href="/archive/{pid_q}">Archive</a>')
        out.append(
            '<section class="card pboard">'
            f'<h3><a href="/project/{pid_q}">{html.escape(c.name)}</a></h3>'
            f"{time_html}"
            '<div class="tlabel mut small">Open threads</div>'
            f"{threads_html}"
            f'<div class="btns">{"".join(btns)}</div>'
            "</section>")
    out.append("</div>")
    return "".join(out)


# --------------------------------------------------------------------------- #
# "Where you left off" — the top of a project page
#
# The project page opened straight into the overview prose. That is a good
# document and the wrong first screen: it describes what the project *is*, not
# the state you put it down in. This panel is the three things you need before
# the prose is useful — the last few days one line each, the areas you were
# actually in, and what is still open — derived from the two files the page
# already reads, so it needs no new file, no new event key and no re-synthesis.
# --------------------------------------------------------------------------- #
# The two lists are kept apart here, unlike on a board card: a page has room for
# both, and "what is unfinished" and "what is planned next" are different
# answers. `THREAD_HEADINGS` keeps its fallback for the card.
OPEN_HEADINGS = ("ongoing threads", "open threads", "in flight")
NEXT_HEADINGS = ("next steps", "next up", "planned", "todo")

# Enough days to recognize a thread of work, few enough to read without
# scrolling — a Monday on its own tells you nothing about the Friday before it.
LEFTOFF_DAYS = 5
MAX_AREAS = 6
MAX_LEFTOFF_THREADS = 5

# `- 09:14 — throughlog/gate.py - Cursor (1820s, PRODUCING) — fixing the gate`
_SESSION_META = re.compile(r"\((\d+)\s*s\b[^)]*\)\s*(?:[—–-]\s*(.*))?$")
# `a1b2c3d fix the gate` — the sha carries no meaning at this size.
_SHA_PREFIX = re.compile(r"^[0-9a-f]{6,40}\b\s*")
# `producing — also: Unknown, Windows PowerShell, …` — the archive appends the
# other windows a session glimpsed. Useful in the session list, noise in a
# one-line headline, where it crowds out the thing the day was actually about.
_ALSO_TAIL = re.compile(r"\s*[—–-]\s*also:.*$", re.IGNORECASE)


def session_parts(line: str) -> tuple[str, int, str]:
    """``(anchor, seconds, intent)`` from one ``### Sessions`` bullet.

    Every field is optional and a miss costs that field, never an exception: this
    reads an archive written by several versions of the writer, and a line that
    parses to ``("", 0, "")`` is still a session that happened.
    """
    m = _SESSION_META.search(line or "")
    secs = int(m.group(1)) if m else 0
    intent = re.sub(r"[*`]", "", (m.group(2) or "").strip()) if m else ""
    return session_anchor(line), secs, intent


@dataclass(frozen=True)
class DayLine:
    """One day of the recent strip: when it was, how long, what it was about."""
    day: date
    active_sec: int = 0
    headline: str = ""
    stats: tuple[tuple[str, str], ...] = ()

    @property
    def label(self) -> str:
        return day_label(self.day)


def _dated_days(archive_md: str) -> list[tuple[date, Section]]:
    """Every dated day section, newest first.

    Newest *by date* and never by position: the archive is append-only in run
    order, so an adopted or re-synthesized day sits wherever the run that wrote
    it happened to land.
    """
    sections = parse_sections(archive_md)
    # A level-1 title is the page heading, not a group — the same unwrap
    # `render_day_page` does, so both read the same file the same way.
    if len(sections) == 1 and sections[0].level == 1 and sections[0].children:
        sections = sections[0].children
    weeks, _ = group_days_by_week(sections)
    out: list[tuple[date, Section]] = []
    for w in weeks:
        out.extend(w.days)
    return out


def _first_bullet(sec: Section | None) -> str:
    for line in (sec.lines if sec is not None else []):
        s = line.strip()
        if s[:1] in ("-", "*", "•"):
            return re.sub(r"[*`]", "", s[1:]).strip()
    return ""


def day_headline(sec: Section) -> str:
    """The one line that says what a day was about, or ``""``.

    Four rungs, strongest first, and it is allowed to reach none of them — the
    same posture as :mod:`throughlog.intent.ladder`, and for the same reason: a
    day that was 179 file saves and nothing else has no headline, and inventing
    one from the file list would be a sentence the archive never said.

    1. the longest session — anchor and intent together, because the archive
       writes both and each alone is half the answer (``Claude`` / ``producing``)
    2. the first commit subject, for a day of saves and commits with no session
    3. the first narration line — a note you actually typed
    4. the day's largest file group, which at least names the area
    """
    sess = sec.child("Sessions")
    mine = partition_machine(sess.lines)[0] if sess is not None else []
    parsed = [session_parts(ln) for ln in mine
              if ln.strip()[:1] in ("-", "*", "•")]
    anchor, _, intent = max(parsed, key=lambda p: p[1], default=("", 0, ""))
    line = " — ".join(p for p in (anchor, _ALSO_TAIL.sub("", intent)) if p)
    if line:
        return line

    commit = _SHA_PREFIX.sub("", _first_bullet(sec.child("Commits")))
    if commit:
        return commit
    note = _first_bullet(sec.child("Narration"))
    if note:
        return note

    groups = group_files(_work_files(sec))
    return f"work in {groups[0].label}" if groups else ""


def recent_days(archive_md: str, limit: int = LEFTOFF_DAYS) -> list[DayLine]:
    """The newest ``limit`` days of an ``archive.md``, one line each.

    Machine runs are excluded from the total for the reason they are excluded
    everywhere else in this module: 151 hours of ``System Idle Process`` are not
    a day's work.
    """
    out: list[DayLine] = []
    for d, sec in _dated_days(archive_md)[:limit]:
        sess = sec.child("Sessions")
        mine = partition_machine(sess.lines)[0] if sess is not None else []
        total = sum(session_parts(ln)[1] for ln in mine
                    if ln.strip()[:1] in ("-", "*", "•"))
        out.append(DayLine(day=d, active_sec=total, headline=day_headline(sec),
                           stats=tuple(day_stats(sec))))
    return out


def _work_files(sec: Section) -> list[FileEntry]:
    """One day's "Files changed", minus the churn and the build output."""
    files = sec.child("Files changed")
    if files is None:
        return []
    real = partition_transient(parse_file_lines(files.lines))[0]
    return [e for e in real
            if not generated.is_generated_path(
                f"{e.folder}/{e.name}" if e.folder else e.name)]


def touched_areas(archive_md: str, *, days: int = LEFTOFF_DAYS,
                  limit: int = MAX_AREAS) -> list[tuple[str, int]]:
    """``[("throughlog/privacy", 84), …]`` over the most recent ``days``.

    Folders when the archive carries them and extensions when it does not — the
    same ``group_files(by="auto")`` fallback the file lists use, so a project
    whose archive predates project-relative paths still answers the question,
    just in the coarser terms its data supports. Transient churn and build output
    are excluded: "where was I" is a question about the tree you edit.
    """
    entries: list[FileEntry] = []
    for _, sec in _dated_days(archive_md)[:days]:
        entries.extend(_work_files(sec))
    return [(g.label, g.count) for g in group_files(entries)[:limit]]


@dataclass(frozen=True)
class LeftOff:
    days: tuple[DayLine, ...] = ()
    areas: tuple[tuple[str, int], ...] = ()
    threads: tuple[str, ...] = ()
    next_steps: tuple[str, ...] = ()

    def __bool__(self) -> bool:
        return bool(self.days or self.areas or self.threads or self.next_steps)


def build_leftoff(archive_md: str, overview_md: str, *,
                  days: int = LEFTOFF_DAYS) -> LeftOff:
    """Everything the panel shows, from the two files the page already reads."""
    return LeftOff(
        days=tuple(recent_days(archive_md, days)),
        areas=tuple(touched_areas(archive_md, days=days)),
        threads=tuple(section_bullets(overview_md, OPEN_HEADINGS,
                                      MAX_LEFTOFF_THREADS)),
        next_steps=tuple(section_bullets(overview_md, NEXT_HEADINGS,
                                         MAX_LEFTOFF_THREADS)),
    )


def _leftoff_list(title: str, items: tuple[str, ...]) -> str:
    if not items:
        return ""
    lis = "".join(f"<li>{html.escape(t)}</li>" for t in items)
    return (f'<div class="lo-col"><div class="tlabel">{html.escape(title)}</div>'
            f'<ul class="threads">{lis}</ul></div>')


def render_leftoff(lo: LeftOff) -> str:
    """The panel above the overview prose; ``""`` when there is nothing to say.

    An empty panel is worse than no panel — it is a promise the page cannot keep,
    and the prose below it is still a perfectly good project page.
    """
    if not lo:
        return ""
    parts = ['<section class="card leftoff">',
             '<h2 class="sech">Where you left off</h2>']

    if lo.days:
        rows = []
        for d in lo.days:
            dur = fmt_dur(d.active_sec) if d.active_sec else ""
            rows.append(
                '<div class="lo-day">'
                f'<span class="lo-when">{html.escape(d.label)}</span>'
                f'<span class="lo-dur">{html.escape(dur)}</span>'
                f'<span class="lo-what">{html.escape(d.headline) or "&mdash;"}</span>'
                f'<span class="lo-chips">{_chips(list(d.stats[:3]))}</span>'
                "</div>")
        parts.append(f'<div class="lo-days">{"".join(rows)}</div>')

    cols = (_leftoff_list("Open threads", lo.threads)
            + _leftoff_list("Next steps", lo.next_steps))
    if lo.areas:
        pills = "".join(
            f'<span class="chip"><b>{html.escape(name)}</b> {n}</span>'
            for name, n in lo.areas)
        cols += ('<div class="lo-col"><div class="tlabel">Recently touched</div>'
                 f'<div class="pills">{pills}</div></div>')
    if cols:
        parts.append(f'<div class="lo-cols">{cols}</div>')

    parts.append("</section>")
    return "".join(parts)
