"""The dashboard's journal presentation layer (``throughlog/journal_view.py``).

Pure-function tests: no socket, no filesystem, inline fixtures shaped like the
real corpus. The fixtures below are deliberately taken from what is actually on
disk — the out-of-order ``2026-05-06`` day, the ``server.py.tmp.19992.…`` atomic
save, the flat ``summaries/`` hierarchy — because each one is a symptom this
module exists to fix.
"""

import os
import re
import sys
import unittest
from datetime import date

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from throughlog import journal_view as jv
from throughlog.schema import FILE_CHANGE, NormalizedEvent
from throughlog.synthesize import build_archive_section, project_roots


# --------------------------------------------------------------------------- #
# Fixtures — the three journal file shapes one parser has to serve
# --------------------------------------------------------------------------- #
ARCHIVE_MD = """\
---
## 2026-06-22

### Sessions
- [09:00] work (1800s, code) — refactor the gate

### Files changed
- throughlog/privacy/gate.py (+34/-8: _post, _targets; code)
- tests/gate.py
- throughlog/server.py.tmp.19992.27f0a4208a9d

---
---
## 2026-05-06

### Sessions
- [10:00] work (600s, code)

---
---
## 2026-06-25

### Sessions
- [08:00] work (300s, code)
- [09:00] work (300s, code)

### Commits
- abc1234 fix the thing

### Time by activity
- meeting: 3h 10m
- review: 40m

---
"""

ENTRIES_MD = """\
# smart-activity-logger — 2026-06

## 2026-06-25

Wrote the week's real prose here.

---
"""

SUMMARY_MD = """\
# Weekly summary — 2026-W27

## foldio

Cross-project prose about foldio.

---

## 2026-07-07

The foldio day.

---

## 2026-07-08

Another foldio day.

---
"""

OVERVIEW_MD = """\
# smart-activity-logger

**Status:** active | **Last Updated:** 2026-07-12

## Current State

Shipping the dashboard.

## Ongoing Threads

- the journal view
"""


# --------------------------------------------------------------------------- #
# Document model
# --------------------------------------------------------------------------- #
class ParseDocument(unittest.TestCase):
    def test_archive_days_are_top_level_with_nested_subsections(self):
        secs = jv.parse_sections(ARCHIVE_MD)
        self.assertEqual([s.title for s in secs],
                         ["2026-06-22", "2026-05-06", "2026-06-25"])
        self.assertEqual([s.level for s in secs], [2, 2, 2])
        self.assertEqual([c.title for c in secs[0].children],
                         ["Sessions", "Files changed"])

    def test_entries_file_has_one_level_one_title_holding_the_days(self):
        secs = jv.parse_sections(ENTRIES_MD)
        self.assertEqual(len(secs), 1)
        self.assertEqual(secs[0].level, 1)
        self.assertEqual([c.title for c in secs[0].children], ["2026-06-25"])

    def test_summary_file_has_project_and_days_as_flat_siblings(self):
        # This *is* the bug render_summary_page re-parents; the parser must
        # report the file faithfully rather than quietly fixing it.
        secs = jv.parse_sections(SUMMARY_MD)
        self.assertEqual([c.title for c in secs[0].children],
                         ["foldio", "2026-07-07", "2026-07-08"])

    def test_horizontal_rules_are_dropped_not_kept_as_body(self):
        secs = jv.parse_sections(ARCHIVE_MD)
        for s in secs:
            self.assertNotIn("---", "".join(s.lines))

    def test_child_matches_exactly_then_by_prefix(self):
        doc = jv.parse_document("## 2026-06-22\n### Clipboard captures: 4\n- x\n")
        day = doc.sections[0]
        self.assertIsNotNone(day.child("Clipboard captures"))   # prefix
        self.assertIsNotNone(day.child("clipboard captures: 4"))  # exact, folded
        self.assertIsNone(day.child("Commits"))

    def test_empty_input_parses_to_an_empty_document(self):
        doc = jv.parse_document("")
        self.assertEqual(doc.sections, [])
        self.assertEqual(doc.preamble, [])


class ParseDayKey(unittest.TestCase):
    def test_a_dated_heading_becomes_a_date(self):
        self.assertEqual(jv.parse_day_key("2026-07-12"), date(2026, 7, 12))

    def test_a_project_name_is_not_a_day(self):
        # The whole reason one parser can serve summaries/ and archive.md.
        self.assertIsNone(jv.parse_day_key("foldio"))
        self.assertIsNone(jv.parse_day_key("Current State"))
        self.assertIsNone(jv.parse_day_key(""))

    def test_an_impossible_date_is_not_a_day(self):
        self.assertIsNone(jv.parse_day_key("2026-13-40"))


class DateLabels(unittest.TestCase):
    def test_labels_are_locale_independent(self):
        # Fixed English tuples, not strftime: this machine's locale is Hebrew.
        self.assertEqual(jv.day_label(date(2026, 7, 12)), "Sun Jul 12")
        self.assertEqual(jv.day_label(date(2026, 5, 6)), "Wed May 06")

    def test_week_span_covers_the_full_monday_to_sunday(self):
        self.assertEqual(jv.week_span_label(2026, 27), "Jun 29 – Jul 05")

    def test_an_impossible_week_degrades_to_its_tag(self):
        self.assertEqual(jv.week_span_label(2026, 99), "2026-W99")


# --------------------------------------------------------------------------- #
# "Files changed"
# --------------------------------------------------------------------------- #
class ParseFileLines(unittest.TestCase):
    def test_legacy_bare_basename(self):
        e = jv.parse_file_line("- server.py")
        self.assertEqual((e.name, e.folder, e.ext, e.digest), ("server.py", "", ".py", ""))

    def test_legacy_basename_with_digest(self):
        e = jv.parse_file_line("- server.py (+34/-8: _post, _targets; code)")
        self.assertEqual(e.name, "server.py")
        self.assertEqual(e.folder, "")
        self.assertEqual(e.digest, "+34/-8: _post, _targets; code")

    def test_path_with_digest(self):
        e = jv.parse_file_line("- throughlog/privacy/gate.py (+2/-0: scrub; code)")
        self.assertEqual(e.name, "gate.py")
        self.assertEqual(e.folder, "throughlog/privacy")
        self.assertEqual(e.digest, "+2/-0: scrub; code")

    def test_backslash_paths_are_normalized(self):
        e = jv.parse_file_line(r"- throughlog\privacy\gate.py")
        self.assertEqual(e.folder, "throughlog/privacy")

    def test_a_dotfile_is_its_own_extension(self):
        self.assertEqual(jv.parse_file_line("- .gitignore").ext, ".gitignore")
        self.assertEqual(jv.parse_file_line("- .env.local").ext, ".local")

    def test_non_bullets_are_skipped(self):
        self.assertIsNone(jv.parse_file_line("### Files changed"))
        self.assertIsNone(jv.parse_file_line(""))
        self.assertIsNone(jv.parse_file_line("-"))

    def test_unicode_and_star_bullets_are_accepted(self):
        self.assertEqual(jv.parse_file_line("• a.py").name, "a.py")
        self.assertEqual(jv.parse_file_line("* a.py").name, "a.py")


