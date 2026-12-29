import json
import os
import sys
import tempfile
import shutil
import unittest
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from throughlog.schema import (
    make_event,
    FOCUS_SESSION, GIT_COMMIT, FILE_CHANGE, NARRATION, CLIPBOARD, IDLE_START,
    AGENT_REPORT,
)
from throughlog.llm.client import LLMError
from throughlog.llm.prompts import DAILY_SEP, ENTRY_SYSTEM, PERIOD_SUMMARY_SYSTEM
from throughlog import synthesize as syn
from throughlog.synthesize import SynthesisOptions

PROJECTS = [
    {"id": "logger", "name": "ThroughLog",
     "description": "the activity logger pipeline"},
    {"id": "shoes", "name": "Training Shoes Research",
     "description": "training shoe research"},
]

TS = "2026-06-21T10:00:00+03:00"


def attributed(ev, pid, method="signal_path", conf=0.95):
    ev.attribution.project_id = pid
    ev.attribution.confidence = conf
    ev.attribution.method = method
    return ev


def focus(anchor, *, pid, process="Code.exe", active_file=None, intent_label="",
          duration=1800, mode="producing", ts=TS):
    payload = {"anchor": anchor, "process": process, "active_file": active_file,
               "satellites": [], "duration_sec": duration, "mode": mode}
    if intent_label:
        payload["intent"] = {"label": intent_label, "method": "title", "confidence": 0.8}
    return attributed(make_event(FOCUS_SESSION, kind="os", adapter="os_focus",
                                 payload=payload, ts_wall=ts), pid)


def filechange(path, *, pid="logger", action="modified", ts=TS, **extra):
    payload = {"path": path, "action": action}
    payload.update(extra)
    return attributed(make_event(FILE_CHANGE, kind="fs", adapter="fs_git",
                                 payload=payload, ts_wall=ts), pid)


# --------------------------------------------------------------------------- #
class FakeClient:
    """Returns a canned reply (or raises) for every chat() call; records count."""
    def __init__(self, reply):
        self.reply = reply
        self.calls = 0
        self.sent = []

    def chat(self, system, user, **kw):
        self.calls += 1
        self.sent.append((system, user))
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply


def _overview_reply(body="Updated body.", daily="Did the thing today."):
    return (
        "# ThroughLog\n"
        "**Status:** active | **Last Updated:** 2026-06-21\n\n"
        "## Current State\n" + body + "\n\n"
        "## Ongoing Threads\n- M8 — in progress\n\n"
        "## Chronological Narrative\nWork happened and connected to prior work.\n\n"
        "## Key Artifacts\n- throughlog/synthesize.py\n"
        f"{DAILY_SEP}\n{daily}"
    )


class TieredFake:
    """Routes by system message: the ENTRY_SYSTEM call returns a detailed entry, any
    other call (overview/exec/chunk) returns a canned overview reply. Records all prompts."""
    def __init__(self, entry_reply, overview_reply=None, fail_entry=False):
        self.entry_reply = entry_reply
        self.overview_reply = overview_reply or _overview_reply()
        self.fail_entry = fail_entry
        self.entry_calls = 0
        self.overview_calls = 0
        self.sent = []

    def chat(self, system, user, **kw):
        self.sent.append((system, user))
        if system == ENTRY_SYSTEM:
            self.entry_calls += 1
            if self.fail_entry:
                raise LLMError("entry model down")
            return self.entry_reply
        self.overview_calls += 1
        return self.overview_reply

    def overview_user(self):
        """The user prompt of the first non-entry (living-doc) call."""
        for system, user in self.sent:
            if system != ENTRY_SYSTEM:
                return user
        return ""


# --------------------------------------------------------------------------- #
class Grouping(unittest.TestCase):
    def test_groups_by_project_and_skips_unattributed(self):
        evs = [
            focus("a", pid="logger"),
            focus("b", pid="shoes"),
        ]
        review = make_event(FOCUS_SESSION, kind="os", adapter="os_focus",
                            payload={"anchor": "mystery"}, ts_wall=TS)  # project_id None
        groups = syn.group_by_project(evs + [review])
        self.assertEqual(set(groups), {"logger", "shoes"})
        self.assertEqual(len(groups["logger"]), 1)

    def test_unrelated_sentinel_skipped(self):
        ev = focus("x", pid="logger")
        ev.attribution.project_id = "__unrelated__"
        self.assertEqual(syn.group_by_project([ev]), {})


# --------------------------------------------------------------------------- #
class DeterministicArchive(unittest.TestCase):
    def test_archive_has_sections_commits_files_narration(self):
        events = [
            focus("editor", pid="logger", active_file="throughlog/x.py",
                  intent_label="writing the synthesizer"),
            attributed(make_event(GIT_COMMIT, kind="git", adapter="fs_git", ts_wall=TS,
                                  payload={"repo": "throughlog", "actor": "human",
                                           "message": "feat: M8", "files": ["throughlog/synthesize.py"]}),
                       "logger"),
            attributed(make_event(FILE_CHANGE, kind="fs", adapter="fs_git", ts_wall=TS,
                                  payload={"path": "~/proj/throughlog/bus.py"}), "logger"),
            attributed(make_event(NARRATION, kind="intent", adapter="intent_bridge", ts_wall=TS,
                                  payload={"note": "deterministic archive first"}), "logger"),
        ]
        section = syn.build_archive_section("2026-06-21", events)
        self.assertIn("## 2026-06-21", section)
        self.assertIn("### Sessions", section)
        self.assertIn("### Commits", section)
        self.assertIn("feat: M8", section)
        self.assertIn("### Files changed", section)
        self.assertIn("synthesize.py", section)        # from commit files
        self.assertIn("bus.py", section)                # from FILE_CHANGE basename
        self.assertIn("### Narration", section)
        self.assertIn("deterministic archive first", section)

    def test_archive_renders_agent_activity(self):
        # "what my agents did" must survive in the deterministic (LLM-free) record.
        agent = attributed(make_event(
            AGENT_REPORT, kind="agent", adapter="agent_ingest", ts_wall=TS,
            identity="agent:claude-code",
            payload={"repo": "github.com/acme/checkout", "tool": "claude-code",
                     "summary": "opened PR #482 with rounding fix",
                     "files": ["src/checkout/currency.ts"]}), "logger")
        section = syn.build_archive_section("2026-06-21", [agent])
        self.assertIn("### Agent activity", section)
        self.assertIn("agent:claude-code", section)
        self.assertIn("opened PR #482", section)
        self.assertIn("currency.ts", section)            # agent files folded in

    def test_clipboard_counted_not_dumped(self):
        clip = attributed(make_event(CLIPBOARD, kind="intent", adapter="intent_bridge",
                                    ts_wall=TS, payload={"kind": "url", "host": "github.com"}),
                          "logger")
        section = syn.build_archive_section("2026-06-21", [clip])
        self.assertIn("### Clipboard captures: 1", section)

    def test_summarize_event_idle_is_empty(self):
        idle = make_event(IDLE_START, kind="os", adapter="os_focus", ts_wall=TS,
                          payload={"idle_after_sec": 700})
        self.assertEqual(syn.summarize_event(idle), "")


