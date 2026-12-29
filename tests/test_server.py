import http.client
import json
import os
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from throughlog import blocks, server
from throughlog.schema import make_event, FOCUS_SESSION, DEEP_WORK, GIT_COMMIT, FILE_CHANGE


# --------------------------------------------------------------------------- #
# md_to_html — pure renderer (escaping + the journal subset)
# --------------------------------------------------------------------------- #
class MarkdownRenderer(unittest.TestCase):
    def test_escapes_html_to_prevent_injection(self):
        out = server.md_to_html("a <script>alert(1)</script> & b")
        self.assertNotIn("<script>", out)
        self.assertIn("&lt;script&gt;", out)
        self.assertIn("&amp;", out)

    def test_headings(self):
        out = server.md_to_html("# Title\n## Sub\n### Deep")
        self.assertIn("<h1>Title</h1>", out)
        self.assertIn("<h2>Sub</h2>", out)
        self.assertIn("<h3>Deep</h3>", out)

    def test_bullets_dash_and_unicode_bullet(self):
        out = server.md_to_html("- one\n• two\n* three")
        self.assertEqual(out.count("<ul>"), 1)        # consecutive items, one list
        self.assertEqual(out.count("</ul>"), 1)
        self.assertEqual(out.count("<li>"), 3)
        self.assertIn("<li>one</li>", out)
        self.assertIn("<li>two</li>", out)

    def test_bold_and_inline_code(self):
        out = server.md_to_html("**Status:** active and `code.py`")
        self.assertIn("<strong>Status:</strong>", out)
        self.assertIn("<code>code.py</code>", out)

    def test_horizontal_rule(self):
        out = server.md_to_html("a\n\n---\n\nb")
        self.assertIn("<hr>", out)

    def test_paragraphs_separated_by_blank_lines(self):
        out = server.md_to_html("line one\n\nline two")
        self.assertEqual(out.count("<p>"), 2)


# --------------------------------------------------------------------------- #
# status_badge — live / paused / offline / not-running
# --------------------------------------------------------------------------- #
class DiffRendering(unittest.TestCase):
    """read_diff verifies the content hash; timeline_html renders a collapsed,
    injection-safe <details> diff only when a valid diff_ref resolves."""

    def _write_diff(self, data_dir: Path, body: str) -> str:
        import hashlib
        ref = hashlib.sha256(body.encode("utf-8")).hexdigest()
        d = data_dir / "diffs"
        d.mkdir(parents=True, exist_ok=True)
        (d / f"{ref}.patch").write_text(body, encoding="utf-8")
        return ref

    def test_read_diff_roundtrip_and_missing(self):
        with tempfile.TemporaryDirectory() as d:
            dd = Path(d)
            ref = self._write_diff(dd, "+ok line\n")
            self.assertEqual(server.read_diff(dd, ref), "+ok line\n")
            self.assertEqual(server.read_diff(dd, "deadbeef" * 8), "")  # missing
            self.assertEqual(server.read_diff(dd, "not-a-hash"), "")    # malformed ref

    def test_read_diff_rejects_tampered_sidecar(self):
        with tempfile.TemporaryDirectory() as d:
            dd = Path(d)
            ref = self._write_diff(dd, "+original\n")
            (dd / "diffs" / f"{ref}.patch").write_text("+TAMPERED\n", encoding="utf-8")
            self.assertEqual(server.read_diff(dd, ref), "")            # hash mismatch

    def test_timeline_renders_escaped_diff(self):
        with tempfile.TemporaryDirectory() as d:
            dd = Path(d)
            body = '+evil = "<script>alert(1)</script>"\n'
            ref = self._write_diff(dd, body)
            ev = make_event(FILE_CHANGE, kind="fs", adapter="fs_git",
                            payload={"path": "throughlog/app.py", "diff_ref": ref})
            out = server.timeline_html([ev], dd)
            self.assertIn("<details", out)
            self.assertNotIn("<script>alert(1)</script>", out)        # escaped
            self.assertIn("&lt;script&gt;", out)

    def test_timeline_without_data_dir_has_no_diff(self):
        ev = make_event(FILE_CHANGE, kind="fs", adapter="fs_git",
                        payload={"path": "x", "diff_ref": "a" * 64})
        self.assertNotIn("<details", server.timeline_html([ev]))


# --------------------------------------------------------------------------- #
# The Timeline day page � the driver half: which day, whose events.
# --------------------------------------------------------------------------- #
class TimelineDayPage(unittest.TestCase):
    def _store(self, d, *keys):
        ev = make_event(FOCUS_SESSION, kind="os", adapter="os_focus",
                        payload={"anchor": "gate.py", "process": "code.exe",
                                 "duration_sec": 1800},
                        ts_wall="2026-08-09T09:00:00+03:00")
        (d / "events").mkdir(parents=True, exist_ok=True)
        for k in keys:
            (d / "events" / f"{k}.jsonl").write_text(ev.to_json() + "\n",
                                                     encoding="utf-8")
        return d

    def test_only_eight_digit_day_files_are_days(self):
        with tempfile.TemporaryDirectory() as t:
            d = self._store(Path(t), "20260808", "20260809")
            (d / "events" / "notes.jsonl").write_text("{}\n", encoding="utf-8")
            (d / "events" / "2026080.jsonl").write_text("{}\n", encoding="utf-8")
            self.assertEqual(sorted(server.day_files(d)), ["20260808", "20260809"])

    def test_a_requested_day_that_was_captured_wins(self):
        self.assertEqual(
            server.resolve_day(["20260808", "20260809"], "20260808"), "20260808")

    def test_a_day_with_nothing_captured_falls_back_to_the_latest(self):
        # Opening the dashboard on a quiet Sunday should show the last real day,
        # not an empty page that reads as "the tool stopped working".
        self.assertEqual(
            server.resolve_day(["20260808", "20260809"], "20260810"), "20260809")

    def test_no_days_at_all_resolves_to_what_was_asked_for(self):
        self.assertEqual(server.resolve_day([], "20260810"), "20260810")

    def test_the_page_draws_a_ribbon_and_a_block(self):
        with tempfile.TemporaryDirectory() as t:
            d = self._store(Path(t), "20260809")
            out = server.day_shape_html(d, "20260809", ["20260809"], projects=[])
            self.assertIn('class="ribbon"', out)
            self.assertIn('class="bar k-work"', out)
            self.assertIn("30m", out)

    def test_it_links_to_the_raw_list_rather_than_replacing_it(self):
        with tempfile.TemporaryDirectory() as t:
            d = self._store(Path(t), "20260809")
            out = server.day_shape_html(d, "20260809", ["20260809"], projects=[])
            self.assertIn("raw=1", out)

    def test_a_day_with_no_file_renders_empty_instead_of_raising(self):
        with tempfile.TemporaryDirectory() as t:
            d = self._store(Path(t), "20260809")
            out = server.day_shape_html(d, "20260101", ["20260809"], projects=[])
            self.assertIn("No captured events", out)

    def test_the_raw_list_still_renders_every_row_flat(self):
        with tempfile.TemporaryDirectory() as t:
            d = self._store(Path(t), "20260809")
            evs = server.day_events(d, "20260809", [])
            self.assertEqual(len(evs), 1)
            self.assertNotIn('class="ribbon"', server.timeline_html(evs, d))