class TransientDetection(unittest.TestCase):
    def test_the_real_atomic_save_shapes_from_the_corpus(self):
        for name in ("server.py.tmp.19992.27f0a4208a9d",
                     "journal_view.py.24836",
                     "gate.pyc", "notes.md.swp", "report.docx.bak",
                     "~$report.docx", ".#server.py", "Thumbs.db"):
            with self.subTest(name=name):
                self.assertTrue(jv.is_transient(name), name)

    def test_real_work_is_not_transient(self):
        for name in ("server.py", "config.json", "README.md", ".gitignore",
                     "temperature.py", "template.html"):
            with self.subTest(name=name):
                self.assertFalse(jv.is_transient(name), name)

    def test_a_build_directory_makes_its_contents_transient(self):
        self.assertTrue(jv.is_transient("gate.py", "throughlog/__pycache__"))
        self.assertTrue(jv.is_transient("x.js", "node_modules/left-pad"))
        self.assertFalse(jv.is_transient("gate.py", "throughlog/privacy"))

    def test_churn_is_bucketed_never_dropped(self):
        entries = jv.parse_file_lines(
            ["- a.py", "- b.py", "- a.py.tmp.1.deadbeef", "- c.py.99"])
        real, churn = jv.partition_transient(entries)
        self.assertEqual([e.name for e in real], ["a.py", "b.py"])
        self.assertEqual(len(churn), 2)
        self.assertEqual(len(real) + len(churn), len(entries))


class GroupFiles(unittest.TestCase):
    def test_auto_groups_by_folder_when_paths_are_present(self):
        entries = jv.parse_file_lines([
            "- throughlog/gate.py", "- throughlog/server.py", "- tests/test_x.py"])
        groups = jv.group_files(entries)
        self.assertEqual([(g.label, g.count) for g in groups],
                         [("throughlog", 2), ("tests", 1)])

    def test_auto_falls_back_to_extension_for_a_legacy_archive(self):
        # Every day already on disk is bare basenames, so this path is the
        # user's original "group by file ending" idea, applied retroactively.
        entries = jv.parse_file_lines(["- a.py", "- b.py", "- c.json"])
        groups = jv.group_files(entries)
        self.assertEqual([(g.label, g.count) for g in groups],
                         [("Python", 2), ("JSON", 1)])

    def test_groups_sort_by_count_then_label(self):
        entries = jv.parse_file_lines(["- z/a.py", "- b/a.py", "- b/b.py"])
        self.assertEqual([g.label for g in jv.group_files(entries)], ["b", "z"])

    def test_a_rootless_file_gets_a_named_bucket_not_an_empty_one(self):
        entries = jv.parse_file_lines(["- pkg/a.py", "- setup.py"])
        self.assertIn("(project root)", [g.label for g in jv.group_files(entries)])

    def test_an_unknown_extension_renders_bare_and_is_never_filtered(self):
        entries = jv.parse_file_lines(["- a.zzz", "- b.zzz"])
        groups = jv.group_files(entries, by="ext")
        self.assertEqual([(g.label, g.count) for g in groups], [(".zzz", 2)])

    def test_ext_breakdown_is_most_common_first(self):
        entries = jv.parse_file_lines(["- a.py", "- b.json", "- c.py", "- d.md"])
        self.assertEqual(jv.ext_breakdown(entries)[0], (".py", 2))


# --------------------------------------------------------------------------- #
# Weeks and stats
# --------------------------------------------------------------------------- #
class WeekGrouping(unittest.TestCase):
    def setUp(self):
        self.weeks, self.orphans = jv.group_days_by_week(jv.parse_sections(ARCHIVE_MD))

    def test_days_are_newest_first_regardless_of_append_order(self):
        flat = [d for w in self.weeks for d, _ in w.days]
        self.assertEqual(flat, [date(2026, 6, 25), date(2026, 6, 22), date(2026, 5, 6)])

    def test_the_out_of_order_day_sorts_into_its_own_week(self):
        # 2026-05-06 sits between 06-22 and 06-25 in the file on disk; the two
        # June days share a week and the May one gets its own, at the bottom.
        self.assertEqual([w.tag for w in self.weeks], ["2026-W26", "2026-W19"])
        self.assertEqual([d for d, _ in self.weeks[0].days],
                         [date(2026, 6, 25), date(2026, 6, 22)])
        self.assertEqual([d for d, _ in self.weeks[-1].days], [date(2026, 5, 6)])

    def test_days_in_the_same_week_share_one_group(self):
        secs = jv.parse_sections("## 2026-06-29\n## 2026-07-05\n## 2026-07-06\n")
        weeks, _ = jv.group_days_by_week(secs)
        self.assertEqual([w.tag for w in weeks], ["2026-W28", "2026-W27"])
        # A week that spans the month boundary keeps both of its days.
        self.assertEqual([d for d, _ in weeks[1].days],
                         [date(2026, 7, 5), date(2026, 6, 29)])

    def test_non_day_sections_come_back_as_orphans(self):
        weeks, orphans = jv.group_days_by_week(jv.parse_sections(SUMMARY_MD)[0].children)
        self.assertEqual([s.title for s in orphans], ["foldio"])
        self.assertEqual(sum(len(w.days) for w in weeks), 2)


