"""Watching local commits — the signal that was missing entirely.

Nothing called ``make_git_commit`` live, and ``.git`` is in ``_NOISE_DIR_PARTS``, so
a local-only repo produced file churn and no history. The properties that matter,
each of which fails *silently* if broken:

  * **Turning it on is not a backfill.** A repo seen for the first time starts at
    now. Importing months of history as if it happened today would corrupt every
    day it landed in, and nothing would raise.
  * **The id is shared with ``tl adopt``.** A commit seen live and later adopted
    must be one event, not two — that is the whole reason ``gitlog`` exists.
  * **The window is overlapped and capped.** Overlapped because commit timestamps
    come from someone else's clock; capped because a daemon that was off for a year
    must not come back and import a year.
  * **Detail is fetched only when a switch consumes it**, and is handed to the gate
    unfiltered — the gate is the single place that decides what survives.

Offline: ``git`` is never invoked. A fake runner returns canned output.
"""

import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from throughlog import gitlog
from throughlog.privacy import diff_policy as dp
from throughlog.sources import fs_git

REPO = "C:/proj/checkout"
NOW = "2026-08-08T12:00:00+03:00"


def _log(*records) -> str:
    out = []
    for sha, author, email, ts, subject, files in records:
        head = gitlog._FLD.join([sha, author, email, ts, subject])
        out.append(gitlog._REC + head + ("\n" + "\n".join(files) if files else ""))
    return "".join(out)


LOG_ONE = _log(("aa" * 20, "Naor", "n@example.com", "2026-08-08T11:00:00+03:00",
                "cap the local window", ("throughlog/config.py",)))
LOG_TWO = LOG_ONE + _log(
    ("bb" * 20, "claude[bot]", "bot@example.com", "2026-08-08T11:30:00+03:00",
     "add the digest", ("throughlog/privacy/diff_digest.py",)))

PATCH = ("diff --git a/throughlog/config.py b/throughlog/config.py\n"
         "--- a/throughlog/config.py\n+++ b/throughlog/config.py\n"
         "@@ -1,3 +1,4 @@ def cap_to_local_window(n, window):\n"
         "-    return n\n+    return min(n, window)\n")


class FakeGit:
    """Answers ``log`` with canned history and each detail read with its own text."""

    def __init__(self, log: str = LOG_ONE, *, body="why it changed",
                 diffstat=" config.py | 2 +-", patch=PATCH):
        self.log, self.body, self.diffstat, self.patch = log, body, diffstat, patch
        self.calls: list[list[str]] = []

    def __call__(self, argv: list[str]) -> str:
        self.calls.append(argv)
        if "log" in argv:
            return self.log
        if "--format=%b" in argv:
            return self.body
        if "--stat" in argv:
            return self.diffstat
        if "--patch" in argv:
            return self.patch
        return ""

    def asked_for(self, token: str) -> bool:
        return any(token in argv for argv in self.calls)


class Collector:
    def __init__(self, accept: bool = True):
        self.events = []
        self.accept = accept

    def emit(self, ev) -> bool:
        self.events.append(ev)
        return self.accept


# --------------------------------------------------------------------------- #
class Watermarks(unittest.TestCase):
    def test_first_sight_of_a_repo_imports_nothing(self):
        t = fs_git.CommitTracker()
        out = Collector()
        n = fs_git.poll_commits_once(out, [REPO], t, runner=FakeGit(LOG_TWO), now=NOW)
        self.assertEqual(n, 0)
        self.assertEqual(out.events, [])
        self.assertTrue(t.knows(REPO))
        self.assertEqual(t.last_seen(REPO), NOW)

    def test_the_second_poll_emits_what_arrived_since(self):
        t = fs_git.CommitTracker()
        out = Collector()
        fs_git.poll_commits_once(out, [REPO], t, runner=FakeGit(""), now=NOW)
        n = fs_git.poll_commits_once(out, [REPO], t, runner=FakeGit(LOG_TWO),
                                     now="2026-08-08T12:01:00+03:00")
        self.assertEqual(n, 2)
        self.assertEqual([e.payload["message"] for e in out.events],
                         ["cap the local window", "add the digest"])

    def test_a_commit_is_never_emitted_twice(self):
        t = fs_git.CommitTracker()
        out = Collector()
        fs_git.poll_commits_once(out, [REPO], t, runner=FakeGit(""), now=NOW)
        fs_git.poll_commits_once(out, [REPO], t, runner=FakeGit(LOG_ONE), now=NOW)
        again = fs_git.poll_commits_once(out, [REPO], t, runner=FakeGit(LOG_TWO), now=NOW)
        self.assertEqual(again, 1)                    # only the new one
        self.assertEqual(len(out.events), 2)

    def test_state_round_trips_through_json_shape(self):
        t = fs_git.CommitTracker()
        t.bootstrap(REPO, NOW)
        t.new_commits(REPO, gitlog.parse_git_log(LOG_ONE), NOW)
        revived = fs_git.CommitTracker(t.state())
        self.assertTrue(revived.knows(REPO))
        self.assertEqual(revived.new_commits(REPO, gitlog.parse_git_log(LOG_ONE), NOW), [])

    def test_the_sha_memory_is_bounded(self):
        t = fs_git.CommitTracker(remember=2)
        t.bootstrap(REPO, NOW)
        commits = gitlog.parse_git_log(LOG_TWO)
        t.new_commits(REPO, commits, NOW)
        self.assertLessEqual(len(t.state()["repos"][REPO]["shas"]), 2)

    def test_forgetting_is_wasteful_not_wrong(self):
        # A bounded memory can re-emit an old commit. That is safe because the id is
        # derived from the sha, so reconcile collapses it — assert the id, since that
        # is the property the bound leans on.
        t = fs_git.CommitTracker(remember=1)
        out = Collector()
        t.bootstrap(REPO, NOW)
        fs_git.poll_commits_once(out, [REPO], t, runner=FakeGit(LOG_TWO), now=NOW)
        fs_git.poll_commits_once(out, [REPO], t, runner=FakeGit(LOG_TWO), now=NOW)
        ids = [e.event_id for e in out.events]
        self.assertEqual(len(set(ids)), 2)            # duplicates share their id
        from throughlog.timeline import reconcile
        self.assertEqual(len(reconcile([e.to_dict() for e in out.events])), 2)