class PurgedDayStillDraws(unittest.TestCase):
    """Once retention ages `data/events/` out, `journal/shapes/` still has a day."""

    def _journal(self, root, *days):
        sdir = Path(root) / "shapes"
        sdir.mkdir(parents=True, exist_ok=True)
        for day in days:
            blk = blocks.Block(start="2026-08-08T09:00:00+00:00",
                               end="2026-08-08T10:00:00+00:00", duration_sec=3600,
                               active_sec=3600, kind="work", project_id="logger",
                               events=4)
            shape = blocks.DayShape(date=day, blocks=(blk,), machine_sec=3600)
            (sdir / f"{day}.json").write_text(json.dumps(shape.to_dict()),
                                              encoding="utf-8")
        return Path(root)

    def test_shape_days_are_named_the_way_the_store_names_days(self):
        with tempfile.TemporaryDirectory() as t:
            j = self._journal(t, "2026-08-08")
            self.assertEqual(server.shape_days(j), ["20260808"])

    def test_a_stray_file_in_the_shapes_folder_is_not_a_day(self):
        with tempfile.TemporaryDirectory() as t:
            j = self._journal(t, "2026-08-08")
            (j / "shapes" / "notes.json").write_text("{}", encoding="utf-8")
            self.assertEqual(server.shape_days(j), ["20260808"])

    def test_the_day_list_is_the_union_so_the_arrows_cross_the_boundary(self):
        # Without the union, "previous day" stops at the oldest raw file and the
        # saved shapes are unreachable — the same as not having kept them.
        with tempfile.TemporaryDirectory() as t:
            d, j = Path(t) / "data", Path(t) / "journal"
            TimelineDayPage()._store(d, "20260809")
            self._journal(j, "2026-08-08")
            self.assertEqual(server.all_days(d, j), ["20260808", "20260809"])

    def test_with_no_journal_the_day_list_is_just_the_raw_days(self):
        with tempfile.TemporaryDirectory() as t:
            d = TimelineDayPage()._store(Path(t), "20260809")
            self.assertEqual(server.all_days(d), ["20260809"])

    def test_a_purged_day_draws_its_ribbon_from_the_saved_shape(self):
        with tempfile.TemporaryDirectory() as t:
            d, j = Path(t) / "data", Path(t) / "journal"
            TimelineDayPage()._store(d, "20260809")
            self._journal(j, "2026-08-08")
            out = server.day_shape_html(d, "20260808", ["20260808", "20260809"],
                                        projects=[], journal_dir_path=j)
            self.assertIn('class="ribbon"', out)
            self.assertIn('class="bar k-work"', out)
            self.assertNotIn("No captured events", out)

    def test_it_says_the_rows_aged_out_rather_than_looking_broken(self):
        # A day thin because nothing was captured and a day thin because the
        # store aged out look identical; only one means the tool stopped working.
        with tempfile.TemporaryDirectory() as t:
            j = self._journal(Path(t) / "journal", "2026-08-08")
            out = server.day_shape_html(Path(t) / "data", "20260808", ["20260808"],
                                        projects=[], journal_dir_path=j)
            self.assertIn("from the saved shape", out)
            self.assertIn("Raw events aged out; the shape is kept.", out)

    def test_a_day_with_neither_rows_nor_a_shape_still_reads_as_empty(self):
        with tempfile.TemporaryDirectory() as t:
            j = self._journal(Path(t) / "journal", "2026-08-08")
            out = server.day_shape_html(Path(t) / "data", "20260101", ["20260808"],
                                        projects=[], journal_dir_path=j)
            self.assertIn("No captured events", out)


class ProjectLeftOff(unittest.TestCase):
    """The project page opens on where you left off, then the prose."""

    def _proj(self, root, *, archive="", overview="# Checkout\n\nSome prose.\n"):
        p = Path(root) / "journal" / "project_checkout"
        p.mkdir(parents=True, exist_ok=True)
        if archive:
            (p / "archive.md").write_text(archive, encoding="utf-8")
        (p / "overview.md").write_text(overview, encoding="utf-8")
        return Path(root) / "journal"

    def test_the_panel_comes_before_the_prose(self):
        # Order is the feature: the overview says what the project is, the panel
        # says what state you put it down in, and you read the second one first.
        with tempfile.TemporaryDirectory() as t:
            j = self._proj(t, archive=("## 2026-07-10\n\n### Narration\n"
                                       "- chased the flaky test\n"))
            h = server.project_html(j, "checkout")
            self.assertLess(h.index("Where you left off"), h.index("Some prose."))
            self.assertIn("chased the flaky test", h)

    def test_a_project_with_no_archive_still_renders_its_prose(self):
        with tempfile.TemporaryDirectory() as t:
            h = server.project_html(self._proj(t), "checkout")
            self.assertNotIn("Where you left off", h)
            self.assertIn("Some prose.", h)

    def test_the_threads_are_lifted_out_of_the_overview(self):
        with tempfile.TemporaryDirectory() as t:
            j = self._proj(t, overview=("# Checkout\n\nSome prose.\n\n"
                                        "## Ongoing Threads\n- refunds retry\n"))
            h = server.project_html(j, "checkout")
            self.assertIn("Open threads", h)
            self.assertIn("refunds retry", h)

    def test_the_jump_links_survive_the_new_panel(self):
        with tempfile.TemporaryDirectory() as t:
            j = self._proj(t, archive="## 2026-07-10\n")
            h = server.project_html(j, "checkout")
            self.assertIn('href="/archive/checkout"', h)

    def test_an_unreadable_archive_costs_the_panel_not_the_page(self):
        # A view must never be the thing that 500s a page whose prose is sitting
        # right there.
        with tempfile.TemporaryDirectory() as t:
            j = self._proj(t)
            boom = lambda *a, **k: (_ for _ in ()).throw(ValueError("boom"))
            with mock.patch.object(server.journal_view, "build_leftoff", boom):
                h = server.project_html(j, "checkout")
            self.assertIn("Some prose.", h)
            self.assertNotIn("Where you left off", h)