class DayStats(unittest.TestCase):
    def test_counts_come_from_the_days_own_subsections(self):
        days = {s.title: s for s in jv.parse_sections(ARCHIVE_MD)}
        stats = dict((label, value) for value, label in jv.day_stats(days["2026-06-25"]))
        self.assertEqual(stats["sessions"], "2")
        self.assertEqual(stats["commit"], "1")
        self.assertEqual(stats["meeting"], "3h 10m")   # only the headline activity
        self.assertNotIn("review", stats)

    def test_transients_are_excluded_from_the_file_count(self):
        days = {s.title: s for s in jv.parse_sections(ARCHIVE_MD)}
        stats = dict((label, value) for value, label in jv.day_stats(days["2026-06-22"]))
        self.assertEqual(stats["files"], "2")          # 3 bullets, one is a .tmp
        self.assertEqual(stats["session"], "1")

    def test_singular_and_plural_labels(self):
        one = jv.parse_sections("## 2026-06-25\n### Sessions\n- a\n")[0]
        self.assertIn(("1", "session"), jv.day_stats(one))

    def test_a_day_with_nothing_recorded_has_no_chips(self):
        empty = jv.parse_sections("## 2026-06-25\n")[0]
        self.assertEqual(jv.day_stats(empty), [])

    def test_week_stats_sum_real_files_only(self):
        weeks, _ = jv.group_days_by_week(jv.parse_sections(ARCHIVE_MD))
        stats = jv.week_stats(weeks[0])          # 06-25 + 06-22
        self.assertIn(("2", "days"), stats)
        self.assertIn(("2", "files"), stats)     # 3 bullets, one is a .tmp
        self.assertEqual(jv.week_stats(weeks[1]), [("1", "day")])


# --------------------------------------------------------------------------- #
# Machine sessions on an archive already written
# --------------------------------------------------------------------------- #
MACHINE_MD = """\
## 2026-08-08

### Sessions
- 03:12 — System Idle Process (26430s)
- 09:41 — MsMpEng.exe (3810s)
- 10:15 — throughlog/gate.py - Cursor (1800s, PRODUCING) — fixing the gate
- 14:00 — Unknown (900s, READING) — also: Confirm Exit
"""


class MachineSessions(unittest.TestCase):
    def test_the_anchor_is_read_back_out_of_a_real_bullet(self):
        self.assertEqual(
            jv.session_anchor("- 08:00 — Unknown (3387s, READING) — also: Confirm Exit"),
            "Unknown")
        self.assertEqual(
            jv.session_anchor("- 03:12 — System Idle Process (26430s)"),
            "System Idle Process")
        self.assertEqual(jv.session_anchor("not a bullet"), "")

    def test_a_hebrew_title_survives_the_parse(self):
        # The real corpus is full of these; a regex that assumes ASCII would file
        # them as unparseable and, worse, could file them as machine activity.
        line = "- 23:24 — מסך הנעילה המשמש כברירת מחדל ב- Windows (244s, READING)"
        self.assertFalse(jv.sysproc.is_system_process(jv.session_anchor(line)))

    def test_partition_splits_the_machines_hours_from_yours(self):
        sec = jv.parse_sections(MACHINE_MD)[0].child("Sessions")
        mine, machine = jv.partition_machine(sec.lines)
        self.assertEqual(len(machine), 2)
        self.assertEqual(jv._count_bullets(mine), 2)
        self.assertTrue(any("System Idle" in l for l in machine))
        self.assertTrue(any("Cursor" in l for l in mine))

    def test_a_collapsed_day_no_longer_claims_them_as_sessions(self):
        day = jv.parse_sections(MACHINE_MD)[0]
        self.assertIn(("2", "sessions"), jv.day_stats(day))

    def test_they_are_shown_muted_rather_than_hidden(self):
        h = jv.render_day(jv.parse_sections(MACHINE_MD)[0])
        self.assertIn("machine activity", h)
        self.assertIn("26430s", h)
        self.assertIn("not counted as work", h)
        self.assertIn("mutgrp", h)

    def test_a_day_with_no_machine_runs_gets_no_bucket(self):
        day = jv.parse_sections(
            "## 2026-08-08\n\n### Sessions\n- 10:15 — Cursor (1800s)\n")[0]
        h = jv.render_day(day)
        self.assertNotIn("machine activity", h)
        self.assertIn("Cursor", h)

    def test_the_new_archive_heading_renders_muted_too(self):
        # Days synthesized after the split arrive already separated.
        day = jv.parse_sections(
            "## 2026-08-08\n\n### Sessions\n- 10:15 — Cursor (1800s)\n\n"
            "### Machine activity\n- 03:12 — System Idle Process (26430s)\n")[0]
        h = jv.render_day(day)
        self.assertIn("Machine activity", h)
        self.assertIn("not counted as work", h)
        self.assertIn(("1", "session"), jv.day_stats(day))


# --------------------------------------------------------------------------- #
# Rendering
# --------------------------------------------------------------------------- #
class RenderDayPage(unittest.TestCase):
    def test_weeks_and_days_are_collapsible_without_javascript(self):
        h = jv.render_day_page(ARCHIVE_MD)
        self.assertIn("<details", h)
        self.assertNotIn("<script", h)
        self.assertNotIn("onclick", h)

    def test_only_the_newest_week_and_its_newest_day_start_open(self):
        h = jv.render_day_page(ARCHIVE_MD)
        self.assertEqual(h.count('class="grp lvl0 week" open'), 1)
        self.assertEqual(h.count('class="grp lvl1 day" open'), 1)

    def test_the_files_wall_stays_collapsed_even_in_the_open_day(self):
        h = jv.render_day_page(ARCHIVE_MD)
        self.assertIn('class="grp lvl2"><summary>', h)
        self.assertNotIn('class="grp lvl2" open', h)

    def test_expand_opens_everything_for_ctrl_f(self):
        # Every single <details>, including the transient bucket — browsers cannot
        # be relied on to auto-open one when find-in-page matches inside it.
        h = jv.render_day_page(ARCHIVE_MD, expand=True)
        self.assertGreater(h.count("<details"), 5)
        self.assertEqual(h.count("<details"), h.count(" open>"))

    def test_the_toolbar_links_toggle_the_query(self):
        self.assertIn("expand=1", jv.render_day_page(ARCHIVE_MD, base="/archive/x"))
        collapsed = jv.render_day_page(ARCHIVE_MD, base="/archive/x", expand=True)
        self.assertIn('href="/archive/x"', collapsed)

    def test_the_toolbar_preserves_an_existing_query(self):
        h = jv.render_day_page(ARCHIVE_MD, base="/entries/x?period=2026-06")
        self.assertIn("?period=2026-06&amp;expand=1", h)

    def test_an_entries_level_one_title_becomes_the_page_heading(self):
        h = jv.render_day_page(ENTRIES_MD)
        self.assertIn("<h2>smart-activity-logger — 2026-06</h2>", h)
        self.assertIn("2026-06-25", h)

    def test_an_empty_file_says_so(self):
        h = jv.render_day_page("", empty="Nothing here yet.")
        self.assertIn("Nothing here yet.", h)

    def test_the_transient_bucket_is_named_and_kept_out_of_the_headline(self):
        h = jv.render_files_section(
            ["- a.py", "- b.py", "- a.py.tmp.19992.27f0a4208a9d"])
        self.assertIn("transient", h)
        self.assertIn("<b>2</b> files", h)
        self.assertIn("a.py.tmp.19992.27f0a4208a9d", h)   # bucketed, not dropped

    def test_an_empty_files_section_renders_nothing(self):
        self.assertEqual(jv.render_files_section([]), "")