# --------------------------------------------------------------------------- #
class ProjectSynthesis(unittest.TestCase):
    def test_overview_split_on_separator(self):
        ev = focus("editor", pid="logger")
        client = FakeClient(_overview_reply(daily="Built the overview writer."))
        pd = syn.synthesize_project(PROJECTS[0], [ev], "old overview",
                                    today="2026-06-21", client=client)
        self.assertEqual(client.calls, 1)
        self.assertIn("## Current State", pd.overview_md)
        self.assertEqual(pd.daily_paragraph, "Built the overview writer.")
        self.assertIsNone(pd.error)
        self.assertTrue(pd.archive_section.startswith("---"))

    def test_no_separator_still_writes_overview(self):
        ev = focus("editor", pid="logger")
        client = FakeClient("# Logger\n## Current State\nJust the overview, no separator.\n")
        pd = syn.synthesize_project(PROJECTS[0], [ev], "old", today="2026-06-21", client=client)
        self.assertIn("no separator", pd.overview_md)
        self.assertEqual(pd.daily_paragraph, "")

    def test_llm_failure_preserves_overview_and_archive(self):
        ev = focus("editor", pid="logger")
        client = FakeClient(LLMError("openrouter down"))
        pd = syn.synthesize_project(PROJECTS[0], [ev], "PRIOR OVERVIEW TEXT",
                                    today="2026-06-21", client=client)
        self.assertEqual(pd.overview_md, "PRIOR OVERVIEW TEXT")       # unchanged
        self.assertIn("### Sessions", pd.archive_section)        # archive still built
        self.assertIsNotNone(pd.error)

    def test_no_client_builds_archive_only(self):
        ev = focus("editor", pid="logger")
        pd = syn.synthesize_project(PROJECTS[0], [ev], "stub", today="2026-06-21", client=None)
        self.assertEqual(pd.llm_calls, 0)
        self.assertIn("### Sessions", pd.archive_section)


# --------------------------------------------------------------------------- #
class ExecSummary(unittest.TestCase):
    def test_llm_exec_summary(self):
        client = FakeClient("Solid day across two projects.\n- logger: shipped M8\n")
        body, err = syn.synthesize_exec_summary(
            {"logger": "Shipped M8.", "shoes": "Read reviews."}, "2026-06-21", client=client)
        self.assertIn("Solid day", body)
        self.assertIsNone(err)
        self.assertEqual(client.calls, 1)

    def test_exec_summary_falls_back_on_failure(self):
        client = FakeClient(LLMError("down"))
        body, err = syn.synthesize_exec_summary(
            {"logger": "Shipped M8."}, "2026-06-21", client=client)
        self.assertIn("Shipped M8.", body)      # deterministic fallback content
        self.assertIsNotNone(err)

    def test_empty_paragraphs_no_summary(self):
        body, err = syn.synthesize_exec_summary({}, "2026-06-21", client=None)
        self.assertEqual(body, "")
        self.assertIsNone(err)


# --------------------------------------------------------------------------- #
class RunDriver(unittest.TestCase):
    def setUp(self):
        self.out = Path(tempfile.mkdtemp(prefix="sal_synth_test_"))

    def tearDown(self):
        shutil.rmtree(self.out, ignore_errors=True)

    def test_run_writes_all_artifacts(self):
        events = [
            focus("logger editor", pid="logger", active_file="throughlog/synthesize.py"),
            focus("shoe review", pid="shoes", process="EXCEL.EXE"),
        ]
        client = FakeClient(_overview_reply(daily="Daily paragraph here."))
        res = syn.run(events, PROJECTS, journal_dir=self.out, client=client, today="2026-06-21")

        self.assertEqual(len(res.projects), 2)
        for pid in ("logger", "shoes"):
            self.assertTrue((self.out / f"project_{pid}" / "overview.md").exists())
            self.assertTrue((self.out / f"project_{pid}" / "archive.md").exists())
        daily = (self.out / "daily.md").read_text(encoding="utf-8")
        self.assertIn("## 2026-06-21", daily)
        self.assertIn("**logger**", daily)
        exec_doc = (self.out / "executive_summary.md").read_text(encoding="utf-8")
        self.assertIn("Executive Summary", exec_doc)

    def test_run_archive_appends_across_calls(self):
        ev1 = focus("day one", pid="logger", ts="2026-06-21T10:00:00+03:00")
        ev2 = focus("day two", pid="logger", ts="2026-06-22T10:00:00+03:00")
        client = FakeClient(_overview_reply())
        syn.run([ev1], PROJECTS, journal_dir=self.out, client=client, today="2026-06-21")
        syn.run([ev2], PROJECTS, journal_dir=self.out, client=client, today="2026-06-22")
        archive = (self.out / "project_logger" / "archive.md").read_text(encoding="utf-8")
        self.assertIn("## 2026-06-21", archive)
        self.assertIn("## 2026-06-22", archive)

    def test_run_offline_archive_and_deterministic_summary(self):
        # No client: archive + no overview rewrite (stub stays), no daily -> no exec doc.
        events = [focus("logger editor", pid="logger")]
        res = syn.run(events, PROJECTS, journal_dir=self.out, client=None, today="2026-06-21")
        archive = (self.out / "project_logger" / "archive.md").read_text(encoding="utf-8")
        self.assertIn("### Sessions", archive)
        self.assertEqual(res.exec_summary, "")          # no daily paragraphs -> no exec
        overview = (self.out / "project_logger" / "overview.md").read_text(encoding="utf-8")
        self.assertIn("ThroughLog", overview)


