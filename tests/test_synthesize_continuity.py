"""Part C + D — process each day once, and write each day as a continuation.

Two properties that only look independent. C stops the pipeline re-writing days it has
already written (the reason a nightly run became unfinishable); D gives the tier-2 entry
the journal context tier 3 always had, so consecutive days read as one thread instead of
several unrelated ones. They meet in `synthesize_project`: the days C selects are exactly
the days whose entries D has to chain together.

All offline (fake client), deterministic, decoupled from the live registry.
"""
import os
import sys
import json
import shutil
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from throughlog.schema import make_event, FOCUS_SESSION
from throughlog.llm.client import LLMError
from throughlog.llm.prompts import DAILY_SEP, ENTRY_SYSTEM, build_entry_prompt
from throughlog import synthesize as syn
from throughlog.synthesize import SynthesisOptions

PROJECT = {"id": "p1", "name": "P1", "description": "the thing"}


def _ev(day: int, k: int = 0, anchor: str | None = None):
    e = make_event(FOCUS_SESSION, kind="os", adapter="os_focus",
                   ts_wall=f"2026-06-{day:02d}T09:{k % 60:02d}:00+03:00",
                   payload={"anchor": anchor or f"file{k}.py", "process": "Code.exe",
                            "duration_sec": 1200, "mode": "producing",
                            "active_file": f"~/p/p1/file{k}.py"})
    e.attribution.project_id = "p1"
    e.attribution.confidence = 0.95
    e.attribution.method = "signal_path"
    return e


def _overview_reply(state="Mid-flight on the packer.", threads="- packer — in progress"):
    return ("# P1\n**Status:** active | **Last Updated:** 2026-06-30\n\n"
            f"## Current State\n{state}\n\n## Ongoing Threads\n{threads}\n\n"
            "## Chronological Narrative\ny\n\n## Key Artifacts\n- f\n"
            f"{DAILY_SEP}\nDaily line.")


class EntryFake:
    """Entry calls answer with a canned entry and record their prompts; everything else
    gets an overview reply. Routed on the system message, which is one constant per tier."""

    def __init__(self, entry="Worked on the packer; split day boundaries."):
        self.entry = entry
        self.entry_prompts: list[str] = []
        self.calls = 0

    def chat(self, system, user, **kw):
        self.calls += 1
        if system == ENTRY_SYSTEM:
            self.entry_prompts.append(user)
            return self.entry
        return _overview_reply()


