"""Adopting a project after the fact — the recovery path for untracked work.

Three properties carry this feature, and each has a test here because each fails
silently if broken:

  * **Backfill is idempotent.** The deterministic ``gitc-<sha>`` event id is the
    only thing stopping ``tl adopt`` from importing the same history again on every
    run; a uuid4 would duplicate months of commits and nothing would complain.
  * **Attribution is not frozen on disk.** Re-categorizing the *same* events after
    a project is added must attribute them. The whole design rests on this, and it
    is a property of ``cli.run_pipeline``, not of anything adopt owns — so a future
    change elsewhere could break retroactive adoption without touching this module.
  * **Suggestions roll up, and never leak a filename.** They exist to name a folder
    worth adopting, not to report what was open.

Offline: ``git`` is never invoked — a fake runner returns canned log output.
"""

import os
import sys
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from throughlog import adopt, gitlog
from throughlog.categorize import categorize_events
from throughlog.privacy.allowlist import Allowlist
from throughlog.schema import DEEP_WORK, FOCUS_SESSION, make_event
from throughlog.timeline import reconcile

REPO = "C:/proj/checkout"


def _log(*records: tuple[str, str, str, str, str, tuple[str, ...]]) -> str:
    """Render records in exactly the format ``git_log_command`` asks git for."""
    out = []
    for sha, author, email, ts, subject, files in records:
        head = gitlog._FLD.join([sha, author, email, ts, subject])
        out.append(gitlog._REC + head + ("\n" + "\n".join(files) if files else ""))
    return "".join(out)


FAKE_LOG = _log(
    ("a1b2c3d4" * 5, "Naor", "n@example.com", "2026-07-14T10:00:00+03:00",
     "add checkout retry", ("src/checkout.py", "tests/test_checkout.py")),
    ("f9e8d7c6" * 5, "claude[bot]", "bot@example.com", "2026-07-15T11:30:00+03:00",
     "refactor session store", ("src/session.py",)),
)


def _focus(ts: str, *, active_file: str = "", anchor: str = "", secs: float = 600.0,
           type_: str = FOCUS_SESSION) -> dict:
    e = make_event(type_, kind="human", adapter="os_focus", ts_wall=ts,
                   payload={"anchor": anchor, "process": "Code.exe",
                            "active_file": active_file, "satellites": [],
                            "duration_sec": secs, "mode": "focus"})
    return e.to_dict()


class ParseGitLog(unittest.TestCase):
    def test_parses_header_and_files(self):
        commits = adopt.parse_git_log(FAKE_LOG)
        self.assertEqual(len(commits), 2)
        self.assertEqual(commits[0].subject, "add checkout retry")
        self.assertEqual(commits[0].author, "Naor")
        self.assertEqual(commits[0].files,
                         ("src/checkout.py", "tests/test_checkout.py"))

    def test_malformed_record_is_skipped_not_raised(self):
        # One good record, one truncated header. Recovering months of history must
        # not be aborted by a single odd commit.
        raw = FAKE_LOG + gitlog._REC + "not-a-header"
        commits = adopt.parse_git_log(raw)
        self.assertEqual(len(commits), 2)

    def test_empty_input(self):
        self.assertEqual(adopt.parse_git_log(""), [])

    def test_command_is_argv_and_bounded(self):
        argv = adopt.git_log_command(REPO, since="90 days ago", max_count=10)
        self.assertIsInstance(argv, list)
        self.assertIn("--no-pager", argv)
        self.assertIn("--since=90 days ago", argv)
        self.assertIn("--max-count=10", argv)

    def test_no_argument_carries_a_literal_control_byte(self):
        """The one failure a faked runner can never catch.

        argv strings are NUL-terminated by the OS, so a literal ``\\x00`` in the
        ``--pretty`` argument truncates it to nothing: git silently falls back to
        its default format, the parse matches no header, and adoption reports
        "0 commits in range" for a repo full of history — with no error anywhere.
        The separators must reach git as its own ``%x00``/``%x1f`` escapes and
        become bytes only in the *output*."""
        for arg in adopt.git_log_command(REPO, since="90 days ago"):
            self.assertNotIn("\x00", arg)
            self.assertNotIn("\x1f", arg)
        self.assertIn("%x00", gitlog._PRETTY)
        self.assertIn("%x1f", gitlog._PRETTY)