class RenderSummaryPage(unittest.TestCase):
    def test_days_are_reparented_under_their_project(self):
        h = jv.render_summary_page(SUMMARY_MD)
        self.assertIn('<h3 class="proj-head">foldio</h3>', h)
        self.assertLess(h.index("foldio"), h.index("2026-07-07"))

    def test_the_projects_own_prose_survives_the_reparenting(self):
        h = jv.render_summary_page(SUMMARY_MD)
        self.assertIn("Cross-project prose about foldio.", h)
        self.assertIn("The foldio day.", h)

    def test_the_doubled_rules_are_gone(self):
        self.assertNotIn("<hr>", jv.render_summary_page(SUMMARY_MD))

    def test_a_summary_with_no_project_heading_still_renders_its_days(self):
        h = jv.render_summary_page("## 2026-07-07\n\nA day.\n")
        self.assertIn("2026-07-07", h)


class RenderOverview(unittest.TestCase):
    def test_the_status_line_becomes_a_header_strip(self):
        h = jv.render_overview(OVERVIEW_MD)
        self.assertIn('class="statusbar"', h)
        self.assertIn("<strong>Status:</strong>", h)

    def test_each_section_becomes_its_own_panel_and_nothing_collapses(self):
        h = jv.render_overview(OVERVIEW_MD)
        self.assertEqual(h.count('<section class="panel">'), 2)
        self.assertNotIn("<details", h)

    def test_extra_html_is_appended_inside_the_card(self):
        h = jv.render_overview(OVERVIEW_MD, extra_html="<p>timeline</p>")
        self.assertTrue(h.rstrip().endswith("</article>"))
        self.assertIn("<p>timeline</p>", h)

    def test_a_missing_overview_says_so(self):
        self.assertIn("No overview", jv.render_overview(""))


# --------------------------------------------------------------------------- #
# Injection safety — mirrors tests/test_verification_findings.py::md_to_html.
# The journal is written from captured window titles and commit messages, so a
# renderer that trusts its input is a stored-XSS hole in a local web server.
# --------------------------------------------------------------------------- #
EVIL = "<img src=x onerror=alert(1)><script>alert(2)</script>"


# --------------------------------------------------------------------------- #
# The day's shape: a ribbon, then one row per block.
# --------------------------------------------------------------------------- #
DAY = "2026-08-09"


class _B:
    """A block seen the way the renderer sees one — by attribute, duck-typed."""

    def __init__(self, start, end, kind="work", project_id=None, **kw):
        self.start, self.end, self.kind = f"{DAY}T{start}:00+03:00", \
            f"{DAY}T{end}:00+03:00", kind
        self.project_id = project_id
        h1, m1 = (int(x) for x in start.split(":"))
        h2, m2 = (int(x) for x in end.split(":"))
        self.duration_sec = (h2 * 60 + m2 - h1 * 60 - m1) * 60
        self.active_sec = kw.get("active_sec", self.duration_sec)
        for a in ("files", "commits", "commands", "events"):
            setattr(self, a, kw.get(a, 0))


class _G:
    def __init__(self, block, events=()):
        self.block, self.events = block, tuple(events)


class _F:
    def __init__(self, groups=(), excluded=()):
        self.groups, self.excluded = tuple(groups), tuple(excluded)


def _row(ev):
    return f"<div class='row'>{ev}</div>"


class FormatDuration(unittest.TestCase):
    def test_under_a_minute_keeps_its_seconds(self):
        # Rounding a commit to "0m" reads as "this took no time", not "instant".
        self.assertEqual(jv.fmt_dur(45), "45s")

    def test_minutes_and_hours(self):
        self.assertEqual((jv.fmt_dur(40 * 60), jv.fmt_dur(95 * 60)), ("40m", "1h35m"))

    def test_a_negative_or_junk_duration_does_not_raise(self):
        self.assertEqual(jv.fmt_dur(-5), "0s")


class RibbonLayout(unittest.TestCase):
    def test_the_axis_spans_only_the_hours_that_were_lived(self):
        # A day that started at nine should not draw nine empty hours first.
        r = jv.build_ribbon([_B("09:15", "11:45")], base_day=DAY)
        self.assertEqual((r.start_hour, r.end_hour), (9, 12))

    def test_a_block_is_placed_proportionally_on_that_axis(self):
        [bar] = jv.build_ribbon([_B("09:00", "12:00")], base_day=DAY).bars
        self.assertEqual((bar.left, bar.width), (0.0, 100.0))

    def test_sequential_blocks_share_one_lane(self):
        r = jv.build_ribbon([_B("09:00", "10:00"), _B("10:00", "11:00")],
                            base_day=DAY)
        self.assertEqual([b.lane for b in r.bars], [0, 0])
        self.assertEqual(r.lanes, 1)

    def test_overlapping_blocks_are_stacked_never_merged(self):
        # An agent working inside an idle stretch is the product's whole wedge.
        r = jv.build_ribbon([_B("09:00", "15:00", kind="idle"),
                             _B("10:00", "11:00", kind="agent")], base_day=DAY)
        self.assertEqual([b.lane for b in r.bars], [0, 1])
        self.assertEqual(r.lanes, 2)

    def test_an_instant_still_gets_a_visible_bar(self):
        [bar] = jv.build_ribbon([_B("09:00", "09:00", kind="work")],
                                base_day=DAY).bars
        self.assertGreaterEqual(bar.width, jv.MIN_BAR_PCT)

    def test_a_bar_never_runs_off_the_end_of_the_ribbon(self):
        for bar in jv.build_ribbon([_B("09:00", "10:00"), _B("23:00", "23:59")],
                                   base_day=DAY).bars:
            self.assertLessEqual(bar.left + bar.width, 100.0001)

    def test_an_unparseable_block_is_skipped_not_placed_at_zero(self):
        b = _B("09:00", "10:00")
        b.start = "not a time"
        self.assertEqual(jv.build_ribbon([b], base_day=DAY).bars, ())

    def test_no_blocks_is_an_empty_ribbon_not_a_crash(self):
        r = jv.build_ribbon([], base_day=DAY)
        self.assertEqual((r.bars, r.lanes), ((), 1))
        self.assertEqual(jv.render_ribbon(r), "")

    def test_ticks_thin_out_as_the_day_gets_longer(self):
        short = jv.build_ribbon([_B("09:00", "13:00")], base_day=DAY).ticks()
        full = jv.build_ribbon([_B("00:00", "23:59")], base_day=DAY).ticks()
        self.assertEqual([t[1] for t in short],
                         ["09:00", "10:00", "11:00", "12:00", "13:00"])
        self.assertLess(len(full), 13)