# --------------------------------------------------------------------------- #
class DayWatermark(unittest.TestCase):
    """C — a day that has been synthesized is not synthesized again."""

    def setUp(self):
        self.out = Path(tempfile.mkdtemp(prefix="tl_wm_"))
        self.opts = SynthesisOptions(write_entries=True)

    def tearDown(self):
        shutil.rmtree(self.out, ignore_errors=True)

    def _run(self, events, client, **kw):
        return syn.run(events, [PROJECT], journal_dir=self.out, client=client,
                       today="2026-06-30", options=kw.pop("options", self.opts), **kw)

    def test_second_run_over_the_same_days_makes_no_entry_call(self):
        events = [_ev(1), _ev(2), _ev(3)]
        c1 = EntryFake()
        self._run(events, c1)
        self.assertEqual(len(c1.entry_prompts), 3)
        c2 = EntryFake()
        res = self._run(events, c2)
        self.assertEqual(c2.calls, 0)                    # nothing new -> no LLM at all
        self.assertEqual(res.days_written, 0)
        self.assertEqual(res.days_skipped, 3)

    def test_a_changed_day_re_enters_only_that_day(self):
        # Note the event objects are REUSED across runs, exactly as a replay off disk
        # would be: the fingerprint hashes the whole gated dict, event id included.
        events = [_ev(1), _ev(2), _ev(3)]
        self._run(events, EntryFake())
        c2 = EntryFake()
        res = self._run(events + [_ev(2, 7, anchor="late arrival.py")], c2)
        self.assertEqual(len(c2.entry_prompts), 1)
        activity = c2.entry_prompts[0].split("ACTIVITY ON ", 1)[1]
        self.assertTrue(activity.startswith("2026-06-02"))
        self.assertIn("late arrival.py", activity)
        self.assertEqual((res.days_written, res.days_skipped), (1, 2))

    def test_a_new_day_costs_one_entry_not_the_corpus(self):
        events = [_ev(1), _ev(2), _ev(3)]
        self._run(events, EntryFake())
        c2 = EntryFake()
        self._run(events + [_ev(4)], c2)
        self.assertEqual(len(c2.entry_prompts), 1)
        self.assertIn("ACTIVITY ON 2026-06-04", c2.entry_prompts[0])

    def test_legacy_state_reads_as_done_and_is_migrated(self):
        # Pre-existing state files carry `synth_days: [...]` with no hashes. Those days
        # are done — re-entering them on upgrade would re-bill the whole history exactly
        # once, which is the cost this feature exists to avoid.
        (self.out / "project_p1").mkdir(parents=True)
        (self.out / "project_p1" / "overview.md").write_text("# P1\n", encoding="utf-8")
        (self.out / syn.SYNTH_STATE_FILE).write_text(
            json.dumps({"p1": {"fingerprint": "x", "daily": "d",
                               "synth_days": ["20260601", "20260602"]}}), encoding="utf-8")
        c = EntryFake()
        self._run([_ev(1), _ev(2)], c)
        self.assertEqual(c.calls, 0)                 # legacy days are done, not re-billed

    def test_a_write_run_migrates_legacy_days_into_the_hashed_form(self):
        (self.out / "project_p1").mkdir(parents=True)
        (self.out / "project_p1" / "overview.md").write_text("# P1\n", encoding="utf-8")
        (self.out / syn.SYNTH_STATE_FILE).write_text(
            json.dumps({"p1": {"fingerprint": "x", "daily": "d",
                               "synth_days": ["20260601"]}}), encoding="utf-8")
        self._run([_ev(1), _ev(2)], EntryFake())     # day 2 is new -> the write path
        state = json.loads((self.out / syn.SYNTH_STATE_FILE).read_text(encoding="utf-8"))
        entered = state["p1"]["entered_days"]
        self.assertEqual(entered["20260601"], "")    # done, hash unknown — still done
        self.assertTrue(entered["20260602"])

    def test_redo_rewrites_every_day_in_the_batch(self):
        events = [_ev(1), _ev(2)]
        self._run(events, EntryFake())
        c2 = EntryFake()
        res = self._run(events, c2, options=SynthesisOptions(write_entries=True, redo=True))
        self.assertEqual(len(c2.entry_prompts), 2)
        self.assertEqual(res.days_written, 2)


# --------------------------------------------------------------------------- #
class ArchiveBeforeLLM(unittest.TestCase):
    """B2 — the deterministic archive reaches disk before any network call.

    `LLMError` always degraded correctly; the failure that actually happened was a run
    that hung on the network and was killed, which had captured a month of events and
    written nothing at all.
    """

    def setUp(self):
        self.out = Path(tempfile.mkdtemp(prefix="tl_arch_"))

    def tearDown(self):
        shutil.rmtree(self.out, ignore_errors=True)

    def test_archive_survives_a_client_that_never_returns(self):
        class Hangs:
            def chat(self, system, user, **kw):
                raise KeyboardInterrupt("killed mid-call")

        with self.assertRaises(KeyboardInterrupt):
            syn.run([_ev(1), _ev(2)], [PROJECT], journal_dir=self.out, client=Hangs(),
                    today="2026-06-30", options=SynthesisOptions(write_entries=True))
        archive = (self.out / "project_p1" / "archive.md").read_text(encoding="utf-8")
        self.assertIn("## 2026-06-01", archive)
        self.assertIn("## 2026-06-02", archive)


# --------------------------------------------------------------------------- #
class EntryContext(unittest.TestCase):
    """D — the pure context builder."""

    def test_pulls_standing_state_and_threads_but_not_the_narrative(self):
        ctx = syn.entry_context(_overview_reply(), [])
        self.assertIn("Mid-flight on the packer.", ctx)
        self.assertIn("packer — in progress", ctx)
        self.assertNotIn("Chronological", ctx)      # unbounded growth stays out of the budget

    def test_prior_entries_are_labelled_and_ordered(self):
        ctx = syn.entry_context("", [("2026-06-01", "Started the packer."),
                                     ("2026-06-02", "Fixed the day boundary.")])
        self.assertLess(ctx.index("Started the packer."), ctx.index("Fixed the day boundary."))
        self.assertIn("Entry for 2026-06-02", ctx)

    def test_a_first_run_has_no_context_to_offer(self):
        stub = syn.overview_stub("P1", "2026-06-30")
        self.assertEqual(syn.entry_context(stub, []), "")
        self.assertEqual(syn.entry_context("", []), "")

    def test_stays_inside_its_share_of_the_budget(self):
        long_entry = "the packer splits days. " * 4000              # ~92k chars
        ctx = syn.entry_context("", [("2026-06-01", long_entry)], budget=10_000)
        self.assertLessEqual(syn.est_tokens(ctx), int(10_000 * syn._CONTEXT_BUDGET_FRACTION) + 2)
        self.assertTrue(ctx.endswith("…"))

    def test_a_malformed_journal_costs_context_not_a_run(self):
        self.assertEqual(syn.entry_context("\x00 not markdown \x00", []), "")