# --------------------------------------------------------------------------- #
class PersistedDayShape(unittest.TestCase):
    """`journal/shapes/` keeps the ribbon after retention purges `data/events/`."""

    def setUp(self):
        self.out = Path(tempfile.mkdtemp(prefix="tl_shape_test_"))

    def tearDown(self):
        shutil.rmtree(self.out, ignore_errors=True)

    def _shape_file(self, day="2026-06-21"):
        return self.out / syn.SHAPES_DIR / f"{day}.json"

    def test_a_run_writes_one_shape_per_day_it_saw(self):
        res = syn.run([focus("a", pid="logger", ts="2026-06-21T10:00:00+03:00"),
                       focus("b", pid="logger", ts="2026-06-22T10:00:00+03:00")],
                      PROJECTS, journal_dir=self.out, client=None, today="2026-06-22")
        self.assertEqual(res.shapes, ["2026-06-21", "2026-06-22"])
        self.assertTrue(self._shape_file("2026-06-21").exists())
        self.assertTrue(self._shape_file("2026-06-22").exists())

    def test_the_shape_reads_back_as_the_day_it_described(self):
        syn.run([focus("a", pid="logger", duration=1800)], PROJECTS,
                journal_dir=self.out, client=None, today="2026-06-21")
        shape = syn.load_day_shape(self.out, "2026-06-21")
        self.assertEqual(shape.date, "2026-06-21")
        self.assertEqual([b.project_id for b in shape.blocks], ["logger"])
        self.assertEqual(shape.active_sec, 1800)

    def test_either_spelling_of_the_date_finds_it(self):
        # The store names days 20260621 and the journal 2026-06-21.
        syn.run([focus("a", pid="logger")], PROJECTS, journal_dir=self.out,
                client=None, today="2026-06-21")
        self.assertIsNotNone(syn.load_day_shape(self.out, "20260621"))
        self.assertIsNotNone(syn.load_day_shape(self.out, "2026-06-21"))

    def test_a_missing_or_corrupt_shape_reads_as_none_not_a_crash(self):
        self.assertIsNone(syn.load_day_shape(self.out, "2026-01-01"))
        (self.out / syn.SHAPES_DIR).mkdir(parents=True, exist_ok=True)
        self._shape_file().write_text("{not json", encoding="utf-8")
        self.assertIsNone(syn.load_day_shape(self.out, "2026-06-21"))

    def test_it_carries_no_title_no_path_and_no_anchor(self):
        # The reason it is safe to keep in the tier retention never ages out.
        syn.run([focus("secret client portal", pid="logger",
                       active_file="~/dev/acme/billing.py")],
                PROJECTS, journal_dir=self.out, client=None, today="2026-06-21")
        text = self._shape_file().read_text(encoding="utf-8")
        for leak in ("secret", "acme", "billing.py", "anchor", "process", "path"):
            self.assertNotIn(leak, text, leak)

    def test_it_is_written_without_an_llm_and_before_one_could_fail(self):
        res = syn.run([focus("a", pid="logger")], PROJECTS, journal_dir=self.out,
                      client=FakeClient(LLMError("down")), today="2026-06-21")
        self.assertEqual(res.shapes, ["2026-06-21"])
        self.assertTrue(self._shape_file().exists())

    def test_re_running_a_day_replaces_its_shape_rather_than_appending(self):
        # What makes `tl forget` + re-synthesize actually shrink the day.
        two = [focus("a", pid="logger", ts="2026-06-21T10:00:00+03:00"),
               focus("b", pid="logger", ts="2026-06-21T18:00:00+03:00")]
        syn.run(two, PROJECTS, journal_dir=self.out, client=None, today="2026-06-21")
        self.assertEqual(len(syn.load_day_shape(self.out, "2026-06-21").blocks), 2)
        syn.run(two[:1], PROJECTS, journal_dir=self.out, client=None,
                today="2026-06-21")
        self.assertEqual(len(syn.load_day_shape(self.out, "2026-06-21").blocks), 1)

    def test_a_reused_run_still_refreshes_the_shape(self):
        # skip_unchanged short-circuits the LLM tiers; the shape is deterministic
        # and must not be skipped with them.
        opts = replace(syn.DEFAULT_SYNTHESIS, skip_unchanged=True)
        evs = [focus("a", pid="logger")]
        syn.run(evs, PROJECTS, journal_dir=self.out, client=FakeClient(
            _overview_reply()), today="2026-06-21", options=opts)
        self._shape_file().unlink()
        res = syn.run(evs, PROJECTS, journal_dir=self.out, client=FakeClient(
            _overview_reply()), today="2026-06-21", options=opts)
        self.assertEqual(res.shapes, ["2026-06-21"])
        self.assertTrue(self._shape_file().exists())

    def test_an_unparseable_date_is_not_written_as_a_day(self):
        ev = focus("a", pid="logger", ts="not a timestamp")
        res = syn.run([ev], PROJECTS, journal_dir=self.out, client=None,
                      today="2026-06-21")
        self.assertEqual(res.shapes, [])


# --------------------------------------------------------------------------- #
class SkipUnchanged(unittest.TestCase):
    """The opt-in re-run economy: an unchanged project reuses its LLM output instead of
    re-billing; any change re-synthesizes it; default OFF is byte-identical to before."""

    def setUp(self):
        self.out = Path(tempfile.mkdtemp(prefix="tl_skip_test_"))

    def tearDown(self):
        shutil.rmtree(self.out, ignore_errors=True)

    def test_unchanged_rerun_makes_no_llm_calls(self):
        opts = SynthesisOptions(skip_unchanged=True)
        events = [focus("logger editor", pid="logger",
                        active_file="throughlog/synthesize.py")]
        c1 = FakeClient(_overview_reply(daily="Day one."))
        syn.run(events, PROJECTS, journal_dir=self.out, client=c1,
                today="2026-06-21", options=opts)
        self.assertGreater(c1.calls, 0)
        overview_before = (self.out / "project_logger" / "overview.md").read_text("utf-8")

        # Re-run the SAME batch: nothing moved -> zero LLM calls, output untouched.
        c2 = FakeClient(_overview_reply(daily="SHOULD NOT APPEAR"))
        res = syn.run(events, PROJECTS, journal_dir=self.out, client=c2,
                      today="2026-06-22", options=opts)
        self.assertEqual(c2.calls, 0)
        self.assertEqual((self.out / "project_logger" / "overview.md").read_text("utf-8"),
                         overview_before)
        self.assertEqual(res.exec_summary, "")      # exec not rebuilt; on-disk copy stays
        self.assertTrue((self.out / "executive_summary.md").exists())
        # The deterministic archive is still present after the skip.
        self.assertIn("## 2026-06-21",
                      (self.out / "project_logger" / "archive.md").read_text("utf-8"))

    def test_changed_events_rerun_resynthesizes(self):
        opts = SynthesisOptions(skip_unchanged=True)
        c1 = FakeClient(_overview_reply())
        syn.run([focus("v1", pid="logger", ts="2026-06-21T10:00:00+03:00")],
                PROJECTS, journal_dir=self.out, client=c1, today="2026-06-21", options=opts)
        c2 = FakeClient(_overview_reply())
        syn.run([focus("v2 different work", pid="logger", ts="2026-06-21T11:00:00+03:00")],
                PROJECTS, journal_dir=self.out, client=c2, today="2026-06-21", options=opts)
        self.assertGreater(c2.calls, 0)             # content changed -> re-synthesized

    def test_unchanged_day_is_never_rebilled_even_without_the_flag(self):
        # The per-day watermark is the pipeline's contract, not an opt-in: `skip_unchanged`
        # is only the coarser whole-batch guard layered on top. Before this, every run
        # re-synthesized the entire corpus, which is what made a nightly run unfinishable.
        events = [focus("logger editor", pid="logger")]
        syn.run(events, PROJECTS, journal_dir=self.out,
                client=FakeClient(_overview_reply()), today="2026-06-21")
        self.assertTrue((self.out / syn.SYNTH_STATE_FILE).exists())
        c2 = FakeClient(_overview_reply())
        syn.run(events, PROJECTS, journal_dir=self.out, client=c2, today="2026-06-21")
        self.assertEqual(c2.calls, 0)               # same day, same events -> nothing to do

    def test_redo_ignores_the_watermark(self):
        events = [focus("logger editor", pid="logger")]
        syn.run(events, PROJECTS, journal_dir=self.out,
                client=FakeClient(_overview_reply()), today="2026-06-21")
        c2 = FakeClient(_overview_reply())
        syn.run(events, PROJECTS, journal_dir=self.out, client=c2, today="2026-06-21",
                options=SynthesisOptions(redo=True))
        self.assertGreater(c2.calls, 0)             # the escape hatch for improved prompts

    def test_state_file_written_when_enabled(self):
        syn.run([focus("x", pid="logger")], PROJECTS, journal_dir=self.out,
                client=FakeClient(_overview_reply()), today="2026-06-21",
                options=SynthesisOptions(skip_unchanged=True))
        self.assertTrue((self.out / syn.SYNTH_STATE_FILE).exists())