class BlockRows(unittest.TestCase):
    def test_a_block_names_its_project_by_display_name(self):
        h = jv.render_blocks([_G(_B("09:00", "10:00", project_id="tl"))],
                             row_fn=_row, names={"tl": "ThroughLog"})
        self.assertIn("ThroughLog", h)

    def test_an_away_block_is_not_labelled_unattributed(self):
        # It has no project by nature; saying so on every away row is noise.
        h = jv.render_blocks([_G(_B("09:00", "10:00", kind="idle"))], row_fn=_row)
        self.assertNotIn("unattributed", h)
        self.assertIn("away", h)

    def test_a_work_block_with_no_project_is(self):
        h = jv.render_blocks([_G(_B("09:00", "10:00"))], row_fn=_row)
        self.assertIn("unattributed", h)

    def test_the_rows_come_from_the_injected_row_fn(self):
        h = jv.render_blocks([_G(_B("09:00", "10:00"), ["alpha", "beta"])],
                             row_fn=_row)
        self.assertIn("alpha", h)
        self.assertIn("beta", h)

    def test_blocks_start_collapsed_and_expand_opens_them(self):
        g = [_G(_B("09:00", "10:00"), ["x"])]
        self.assertNotIn(" open>", jv.render_blocks(g, row_fn=_row))
        self.assertIn(" open>", jv.render_blocks(g, row_fn=_row, expand=True))

    def test_active_time_is_shown_only_when_it_disagrees_with_the_span(self):
        same = jv.block_stats(_B("09:00", "10:00"))
        differs = jv.block_stats(_B("09:00", "10:00", active_sec=600))
        self.assertNotIn("active", [label for _, label in same])
        self.assertIn("active", [label for _, label in differs])

    def test_a_long_span_with_no_measured_session_says_so(self):
        # 381 files across an hour nobody was recorded for is an agent, and it
        # must not render identically to an hour someone spent.
        stats = jv.block_stats(_B("09:00", "10:00", active_sec=0, files=381))
        self.assertIn("no session", [text for text, _ in stats])

    def test_a_commit_sized_block_is_not_captioned(self):
        stats = jv.block_stats(_B("09:00", "09:02", active_sec=0, commits=1))
        self.assertNotIn("no session", [text for text, _ in stats])

    def test_an_away_block_is_not_captioned_either(self):
        # Away has no session by definition; saying so is not information.
        stats = jv.block_stats(_B("09:00", "15:00", kind="idle", active_sec=0))
        self.assertNotIn("no session", [text for text, _ in stats])

    def test_zero_counts_are_left_off_and_ones_are_singular(self):
        stats = jv.block_stats(_B("09:00", "10:00", files=1, commits=2))
        self.assertEqual(stats[1:], [("1", "file"), ("2", "commits")])


class ExcludedBucket(unittest.TestCase):
    def _page(self, n, **kw):
        return jv.render_day_shape(
            _F([_G(_B("09:00", "10:00"), ["real"])], [f"e{i}" for i in range(n)]),
            row_fn=_row, base_day=DAY, **kw)

    def test_what_is_left_out_is_shown_and_labelled(self):
        h = self._page(3)
        self.assertIn("not part of the day", h)
        self.assertIn("e0", h)

    def test_a_gradle_day_is_capped_rather_than_rendering_three_megabytes(self):
        h = self._page(jv.EXCLUDED_ROW_CAP + 500)
        self.assertLess(h.count("class='row'"), jv.EXCLUDED_ROW_CAP + 100)
        self.assertIn(f"and 500 more", h)

    def test_the_cap_links_out_to_the_raw_list_that_holds_them_all(self):
        h = self._page(jv.EXCLUDED_ROW_CAP + 1, raw_href="/timeline?raw=1")
        self.assertIn("/timeline?raw=1", h)
        self.assertIn("see them all", h)

    def test_the_headline_count_is_everything_not_just_what_is_drawn(self):
        self.assertIn(f"<b>{jv.EXCLUDED_ROW_CAP + 500}</b>",
                      self._page(jv.EXCLUDED_ROW_CAP + 500))

    def test_a_day_with_nothing_at_all_says_so(self):
        h = jv.render_day_shape(_F(), row_fn=_row, base_day=DAY)
        self.assertIn("No captured events", h)


class InjectionSafety(unittest.TestCase):
    def _assert_clean(self, html_out):
        self.assertNotIn("<script", html_out)
        self.assertNotIn("<img", html_out)
        self.assertNotIn("onerror=alert(1)>", html_out)
        self.assertIn("&lt;", html_out)

    def test_a_hostile_day_heading_is_escaped(self):
        self._assert_clean(jv.render_day_page(f"## 2026-06-25 {EVIL}\n- body\n"))

    def test_a_hostile_file_name_is_escaped(self):
        self._assert_clean(jv.render_files_section([f"- {EVIL}.py"]))

    def test_a_hostile_file_digest_is_escaped(self):
        self._assert_clean(jv.render_files_section([f"- a.py (+1/-0: {EVIL}; code)"]))

    def test_a_hostile_folder_name_is_escaped(self):
        self._assert_clean(jv.render_files_section([f"- {EVIL}/a.py"]))

    def test_a_hostile_stat_value_is_escaped(self):
        self._assert_clean(jv.render_day_page(
            f"## 2026-06-25\n### Time by activity\n- {EVIL}: 3h\n"))

    def test_a_hostile_project_name_is_escaped(self):
        self._assert_clean(jv.render_summary_page(f"## {EVIL}\n\n## 2026-07-07\n- x\n"))

    def test_a_hostile_overview_heading_is_escaped(self):
        self._assert_clean(jv.render_overview(f"# {EVIL}\n\n## {EVIL}\n\ntext\n"))

    def test_a_hostile_project_name_is_escaped_on_a_block_row(self):
        self._assert_clean(jv.render_blocks(
            [_G(_B("09:00", "10:00", project_id="p"), ["x"])],
            row_fn=_row, names={"p": EVIL}))

    def test_a_hostile_project_name_is_escaped_inside_the_bar_tooltip(self):
        # The bar's title= attribute is the one place text lands in an attribute.
        r = jv.build_ribbon([_B("09:00", "10:00", project_id="p")], base_day=DAY)
        h = jv.render_ribbon(r, names={"p": '" onmouseover=alert(1) x="'})
        # The payload survives as *text*; what it must not do is close the quote.
        self.assertIn("&quot; onmouseover=alert(1) x=&quot;", h)
        self.assertNotIn('" onmouseover=', h)

    def test_a_hostile_raw_href_cannot_break_out_of_the_link(self):
        h = jv.render_day_shape(_F([], ["a"] * (jv.EXCLUDED_ROW_CAP + 1)),
                                row_fn=_row, base_day=DAY,
                                raw_href='/x"><script>alert(1)</script>')
        self.assertNotIn("<script", h)
        self.assertIn("&quot;", h)

    def test_a_hostile_base_url_cannot_break_out_of_the_href(self):
        h = jv.render_day_page(ARCHIVE_MD, base='/a"><script>alert(1)</script>')
        self.assertNotIn("<script", h)
        self.assertIn("&quot;", h)