class BoardDriver(unittest.TestCase):
    """`/` reads the saved shapes first and folds a raw day only to cover the gap."""

    def _shape(self, journal, day, pid, secs):
        sdir = journal / "shapes"
        sdir.mkdir(parents=True, exist_ok=True)
        blk = blocks.Block(start=f"{day}T09:00:00+00:00", end=f"{day}T10:00:00+00:00",
                           duration_sec=secs, active_sec=secs, kind="work",
                           project_id=pid, events=3)
        (sdir / f"{day}.json").write_text(
            json.dumps(blocks.DayShape(date=day, blocks=(blk,)).to_dict()),
            encoding="utf-8")

    def test_the_axis_is_seven_calendar_days_ending_today(self):
        # Calendar days, not "days that have a file": that is what makes a gap in
        # the sparkline mean nothing happened rather than nothing was written.
        got = server.recent_day_labels("2026-08-09")
        self.assertEqual(len(got), 7)
        self.assertEqual(got[0], "2026-08-03")
        self.assertEqual(got[-1], "2026-08-09")

    def test_a_junk_date_falls_back_to_now_rather_than_raising(self):
        self.assertEqual(len(server.recent_day_labels("not a date")), 7)

    def test_a_saved_shape_is_used_without_touching_the_raw_day(self):
        with tempfile.TemporaryDirectory() as t:
            j = Path(t) / "journal"
            self._shape(j, "2026-08-08", "logger", 1800)
            got = server.week_shapes(Path(t) / "nodata", j, ["2026-08-08"], [])
            self.assertEqual(len(got), 1)
            self.assertEqual(got[0].blocks[0].project_id, "logger")

    def test_a_day_with_no_shape_yet_is_folded_from_the_raw_store(self):
        # The read-through that covers the days between the last synthesis and
        # now; it shrinks to nothing as the nightly run writes them.
        with tempfile.TemporaryDirectory() as t:
            d = TimelineDayPage()._store(Path(t) / "data", "20260809")
            got = server.week_shapes(d, Path(t) / "journal", ["2026-08-09"], [])
            self.assertEqual(len(got), 1)
            self.assertTrue(got[0].blocks)

    def test_a_day_with_neither_contributes_nothing(self):
        with tempfile.TemporaryDirectory() as t:
            self.assertEqual(
                server.week_shapes(Path(t) / "d", Path(t) / "j", ["2026-01-01"], []), [])

    def test_the_card_totals_the_week_and_names_the_project(self):
        with tempfile.TemporaryDirectory() as t:
            j = Path(t) / "journal"
            (j / "project_logger").mkdir(parents=True)
            (j / "project_logger" / "overview.md").write_text(
                "## Ongoing Threads\n- finish the board\n", encoding="utf-8")
            self._shape(j, "2026-08-08", "logger", 1800)
            self._shape(j, "2026-08-09", "logger", 1800)
            h = server.board_html(j, [("logger", "ThroughLog")],
                                  data_dir_path=Path(t) / "nodata",
                                  today="2026-08-09")
            self.assertIn("ThroughLog", h)
            self.assertIn("1h", h)                 # 1800 + 1800
            self.assertIn("finish the board", h)

    def test_a_week_with_no_shape_anywhere_says_so(self):
        with tempfile.TemporaryDirectory() as t:
            j = Path(t) / "journal"
            (j / "project_logger").mkdir(parents=True)
            h = server.board_html(j, [("logger", "ThroughLog")],
                                  data_dir_path=Path(t) / "nodata",
                                  today="2026-08-09")
            self.assertIn("No day shape written yet", h)

    def test_no_projects_is_the_first_run_message_not_an_empty_board(self):
        with tempfile.TemporaryDirectory() as t:
            self.assertIn("synthesize --replay",
                          server.board_html(Path(t), [], today="2026-08-09"))


class StatusBadge(unittest.TestCase):
    def _now(self):
        return datetime(2026, 6, 24, 12, 0, 0, tzinfo=timezone.utc)

    def test_none_is_not_running(self):
        self.assertEqual(server.status_badge(None)[0], "off")

    def test_fresh_alive_is_recording(self):
        hb = (self._now() - timedelta(seconds=5)).isoformat()
        cls, label = server.status_badge({"alive": True, "heartbeat": hb}, now=self._now())
        self.assertEqual(cls, "live")
        self.assertEqual(label, "Recording")

    def test_paused(self):
        hb = (self._now() - timedelta(seconds=5)).isoformat()
        cls, _ = server.status_badge({"alive": True, "paused": True, "heartbeat": hb},
                                     now=self._now())
        self.assertEqual(cls, "paused")

    def test_stale_heartbeat_is_offline(self):
        hb = (self._now() - timedelta(minutes=10)).isoformat()
        cls, _ = server.status_badge({"alive": True, "heartbeat": hb}, now=self._now())
        self.assertEqual(cls, "off")