# --------------------------------------------------------------------------- #
class EchoCheckIgnoresContext(unittest.TestCase):
    """D's one real regression risk, asserted directly.

    `is_echoed_prompt` rejects a reply that reproduces its prompt. Once prior journal
    prose is IN the prompt, a genuinely continuous entry — the thing this feature exists
    to produce — starts scoring as an echo and gets thrown away as an LLMError.
    """

    def test_an_entry_that_continues_the_supplied_context_is_not_an_echo(self):
        carried = ["Split the day at budget boundaries rather than condensing it.",
                   "The chunker emits one call per chunk and never summarizes away.",
                   "Open question: est_tokens under-counts path-heavy lines badly."]
        context = "### Entry for 2026-06-01\n" + "\n".join(carried)
        block = "\n".join(f"[09:0{i}] file modified: ~/p/p1/pack{i}.py" for i in range(6))
        _, with_ctx = build_entry_prompt(PROJECT, block, "2026-06-02", None,
                                         journal_context=context)
        _, without = build_entry_prompt(PROJECT, block, "2026-06-02", None)
        # A continuous entry restates the thread it is continuing — three carried lines
        # plus today's own. Against the context-bearing prompt that is 3/4 overlap.
        reply = "\n".join(carried + ["Today pack1.py through pack5.py were reworked."])
        self.assertTrue(syn.is_echoed_prompt(reply, with_ctx),
                        "precondition: against the context-bearing prompt it DOES look echoed")
        self.assertFalse(syn.is_echoed_prompt(reply, without),
                         "so the check must be scored against the context-free prompt")

    def test_the_pipeline_scores_echo_without_the_context(self):
        out = Path(tempfile.mkdtemp(prefix="tl_echo_"))
        try:
            (out / "project_p1").mkdir(parents=True)
            (out / "project_p1" / "overview.md").write_text(
                _overview_reply(state="Mid-flight on the packer."), encoding="utf-8")

            class EchoesContext:
                """Replies with the context it was handed — continuous, not regurgitated."""
                def __init__(self):
                    self.entries = 0

                def chat(self, system, user, **kw):
                    if system == ENTRY_SYSTEM:
                        self.entries += 1
                        return ("Mid-flight on the packer. Today the packer thread "
                                "continued: pack0.py was reworked.")
                    return _overview_reply()

            c = EchoesContext()
            syn.run([_ev(5)], [PROJECT], journal_dir=out, client=c, today="2026-06-30",
                    options=SynthesisOptions(write_entries=True))
            text = (out / "project_p1" / "entries" / "2026-06.md").read_text(encoding="utf-8")
            self.assertEqual(c.entries, 1)
            self.assertIn("the packer thread", text)     # kept, not discarded as an echo
        finally:
            shutil.rmtree(out, ignore_errors=True)