class DeterministicEventId(unittest.TestCase):
    def test_id_is_derived_from_sha(self):
        sha = "A1B2C3"
        self.assertEqual(adopt.commit_event_id(sha), "gitc-a1b2c3")
        self.assertEqual(adopt.commit_event_id(" a1b2c3 "), "gitc-a1b2c3")

    def test_event_carries_it(self):
        c = adopt.parse_git_log(FAKE_LOG)[0]
        ev = adopt.to_event(c, REPO)
        self.assertEqual(ev.event_id, f"gitc-{c.sha.lower()}")
        self.assertEqual(ev.payload["repo"], REPO)

    def test_agent_author_is_classified(self):
        agent = adopt.parse_git_log(FAKE_LOG)[1]
        self.assertEqual(adopt.to_event(agent, REPO).payload["actor"], "agent")


class BackfillIdempotence(unittest.TestCase):
    """The property the whole command rests on: adopting twice imports once."""

    def setUp(self):
        self.emitted: list = []
        self.runner = lambda argv: FAKE_LOG

    def _emit(self, ev) -> bool:
        self.emitted.append(ev)
        return True

    def test_second_run_over_same_log_yields_one_event_per_commit(self):
        first = adopt.backfill_commits(self._emit, [REPO], runner=self.runner)
        second = adopt.backfill_commits(self._emit, [REPO], runner=self.runner)
        self.assertEqual(first.commits_emitted, 2)
        self.assertEqual(second.commits_emitted, 2)   # no events_dir -> re-emitted

        # reconcile() is what the pipeline actually reads through, and it is where
        # the duplicate must disappear.
        merged = reconcile([e.to_dict() for e in self.emitted])
        self.assertEqual(len(merged), 2)
        self.assertEqual({d["event_id"] for d in merged},
                         {c.event_id for c in adopt.parse_git_log(FAKE_LOG)})

    def test_existing_ids_on_disk_are_skipped(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            events = Path(td)
            adopt.backfill_commits(self._emit, [REPO], runner=self.runner)
            (events / "20260714.jsonl").write_text(
                "\n".join(e.to_json() for e in self.emitted), encoding="utf-8")

            again = adopt.backfill_commits(self._emit, [REPO], events_dir=events,
                                           runner=self.runner)
        self.assertEqual(again.commits_emitted, 0)
        self.assertEqual(again.commits_skipped, 2)

    def test_gate_rejection_is_counted_not_forced(self):
        res = adopt.backfill_commits(lambda ev: False, [REPO], runner=self.runner)
        self.assertEqual(res.commits_emitted, 0)
        self.assertEqual(res.commits_dropped, 2)

    def test_one_bad_repo_does_not_abort_the_others(self):
        def runner(argv):
            if "bad" in " ".join(argv):
                raise OSError("git exploded")
            return FAKE_LOG
        res = adopt.backfill_commits(self._emit, ["C:/proj/bad", REPO], runner=runner)
        self.assertEqual(res.commits_emitted, 2)
        self.assertTrue(res.errors)

    def test_days_are_the_commit_days(self):
        res = adopt.backfill_commits(self._emit, [REPO], runner=self.runner)
        self.assertEqual(res.days, ["20260714", "20260715"])

    def test_result_states_what_it_cannot_recover(self):
        res = adopt.backfill_commits(self._emit, [REPO], runner=self.runner)
        self.assertIn("working-tree", adopt.format_result(res))


class LateAttribution(unittest.TestCase):
    """Attribution is recomputed every run, never frozen on disk.

    This is what makes adopting late work at all, and it is owned by the
    categorizer — so it can break from a long way away."""

    def setUp(self):
        self.events = [
            adopt.to_event(c, "C:/proj/checkout")
            for c in adopt.parse_git_log(FAKE_LOG)
        ]

    def test_unknown_project_leaves_events_for_review(self):
        categorize_events(self.events, [], client=None)
        for ev in self.events:
            self.assertIn(ev.attribution.method, ("needs_review", "unassigned", None))
            self.assertFalse(ev.attribution.project_id)

    def test_same_events_attribute_once_the_project_exists(self):
        categorize_events(self.events, [], client=None)      # first: nothing tracked
        project = {"id": "checkout", "name": "Checkout",
                   "signals": {"paths": ["C:/proj/checkout"]}}
        categorize_events(self.events, [project], client=None)
        for ev in self.events:
            self.assertEqual(ev.attribution.project_id, "checkout")


class Rollup(unittest.TestCase):
    HOME = Path("C:/Users/dev")

    def test_absolute_path_rolls_up_to_its_folder(self):
        root = adopt.rollup_root("C:/proj/checkout/src/app.py", home=self.HOME,
                                 repo_root_fn=lambda p: None)
        self.assertEqual(Path(root), Path("C:/proj/checkout/src"))

    def test_repo_root_wins_over_the_subdirectory(self):
        root = adopt.rollup_root("C:/proj/checkout/src/app.py", home=self.HOME,
                                 repo_root_fn=lambda p: "C:/proj/checkout")
        self.assertEqual(root, "C:/proj/checkout")

    def test_bare_filename_is_skipped_not_guessed(self):
        self.assertIsNone(adopt.rollup_root("report.docx", home=self.HOME,
                                            repo_root_fn=lambda p: None))

    def test_home_tilde_is_expanded_before_comparison(self):
        root = adopt.rollup_root(r"~\code\app\main.py", home=self.HOME,
                                 repo_root_fn=lambda p: None)
        self.assertIn("dev", str(root))
        self.assertNotIn("~", str(root))


class WorkspaceFromTitle(unittest.TestCase):
    """The rung that makes suggestions work at all in practice.

    Measured on a real corpus, ``active_file`` resolved a folder for 0.3% of focus
    time; the editor title named the workspace for most of the rest."""

    def test_vscode_title(self):
        self.assertEqual(
            adopt.extract_workspace("01_eda.ipynb - CellML - Visual Studio Code"),
            "CellML")

    def test_unsaved_marker_is_stripped_from_the_workspace(self):
        self.assertEqual(
            adopt.extract_workspace("● app.py - ● myproj - Visual Studio Code"),
            "myproj")

    def test_non_editor_title_yields_nothing(self):
        self.assertIsNone(adopt.extract_workspace(
            "Inbox - mail - Mozilla Firefox"))
        self.assertIsNone(adopt.extract_workspace("Windows PowerShell"))

    def test_two_segment_title_has_no_workspace(self):
        self.assertIsNone(adopt.extract_workspace("app.py - Visual Studio Code"))

    def test_document_segment_is_not_mistaken_for_a_workspace(self):
        self.assertIsNone(adopt.extract_workspace(
            "something - notes.md - Visual Studio Code"))

    def test_prose_segment_is_rejected_by_length(self):
        long = "a fairly long browser tab title that is clearly not a folder name"
        self.assertIsNone(adopt.extract_workspace(f"x - {long} - Visual Studio Code"))

    def test_resolution_needs_exactly_one_candidate(self):
        import tempfile
        with tempfile.TemporaryDirectory() as a, tempfile.TemporaryDirectory() as b:
            (Path(a) / "proj").mkdir()
            self.assertEqual(adopt.resolve_workspace("proj", [a, b]),
                             str(Path(a) / "proj"))
            (Path(b) / "proj").mkdir()
            self.assertIsNone(adopt.resolve_workspace("proj", [a, b]))  # ambiguous
            self.assertIsNone(adopt.resolve_workspace("nope", [a, b]))


class Suggestions(unittest.TestCase):
    HOME = Path("C:/Users/dev")

    def _suggest(self, events, tracked=("C:/proj/tracked",), **kw):
        return adopt.suggest_untracked(
            events, Allowlist(list(tracked)), home=self.HOME, min_seconds=1.0,
            repo_root_fn=lambda p: None, **kw)

    def test_untracked_folder_is_reported(self):
        events = [_focus("2026-07-14T10:00:00+03:00",
                         active_file="C:/proj/newapp/main.py", secs=1200.0)]
        out = self._suggest(events)
        self.assertEqual(len(out), 1)
        self.assertTrue(out[0].resolved)
        self.assertEqual(out[0].sessions, 1)

    def test_tracked_folder_is_not_reported(self):
        events = [_focus("2026-07-14T10:00:00+03:00",
                         active_file="C:/proj/tracked/main.py")]
        self.assertEqual(self._suggest(events), [])

    def test_never_reports_a_filename(self):
        events = [_focus("2026-07-14T10:00:00+03:00",
                         active_file="C:/proj/newapp/secret_notes.py", secs=1200.0)]
        out = self._suggest(events)
        self.assertEqual(len(out), 1)
        self.assertNotIn("secret_notes", out[0].root)
        self.assertNotIn("secret_notes", adopt.format_suggestions(out))

    def test_time_and_days_accumulate_per_folder(self):
        events = [
            _focus("2026-07-14T10:00:00+03:00",
                   active_file="C:/proj/newapp/a.py", secs=600.0),
            _focus("2026-07-15T10:00:00+03:00",
                   active_file="C:/proj/newapp/b.py", secs=1800.0, type_=DEEP_WORK),
        ]
        out = self._suggest(events)
        self.assertEqual(len(out), 1)
        self.assertAlmostEqual(out[0].seconds, 2400.0)
        self.assertEqual(out[0].days, ("20260714", "20260715"))

    def test_below_the_floor_is_dropped(self):
        events = [_focus("2026-07-14T10:00:00+03:00",
                         active_file="C:/proj/newapp/a.py", secs=30.0)]
        self.assertEqual(
            adopt.suggest_untracked(events, Allowlist([]), home=self.HOME,
                                    min_seconds=600.0,
                                    repo_root_fn=lambda p: None), [])

    def test_unresolved_workspace_is_reported_but_marked(self):
        events = [_focus("2026-07-14T10:00:00+03:00",
                         anchor="a.py - CellML - Visual Studio Code", secs=1200.0)]
        out = self._suggest(events)
        self.assertEqual(len(out), 1)
        self.assertFalse(out[0].resolved)
        self.assertEqual(out[0].root, "CellML")
        # It must NOT offer a --path for something it cannot locate.
        rendered = adopt.format_suggestions(out)
        self.assertNotIn("tl adopt --path CellML", rendered)
        self.assertIn("location unknown", rendered)

    def test_workspace_matching_a_tracked_project_is_suppressed(self):
        events = [_focus("2026-07-14T10:00:00+03:00",
                         anchor="a.py - tracked - Visual Studio Code", secs=1200.0)]
        self.assertEqual(self._suggest(events, known_names={"tracked"}), [])

    def test_active_file_outranks_the_title(self):
        events = [_focus("2026-07-14T10:00:00+03:00",
                         active_file="C:/proj/newapp/a.py",
                         anchor="a.py - Elsewhere - Visual Studio Code", secs=1200.0)]
        out = self._suggest(events)
        self.assertEqual(len(out), 1)
        self.assertTrue(out[0].resolved)

    def test_empty_reports_nothing_found(self):
        self.assertIn("no untracked work", adopt.format_suggestions([]))


class TouchedDays(unittest.TestCase):
    HOME = Path("C:/Users/dev")

    def test_days_inside_the_allowlist_are_returned(self):
        events = [
            _focus("2026-07-14T10:00:00+03:00", active_file="C:/proj/mine/a.py"),
            _focus("2026-07-20T10:00:00+03:00", active_file="C:/proj/other/b.py"),
        ]
        days = adopt.touched_days(events, Allowlist(["C:/proj/mine"]),
                                  home=self.HOME, repo_root_fn=lambda p: None)
        self.assertEqual(days, {"20260714"})

    def test_unresolved_workspace_does_not_trigger_a_resynthesis(self):
        events = [_focus("2026-07-14T10:00:00+03:00",
                         anchor="a.py - mine - Visual Studio Code")]
        self.assertEqual(
            adopt.touched_days(events, Allowlist(["C:/proj/mine"]), home=self.HOME,
                               repo_root_fn=lambda p: None), set())


class RegistryHelpers(unittest.TestCase):
    PROJECTS = [{"id": "checkout", "name": "Checkout",
                 "signals": {"paths": ["C:/proj/checkout", "C:/work/other"]}}]

    def test_search_roots_are_parents_only(self):
        roots = adopt.search_roots_from(self.PROJECTS)
        self.assertEqual([Path(r) for r in roots],
                         [Path("C:/proj"), Path("C:/work")])

    def test_tracked_names_cover_id_name_and_basename(self):
        names = adopt.tracked_names(self.PROJECTS)
        self.assertIn("checkout", names)
        self.assertIn("other", names)

    def test_repos_for_project_skips_non_repos(self):
        self.assertEqual(adopt.repos_for_project(self.PROJECTS[0]), [])


if __name__ == "__main__":
    unittest.main()