# --------------------------------------------------------------------------- #
# End-to-end HTTP smoke (in-process, ephemeral port, fully offline)
# --------------------------------------------------------------------------- #
class HttpSmoke(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="sal_server_test_"))
        journal_root = cls.tmp / "journal"
        pdir = journal_root / "project_demo"
        pdir.mkdir(parents=True)
        (pdir / "overview.md").write_text(
            "# Demo Project\n**Status:** active\n\n## Current State\n"
            "Wrote the dashboard and verified <it> renders.\n", encoding="utf-8")
        (pdir / "archive.md").write_text("---\n## 2026-06-24\n### Sessions\n- 10:00 — work\n",
                                         encoding="utf-8")
        (journal_root / "executive_summary.md").write_text(
            "# Executive Summary\n\nShipped the dashboard.\n", encoding="utf-8")
        (journal_root / "daily.md").write_text("## 2026-06-24\n\n**demo** — built the UI\n",
                                          encoding="utf-8")

        data = cls.tmp / "data"
        events = data / "events"
        events.mkdir(parents=True)
        evs = [
            make_event(FOCUS_SESSION, kind="os", adapter="os_focus",
                       payload={"anchor": "editor", "duration_sec": 600},
                       ts_wall="2026-06-24T10:00:00+00:00"),
            make_event(GIT_COMMIT, kind="vcs", adapter="fs_git",
                       payload={"repo": "demo", "message": "feat: dashboard"},
                       ts_wall="2026-06-24T11:00:00+00:00"),
        ]
        (events / "20260624.jsonl").write_text(
            "\n".join(e.to_json() for e in evs) + "\n", encoding="utf-8")

        cls.httpd = server.make_server(
            "127.0.0.1", 0, journal_dir=journal_root, data_dir_path=data,
            registry={"demo": "Demo Project"})
        cls.port = cls.httpd.server_address[1]
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        import shutil
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def _get(self, path):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.request("GET", path)
        resp = conn.getresponse()
        body = resp.read().decode("utf-8")
        conn.close()
        return resp.status, body

    def test_the_home_page_is_a_board_of_projects(self):
        status, body = self._get("/")
        self.assertEqual(status, 200)
        self.assertIn("Demo Project", body)
        self.assertIn('href="/project/demo"', body)

    def test_the_home_page_links_to_the_prose_instead_of_printing_it(self):
        # `/` is a launchpad; the executive summary and the daily feed are the
        # things you read deliberately, and they moved to /summaries whole.
        _, home = self._get("/")
        self.assertNotIn("Shipped the dashboard.", home)
        self.assertIn('href="/summaries"', home)
        _, sums = self._get("/summaries")
        self.assertIn("Shipped the dashboard.", sums)
        self.assertIn("built the UI", sums)

    def test_project_page_renders_overview_and_escapes(self):
        status, body = self._get("/project/demo")
        self.assertEqual(status, 200)
        self.assertIn("Current State", body)
        self.assertNotIn("<it>", body)            # escaped, not a live tag
        self.assertIn("&lt;it&gt;", body)
        self.assertIn('href="/archive/demo"', body)

    def test_timeline_uses_day_file(self):
        status, body = self._get("/timeline?date=20260624")
        self.assertEqual(status, 200)
        self.assertIn("feat: dashboard", body)
        self.assertIn("2 events", body)

    def test_api_status_is_json(self):
        status, body = self._get("/api/status")
        self.assertEqual(status, 200)
        import json
        self.assertIsInstance(json.loads(body), dict)   # no status file => {}

    def test_unknown_path_404(self):
        status, _ = self._get("/nope")
        self.assertEqual(status, 404)


# --------------------------------------------------------------------------- #
# Time-per-project chart (pure, deterministic)
# --------------------------------------------------------------------------- #
class ProjectChart(unittest.TestCase):
    # A project path NOT under $HOME so home-normalization leaves it unchanged and
    # the (ungated) event path matches it exactly in this pure unit test.
    PROJ = {"id": "p1", "name": "Proj One", "status": "active",
            "signals": {"paths": ["/work/proj"], "keywords": [], "git_remotes": [],
                        "jira_prefixes": [], "apps": [], "domains": [],
                        "window_patterns": []}}

    def _focus(self, dur, f):
        return make_event(FOCUS_SESSION, kind="os", adapter="os_focus",
                          payload={"anchor": "editor", "duration_sec": dur,
                                   "active_file": f})

    def test_durations_sum_per_project(self):
        evs = [self._focus(1200, "/work/proj/a.py"),
               make_event(DEEP_WORK, kind="os", adapter="os_focus",
                          payload={"duration_sec": 600, "active_file": "/work/proj/b.py"})]
        rows = server.project_durations(evs, [self.PROJ])
        self.assertEqual(rows, [("Proj One", 1800)])

    def test_unattributed_events_excluded(self):
        rows = server.project_durations([self._focus(900, "/elsewhere/x.py")], [self.PROJ])
        self.assertEqual(rows, [])

    def test_svg_is_escaped_and_clamped(self):
        evil = {**self.PROJ, "name": "<script>x</script>"}
        rows = server.project_durations([self._focus(60, "/work/proj/a.py")], [evil])
        svg = server.project_time_svg(rows)
        self.assertTrue(svg.startswith("<svg"))
        self.assertNotIn("<script>x</script>", svg)
        self.assertIn("&lt;script&gt;", svg)

    def test_empty_rows_degrade(self):
        self.assertIn("No tracked", server.project_time_svg([]))

    def test_fmt_dur(self):
        self.assertEqual(server._fmt_dur(40 * 60), "40m")
        self.assertEqual(server._fmt_dur(95 * 60), "1h35m")


# --------------------------------------------------------------------------- #
# CSRF guard (pure)
# --------------------------------------------------------------------------- #
class CsrfGuard(unittest.TestCase):
    def test_valid_token_no_origin(self):
        ok = server.csrf_ok({"Host": "127.0.0.1:8799"}, {"_token": ["t"]}, "t")
        self.assertTrue(ok)

    def test_missing_or_wrong_token(self):
        self.assertFalse(server.csrf_ok({}, {}, "t"))
        self.assertFalse(server.csrf_ok({}, {"_token": ["wrong"]}, "t"))

    def test_matching_origin_passes(self):
        h = {"Host": "127.0.0.1:8799", "Origin": "http://127.0.0.1:8799"}
        self.assertTrue(server.csrf_ok(h, {"_token": ["t"]}, "t"))

    def test_foreign_origin_rejected(self):
        h = {"Host": "127.0.0.1:8799", "Origin": "http://evil.example"}
        self.assertFalse(server.csrf_ok(h, {"_token": ["t"]}, "t"))


# --------------------------------------------------------------------------- #
# Automation card — pure render (autostart + nightly synthesis toggles)
# --------------------------------------------------------------------------- #
class AutomationSettings(unittest.TestCase):
    def test_off_shows_turn_on_controls(self):
        out = server.settings_html({}, [], token="t",
                                   automation={"capture": False, "synthesis": False})
        self.assertIn("/settings/autostart", out)
        self.assertIn("/settings/schedule", out)
        self.assertIn("Turn on", out)
        self.assertIn('name="tray"', out)          # tray opt-in only offered when off
        self.assertIn('name="time"', out)

    def test_on_shows_turn_off_and_no_tray(self):
        out = server.settings_html(
            {}, [], token="t",
            automation={"capture": True, "synthesis": True, "synthesis_time": "23:15"})
        self.assertIn("Turn off", out)
        self.assertIn("runs hidden in the background", out)   # no-admin capture pill
        self.assertNotIn('name="tray"', out)       # no re-opt-in once enabled

    def test_nightly_time_is_prefilled(self):
        out = server.settings_html(
            {}, [], token="t",
            automation={"capture": False, "synthesis": True, "synthesis_time": "06:45"})
        self.assertIn('value="06:45"', out)        # configured time round-trips
        self.assertIn("runs nightly at 06:45", out)

    def test_no_automation_arg_degrades_to_off(self):
        out = server.settings_html({}, [], token="t")   # None -> all off, no crash
        self.assertIn("Automation", out)
        self.assertIn("Turn on", out)

    def test_projects_card_has_scan_form(self):
        out = server.settings_html({}, [], token="t")
        self.assertIn("/settings/scan", out)
        self.assertIn("Scan for projects", out)
        self.assertIn('name="root"', out)

    def test_reasoning_select_renders_and_preselects(self):
        out = server.settings_html({"llm": {"reasoning_effort": "high"}}, [], token="t")
        self.assertIn('name="reasoning_effort"', out)
        self.assertIn('<option value="high" selected>High</option>', out)

    def test_reasoning_select_defaults_to_provider_default(self):
        out = server.settings_html({}, [], token="t")     # unset -> "Default" selected
        self.assertIn('<option value="" selected>Default</option>', out)