# --------------------------------------------------------------------------- #
# The archive side: rel_to is opt-in and byte-identical when omitted.
# --------------------------------------------------------------------------- #
def _file_event(path, eid):
    return NormalizedEvent.from_dict({
        "event_id": eid, "type": FILE_CHANGE,
        "ts_wall": "2026-07-12T10:00:00+00:00",
        "source": {"kind": "local", "adapter": "fs_git"},
        "payload": {"path": path, "action": "modified"},
    })


ROOT = "~\\Desktop\\naor_projects\\smart-activity-logger"


class ArchiveRelativePaths(unittest.TestCase):
    def setUp(self):
        self.events = [
            _file_event(ROOT + "\\throughlog\\privacy\\gate.py", "e1"),
            _file_event(ROOT + "\\tests\\gate.py", "e2"),
            _file_event(ROOT + "\\throughlog\\server.py", "e3"),
        ]

    def test_without_rel_to_the_output_is_byte_identical_to_basenames(self):
        # The exact string every archive already on disk was written with.
        self.assertEqual(
            build_archive_section("2026-07-12", self.events),
            "---\n## 2026-07-12\n\n### Files changed\n"
            "- gate.py\n- server.py\n\n---\n",
        )

    def test_rel_to_emits_the_project_relative_path(self):
        out = build_archive_section("2026-07-12", self.events, rel_to=(ROOT,))
        self.assertIn("- throughlog/privacy/gate.py\n", out)
        self.assertIn("- tests/gate.py\n", out)
        self.assertIn("- throughlog/server.py\n", out)

    def test_two_same_named_files_no_longer_collapse_into_one(self):
        without = build_archive_section("2026-07-12", self.events)
        with_ = build_archive_section("2026-07-12", self.events, rel_to=(ROOT,))
        self.assertEqual(without.count("gate.py"), 1)     # the bug
        self.assertEqual(with_.count("gate.py"), 2)       # the fix

    def test_a_path_outside_every_root_falls_back_to_its_basename(self):
        out = build_archive_section(
            "2026-07-12", [_file_event("~\\elsewhere\\other.py", "e9")],
            rel_to=(ROOT,))
        self.assertIn("- other.py\n", out)

    def test_empty_roots_behave_exactly_like_no_rel_to(self):
        self.assertEqual(build_archive_section("2026-07-12", self.events, rel_to=()),
                         build_archive_section("2026-07-12", self.events))

    def test_the_rendered_archive_groups_by_folder(self):
        md = build_archive_section("2026-07-12", self.events, rel_to=(ROOT,))
        day = jv.parse_sections(md)[0]
        groups = jv.group_files(jv.parse_file_lines(day.child("Files changed").lines))
        # Equal counts fall back to alphabetical, so the order is stable.
        self.assertEqual([(g.label, g.count) for g in groups],
                         [("tests", 1), ("throughlog", 1), ("throughlog/privacy", 1)])


class ProjectRoots(unittest.TestCase):
    def test_both_the_raw_and_home_normalized_forms_are_returned(self):
        # projects.json holds what the user typed; a gated event holds what
        # normalize_home_paths wrote. A prefix match needs both.
        home = os.path.expanduser("~")
        roots = project_roots({"signals": {"paths": [os.path.join(home, "dev", "app")]}})
        self.assertIn(os.path.join(home, "dev", "app"), roots)
        self.assertTrue(any(r.startswith("~") for r in roots), roots)

    def test_a_path_outside_home_yields_one_root(self):
        self.assertEqual(project_roots({"signals": {"paths": ["/srv/app"]}}),
                         ("/srv/app",))

    def test_a_project_without_paths_yields_nothing(self):
        self.assertEqual(project_roots(None), ())
        self.assertEqual(project_roots({}), ())
        self.assertEqual(project_roots({"signals": {"paths": ["", None]}}), ())

    def test_the_longest_matching_root_wins(self):
        roots = ("/srv", "/srv/app")
        from throughlog.synthesize import _rel_display
        self.assertEqual(_rel_display("/srv/app/pkg/x.py", roots), "pkg/x.py")



# --------------------------------------------------------------------------- #
# The board: what `/` shows instead of prose
# --------------------------------------------------------------------------- #
class _SB:                       # a shape's block, duck-typed
    def __init__(self, pid, active):
        self.project_id, self.active_sec = pid, active


class _SS:                       # a day shape, duck-typed
    def __init__(self, date, blocks):
        self.date, self.blocks = date, blocks


class OpenThreads(unittest.TestCase):
    MD = ("# Checkout\n\n**Status:** active\n\n## Current State\nShipping.\n\n"
          "## Ongoing Threads\n- **Refunds** needs the API contract\n"
          "- Flaky test in `test_pay.py`\n- A third thing\n- A fourth thing\n\n"
          "## Notes\n- not a thread\n")

    def test_it_reads_the_threads_and_stops_at_the_next_heading(self):
        got = jv.parse_threads(self.MD)
        self.assertEqual(got[0], "Refunds needs the API contract")
        self.assertNotIn("not a thread", " ".join(got))

    def test_emphasis_and_code_ticks_come_out_as_plain_text(self):
        # These land in a card as one line each, so they are text, not markdown.
        self.assertIn("Flaky test in test_pay.py", jv.parse_threads(self.MD))

    def test_a_card_shows_three_not_nine(self):
        self.assertEqual(len(jv.parse_threads(self.MD)), 3)

    def test_other_headings_for_the_same_idea_resolve(self):
        for head in ("## Open Threads", "## Next Steps", "## In flight now"):
            self.assertEqual(jv.parse_threads(f"{head}\n- a thing\n"), ["a thing"])

    def test_a_document_without_them_returns_nothing_rather_than_a_guess(self):
        # An overview synthesized without an LLM has no such section, and an
        # invented "thread" is worse than an empty card.
        self.assertEqual(jv.parse_threads("# P\n\n## Current State\n- did stuff\n"), [])
        self.assertEqual(jv.parse_threads(""), [])


