"""Window titles outside tracked projects: 7 days, then only app and time; none at all in
privacy mode. The proof is always the same: plant a title, then search the raw bytes of
every file there is.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import re
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.test_report_projects import bytes_holding
from throughlog import capture, config as cfgmod, titles
from throughlog.bus import EventBus
from throughlog.categorize import categorize_events, title_rule
from throughlog.privacy.allowlist import Allowlist
from throughlog.privacy.titles import trim
from throughlog.schema import (DEEP_WORK, FOCUS_SESSION, LONG_RUN, NARRATION, NormalizedEvent,
                               make_event)
from throughlog.store import DB_NAME, Database, read_captured

NOW = datetime(2026, 6, 24, 10, 0).astimezone()
SECRET = "zebrafish-merger"
OURS = "bracket-v2"
# No git anywhere: a CAD project known by its folder and a word.
PROJECTS = [{"id": "cad", "name": "Bracket", "status": "active",
             "signals": {"paths": ["C:/work/bracket"], "keywords": [OURS], "apps": ["cad.exe"]}}]


def window(title, *, at=NOW, process="C:/Apps/browser.exe", kind=FOCUS_SESSION, **more):
    payload = {"anchor": title, "process": process, "duration_sec": 600.0,
               "active_file": None, "satellites": [], "ended": "focus_change",
               "intent": {"label": title, "method": "title", "confidence": 0.5}, **more}
    return make_event(kind, kind="os", adapter="os_focus", payload=payload,
                      ts_wall=at.isoformat())


class Rule(unittest.TestCase):
    def setUp(self):
        self.inside = title_rule(PROJECTS)

    def trimmed(self, ev):
        return trim(ev.type, ev.payload, self.inside)

    def test_outside_keeps_app_and_time(self):
        for kind in (FOCUS_SESSION, DEEP_WORK):
            self.assertEqual(self.trimmed(window(SECRET, kind=kind, invented="x")),
                             {"process": "browser.exe", "duration_sec": 600.0,
                              "ended": "focus_change"})

    def test_inside_is_untouched(self):
        for ev in (window(f"{OURS} - drawing"), window("Part1", process="cad.exe"),
                   window("Part1", active_file="C:/work/bracket/part.sldprt")):
            self.assertIs(self.trimmed(ev), ev.payload)

    def test_each_background_window_on_its_own(self):
        back = [{"title": SECRET, "process": "chat.exe"},
                {"title": f"{OURS} notes", "process": "notes.exe"}]
        ours = self.trimmed(window(OURS, satellites=back))
        self.assertEqual(ours["anchor"], OURS)
        self.assertEqual(ours["satellites"], [{"process": "chat.exe"}, back[1]])
        theirs = self.trimmed(window(SECRET, satellites=back))
        self.assertNotIn(SECRET, json.dumps(theirs))
        self.assertEqual(theirs["satellites"], [{"process": "chat.exe"}, back[1]])

    def test_a_long_run_loses_its_command_line(self):
        ev = make_event(LONG_RUN, kind="os", adapter="proc", ts_wall=NOW.isoformat(), payload={
            "pid": 1, "process": "tool.exe", "cmdline": f"tool {SECRET}.doc",
            "duration_sec": 900, "unattended": True})
        self.assertEqual(self.trimmed(ev),
                         {"process": "tool.exe", "duration_sec": 900, "unattended": True})

    def test_twice_is_once_and_other_types_stay(self):
        once = self.trimmed(window(SECRET, satellites=[{"title": "a", "process": "b.exe"}]))
        self.assertIs(trim(FOCUS_SESSION, once, self.inside), once)
        note = {"note": SECRET}
        self.assertIs(trim(NARRATION, note, self.inside), note)

    def test_a_tie_between_projects_is_inside(self):
        twins = [{**PROJECTS[0], "id": i} for i in ("a", "b")]
        self.assertTrue(title_rule(twins)(FOCUS_SESSION, {"anchor": OURS}))

    def test_attribution_is_the_same_after_the_title_is_gone(self):
        ev = window(SECRET, satellites=[{"title": f"{OURS} plan", "process": "notes.exe"}])
        late = NormalizedEvent.from_dict({**ev.to_dict(), "payload": self.trimmed(ev)})
        categorize_events([ev, late], PROJECTS)
        self.assertEqual((ev.attribution.project_id, late.attribution.project_id),
                         ("cad", "cad"))


class Folder(unittest.TestCase):
    """A data folder with its own config, projects and journal."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.data, self.journal = self.root / "data", self.root / "journal"
        self.events = self.data / "events"
        self.events.mkdir(parents=True)
        self.journal.mkdir()
        self.config, self.projects = self.root / "config.json", self.root / "projects.json"
        self.set_mode(False)
        self.projects.write_text(json.dumps({"projects": PROJECTS}), encoding="utf-8")
        for name, value in (("CONFIG_PATH", self.config), ("PROJECTS_PATH", self.projects),
                            ("BASE_DIR", self.root)):
            patch = mock.patch.object(cfgmod, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def set_mode(self, on):
        self.config.write_text(json.dumps({"privacy": {"privacy_mode": on}}), encoding="utf-8")

    def bus(self, rule=None):
        bus = EventBus(Allowlist(["C:/work/bracket"]),
                       store=Database(self.data / DB_NAME))
        self.addCleanup(bus.close)
        if rule is not None:
            bus.title_rule = rule
        return bus

    def plant(self, *, at=NOW):
        """One title outside and one inside, in every kind of copy."""
        bus = self.bus()
        bus.emit(window(SECRET, at=at, satellites=[{"title": SECRET, "process": "chat.exe"}]))
        bus.emit(window(f"{OURS} \u05e9\u05dc\u05d5\u05dd", at=at))
        with open(self.events / "20260624.jsonl", "ab") as f:    # as the older version wrote it
            for ev in bus.store.events():
                f.write(json.dumps(ev, ensure_ascii=False).encode() + b"\n")
        kept = self.data / "agent_drop" / "_processed"
        kept.mkdir(parents=True, exist_ok=True)
        (kept / "r.json").write_text(json.dumps([
            window(SECRET, at=at).to_dict(), window(OURS, at=at).to_dict()]), encoding="utf-8")
        bus.store.flush()
        return bus

    def holding(self, text=SECRET):
        return bytes_holding(self.root, text)

    def clean(self, now=NOW, **kw):
        return titles.clean(self.data, self.journal, now=now, **kw)


class SevenDays(Folder):
    def test_a_title_is_in_no_file_after_eight_days(self):
        bus = self.plant()
        self.assertGreaterEqual(len(self.holding()), 3)     # day file, database, report
        self.clean(NOW + timedelta(days=6))
        self.assertGreaterEqual(len(self.holding()), 3)
        out = self.clean(NOW + timedelta(days=8))
        self.assertEqual(out.problem, "")
        self.assertEqual(self.holding(), [])
        self.assertGreaterEqual(len(self.holding(OURS)), 3)
        bus.close()
        self.assertEqual(self.holding(), [])

    def test_hours_and_size_stay_as_they_were(self):
        self.plant().close()
        path = self.events / "20260624.jsonl"
        size, inside = path.stat().st_size, None
        with Database(self.data / DB_NAME, readonly=True) as db:
            stored = db.day_size("20260624")
        self.clean(NOW + timedelta(days=8))
        with Database(self.data / DB_NAME, readonly=True) as db:
            self.assertEqual(db.day_size("20260624"), stored)
        self.assertEqual(path.stat().st_size, size)
        events, damaged = read_captured(path)
        self.assertEqual((len(events), damaged), (2, 0))
        self.assertEqual(sum(e["payload"]["duration_sec"] for e in events), 1200)
        self.assertEqual([e["payload"].get("process") for e in events],
                         ["browser.exe", "C:/Apps/browser.exe"])

    def test_capture_goes_on_beside_a_clean_up(self):
        bus = self.plant()
        self.clean(everything=True)
        self.assertTrue(bus.emit(window(OURS)))
        bus.close()
        self.assertEqual(len(read_captured(self.events / "20260624.jsonl")[0]), 3)
        self.assertEqual(self.holding(), [])

    def test_a_clock_that_was_ahead_does_not_keep_a_title(self):
        bus = self.bus()
        ev = window(SECRET, at=NOW + timedelta(days=4000))
        ev.recv_ts = NOW.isoformat()
        bus.emit(ev)
        bus.close()
        self.clean(NOW + timedelta(days=8))
        self.assertEqual(self.holding(), [])

    def test_only_in_the_database(self):
        self.plant().close()
        (self.events / "20260624.jsonl").unlink()
        (self.data / "agent_drop" / "_processed" / "r.json").unlink()
        self.clean(NOW + timedelta(days=8))
        self.assertEqual(self.holding(), [])

    def test_a_copy_left_by_an_interrupted_rewrite(self):
        left = self.events / "20260624.jsonl.tmp"
        left.write_text(SECRET, encoding="utf-8")
        os.utime(left, (time.time() - 7200,) * 2)
        self.clean(NOW + timedelta(days=8))
        self.assertEqual(self.holding(), [])


class WhenUnsure(Folder):
    def test_an_unreadable_project_list_deletes_nothing_and_says_so(self):
        self.plant()
        self.projects.write_text("{broken", encoding="utf-8")
        out = self.clean(NOW + timedelta(days=8))
        self.assertIn("projects.json", out.problem)
        self.assertGreaterEqual(len(self.holding()), 3)
        self.assertIn("projects.json", titles.problem_line(self.data))

    def test_a_list_that_disappeared_is_unknown_not_empty(self):
        self.plant()
        self.clean()
        self.projects.unlink()
        self.assertIn("projects.json", self.clean(NOW + timedelta(days=8)).problem)
        self.assertGreaterEqual(len(self.holding(OURS)), 3)

    def test_a_file_without_a_list_of_projects_is_unknown(self):
        self.plant()
        for damaged in ({}, {"project": PROJECTS}, {"projects": None}, {"projects": "x"}):
            self.projects.write_text(json.dumps(damaged), encoding="utf-8")
            for how in ({"now": NOW + timedelta(days=8)}, {"everything": True}):
                with self.subTest(damaged=damaged, how=how):
                    self.assertIn("projects.json", self.clean(**how).problem)
                    self.assertIn("projects.json", titles.problem_line(self.data))
                    self.assertGreaterEqual(len(self.holding(OURS)), 3)
                    self.assertGreaterEqual(len(self.holding()), 3)

    def test_an_empty_list_means_no_projects(self):
        self.plant()
        self.projects.write_text('{"projects": []}', encoding="utf-8")
        self.assertEqual(self.clean(NOW + timedelta(days=8)).problem, "")
        self.assertEqual(self.holding(OURS) + self.holding(), [])

    def test_a_recorder_starts_without_a_known_list_and_says_so(self):
        for damaged in ("{}", "{broken"):
            with self.subTest(damaged):
                self.projects.write_text(damaged, encoding="utf-8")
                rt = capture.build_runtime(enable_agents=False, enable_git=False,
                                           enable_shell=False)
                self.addCleanup(rt.bus.close)
                self.assertEqual(rt.roots, [])      # nothing extra is watched
                self.assertTrue(rt.bus.emit(window(SECRET)))

    def test_the_app_opens_without_a_known_list(self):
        from throughlog import cli, nightly, server
        self.projects.write_text("{}", encoding="utf-8")
        args = mock.Mock(host="127.0.0.1", port=1, no_capture=True, no_browser=True)
        with mock.patch.object(cli, "BASE_DIR", self.root), \
                mock.patch.object(cli, "_server_running", return_value=False), \
                mock.patch.object(nightly, "NightlyTimer"), \
                mock.patch.object(server, "serve") as serve, \
                contextlib.redirect_stdout(io.StringIO()) as said:
            self.assertEqual(cli.cmd_up(args), 0)
        self.assertEqual(serve.call_args.kwargs["projects"], [])
        self.assertIn("projects.json could not be read", said.getvalue())

    def test_no_folder_is_suggested_from_an_unknown_list(self):
        from throughlog import cli
        from throughlog.safejson import UnreadableFile
        self.projects.write_text("{}", encoding="utf-8")
        with mock.patch.object(cli, "BASE_DIR", self.root), \
                self.assertRaises(UnreadableFile):
            cli.cmd_suggest(mock.Mock(min_minutes=0, limit=5))

    def test_there_never_was_a_list(self):
        self.projects.unlink()
        self.plant()
        self.assertEqual(self.clean(NOW + timedelta(days=8)).problem, "")
        self.assertEqual(self.holding(), [])

    def test_a_database_in_the_way_is_said_and_finished_later(self):
        self.plant().close()
        lock = sqlite3.connect(self.data / DB_NAME, isolation_level=None)
        lock.execute("BEGIN IMMEDIATE")
        with mock.patch.object(titles, "Database",
                               lambda p: Database(p, busy_sec=0.1)):
            self.assertTrue(self.clean(NOW + timedelta(days=8)).problem)
        lock.execute("ROLLBACK")
        lock.close()
        self.assertEqual(self.clean(NOW + timedelta(days=8)).problem, "")
        self.assertEqual(self.holding(), [])

    def test_a_damaged_line_is_counted_and_kept(self):
        (self.events / "20260624.jsonl").write_text('{"torn', encoding="utf-8")
        self.assertEqual(self.clean(NOW + timedelta(days=8)).unreadable, 1)


class PrivacyMode(Folder):
    def test_nothing_outside_is_stored_and_inside_is(self):
        self.set_mode(True)
        bus = self.bus(titles.Guard())
        bus.emit(window(SECRET, satellites=[{"title": SECRET, "process": "c.exe"}]))
        bus.emit(window(OURS))
        bus.close()
        self.assertEqual(self.holding(), [])
        events, _ = read_captured(self.events / "20260624.jsonl")
        self.assertEqual(events[0]["payload"], {
            "process": "browser.exe", "duration_sec": 600.0, "ended": "focus_change",
            "satellites": [{"process": "c.exe"}]})
        self.assertEqual(events[1]["payload"]["anchor"], OURS)

    def test_the_switch_works_in_a_running_recorder(self):
        guard = titles.Guard()
        bus = self.bus(guard)
        bus.emit(window(SECRET))
        self.assertEqual(guard(), None)
        self.set_mode(True)
        bus.emit(window("walrus-plan"))
        bus.close()
        self.assertEqual(self.holding("walrus-plan"), [])
        self.assertTrue(self.holding())

    def test_an_unknown_project_list_stores_no_title(self):
        self.set_mode(True)
        for damaged in ("{broken", "{}"):
            with self.subTest(damaged):
                self.projects.write_text(damaged, encoding="utf-8")
                bus = self.bus(titles.Guard())
                bus.emit(window(OURS))
                self.assertEqual(self.holding(f'"{OURS}'), [])
                self.assertEqual(bus.written, 1)

    def test_an_unreadable_config_keeps_the_last_known_mode(self):
        for on in (True, False):
            self.set_mode(on)
            guard = titles.Guard()
            guard()
            self.config.write_text("{broken", encoding="utf-8")
            self.assertEqual(guard() is not None, on)
        self.assertIsNotNone(titles.Guard()())      # never known: keep no title

    def test_a_mistake_in_the_project_list_costs_no_event(self):
        self.set_mode(True)
        self.projects.write_text(json.dumps({"projects": [{"signals": {"keywords": 3}}]}),
                                 encoding="utf-8")
        self.assertTrue(self.bus(titles.Guard()).emit(window(SECRET)))

    def test_only_a_real_true_switches_it_on(self):
        for junk in ("true", 1, None, [], "yes"):
            self.set_mode(junk)
            self.assertFalse(titles.mode_on())
        self.assertFalse(titles.mode_in({"privacy": None}))


class Running(Folder):
    def test_a_recorder_cleans_at_the_start_daily_and_on_the_switch(self):
        self.plant()
        now, stop, runs = [NOW], threading.Event(), []
        real = titles.clean

        def counted(*a, **kw):
            runs.append(kw["everything"])
            return real(*a, **kw)

        def until(n):
            end = time.monotonic() + 10
            while len(runs) < n and time.monotonic() < end:
                time.sleep(0.01)
            time.sleep(0.05)
            self.assertEqual(len(runs), n)

        with mock.patch.object(titles, "clean", counted):
            t = threading.Thread(target=titles.keep_clean, args=(self.data, self.journal, stop),
                                 kwargs={"clock": lambda: now[0], "check_sec": 0.01})
            t.start()
            try:
                until(1)
                now[0] = NOW + timedelta(hours=23)
                time.sleep(0.05)
                until(1)
                now[0] = NOW + timedelta(hours=25)
                until(2)
                self.assertTrue(self.holding())
                self.set_mode(True)
                until(3)
            finally:
                stop.set()
                t.join(10)
        self.assertEqual(runs, [False, False, True])
        self.assertEqual(self.holding(), [])

    def test_the_real_runtime_has_the_guard_and_the_clean_up(self):
        rt = capture.build_runtime(enable_git=False, enable_shell=False)
        self.addCleanup(rt.bus.close)
        self.assertIsInstance(rt.bus.title_rule, titles.Guard)
        self.assertIn("titles", [s.name for s in rt.sup.sources])
        rt.bus.emit(window(SECRET))
        self.set_mode(True)
        spec, = [s for s in rt.sup.sources if s.name == "titles"]
        stop = threading.Event()
        t = threading.Thread(target=spec.run, args=(rt.sup.emitter, stop))
        t.start()
        end = time.monotonic() + 10
        while not titles.read_status(self.data).get("everything") and time.monotonic() < end:
            time.sleep(0.02)
        stop.set()
        t.join(10)
        self.assertEqual(self.holding(), [])
        self.assertEqual(rt.sup.errors, {})


class Switch(Folder):
    """One click in the dashboard or the tray."""

    def serve(self, data=None):
        from throughlog.server import make_server
        httpd = make_server("127.0.0.1", 0, journal_dir=self.journal,
                            data_dir_path=data or self.data, registry={}, projects=PROJECTS)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        return f"http://127.0.0.1:{httpd.server_address[1]}"

    def get(self, url):
        with urllib.request.urlopen(url, timeout=20) as r:
            return r.read().decode("utf-8")

    def post(self, url, **form):
        return self.get(urllib.request.Request(
            url + "/action/privacy", data=urllib.parse.urlencode(form).encode()))

    def test_off_by_default(self):
        self.config.unlink()
        self.assertFalse(titles.mode_on())
        example = json.loads((Path(__file__).parents[1] / "config.example.json")
                             .read_text(encoding="utf-8"))
        self.assertIs(example["privacy"]["privacy_mode"], False)

    def test_the_dashboard_says_it_deletes_then_deletes_and_shows_the_state(self):
        self.plant().close()
        url = self.serve()
        page = self.get(url)
        self.assertIn("Turning it on deletes the window titles", page)
        self.assertIn("Journals already written are not changed", page)
        self.assertNotIn("Privacy mode on<", page)
        token = re.search(r'name="_token" value="([^"]+)"', page).group(1)
        with self.assertRaises(urllib.error.HTTPError) as refused:
            self.post(url, on="1")
        self.assertEqual(refused.exception.code, 403)
        refused.exception.close()
        self.assertFalse(titles.mode_on())
        page = self.post(url, on="1", _token=token)
        self.assertIn("Turn off privacy mode", page)
        self.assertEqual(self.holding(), [])
        self.assertTrue(self.holding(OURS))
        self.assertIn("Privacy mode on<", self.get(url + "/settings"))
        self.post(url, on="1", _token=token)          # a second click on an old page
        self.assertTrue(titles.mode_on())           # read from the file: survives a restart
        self.assertIn("Turn on privacy mode", self.post(url, on="0", _token=token))

    def test_a_failure_shows_on_the_page(self):
        self.plant()
        self.projects.write_text("{broken", encoding="utf-8")
        titles.switch(True, self.data, self.journal)
        self.assertIn("Old window titles could not be deleted", self.get(self.serve()))

    def test_a_page_about_other_data_has_no_switch(self):
        other = self.root / "demo"
        other.mkdir()
        self.assertNotIn("/action/privacy", self.get(self.serve(other)))

    def test_the_tray(self):
        from throughlog import tray
        self.plant().close()
        self.assertIn("deletes", tray.privacy_label(False))
        self.assertIn("not from journals", tray.privacy_label(False))
        self.assertIn("is on", tray.privacy_label(True))
        self.assertIn("privacy mode", tray.status_line({}, True))
        self.assertNotIn("privacy mode", tray.status_line({}))
        self.assertEqual(tray.switch_privacy(True, self.data, self.journal), "")
        self.assertEqual(self.holding(), [])
        self.assertEqual(tray.problem_line({}, "old titles"), "old titles")
        self.config.write_text("{broken", encoding="utf-8")
        self.assertIn("could not be changed",
                      tray.switch_privacy(False, self.data, self.journal))

    def test_suggestions_look_at_seven_days_and_at_none_in_privacy_mode(self):
        for day in ("20260617", "20260618", "20260624"):
            (self.events / f"{day}.jsonl").write_text("{}\n", encoding="utf-8")
        days = titles.suggestion_days(self.events, {}, now=NOW)
        self.assertEqual([p.stem for p in days], ["20260618", "20260624"])
        self.assertEqual(titles.suggestion_days(
            self.events, {"privacy": {"privacy_mode": True}}, now=NOW), [])


class Journal(Folder):
    def test_a_title_outside_never_reaches_the_journal(self):
        from throughlog import cli
        self.plant().close()
        events = cli.gather_events([self.events / "20260624.jsonl"])
        cli.run_pipeline(events, PROJECTS, journal_dir=self.journal, client=None,
                         today="2026-06-24")
        self.assertEqual(bytes_holding(self.journal, SECRET), [])
        self.assertTrue(bytes_holding(self.journal, OURS))


if __name__ == "__main__":
    unittest.main()