# --------------------------------------------------------------------------- #
# Privacy + retention cards — the controls that make the posture editable
# --------------------------------------------------------------------------- #
class PrivacyAndRetentionSettings(unittest.TestCase):
    def test_denylist_toggle_defaults_on(self):
        """It defaults ON in config.py, so an unset config must not render it as off —
        that would tell the user the opposite of what capture is actually doing."""
        out = server.settings_html({}, [], token="t")
        self.assertIn('name="deny_sensitive_apps"', out)
        idx = out.index('name="deny_sensitive_apps"')
        self.assertIn("checked", out[idx:idx + 60])

    def test_denylist_toggle_reflects_being_turned_off(self):
        out = server.settings_html({"privacy": {"deny_sensitive_apps": False}}, [],
                                   token="t")
        idx = out.index('name="deny_sensitive_apps"')
        self.assertNotIn("checked", out[idx:idx + 60])

    def test_extra_terms_round_trip_one_per_line(self):
        out = server.settings_html(
            {"privacy": {"app_denylist": ["pokerstars", "-paypal"]}}, [], token="t")
        self.assertIn('name="app_denylist"', out)
        self.assertIn("pokerstars\n-paypal</textarea>", out)

    def test_the_card_admits_the_denylist_is_incomplete(self):
        """A denylist fails open by construction; the page must say so where someone
        is deciding whether to rely on it."""
        out = server.settings_html({}, [], token="t")
        self.assertIn("can never be complete", out)
        self.assertIn("tl forget", out)

    def test_denylist_terms_are_escaped(self):
        out = server.settings_html(
            {"privacy": {"app_denylist": ["</textarea><script>x</script>"]}}, [],
            token="t")
        self.assertNotIn("<script>", out)

    def test_retention_card_shows_the_window(self):
        out = server.settings_html({"retention": {"raw_days": 45, "sidecar_days": 30}},
                                   [], token="t")
        self.assertIn('action="/settings/retention"', out)
        self.assertIn('value="45"', out)
        self.assertIn('value="30"', out)

    def test_retention_defaults_to_ninety_days_on(self):
        out = server.settings_html({}, [], token="t")
        self.assertIn('value="90"', out)
        idx = out.index('name="enabled"')
        self.assertIn("checked", out[idx:idx + 60])

    def test_retention_card_states_the_journal_is_never_touched(self):
        out = server.settings_html({}, [], token="t")
        self.assertIn("the journal never does", out)
        self.assertIn("Nothing is deleted automatically", out)


# --------------------------------------------------------------------------- #
# "What's being captured" card — the inventory, rendered
# --------------------------------------------------------------------------- #
class CaptureInventoryCard(unittest.TestCase):
    def _ev(self, etype="FOCUS_SESSION", **payload):
        return {"schema_version": 2, "event_id": "e", "type": etype,
                "ts_wall": "2026-08-08T10:00:00+03:00", "payload": payload}

    def test_settings_renders_the_card(self):
        from throughlog.privacy.inventory import observe
        inv = observe([self._ev(anchor="Some window", process="code.exe")])
        out = server.settings_html({}, [], token="t", inventory=inv)
        self.assertIn("What's being captured", out)
        self.assertIn("anchor", out)

    def test_no_inventory_argument_still_renders(self):
        out = server.settings_html({}, [], token="t")
        self.assertIn("Nothing captured yet", out)

    def test_the_card_never_carries_a_captured_value(self):
        """The one property that makes it safe to put on a page at all."""
        from throughlog.privacy.inventory import observe
        inv = observe([self._ev(anchor="Barclays - Statements", process="chrome.exe"),
                       self._ev("FILE_CHANGE", path="~/secret-project/x.py")])
        out = server.settings_html({}, [], token="t", inventory=inv)
        for value in ("Barclays", "chrome", "secret-project"):
            self.assertNotIn(value, out)

    def test_reader_is_bounded_and_degrades_to_empty(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "events").mkdir()
            for name in ("20260101.jsonl", "20260807.jsonl", "20260808.jsonl"):
                (root / "events" / name).write_text(
                    json.dumps(self._ev(anchor="x")) + "\n", encoding="utf-8")
            self.assertEqual(server.capture_inventory(root, days=2).events, 2)
            # A path with no events dir must not be able to break Settings.
            self.assertEqual(server.capture_inventory(root / "nope").events, 0)


# --------------------------------------------------------------------------- #
# Untracked-work card — pure render over adopt.Suggestion
# --------------------------------------------------------------------------- #
class UntrackedCard(unittest.TestCase):
    def _sug(self, root, secs=4000.0, sessions=3, days=("20260805",), resolved=True):
        from throughlog.adopt import Suggestion
        return Suggestion(root=root, seconds=secs, sessions=sessions,
                          days=days, resolved=resolved)

    def test_absent_when_nothing_untracked(self):
        self.assertEqual(server.untracked_card_html([], "t"), "")
        out = server.settings_html({}, [], token="t")     # default -> no card at all
        self.assertNotIn("Worked on, but not tracked", out)

    def test_resolved_folder_gets_an_adopt_button(self):
        out = server.untracked_card_html([self._sug(r"~\dev\newapp")], "tok")
        self.assertIn("Worked on, but not tracked", out)
        self.assertIn('action="/settings/project"', out)  # same guarded endpoint
        self.assertIn('name="folder" value="~\\dev\\newapp"', out)
        self.assertIn("tok", out)                         # CSRF token carried
        self.assertIn("1h 06m over 1 day(s), 3 session(s)", out)

    def test_named_workspace_is_reported_not_offered(self):
        """A workspace name is not a path — offering a button would post a folder that
        does not exist. It is told, not offered."""
        out = server.untracked_card_html([self._sug("CellML", resolved=False)], "tok")
        self.assertIn("CellML", out)
        self.assertIn("location unknown", out)
        self.assertNotIn('name="folder"', out)

    def test_card_renders_inside_the_projects_section(self):
        out = server.settings_html({}, [], token="t",
                                   untracked=[self._sug(r"~\dev\newapp")])
        self.assertIn("Worked on, but not tracked", out)
        self.assertIn("Add a project folder", out)        # still the manual adder too

    def test_root_is_escaped(self):
        out = server.untracked_card_html([self._sug('~/x"><script>')], "t")
        self.assertNotIn("<script>", out)

    def test_recovered_count_is_reported_on_the_added_banner(self):
        out = server.settings_html({}, [], token="t", added="newapp", recovered=12)
        self.assertIn("Replayed 12 past commit(s)", out)
        plain = server.settings_html({}, [], token="t", added="newapp")
        self.assertNotIn("Replayed", plain)               # 0 -> no misleading claim