class WeekTime(unittest.TestCase):
    def test_a_project_day_is_the_sum_of_its_blocks(self):
        per = jv.project_day_seconds([_SS("2026-08-08", [_SB("a", 600), _SB("a", 300)])])
        self.assertEqual(per, {"a": {"2026-08-08": 900}})

    def test_time_with_no_project_is_not_a_project_called_blank(self):
        # Idle, machine runs and private stretches carry no project id.
        per = jv.project_day_seconds([_SS("2026-08-08", [_SB(None, 7200), _SB("", 60)])])
        self.assertEqual(per, {})

    def test_it_sums_active_seconds_not_spans(self):
        # A block's span closes over gaps and blocks may overlap, so the span is
        # the one of the two that cannot be added up.
        b = _SB("a", 600)
        b.duration_sec = 99999
        self.assertEqual(jv.project_day_seconds([_SS("2026-08-08", [b])]),
                         {"a": {"2026-08-08": 600}})

    def test_nothing_measured_is_an_empty_map_not_a_zero_row(self):
        self.assertEqual(jv.project_day_seconds([]), {})


class Sparkline(unittest.TestCase):
    def test_it_draws_one_bar_per_day(self):
        svg = jv.render_sparkline([0, 60, 3600, 0, 1800, 0, 0])
        self.assertEqual(svg.count("<rect"), 7)

    def test_a_short_day_still_shows_and_an_empty_one_does_not(self):
        # The days you did *something* are the signal; a 60s day against an 8h
        # peak rounds to nothing without a floor.
        svg = jv.render_sparkline([60, 28800])
        heights = [float(h) for h in re.findall(r'height="([\d.]+)"', svg)]
        self.assertGreaterEqual(heights[0], 2.0)
        self.assertEqual(jv.render_sparkline([0, 0]).count('height="0.0"'), 2)

    def test_no_days_draws_nothing_rather_than_an_empty_frame(self):
        self.assertEqual(jv.render_sparkline([]), "")

    def test_a_hostile_day_label_cannot_escape_the_tooltip(self):
        svg = jv.render_sparkline([60], ['"><script>alert(1)</script>'])
        self.assertNotIn("<script>", svg)
        self.assertIn("&lt;script&gt;", svg)


class BoardCards(unittest.TestCase):
    def _card(self, **kw):
        kw.setdefault("pid", "checkout")
        kw.setdefault("name", "Checkout")
        return jv.BoardCard(**kw)

    def test_a_card_leads_with_the_time_and_the_threads(self):
        h = jv.render_board([self._card(threads=("Refunds pending",),
                                       week=(0, 3600, 1800),
                                       day_labels=("a", "b", "c"))])
        self.assertIn("1h30m", h)          # 3600 + 1800
        self.assertIn("Refunds pending", h)
        self.assertIn("<svg", h)

    def test_the_buttons_are_only_offered_for_files_that_exist(self):
        h = jv.render_board([self._card(has_entries=True)])
        self.assertIn('href="/entries/checkout"', h)
        self.assertNotIn('href="/archive/checkout"', h)

    def test_it_says_unmeasured_rather_than_drawing_a_flat_week(self):
        # An unmeasured week and a week spent elsewhere look identical, and only
        # one of them means the tool has nothing to show yet.
        h = jv.render_board([self._card()], measured=False)
        self.assertIn("No day shape written yet", h)
        self.assertNotIn("<svg", h)
        h2 = jv.render_board([self._card()], measured=True)
        self.assertIn("No time this week", h2)

    def test_a_project_with_no_threads_says_so_instead_of_inventing_one(self):
        self.assertIn("No open threads recorded", jv.render_board([self._card()]))

    def test_no_projects_at_all_points_at_the_command_that_makes_one(self):
        h = jv.render_board([])
        self.assertIn("cli init", h)

    def test_a_hostile_project_name_and_thread_are_escaped(self):
        h = jv.render_board([jv.BoardCard(pid='a"b', name="<img src=x>",
                                          threads=("<script>alert(1)</script>",))])
        self.assertNotIn("<img src=x>", h)
        self.assertNotIn("<script>", h)
        self.assertIn("&lt;img src=x&gt;", h)
        self.assertNotIn('href="/project/a"b"', h)


# --------------------------------------------------------------------------- #
# "Where you left off" — the panel above a project's prose
# --------------------------------------------------------------------------- #
_ARCHIVE = """# Archive

## 2026-07-10

### Sessions
- 09:14 — throughlog/gate.py - Cursor (1820s, PRODUCING) — fixing the gate
- 13:02 — System Idle Process (54000s, IDLE) — idle
- 15:40 — README.md - Cursor (600s, PRODUCING) — writing docs

### Files changed
- throughlog/gate.py (+34/-8: _post; code)
- throughlog/privacy/egress.py (+2/-0)
- README.md
- server.py.tmp.19992.27f0a4208a9d

## 2026-07-08

### Commits
- a1b2c3d4 tighten the allowlist
- 99ffee1a add a test

### Files changed
- throughlog/config.py

## 2026-07-02

### Narration
- chased the flaky test all afternoon

## 2026-06-30

### Files changed
- build/generated/R.java
- throughlog/server.py
"""

_OVERVIEW = """# Checkout

**Status:** active

## Ongoing Threads
- refunds still double-charge on retry
- the gate drops agent reports

## Next Steps
- ship the retry fix
"""