# --------------------------------------------------------------------------- #
class WatermarkRecordsOnlyRealEntries(unittest.TestCase):
    """A day is recorded as entried only when an entry was really written for it.

    The watermark's whole value is that it is never revisited, which is exactly why
    it must not accept a degrade. An entry that falls back to its archive section
    (no key, or the provider's daily cap spent) still lands in the journal — and the
    old code recorded that as done, so the fallback became permanent and the day
    could only be rescued with `--redo` over the whole window. Every test here is the
    same shape: degrade, then come back with a working model and check the day is
    still owed."""

    def setUp(self):
        self.out = Path(tempfile.mkdtemp(prefix="tl_watermark_test_"))
        self.opts = SynthesisOptions(write_entries=True)
        self.events = [focus("logger editor", pid="logger",
                             active_file="throughlog/synthesize.py")]

    def tearDown(self):
        shutil.rmtree(self.out, ignore_errors=True)

    def _entries(self):
        p = self.out / "project_logger" / "entries" / "2026-06.md"
        return p.read_text(encoding="utf-8") if p.exists() else ""

    def _entered_days(self):
        state = json.loads((self.out / syn.SYNTH_STATE_FILE).read_text(encoding="utf-8"))
        return (state.get("logger") or {}).get("entered_days") or {}

    def _run(self, client, **kw):
        return syn.run(self.events, PROJECTS, journal_dir=self.out, client=client,
                       today="2026-06-21", options=replace(self.opts, **kw))

    def test_a_keyless_run_never_claims_the_day_was_entried(self):
        # The one that actually bit: a `--no-llm` sweep to rebuild the archives marked a
        # month of days done, so the prose could never arrive once a key was available.
        self._run(None)
        self.assertEqual(self._entered_days(), {})
        fake = TieredFake("Worked on the packer; the budget maths was the problem.")
        self._run(fake)
        self.assertGreater(fake.entry_calls, 0)
        self.assertIn("budget maths", self._entries())

    def test_a_degraded_entry_is_retried_rather_than_locked_in(self):
        down = TieredFake("unused", fail_entry=True)
        self._run(down)
        self.assertGreater(down.entry_calls, 0)         # it tried
        self.assertEqual(self._entered_days(), {})      # and does not claim success
        back = TieredFake("Real prose about the day.")
        self._run(back)
        self.assertGreater(back.entry_calls, 0)
        self.assertIn("Real prose about the day.", self._entries())

    def test_skip_unchanged_cannot_swallow_a_day_still_owed_an_entry(self):
        # The batch fingerprint says "nothing arrived", which is true and beside the
        # point: the cheapest run and the one that never recovers were the same run.
        self._run(TieredFake("unused", fail_entry=True), skip_unchanged=True)
        back = TieredFake("Recovered prose.")
        self._run(back, skip_unchanged=True)
        self.assertGreater(back.entry_calls, 0)
        self.assertIn("Recovered prose.", self._entries())

    def test_a_day_written_properly_is_still_never_written_twice(self):
        # The other half of the contract — the retry must not become a re-run.
        first = TieredFake("The day, written once.")
        self._run(first)
        self.assertEqual(list(self._entered_days()), ["20260621"])
        second = TieredFake("SHOULD NOT APPEAR")
        self._run(second)
        self.assertEqual(second.entry_calls, 0)
        self.assertNotIn("SHOULD NOT APPEAR", self._entries())

    def test_entries_off_still_watermarks_the_day(self):
        # Nothing is owed per-day when there are no entries, so the watermark goes on
        # guarding the tier that does run. Without this the overview is re-billed nightly.
        first = FakeClient(_overview_reply())
        syn.run(self.events, PROJECTS, journal_dir=self.out, client=first,
                today="2026-06-21", options=SynthesisOptions(write_entries=False))
        self.assertEqual(list(self._entered_days()), ["20260621"])
        second = FakeClient(_overview_reply())
        syn.run(self.events, PROJECTS, journal_dir=self.out, client=second,
                today="2026-06-21", options=SynthesisOptions(write_entries=False))
        self.assertEqual(second.calls, 0)