class UntrackedWorkReader(unittest.TestCase):
    """The bounded disk reader behind the card."""

    def test_missing_events_dir_yields_nothing(self):
        with tempfile.TemporaryDirectory() as td:
            self.assertEqual(server.untracked_work(Path(td), {}, []), [])

    def test_finds_a_folder_no_project_covers(self):
        import json
        with tempfile.TemporaryDirectory() as td:
            ev = Path(td) / "events"
            ev.mkdir()
            now = datetime.now(timezone.utc)
            rows = [make_event(FOCUS_SESSION, kind="human", adapter="os_focus",
                               ts_wall=(now - timedelta(minutes=i)).isoformat(),
                               payload={"anchor": "Code", "duration_sec": 1200.0,
                                        "active_file": r"~\dev\newapp\main.py"}).to_dict()
                    for i in range(3)]
            (ev / "20260805.jsonl").write_text(
                "\n".join(json.dumps(r) for r in rows), encoding="utf-8")
            out = server.untracked_work(Path(td), {}, [], min_seconds=60.0)
            self.assertTrue(any("newapp" in s.root for s in out))

    def test_bad_json_degrades_to_empty_not_a_broken_settings_page(self):
        with tempfile.TemporaryDirectory() as td:
            ev = Path(td) / "events"
            ev.mkdir()
            (ev / "20260805.jsonl").write_text("{not json\n", encoding="utf-8")
            self.assertEqual(server.untracked_work(Path(td), {}, []), [])


class BackfillOnAdd(unittest.TestCase):
    def test_non_git_project_recovers_nothing_and_does_not_raise(self):
        with tempfile.TemporaryDirectory() as td:
            entry = {"id": "x", "signals": {"paths": [td]}}
            self.assertEqual(
                server.backfill_project(entry, {}, [entry], Path(td) / "data"), 0)

    def test_empty_entry_is_safe(self):
        with tempfile.TemporaryDirectory() as td:
            self.assertEqual(server.backfill_project({}, {}, [], Path(td)), 0)

    def test_project_for_folder_matches_through_the_allowlist(self):
        with tempfile.TemporaryDirectory() as td:
            sub = Path(td) / "pkg"
            sub.mkdir()
            entry = {"id": "x", "signals": {"paths": [str(sub)]}}
            self.assertEqual(server._project_for_folder(str(sub), [entry]), entry)
            self.assertEqual(server._project_for_folder(td, [entry]), {})