class Window(unittest.TestCase):
    def test_the_window_overlaps_the_watermark(self):
        since = gitlog.since_arg("2026-08-08T12:00:00+03:00",
                                 "2026-08-08T12:05:00+03:00", overlap_sec=300.0)
        self.assertEqual(since, "2026-08-08T11:55:00+03:00")

    def test_a_long_outage_is_capped_not_backfilled(self):
        since = gitlog.since_arg("2025-01-01T00:00:00+03:00",
                                 "2026-08-08T12:00:00+03:00", cap_days=30)
        self.assertEqual(since[:10], "2026-07-09")

    def test_an_unparseable_watermark_takes_the_cap(self):
        since = gitlog.since_arg("", "2026-08-08T12:00:00+03:00", cap_days=30)
        self.assertEqual(since[:10], "2026-07-09")

    def test_a_naive_watermark_does_not_crash_on_comparison(self):
        # Mixing naive and aware datetimes raises in Python; a stale state file with
        # a naive timestamp must degrade to the cap, not take down capture.
        since = gitlog.since_arg("2026-08-01T00:00:00", "2026-08-08T12:00:00+03:00")
        self.assertTrue(since)


class DetailReads(unittest.TestCase):
    def _poll(self, policy):
        t = fs_git.CommitTracker()
        t.bootstrap(REPO, NOW)
        out, git = Collector(), FakeGit(LOG_ONE)
        fs_git.poll_commits_once(out, [REPO], t, policy=policy, runner=git, now=NOW)
        return out.events[0], git

    def test_nothing_extra_is_read_under_the_default_policy(self):
        ev, git = self._poll(dp.DEFAULT_POLICY)
        self.assertNotIn("body", ev.payload)
        self.assertNotIn("diff", ev.payload)
        self.assertFalse(git.asked_for("--patch"))
        self.assertFalse(git.asked_for("--format=%b"))

    def test_the_digest_toggle_alone_is_enough_to_ask_for_the_patch(self):
        # diff_digest keeps only derived structure, but it still needs the patch to
        # derive it from — so the read happens with the digest switch alone.
        ev, git = self._poll(dp.DiffPolicy(diff_digest=True))
        self.assertTrue(git.asked_for("--patch"))
        self.assertIn("diff", ev.payload)

    def test_body_and_diffstat_follow_their_own_switches(self):
        ev, _ = self._poll(dp.DiffPolicy(commit_body=True, diffstat=True))
        self.assertEqual(ev.payload["body"], "why it changed")
        self.assertEqual(ev.payload["diffstat"], " config.py | 2 +-")
        self.assertNotIn("diff", ev.payload)

    def test_commit_wants_maps_the_policy(self):
        self.assertEqual(fs_git.commit_wants(dp.DEFAULT_POLICY), (False, False, False))
        self.assertEqual(fs_git.commit_wants(dp.DiffPolicy(
            commit_body=True, diffstat=True, diff_digest=True)),
                         (True, True, True))
        self.assertEqual(fs_git.commit_wants(None), (False, False, False))