# --------------------------------------------------------------------------- #
class DetailedEntries(unittest.TestCase):
    def setUp(self):
        self.out = Path(tempfile.mkdtemp(prefix="tl_entries_test_"))
        self.proj = {"id": "logger", "name": "ThroughLog",
                     "description": "the pipeline",
                     "signals": {"entry_extract": ["params and values tried"]}}

    def tearDown(self):
        shutil.rmtree(self.out, ignore_errors=True)

    def _entries_dir(self, pid="logger"):
        return self.out / f"project_{pid}" / "entries"

    def test_off_by_default_writes_no_entries(self):
        # The library default (no options) is OFF -> byte-identical to before the feature.
        ev = focus("editor", pid="logger")
        client = FakeClient(_overview_reply())
        pd = syn.synthesize_project(PROJECTS[0], [ev], "old", today="2026-06-21",
                                    client=client)
        self.assertEqual(client.calls, 1)               # only the overview call, no entries
        self.assertEqual(pd.entries_by_period, {})
        syn.run([ev], PROJECTS, journal_dir=self.out, client=client, today="2026-06-21")
        self.assertFalse(self._entries_dir().exists())

    def test_entries_on_writes_month_file_with_specifics(self):
        ev = focus("tuning", pid="logger", ts="2026-06-21T10:00:00+03:00")
        client = TieredFake("Tried damping=0.1, 0.2; best RMSE 0.044 at 0.2.")
        syn.run([ev], [self.proj], journal_dir=self.out, client=client,
                today="2026-06-21", options=SynthesisOptions(write_entries=True))
        jfile = self._entries_dir() / "2026-06.md"
        self.assertTrue(jfile.exists())
        text = jfile.read_text(encoding="utf-8")
        self.assertIn("## 2026-06-21", text)
        self.assertIn("damping=0.1", text)              # specifics preserved
        self.assertIn("RMSE 0.044", text)
        self.assertEqual(client.entry_calls, 1)

    def test_living_doc_is_fed_entries_and_told_high_level(self):
        ev = focus("tuning", pid="logger")
        client = TieredFake("Tried damping=0.1, 0.2.")
        syn.synthesize_project(self.proj, [ev], "old", today="2026-06-21",
                               client=client, options=SynthesisOptions(write_entries=True))
        overview_user = client.overview_user()
        self.assertIn("damping=0.1", overview_user)         # fed the entry text
        self.assertIn("STAY HIGH-LEVEL", overview_user)     # rollup directive present

    def test_entries_idempotent_per_day(self):
        opts = SynthesisOptions(write_entries=True)
        c1 = TieredFake("First entry for the day.")
        syn.run([focus("a", pid="logger", ts="2026-06-21T10:00:00+03:00")],
                [self.proj], journal_dir=self.out, client=c1, today="2026-06-21", options=opts)
        c2 = TieredFake("Revised entry for the same day.")
        syn.run([focus("a redux", pid="logger", ts="2026-06-21T11:00:00+03:00")],
                [self.proj], journal_dir=self.out, client=c2, today="2026-06-21", options=opts)
        text = (self._entries_dir() / "2026-06.md").read_text(encoding="utf-8")
        self.assertEqual(text.count("## 2026-06-21"), 1)     # replaced, not duplicated
        self.assertIn("Revised entry", text)
        self.assertNotIn("First entry", text)

    def test_entries_routes_to_month_files(self):
        opts = SynthesisOptions(write_entries=True)
        events = [focus("june", pid="logger", ts="2026-06-30T10:00:00+03:00"),
                  focus("july", pid="logger", ts="2026-07-01T10:00:00+03:00")]
        syn.run(events, [self.proj], journal_dir=self.out,
                client=TieredFake("entry"), today="2026-07-01", options=opts)
        months = sorted(p.name for p in self._entries_dir().glob("*.md"))
        self.assertEqual(months, ["2026-06.md", "2026-07.md"])

    def test_entries_failure_falls_back_to_archive_section(self):
        ev = focus("editor", pid="logger", active_file="throughlog/x.py")
        client = TieredFake("unused", fail_entry=True)
        pd = syn.synthesize_project(self.proj, [ev], "PRIOR", today="2026-06-21",
                                    client=client, options=SynthesisOptions(write_entries=True))
        entry = pd.entries_by_period["2026-06"]
        self.assertIn("### Sessions", entry)             # deterministic archive fallback
        self.assertIsNotNone(pd.entry_error)
        self.assertIn("### Sessions", pd.archive_section)  # archive still built
        self.assertNotEqual(pd.overview_md, "PRIOR")          # overview call still ran


class PeriodFake:
    """Routes by system message: entries, period-summary, or overview replies. Records
    the period-summary user prompt and can be told to fail the period call."""
    def __init__(self, entry_reply="entry", period_reply="WEEKLY ROLLUP",
                 fail_period=False):
        self.entry_reply = entry_reply
        self.period_reply = period_reply
        self.fail_period = fail_period
        self.overview_reply = _overview_reply()
        self.period_calls = 0
        self.period_user = ""

    def chat(self, system, user, **kw):
        if system == ENTRY_SYSTEM:
            return self.entry_reply
        if system == PERIOD_SUMMARY_SYSTEM:
            self.period_calls += 1
            self.period_user = user
            if self.fail_period:
                raise LLMError("period model down")
            return self.period_reply
        return self.overview_reply