# --------------------------------------------------------------------------- #
# POST routes — CSRF, ask, actions, settings (in-process, offline)
# These never write real config.json/projects.json: config-mutating routes are
# covered by test_appconfig with temp paths; here we exercise routing + guards
# with an injected controller and read-only/confirm-only paths.
# --------------------------------------------------------------------------- #
class PostRoutes(unittest.TestCase):
    TOKEN = "fixed-test-token"

    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="sal_post_test_"))
        journal_root = cls.tmp / "journal"
        pdir = journal_root / "project_demo"
        pdir.mkdir(parents=True)
        (pdir / "overview.md").write_text(
            "# Demo\n## Current State\nShipped the checkout flow.\n", encoding="utf-8")
        (journal_root / "executive_summary.md").write_text("# Exec\n\nA day.\n", encoding="utf-8")
        sdir = journal_root / "summaries"
        sdir.mkdir()
        (sdir / "2026-W26.md").write_text(
            "# Weekly summary — 2026-W26\n\nShipped a lot this week.\n", encoding="utf-8")
        data = cls.tmp / "data"
        (data / "events").mkdir(parents=True)

        cls.synth_calls = []
        controller = server.Controller(
            on_synthesize=lambda: cls.synth_calls.append(1))
        cls.httpd = server.make_server(
            "127.0.0.1", 0, journal_dir=journal_root, data_dir_path=data,
            registry={"demo": "Demo"}, projects=[], controller=controller,
            csrf_token=cls.TOKEN)
        cls.port = cls.httpd.server_address[1]
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        import shutil
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def _req(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.request(method, path, body=body, headers=headers or {})
        resp = conn.getresponse()
        out = resp.read().decode("utf-8")
        conn.close()
        return resp.status, out

    def _form(self, **kw):
        from urllib.parse import urlencode
        return (urlencode(kw),
                {"Content-Type": "application/x-www-form-urlencoded"})

    def test_overview_has_controls_and_ask(self):
        status, body = self._req("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("Ask your", body)
        self.assertIn("Synthesize now", body)
        self.assertIn(self.TOKEN, body)            # forms carry the token

    def test_settings_page_has_key_field_and_token(self):
        status, body = self._req("GET", "/settings")
        self.assertEqual(status, 200)
        self.assertIn('name="api_key"', body)
        self.assertIn(self.TOKEN, body)

    def test_ask_with_token_returns_passages(self):
        # Force the offline path (no LLM): the handler resolves server._llm_client at
        # call time, so patching the module global keeps the test hermetic even if a
        # real key is configured on this machine.
        import unittest.mock as mock
        with mock.patch.object(server, "_llm_client", return_value=None):
            body, headers = self._form(_token=self.TOKEN, q="checkout")
            status, out = self._req("POST", "/ask", body=body, headers=headers)
        self.assertEqual(status, 200)
        self.assertIn("checkout", out.lower())

    def test_post_without_token_is_forbidden(self):
        body, headers = self._form(q="x")
        status, _ = self._req("POST", "/action/synthesize", body=body, headers=headers)
        self.assertEqual(status, 403)

    def test_post_with_foreign_origin_forbidden(self):
        body, headers = self._form(_token=self.TOKEN)
        headers["Origin"] = "http://evil.example"
        status, _ = self._req("POST", "/action/synthesize", body=body, headers=headers)
        self.assertEqual(status, 403)

    def test_synthesize_action_invokes_controller(self):
        before = len(self.synth_calls)
        body, headers = self._form(_token=self.TOKEN)
        status, _ = self._req("POST", "/action/synthesize", body=body, headers=headers)
        self.assertEqual(status, 303)             # redirect, no re-POST on reload
        self.assertEqual(len(self.synth_calls), before + 1)

    def test_autostart_enable_invokes_deploy(self):
        # The handler resolves server._set_autostart at call time, so patching the
        # module global keeps this offline — the real scheduler is never touched.
        import unittest.mock as mock
        with mock.patch.object(server, "_set_autostart",
                               return_value=(True, "ok")) as m:
            body, headers = self._form(_token=self.TOKEN, action="enable", tray="1")
            status, _ = self._req("POST", "/settings/autostart",
                                  body=body, headers=headers)
        self.assertEqual(status, 303)
        m.assert_called_once_with(True, tray=True)

    def test_autostart_disable_invokes_deploy(self):
        import unittest.mock as mock
        with mock.patch.object(server, "_set_autostart",
                               return_value=(True, "ok")) as m:
            body, headers = self._form(_token=self.TOKEN, action="disable")
            status, _ = self._req("POST", "/settings/autostart",
                                  body=body, headers=headers)
        self.assertEqual(status, 303)
        m.assert_called_once_with(False, tray=False)

    # -- Journal & summaries settings -------------------------------------- #
    def test_settings_has_journal_card(self):
        status, body = self._req("GET", "/settings")
        self.assertEqual(status, 200)
        self.assertIn("Journal &amp; summaries", body)
        self.assertIn('action="/settings/synthesis"', body)
        self.assertIn('action="/settings/init"', body)

    def test_synthesis_route_writes_validated_patch(self):
        import unittest.mock as mock
        from throughlog import appconfig
        with mock.patch.object(appconfig, "update_synthesis") as m:
            body, headers = self._form(_token=self.TOKEN, write_entries="1",
                                       entry_period="week", summary_cadence="monthly")
            status, _ = self._req("POST", "/settings/synthesis", body=body, headers=headers)
        self.assertEqual(status, 303)
        patch = m.call_args.args[0]
        self.assertIs(patch["write_entries"], True)
        self.assertEqual(patch["entry_period"], "week")
        self.assertEqual(patch["summary_cadence"], "monthly")

    def test_synthesis_route_rejects_bad_enum(self):
        import unittest.mock as mock
        from throughlog import appconfig
        with mock.patch.object(appconfig, "update_synthesis") as m:
            body, headers = self._form(_token=self.TOKEN, entry_period="yearly",
                                       summary_cadence="hourly")
            self._req("POST", "/settings/synthesis", body=body, headers=headers)
        patch = m.call_args.args[0]
        self.assertNotIn("entry_period", patch)        # invalid enums dropped
        self.assertNotIn("summary_cadence", patch)
        self.assertIs(patch["write_entries"], False)     # unchecked checkbox -> False

    def test_init_route_writes_enrich_toggle(self):
        import unittest.mock as mock
        from throughlog import appconfig
        with mock.patch.object(appconfig, "update_init") as m:
            body, headers = self._form(_token=self.TOKEN, llm_enrich="1")
            status, _ = self._req("POST", "/settings/init", body=body, headers=headers)
        self.assertEqual(status, 303)
        self.assertIs(m.call_args.args[0]["llm_enrich"], True)

    # -- Summaries view ----------------------------------------------------- #
    def test_summaries_route_renders(self):
        status, body = self._req("GET", "/summaries")
        self.assertEqual(status, 200)
        self.assertIn("2026-W26", body)
        self.assertIn("Shipped a lot this week", body)

    def test_summary_path_traversal_falls_back(self):
        status, body = self._req("GET", "/summary/..%2f..%2fetc")
        self.assertEqual(status, 200)
        self.assertIn("2026-W26", body)                  # crafted period -> newest valid file

    def test_the_latest_summary_is_a_link_from_home_not_a_wall_on_it(self):
        _, body = self._req("GET", "/")
        self.assertNotIn("Shipped a lot this week", body)
        self.assertIn("Weekly &amp; monthly summaries", body)

    def test_add_project_enrich_gated_on_toggle_and_key(self):
        import unittest.mock as mock
        from throughlog import appconfig
        folder = self.tmp / "enrich_repo"
        folder.mkdir(exist_ok=True)
        sentinel = object()
        # Toggle ON + key resolvable -> a client is passed to add_project.
        with mock.patch.object(appconfig, "init_enrich_enabled", return_value=True), \
             mock.patch.object(server, "_llm_client", return_value=sentinel), \
             mock.patch.object(appconfig, "allowlist_delta", return_value=[]), \
             mock.patch.object(appconfig, "add_project",
                               return_value={"id": "enrich_repo"}) as m:
            body, headers = self._form(_token=self.TOKEN, folder=str(folder), confirm="1")
            self._req("POST", "/settings/project", body=body, headers=headers)
        self.assertIs(m.call_args.kwargs["client"], sentinel)
        # Toggle OFF -> client is None regardless of key.
        with mock.patch.object(appconfig, "init_enrich_enabled", return_value=False), \
             mock.patch.object(appconfig, "allowlist_delta", return_value=[]), \
             mock.patch.object(appconfig, "add_project",
                               return_value={"id": "enrich_repo"}) as m2:
            body, headers = self._form(_token=self.TOKEN, folder=str(folder), confirm="1")
            self._req("POST", "/settings/project", body=body, headers=headers)
        self.assertIsNone(m2.call_args.kwargs["client"])

    def test_schedule_enable_passes_time(self):
        import unittest.mock as mock
        with mock.patch.object(server, "_set_nightly",
                               return_value=(True, "ok")) as m:
            body, headers = self._form(_token=self.TOKEN, action="enable", time="07:15")
            status, _ = self._req("POST", "/settings/schedule",
                                  body=body, headers=headers)
        self.assertEqual(status, 303)
        m.assert_called_once_with(True, time_hhmm="07:15")

    def test_schedule_rejects_bad_time_without_calling_deploy(self):
        import unittest.mock as mock
        with mock.patch.object(server, "_set_nightly") as m, \
             mock.patch.object(server, "automation_state",
                               return_value={"capture": False, "synthesis": False}):
            body, headers = self._form(_token=self.TOKEN, action="enable", time="99:99")
            status, out = self._req("POST", "/settings/schedule",
                                    body=body, headers=headers)
        self.assertEqual(status, 400)
        self.assertIn("Invalid time", out)
        m.assert_not_called()

    def test_automation_route_requires_token(self):
        body, headers = self._form(action="enable")     # no _token -> forbidden
        status, _ = self._req("POST", "/settings/autostart", body=body, headers=headers)
        self.assertEqual(status, 403)

    def test_add_project_shows_confirmation_before_writing(self):
        # An uncovered temp folder -> the widening interstitial, NOT an immediate add.
        folder = self.tmp / "newrepo"
        folder.mkdir()
        body, headers = self._form(_token=self.TOKEN, folder=str(folder))
        status, out = self._req("POST", "/settings/project", body=body, headers=headers)
        self.assertEqual(status, 200)
        self.assertIn("widens", out.lower())
        self.assertIn('name="confirm"', out)      # second-step confirm form

    def test_scan_nonfolder_is_rejected(self):
        body, headers = self._form(_token=self.TOKEN, root=str(self.tmp / "nope"))
        status, out = self._req("POST", "/settings/scan", body=body, headers=headers)
        self.assertEqual(status, 400)
        self.assertIn("Not a folder", out)

    def test_scan_empty_folder_shows_scan_page_not_write(self):
        # A real folder with no git repos -> the scan result page (nothing added),
        # never an immediate write.
        empty = self.tmp / "no_repos_here"
        empty.mkdir()
        body, headers = self._form(_token=self.TOKEN, root=str(empty))
        status, out = self._req("POST", "/settings/scan", body=body, headers=headers)
        self.assertEqual(status, 200)
        self.assertIn("No new git repos", out)

    def test_quit_route_is_noop_without_a_bound_server(self):
        # The shared test server never calls bind_server, so can_quit is False and
        # /action/quit must just redirect (NEVER shut the server down).
        body, headers = self._form(_token=self.TOKEN)
        status, _ = self._req("POST", "/action/quit", body=body, headers=headers)
        self.assertEqual(status, 303)


# --------------------------------------------------------------------------- #
# Capture coherence — one engine, three hosts; `tl up` reads the shared status
# --------------------------------------------------------------------------- #
class CaptureIsLive(unittest.TestCase):
    def _write_status(self, d: Path, *, alive: bool, heartbeat: datetime):
        import json
        (d).mkdir(parents=True, exist_ok=True)
        (d / "daemon_status.json").write_text(
            json.dumps({"alive": alive, "paused": False,
                        "heartbeat": heartbeat.isoformat()}), encoding="utf-8")

    def test_no_status_file_is_not_live(self):
        with tempfile.TemporaryDirectory() as t:
            self.assertFalse(server.capture_is_live(Path(t)))

    def test_fresh_heartbeat_is_live(self):
        now = datetime(2026, 6, 28, 12, 0, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as t:
            self._write_status(Path(t), alive=True, heartbeat=now)
            self.assertTrue(server.capture_is_live(Path(t), now=now))

    def test_stale_heartbeat_is_not_live(self):
        now = datetime(2026, 6, 28, 12, 0, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as t:
            self._write_status(Path(t), alive=True, heartbeat=now - timedelta(hours=1))
            self.assertFalse(server.capture_is_live(Path(t), now=now))


# --------------------------------------------------------------------------- #
# Controller — the dashboard Quit (fool-proof stop for detached/no-console runs)
# --------------------------------------------------------------------------- #
class ControllerQuit(unittest.TestCase):
    class _FakeSup:
        def __init__(self):
            self.stopped = False

        def stop(self):
            self.stopped = True

    class _FakeHttpd:
        def __init__(self):
            self.shut = False

        def shutdown(self):
            self.shut = True

    def test_can_quit_only_after_bind(self):
        c = server.Controller()
        self.assertFalse(c.can_quit)
        c.bind_server(self._FakeHttpd())
        self.assertTrue(c.can_quit)

    def test_quit_stops_supervisor_and_shuts_server(self):
        sup, httpd = self._FakeSup(), self._FakeHttpd()
        c = server.Controller(supervisor=sup)
        c.bind_server(httpd)
        c.quit()
        # quit() shuts down on a side thread; give it a moment to run.
        import time
        for _ in range(50):
            if sup.stopped and httpd.shut:
                break
            time.sleep(0.01)
        self.assertTrue(sup.stopped)
        self.assertTrue(httpd.shut)


# --------------------------------------------------------------------------- #
# Control bar — Quit button only when the app can actually quit
# --------------------------------------------------------------------------- #
class ControlBar(unittest.TestCase):
    def test_quit_hidden_by_default(self):
        out = server.control_bar_html("t", has_capture=True, paused=False)
        self.assertNotIn("/action/quit", out)

    def test_quit_shown_when_can_quit(self):
        out = server.control_bar_html("t", has_capture=True, paused=False,
                                      can_quit=True)
        self.assertIn("/action/quit", out)
        self.assertIn("Quit app", out)

    def test_no_capture_anywhere_says_start_it(self):
        out = server.control_bar_html("t", has_capture=False, paused=False)
        self.assertIn("tl up", out)
        self.assertIn("not running", out)

    def test_capture_elsewhere_points_at_tray_not_tl_up(self):
        # Capture is live in another process (the tray): don't tell the user to run
        # `tl up` (they effectively have) — point them at the tray to pause/resume.
        out = server.control_bar_html("t", has_capture=False, paused=False,
                                      capture_elsewhere=True)
        self.assertIn("tray", out)
        self.assertNotIn("tl up", out)
        self.assertNotIn("/action/pause", out)   # this window can't control it

    def test_has_capture_hides_both_footer_notes(self):
        out = server.control_bar_html("t", has_capture=True, paused=False,
                                      capture_elsewhere=True)
        self.assertIn("/action/pause", out)      # real control instead
        self.assertNotIn("tl up", out)
        self.assertNotIn("in the ThroughLog tray", out)

    def test_synth_status_renders_next_to_the_button(self):
        # Synthesis runs for minutes in ANOTHER process; without this the button was
        # a no-op as far as the page was concerned, which is what made a working
        # pipeline look broken.
        out = server.control_bar_html("t", has_capture=True, paused=False,
                                      synth_status="last run 22:31 — 3 days written")
        self.assertIn("3 days written", out)

    def test_a_machine_that_never_synthesized_shows_no_furniture(self):
        out = server.control_bar_html("t", has_capture=True, paused=False)
        self.assertIn("Synthesize now", out)
        self.assertNotIn("last run", out)

    def test_synth_status_is_escaped(self):
        out = server.control_bar_html("t", has_capture=True, paused=False,
                                      synth_status="failed: <script>x</script>")
        self.assertNotIn("<script>", out)
        self.assertIn("&lt;script&gt;", out)


if __name__ == "__main__":
    unittest.main()