# --------------------------------------------------------------------------- #
class ContextReachesThePrompt(unittest.TestCase):
    """D end to end: what the model is actually handed."""

    def setUp(self):
        self.out = Path(tempfile.mkdtemp(prefix="tl_ctx_"))
        self.opts = SynthesisOptions(write_entries=True)

    def tearDown(self):
        shutil.rmtree(self.out, ignore_errors=True)

    def test_day_two_is_handed_day_ones_entry_within_the_same_run(self):
        c = EntryFake(entry="Landed the budget packer; est_tokens under-counts by 43%.")
        syn.run([_ev(1), _ev(2)], [PROJECT], journal_dir=self.out, client=c,
                today="2026-06-30", options=self.opts)
        self.assertEqual(len(c.entry_prompts), 2)
        self.assertNotIn("PROJECT CONTEXT SO FAR", c.entry_prompts[0])   # nothing precedes it
        self.assertIn("PROJECT CONTEXT SO FAR", c.entry_prompts[1])
        self.assertIn("est_tokens under-counts", c.entry_prompts[1])

    def test_a_later_run_picks_the_thread_up_from_disk(self):
        day1 = [_ev(1)]
        c1 = EntryFake(entry="Landed the budget packer; est_tokens under-counts by 43%.")
        syn.run(day1, [PROJECT], journal_dir=self.out, client=c1,
                today="2026-06-30", options=self.opts)
        c2 = EntryFake()
        syn.run(day1 + [_ev(2)], [PROJECT], journal_dir=self.out, client=c2,
                today="2026-06-30", options=self.opts)
        self.assertEqual(len(c2.entry_prompts), 1)                    # only the new day
        self.assertIn("est_tokens under-counts", c2.entry_prompts[0])  # read back off disk
        self.assertIn("Mid-flight on the packer", c2.entry_prompts[0])  # + standing state

    def test_a_day_that_fell_back_to_its_archive_is_not_carried_forward(self):
        # An archive section is raw event text. Feeding it forward as "the story so far"
        # would teach the next day to write archives.
        class FailsFirstDay:
            def __init__(self):
                self.entry_prompts: list[str] = []

            def chat(self, system, user, **kw):
                if system == ENTRY_SYSTEM:
                    self.entry_prompts.append(user)
                    if "2026-06-01" in user:
                        raise LLMError("entry model down")
                    return "Second day went fine."
                return _overview_reply()

        c = FailsFirstDay()
        syn.run([_ev(1), _ev(2)], [PROJECT], journal_dir=self.out, client=c,
                today="2026-06-30", options=self.opts)
        self.assertEqual(len(c.entry_prompts), 2)
        self.assertNotIn("Entry for 2026-06-01", c.entry_prompts[1])

    def test_prior_entries_are_read_across_the_period_boundary(self):
        # The first day of a month has its predecessor in the previous file — the case
        # where continuity is most likely to break and least likely to be noticed.
        edir = self.out / "project_p1" / "entries"
        edir.mkdir(parents=True)
        (edir / "2026-05.md").write_text(
            "## 2026-05-31\nClosed out the migration thread.\n", encoding="utf-8")
        prior = syn.read_prior_entries(self.out / "project_p1", "20260601",
                                       SynthesisOptions(write_entries=True))
        self.assertEqual(prior, [("2026-05-31", "Closed out the migration thread.")])

    def test_read_prior_entries_never_returns_the_day_being_written(self):
        edir = self.out / "project_p1" / "entries"
        edir.mkdir(parents=True)
        (edir / "2026-06.md").write_text(
            "## 2026-06-01\nDay one.\n\n## 2026-06-02\nDay two.\n", encoding="utf-8")
        prior = syn.read_prior_entries(self.out / "project_p1", "20260602",
                                       SynthesisOptions(write_entries=True))
        self.assertEqual([d for d, _ in prior], ["2026-06-01"])

    def test_no_journal_dir_is_survivable(self):
        self.assertEqual(syn.read_prior_entries(None, "20260602", SynthesisOptions()), [])


# --------------------------------------------------------------------------- #
class ContextBudget(unittest.TestCase):
    """D pays for itself out of the input budget rather than off the books."""

    def test_the_events_budget_is_reduced_by_the_context_ceiling(self):
        opts = SynthesisOptions(write_entries=True, max_input_tokens=10_000)
        plain = syn.budget_for_events(PROJECT, opts).max_input_tokens
        reserved = syn.budget_for_events(PROJECT, opts,
                                          reserve=syn.context_reserve(opts)).max_input_tokens
        self.assertEqual(plain - reserved, int(10_000 * syn._CONTEXT_BUDGET_FRACTION))

    def test_unbounded_stays_unbounded(self):
        opts = SynthesisOptions(write_entries=True, max_input_tokens=0)
        self.assertEqual(syn.context_reserve(opts), 0)
        self.assertEqual(syn.budget_for_events(PROJECT, opts).max_input_tokens, 0)

    def test_overhead_counts_the_context_it_is_given(self):
        bare = syn.entry_prompt_overhead(PROJECT)
        withctx = syn.entry_prompt_overhead(PROJECT, "### Ongoing Threads\n- packer — wip")
        self.assertGreater(withctx, bare)


if __name__ == "__main__":
    unittest.main()