class OverBudgetSingleDay(unittest.TestCase):
    """A day too big for ONE call must still get prose.

    The packer cuts only between days, so a single over-budget day used to form its own
    oversized unit and be sent anyway. A 128k cloud window hides that; an 8k local window
    rejects the request outright (measured: a 370-event day renders ~13.4k tokens against
    an 8192 window -> HTTP 400 -> every busy day silently degrades to the raw archive)."""

    def _day(self, n, ts="2026-06-21T10:00:00+03:00"):
        return [focus(f"editing module_{i}.py - Visual Studio Code", pid="logger",
                      active_file=f"C:/repo/module_{i}.py", ts=ts) for i in range(n)]

    def test_a_day_that_fits_is_one_chunk(self):
        evs = self._day(3)
        self.assertEqual(syn.chunk_day_by_budget(evs, 100_000), [evs])

    def test_unbounded_budget_never_splits(self):
        evs = self._day(50)
        self.assertEqual(len(syn.chunk_day_by_budget(evs, 0)), 1)

    def test_over_budget_day_splits_and_keeps_every_event(self):
        evs = self._day(40)
        budget = syn.est_tokens(syn._raw_day_block(evs)) // 4
        chunks = syn.chunk_day_by_budget(evs, budget)
        self.assertGreater(len(chunks), 1)
        self.assertEqual([e for c in chunks for e in c], evs)     # C5 — nothing dropped
        for c in chunks[:-1]:
            self.assertLessEqual(syn.est_tokens(syn._raw_day_block(c)), budget)

    def test_entry_call_is_split_so_prose_survives_a_small_window(self):
        evs = self._day(40)
        by_date = {"20260621": evs}
        budget = syn.est_tokens(syn._raw_day_block(evs)) // 4
        client = FakeClient("Worked through the module edits.")
        opts = SynthesisOptions(write_entries=True, entry_batch="adaptive",
                                max_input_tokens=budget)
        sections, feeds, calls, errs = syn._entry_for_unit(
            PROJECTS[0], ["20260621"], by_date, client, opts)

        self.assertGreater(calls, 1)                              # split across calls
        self.assertEqual(errs, [])
        self.assertIn("Worked through the module edits.", sections["20260621"])
        # Every chunk's prompt fits the budget — the whole point of the split.
        for _system, user in client.sent:
            self.assertLessEqual(syn.est_tokens(user), budget * 2)
        # One day heading, not one per chunk.
        self.assertEqual(sections["20260621"].count("## 2026-06-21"), 1)

    def test_the_budget_pays_for_the_prompt_scaffolding_too(self):
        """The packer measured only the rendered event block, so the system prompt, project
        description and keyword list rode along unbudgeted — a real request is always bigger
        than the batch the caller sized."""
        project = {"id": "logger", "name": "ThroughLog",
                   "description": "d " * 400,
                   "signals": {"keywords": [f"kw{i}" for i in range(60)]}}
        opts = SynthesisOptions(write_entries=True, entry_batch="adaptive",
                                max_input_tokens=5461)
        overhead = syn.entry_prompt_overhead(project)
        self.assertGreater(overhead, 100)                        # the template is not free
        tightened = syn.budget_for_events(project, opts)
        self.assertEqual(tightened.max_input_tokens, 5461 - overhead)
        # Unbounded stays unbounded — cloud path untouched.
        self.assertEqual(
            syn.budget_for_events(project, replace(opts, max_input_tokens=0)).max_input_tokens, 0)

    def test_rendered_entry_prompt_fits_the_window(self):
        """The assertion the earlier tests were missing: measure the prompt that is
        actually SENT, not the block that goes into it."""
        window, reply = 8192, 1500
        budget = (window - reply) * 2 // 3
        project = {"id": "logger", "name": "ThroughLog",
                   "description": "a long project description. " * 60,
                   "signals": {"keywords": [f"kw{i}" for i in range(40)]}}
        evs = self._day(300)
        by_date = {"20260621": evs}
        opts = syn.budget_for_events(
            project, SynthesisOptions(write_entries=True, entry_batch="adaptive",
                                      max_input_tokens=budget, entry_max_tokens=reply))
        client = FakeClient("Prose.")
        syn._entry_for_unit(project, ["20260621"], by_date, client, opts)

        self.assertGreater(len(client.sent), 1)                  # it did have to split
        for system, user in client.sent:
            total = syn.est_tokens(system) + syn.est_tokens(user) + reply
            self.assertLessEqual(total, window,
                                 f"request of {total} tok would be rejected by a {window} window")

    def test_one_failed_chunk_still_yields_the_others(self):
        evs = self._day(40)
        by_date = {"20260621": evs}
        budget = syn.est_tokens(syn._raw_day_block(evs)) // 4

        class FlakyFirst:
            def __init__(self):
                self.calls = 0

            def chat(self, system, user, **kw):
                self.calls += 1
                if self.calls == 1:
                    raise LLMError("model down")
                return "Second half went fine."

        client = FlakyFirst()
        opts = SynthesisOptions(write_entries=True, entry_batch="adaptive",
                                max_input_tokens=budget)
        sections, _feeds, calls, errs = syn._entry_for_unit(
            PROJECTS[0], ["20260621"], by_date, client, opts)
        self.assertTrue(errs)
        self.assertIn("Second half went fine.", sections["20260621"])

    def test_every_chunk_failing_falls_back_to_the_archive(self):
        evs = self._day(40)
        by_date = {"20260621": evs}
        budget = syn.est_tokens(syn._raw_day_block(evs)) // 4
        opts = SynthesisOptions(write_entries=True, entry_batch="adaptive",
                                max_input_tokens=budget)
        sections, _feeds, calls, errs = syn._entry_for_unit(
            PROJECTS[0], ["20260621"], by_date, FakeClient(LLMError("dead")), opts)
        self.assertEqual(calls, 0)
        self.assertTrue(errs)
        self.assertIn("module_0.py", sections["20260621"])         # deterministic archive


class EchoedPromptIsAFailure(unittest.TestCase):
    """A small model handing the prompt back is a failure that is not empty, so the
    empty-reply check waved it through and the scaffolding landed in the journal looking
    like a real entry. Observed live from qwen2.5-1.5b-Q4."""

    PROMPT = (
        "PROJECT: \"Smart Activity Logger\"\n"
        "DATE: 2026-08-06\n"
        "For THIS project, be especially sure to capture: the signal stack and the gate\n"
        "[22:33] file modified: ~/repo/tests/test_nightly.py\n"
        "[22:33] file modified: ~/repo/tests/test_onboard.py\n"
        "[22:34] file modified: ~/repo/tests/test_os_focus.py\n"
    )

    def test_verbatim_echo_is_caught(self):
        self.assertTrue(syn.is_echoed_prompt(self.PROMPT, self.PROMPT))

    def test_fenced_echo_is_caught(self):
        self.assertTrue(syn.is_echoed_prompt(f"```markdown\n{self.PROMPT}```", self.PROMPT))

    def test_real_prose_is_not_flagged_even_when_it_quotes_a_line(self):
        prose = (
            "Spent the evening on the test suite, touching the nightly scheduler and the\n"
            "onboarding path. The focus-probe tests were updated alongside them, which\n"
            "suggests the platform dispatch changed shape rather than just gaining cases.\n"
            "[22:33] file modified: ~/repo/tests/test_nightly.py\n"
        )
        self.assertFalse(syn.is_echoed_prompt(prose, self.PROMPT))

    def test_short_replies_are_left_alone(self):
        self.assertFalse(syn.is_echoed_prompt("Fixed the gate.", self.PROMPT))

    def test_reformatted_echo_still_counts_as_echo(self):
        """The live miss: chunk 4 of 4 handed the task instruction back wrapped in `**...**`
        and bulleted the event lines, so exact matching scored it as original writing and it
        landed just under the threshold. Re-decoration is not authorship."""
        reply = (
            "- **[22:33] file modified: ~/repo/tests/test_nightly.py**\n"
            "* [22:33] file modified: ~/repo/tests/test_onboard.py\n"
            "1. [22:34] file modified: ~/repo/tests/test_os_focus.py\n"
            "> **For THIS project, be especially sure to capture: the signal stack and the gate**\n"
        )
        self.assertTrue(syn.is_echoed_prompt(reply, self.PROMPT))

    def test_normalizing_does_not_reach_inside_the_line(self):
        """_echo_norm strips decoration only. A sentence that merely *mentions* a file is
        still original writing, and bulleting a real observation must not make it an echo."""
        self.assertEqual(syn._echo_norm("  - **hello world**  "), "hello world")
        self.assertEqual(syn._echo_norm("2) *nested `code` here*"), "nested `code` here")
        self.assertEqual(syn._echo_norm("plain line"), "plain line")
        self.assertEqual(syn._echo_norm("a * b and c * d"), "a * b and c * d")   # not emphasis
        prose = (
            "- Reworked the nightly scheduler so a missed window retries at next launch.\n"
            "- Onboarding now merges rather than clobbers an existing project entry.\n"
            "- Focus probes moved behind the platform dispatch, tests updated to match.\n"
        )
        self.assertFalse(syn.is_echoed_prompt(prose, self.PROMPT))

    def test_the_real_failure_shape_is_caught(self):
        """The live failure was not a *pure* echo: the model added a heading of its own and
        stopped mid-line, so an equality check would have missed it. Verified against the
        captured reply from a real qwen2.5-1.5b run before being pinned here."""
        reply = (
            "**2026-08-06 (part 1/3)**\n"                     # model-authored, not echoed
            "\n"
            "[22:33] file modified: ~/repo/tests/test_nightly.py\n"
            "[22:33] file modified: ~/repo/tests/test_onboard.py\n"
            "[22:34] file modified: ~/repo/tests/test_os_focus.py\n"
            "[22:34] file modified: ~/repo/thro\n"            # truncated mid-path
        )
        self.assertTrue(syn.is_echoed_prompt(reply, self.PROMPT))

    def test_echo_degrades_to_the_deterministic_archive(self):
        evs = [focus("editing gate.py - Visual Studio Code", pid="logger",
                     active_file="C:/repo/gate.py")]
        by_date = {"20260621": evs}

        class Echoer:
            def chat(self, system, user, **kw):
                return user                                  # hand the prompt straight back

        sections, _feeds, calls, errs = syn._entry_for_unit(
            PROJECTS[0], ["20260621"], by_date, Echoer(),
            SynthesisOptions(write_entries=True, entry_batch="adaptive"))
        self.assertEqual(calls, 0)
        self.assertTrue(any("echoed" in e for e in errs), errs)
        self.assertNotIn("ACTIVITY ON", sections["20260621"])
        self.assertIn("gate.py", sections["20260621"])        # archive fallback, not scaffolding