class LeftOffCore(unittest.TestCase):
    def test_the_longest_session_names_the_day(self):
        # The 15-hour idle run is longer than either, and is not the day.
        days = jv.recent_days(_ARCHIVE)
        self.assertEqual(days[0].day, date(2026, 7, 10))
        self.assertIn("fixing the gate", days[0].headline)
        self.assertIn("throughlog/gate.py", days[0].headline)

    def test_the_machine_is_not_in_the_hours(self):
        # 1820 + 600, not 1820 + 600 + 54000.
        self.assertEqual(jv.recent_days(_ARCHIVE)[0].active_sec, 2420)

    def test_a_day_of_commits_is_named_by_its_first_commit(self):
        day = jv.recent_days(_ARCHIVE)[1]
        self.assertEqual(day.headline, "tighten the allowlist")

    def test_the_sha_is_dropped_from_the_headline(self):
        self.assertNotIn("a1b2c3d4", jv.recent_days(_ARCHIVE)[1].headline)

    def test_a_day_with_only_a_note_is_named_by_the_note(self):
        self.assertEqual(jv.recent_days(_ARCHIVE)[2].headline,
                         "chased the flaky test all afternoon")

    def test_a_day_of_nothing_but_saves_names_the_area_it_touched(self):
        # The weakest rung, and still better than a blank line: the day happened.
        self.assertEqual(jv.recent_days(_ARCHIVE)[3].headline,
                         "work in throughlog")

    def test_a_day_that_reaches_no_rung_says_nothing_rather_than_guessing(self):
        self.assertEqual(jv.recent_days("## 2026-07-10\n\n### Clipboard captures: 2\n"
                                        )[0].headline, "")

    def test_the_satellite_tail_is_cut_from_the_headline(self):
        # `producing — also: Unknown, Windows PowerShell, …` is every other window
        # the session glimpsed; in one line it crowds out the actual work.
        md = ("## 2026-07-10\n\n### Sessions\n"
              "- 11:14 — Claude (545s, PRODUCING) — producing — also: Unknown, "
              "Windows PowerShell, checkout\n")
        self.assertEqual(jv.recent_days(md)[0].headline, "Claude — producing")

    def test_days_come_back_newest_first_however_the_archive_was_appended(self):
        md = "## 2026-06-01\n\n### Narration\n- old\n\n## 2026-07-20\n\n### Narration\n- new\n"
        self.assertEqual([d.headline for d in jv.recent_days(md)], ["new", "old"])

    def test_only_the_asked_for_number_of_days_comes_back(self):
        self.assertEqual(len(jv.recent_days(_ARCHIVE, 2)), 2)

    def test_a_day_still_carries_its_at_a_glance_chips(self):
        self.assertIn(("2", "sessions"), jv.recent_days(_ARCHIVE)[0].stats)

    def test_an_empty_archive_is_no_days_not_an_exception(self):
        self.assertEqual(jv.recent_days(""), [])


class TouchedAreas(unittest.TestCase):
    def test_folders_when_the_archive_carries_them(self):
        areas = dict(jv.touched_areas(_ARCHIVE))
        self.assertEqual(areas["throughlog"], 3)   # gate.py, config.py, server.py
        self.assertEqual(areas["throughlog/privacy"], 1)

    def test_transient_saves_are_not_an_area(self):
        self.assertNotIn("server.py.tmp", "".join(
            k for k, _ in jv.touched_areas(_ARCHIVE)))

    def test_build_output_is_not_an_area(self):
        # It is where the compiler was, not where you were.
        self.assertNotIn("build/generated", dict(jv.touched_areas(_ARCHIVE)))

    def test_a_legacy_archive_of_bare_basenames_falls_back_to_extensions(self):
        # The question still gets an answer, in the coarser terms the data
        # supports — which is the whole reason `group_files` has an "auto" mode.
        md = "## 2026-07-10\n\n### Files changed\n- gate.py\n- egress.py\n- notes.md\n"
        self.assertEqual(jv.touched_areas(md), [("Python", 2), ("Markdown", 1)])

    def test_only_the_recent_window_counts(self):
        self.assertNotIn("throughlog", dict(jv.touched_areas(_ARCHIVE, days=0)))

    def test_no_files_anywhere_is_an_empty_list(self):
        self.assertEqual(jv.touched_areas("## 2026-07-10\n"), [])


class LeftOffPanel(unittest.TestCase):
    def test_open_threads_and_next_steps_stay_apart_on_the_page(self):
        # The board card falls back from one to the other because it has room for
        # one list; a page has room for both, and they are different answers.
        lo = jv.build_leftoff(_ARCHIVE, _OVERVIEW)
        self.assertIn("the gate drops agent reports", lo.threads)
        self.assertEqual(lo.next_steps, ("ship the retry fix",))
        self.assertNotIn("ship the retry fix", lo.threads)

    def test_an_overview_with_only_next_steps_does_not_double_print_them(self):
        lo = jv.build_leftoff("", "## Next Steps\n- ship it\n")
        self.assertEqual(lo.threads, ())
        self.assertEqual(lo.next_steps, ("ship it",))

    def test_the_panel_renders_the_days_the_areas_and_both_lists(self):
        h = jv.render_leftoff(jv.build_leftoff(_ARCHIVE, _OVERVIEW))
        self.assertIn("Where you left off", h)
        self.assertIn("Fri Jul 10", h)
        self.assertIn("40m", h)                       # 2420s
        self.assertIn("fixing the gate", h)
        self.assertIn("throughlog/privacy", h)
        self.assertIn("Open threads", h)
        self.assertIn("Next steps", h)
        self.assertIn("Recently touched", h)

    def test_nothing_to_say_is_no_panel_rather_than_an_empty_one(self):
        # An empty panel is a promise the page cannot keep, and the prose below
        # it is still a perfectly good project page.
        self.assertEqual(jv.render_leftoff(jv.build_leftoff("", "")), "")

    def test_a_project_with_only_prose_still_gets_its_threads(self):
        h = jv.render_leftoff(jv.build_leftoff("", _OVERVIEW))
        self.assertIn("refunds still double-charge", h)
        self.assertNotIn("lo-days", h)

    def test_nothing_reaches_the_page_unescaped(self):
        md = ("## 2026-07-10\n\n### Narration\n- <script>alert(1)</script>\n\n"
              "### Files changed\n- <img src=x>/a.py\n")
        h = jv.render_leftoff(jv.build_leftoff(md, "## Open Threads\n- <b>x</b>\n"))
        self.assertNotIn("<script>", h)
        self.assertNotIn("<img src=x>", h)
        self.assertNotIn("<b>x</b>", h)
        self.assertIn("&lt;script&gt;", h)


class SessionParts(unittest.TestCase):
    def test_the_three_fields_of_a_session_bullet(self):
        anchor, secs, intent = jv.session_parts(
            "- 09:14 — throughlog/gate.py - Cursor (1820s, PRODUCING) — fixing the gate")
        self.assertEqual(anchor, "throughlog/gate.py - Cursor")
        self.assertEqual(secs, 1820)
        self.assertEqual(intent, "fixing the gate")

    def test_a_bullet_with_no_intent_keeps_the_rest(self):
        self.assertEqual(jv.session_parts("- 09:14 — Claude (545s, PRODUCING)"),
                         ("Claude", 545, ""))

    def test_a_line_from_an_older_writer_costs_a_field_not_an_exception(self):
        self.assertEqual(jv.session_parts("- something else entirely"), ("", 0, ""))

if __name__ == "__main__":
    unittest.main()