class EventShape(unittest.TestCase):
    def test_the_id_matches_what_adopt_would_replay(self):
        from throughlog import adopt
        c = gitlog.parse_git_log(LOG_ONE)[0]
        live = fs_git.build_commit_event(c, REPO)
        replayed = adopt.to_event(c, REPO)
        self.assertEqual(live.event_id, replayed.event_id)

    def test_an_agent_author_is_still_classified(self):
        c = gitlog.parse_git_log(LOG_TWO)[1]
        self.assertEqual(fs_git.build_commit_event(c, REPO).payload["actor"], "agent")

    def test_the_short_sha_is_recorded(self):
        c = gitlog.parse_git_log(LOG_ONE)[0]
        self.assertEqual(fs_git.build_commit_event(c, REPO).payload["sha"], "a" * 12)

    def test_detail_is_handed_over_unfiltered_for_the_gate_to_judge(self):
        # Deliberately NOT pre-scrubbed here: a second, weaker copy of the gate's
        # judgement is exactly the thing that drifts.
        c = gitlog.parse_git_log(LOG_ONE)[0]
        ev = fs_git.build_commit_event(c, REPO, diff=PATCH, body="b", diffstat="s")
        self.assertEqual(ev.payload["diff"], PATCH)


class ThroughTheGate(unittest.TestCase):
    """The watcher adds no privacy surface — the gate treats it like any commit."""

    def test_a_commit_outside_the_allowlist_is_dropped(self):
        from throughlog.privacy.allowlist import Allowlist
        from throughlog.privacy.gate import gate, Dropped
        c = gitlog.parse_git_log(LOG_ONE)[0]
        ev = fs_git.build_commit_event(c, "C:/somewhere/else")
        self.assertIsInstance(gate(ev, Allowlist([REPO])), Dropped)

    def test_a_watched_commit_digests_without_keeping_the_patch(self):
        from throughlog.privacy.allowlist import Allowlist
        from throughlog.privacy.gate import gate
        from throughlog.schema import NormalizedEvent
        c = gitlog.parse_git_log(LOG_ONE)[0]
        ev = fs_git.build_commit_event(c, REPO, diff=PATCH, body="why it changed")
        out = gate(ev, Allowlist([REPO]),
                   dp.DiffPolicy(diff_digest=True, commit_body=True))
        self.assertIsInstance(out, NormalizedEvent)
        self.assertNotIn("diff", out.payload)
        self.assertIn("diff_digest", out.payload)
        self.assertIn("cap_to_local_window",
                      str(out.payload["diff_digest"]))
        self.assertEqual(out.payload["body"], "why it changed")


class Robustness(unittest.TestCase):
    def test_one_unreadable_repo_does_not_abort_the_sweep(self):
        good = FakeGit(LOG_ONE)

        def runner(argv):
            if "bad" in " ".join(argv):
                raise OSError("git exploded")
            return good(argv)

        t = fs_git.CommitTracker()
        t.bootstrap("C:/proj/bad", NOW)
        t.bootstrap(REPO, NOW)
        out = Collector()
        n = fs_git.poll_commits_once(out, ["C:/proj/bad", REPO], t,
                                     runner=runner, now=NOW)
        self.assertEqual(n, 1)

    def test_a_gate_rejection_is_not_counted_as_emitted(self):
        t = fs_git.CommitTracker()
        t.bootstrap(REPO, NOW)
        out = Collector(accept=False)
        self.assertEqual(
            fs_git.poll_commits_once(out, [REPO], t, runner=FakeGit(LOG_ONE), now=NOW), 0)

    def test_unreadable_state_starts_fresh_rather_than_raising(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "git_watermarks.json"
            p.write_text("{not json", encoding="utf-8")
            self.assertEqual(fs_git._load_tracker_state(p), {})

    def test_state_is_written_atomically_and_reloads(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "sub" / "git_watermarks.json"
            t = fs_git.CommitTracker()
            t.bootstrap(REPO, NOW)
            fs_git._save_tracker_state(p, t.state())
            self.assertTrue(fs_git.CommitTracker(fs_git._load_tracker_state(p)).knows(REPO))

    def test_watch_exits_cleanly_when_there_is_nothing_to_watch(self):
        fs_git.watch_commits_live(Collector(), [])          # returns, does not hang


class Discovery(unittest.TestCase):
    def test_a_repo_root_is_found_and_deduped(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "repo"
            (root / ".git").mkdir(parents=True)
            (root / "src").mkdir()
            found = fs_git.discover_repos([str(root), str(root / "src")])
            self.assertEqual(found, [os.path.abspath(str(root))])

    def test_a_folder_with_no_repo_yields_nothing(self):
        with tempfile.TemporaryDirectory() as td:
            plain = Path(td) / "notes"
            plain.mkdir()
            self.assertEqual(fs_git.discover_repos([str(plain)]), [])


if __name__ == "__main__":
    unittest.main()