class PeriodKey(unittest.TestCase):
    def test_month_and_week(self):
        self.assertEqual(syn._period_key("20260621", "month"), "2026-06")
        self.assertEqual(syn._period_key("20260621", "week"), "2026-W25")
        self.assertEqual(syn._period_key("20260622", "week"), "2026-W26")  # Monday -> next week

    def test_junk(self):
        self.assertEqual(syn._period_key("nope", "month"), "0000-00")
        self.assertEqual(syn._period_key("nope", "week"), "0000-W00")


class PeriodSummary(unittest.TestCase):
    def setUp(self):
        self.out = Path(tempfile.mkdtemp(prefix="sal_period_test_"))
        self.proj = {"id": "logger", "name": "ThroughLog", "description": "the pipeline"}

    def tearDown(self):
        shutil.rmtree(self.out, ignore_errors=True)

    def _summaries(self):
        sdir = self.out / "summaries"
        return sorted(p.name for p in sdir.glob("*.md")) if sdir.is_dir() else []

    def test_off_by_default_writes_no_summaries(self):
        # Function-level default summary_cadence='off' -> byte-identical (no summaries dir).
        ev = focus("a", pid="logger")
        syn.run([ev], [self.proj], journal_dir=self.out,
                client=PeriodFake(), today="2026-06-21",
                options=SynthesisOptions(write_entries=True))
        self.assertFalse((self.out / "summaries").exists())

    def test_entries_routes_to_week_files(self):
        opts = SynthesisOptions(write_entries=True, entry_period="week")
        events = [focus("sun", pid="logger", ts="2026-06-21T10:00:00+03:00"),   # W25
                  focus("mon", pid="logger", ts="2026-06-22T10:00:00+03:00")]   # W26
        syn.run(events, [self.proj], journal_dir=self.out,
                client=PeriodFake(), today="2026-06-22", options=opts)
        files = sorted(p.name for p in (self.out / "project_logger" / "entries").glob("*.md"))
        self.assertEqual(files, ["2026-W25.md", "2026-W26.md"])

    def test_weekly_summary_written_and_idempotent(self):
        opts = SynthesisOptions(write_entries=True, summary_cadence="weekly")
        c1 = PeriodFake(period_reply="First rollup")
        syn.run([focus("a", pid="logger", ts="2026-06-21T10:00:00+03:00")],
                [self.proj], journal_dir=self.out, client=c1, today="2026-06-21", options=opts)
        self.assertEqual(self._summaries(), ["2026-W25.md"])
        text = (self.out / "summaries" / "2026-W25.md").read_text(encoding="utf-8")
        self.assertIn("Weekly summary — 2026-W25", text)
        self.assertIn("First rollup", text)
        # Re-running the same week replaces (overwrites) the summary, never appends.
        c2 = PeriodFake(period_reply="Second rollup")
        syn.run([focus("a redux", pid="logger", ts="2026-06-21T11:00:00+03:00")],
                [self.proj], journal_dir=self.out, client=c2, today="2026-06-21", options=opts)
        text2 = (self.out / "summaries" / "2026-W25.md").read_text(encoding="utf-8")
        self.assertIn("Second rollup", text2)
        self.assertNotIn("First rollup", text2)

    def test_summary_fed_already_gated_entries_sections(self):
        opts = SynthesisOptions(write_entries=True, summary_cadence="weekly")
        c = PeriodFake(entry_reply="Tried damping=0.2; RMSE 0.044.")
        syn.run([focus("tuning", pid="logger", ts="2026-06-21T10:00:00+03:00")],
                [self.proj], journal_dir=self.out, client=c, today="2026-06-21", options=opts)
        self.assertEqual(c.period_calls, 1)
        self.assertIn("damping=0.2", c.period_user)        # the entry feeds the summary
        self.assertIn("logger", c.period_user)

    def test_summary_llm_failure_falls_back_to_concat(self):
        opts = SynthesisOptions(write_entries=True, summary_cadence="weekly")
        c = PeriodFake(entry_reply="Detailed entries body here.", fail_period=True)
        res = syn.run([focus("a", pid="logger", ts="2026-06-21T10:00:00+03:00")],
                      [self.proj], journal_dir=self.out, client=c, today="2026-06-21",
                      options=opts)
        text = (self.out / "summaries" / "2026-W25.md").read_text(encoding="utf-8")
        self.assertIn("## logger", text)                   # deterministic concat fallback
        self.assertIn("Detailed entries body here.", text)
        self.assertIsNotNone(res.summary_error)

    def test_summarize_period_falls_back_to_archive_without_entries(self):
        # No entries: the summary still works off the deterministic archive sections.
        syn.run([focus("editor", pid="logger", active_file="x.py",
                        ts="2026-06-21T10:00:00+03:00")],
                [self.proj], journal_dir=self.out, client=None, today="2026-06-21")
        body, err = syn.summarize_period(self.out, "2026-W25", "week", client=None)
        self.assertIn("## logger", body)
        self.assertIn("### Sessions", body)                # archive section content
        self.assertIsNone(err)

    def test_summarize_period_empty_when_no_activity(self):
        body, err = syn.summarize_period(self.out, "2026-W01", "week", client=None)
        self.assertEqual(body, "")
        self.assertIsNone(err)


class RolledFileRuns(unittest.TestCase):
    """The day block the entry prompt sees, once file saves are rolled up per run.

    Measured on the real store: 2,186 ``FILE_CHANGE`` events behind 163 distinct paths —
    13.4 saves per file — were 97.9% of that day's prompt. The rollup keeps which files,
    how many times, in which folder, over what span; ``archive.md`` and the raw store are
    untouched, so this is one consumer getting a denser view, not data leaving the system.
    """

    ROOTS = ("~/proj/app",)

    def _at(self, hhmm):
        return f"2026-06-21T{hhmm}:00+03:00"

    # -- A: noise never reaches the prompt ---------------------------------- #
    def test_generated_output_is_not_a_line(self):
        block = syn._raw_day_block([filechange("~/proj/app/build/x.class")], self.ROOTS)
        self.assertEqual(block, "")

    def test_save_scratch_is_not_a_line(self):
        block = syn._raw_day_block(
            [filechange("~/proj/app/src/client.py.tmp.19992.27f0a4208")], self.ROOTS)
        self.assertEqual(block, "")

    def test_marked_generated_payload_is_not_a_line(self):
        # The capture-time mark, not the path rule — a file under no known build folder.
        block = syn._raw_day_block(
            [filechange("~/proj/app/gen/out.txt", generated=True)], self.ROOTS)
        self.assertEqual(block, "")

    def test_single_summarize_event_drops_noise_too(self):
        p = {"path": "~/proj/app/build/x.class", "action": "modified"}
        self.assertEqual(syn.summarize_event(
            make_event(FILE_CHANGE, kind="fs", adapter="fs_git", ts_wall=TS, payload=p)), "")

    # -- B: project-relative paths ------------------------------------------ #
    def test_paths_render_project_relative_and_group_by_folder(self):
        evs = [filechange("~/proj/app/throughlog/gate.py"),
               filechange("~/proj/app/tests/gate.py")]
        block = syn._raw_day_block(evs, self.ROOTS)
        self.assertIn("throughlog/: gate.py", block)
        self.assertIn("tests/: gate.py", block)
        self.assertNotIn("proj/app", block)          # the root prefix is not repeated

    def test_without_roots_paths_fall_back_to_basenames(self):
        block = syn._raw_day_block([filechange("~/proj/app/throughlog/gate.py")])
        self.assertIn("gate.py", block)
        self.assertNotIn("throughlog", block)

    # -- C: the rollup itself ----------------------------------------------- #
    def test_repeated_saves_collapse_to_one_counted_entry(self):
        evs = [filechange("~/proj/app/throughlog/a.py", ts=self._at(f"10:{m:02d}"))
               for m in range(12)]
        block = syn._raw_day_block(evs, self.ROOTS)
        self.assertEqual(block.count("a.py"), 1)
        self.assertIn("a.py x12", block)
        self.assertIn("[10:00-10:11] 12 file changes:", block)

    def test_a_non_modify_action_is_flagged_not_flattened(self):
        evs = [filechange("~/proj/app/a.py"),
               filechange("~/proj/app/a.py", action="deleted", ts=self._at("10:01"))]
        block = syn._raw_day_block(evs, self.ROOTS)
        self.assertIn("a.py x2 (deleted)", block)

    def test_most_touched_file_is_named_first(self):
        evs = ([filechange("~/proj/app/quiet.py")]
               + [filechange("~/proj/app/busy.py", ts=self._at(f"10:{m:02d}"))
                  for m in range(5)])
        line = [l for l in syn._raw_day_block(evs, self.ROOTS).splitlines()
                if l.startswith("  ./")][0]
        self.assertLess(line.index("busy.py"), line.index("quiet.py"))

    def test_a_run_breaks_on_an_intervening_event(self):
        evs = [filechange("~/proj/app/a.py", ts=self._at("10:00")),
               attributed(make_event(GIT_COMMIT, kind="git", adapter="fs_git",
                                     ts_wall=self._at("10:05"),
                                     payload={"repo": "app", "actor": "human",
                                              "message": "feat: land it"}), "logger"),
               filechange("~/proj/app/a.py", ts=self._at("10:10"))]
        block = syn._raw_day_block(evs, self.ROOTS)
        self.assertEqual(block.count("1 file change:"), 2)   # two runs, not one
        self.assertIn("feat: land it", block)
        self.assertLess(block.index("feat: land it"), block.rindex("1 file change:"))

    def test_a_run_breaks_on_a_long_gap(self):
        evs = [filechange("~/proj/app/a.py", ts=self._at("10:00")),
               filechange("~/proj/app/a.py", ts=self._at("11:00"))]   # > 15 min
        self.assertEqual(syn._raw_day_block(evs, self.ROOTS).count("1 file change:"), 2)

    def test_a_short_gap_keeps_one_run(self):
        evs = [filechange("~/proj/app/a.py", ts=self._at("10:00")),
               filechange("~/proj/app/a.py", ts=self._at("10:10"))]   # < 15 min
        self.assertEqual(syn._raw_day_block(evs, self.ROOTS).count("file change"), 1)

    def test_an_unreadable_timestamp_does_not_split_a_run(self):
        evs = [filechange("~/proj/app/a.py", ts="not-a-time"),
               filechange("~/proj/app/a.py", ts="also-not-a-time")]
        self.assertEqual(syn._raw_day_block(evs, self.ROOTS).count("file change"), 1)

    # -- C5: nothing is ever dropped ---------------------------------------- #
    def test_segments_partition_the_day_exactly(self):
        evs = [filechange("~/proj/app/build/x.class"),          # renders to nothing
               make_event(IDLE_START, kind="os", adapter="os_focus", ts_wall=TS,
                          payload={"away_sec": 600}),           # renders to nothing
               filechange("~/proj/app/a.py"),
               focus("editing a.py", pid="logger"),
               filechange("~/proj/app/b.py.tmp.1.ff")]          # trailing carry
        segs = syn._day_segments(evs, self.ROOTS)
        self.assertEqual([e for s, _ in segs for e in s], evs)

    def test_chunking_still_partitions_and_respects_the_budget(self):
        evs = []
        for h in range(9, 18):                                  # 9 runs, hourly
            evs += [filechange(f"~/proj/app/mod_{h}/file_{i}.py", ts=self._at(f"{h}:{i:02d}"))
                    for i in range(6)]
        budget = max(1, syn.est_tokens(syn._raw_day_block(evs, self.ROOTS)) // 3)
        chunks = syn.chunk_day_by_budget(evs, budget, self.ROOTS)
        self.assertGreater(len(chunks), 1)
        self.assertEqual([e for c in chunks for e in c], evs)   # C5 — nothing dropped
        for c in chunks[:-1]:
            self.assertLessEqual(syn.est_tokens(syn._raw_day_block(c, self.ROOTS)), budget)


class Helpers(unittest.TestCase):
    def test_basename_handles_both_separators(self):
        self.assertEqual(syn._basename(r"C:\a\b\c.py"), "c.py")
        self.assertEqual(syn._basename("~/a/b/c.py"), "c.py")

    def test_date_label(self):
        self.assertEqual(syn._date_label("20260621"), "2026-06-21")
        self.assertEqual(syn._date_label("weird"), "weird")


if __name__ == "__main__":
    unittest.main()
