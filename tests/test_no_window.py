"""Every git launcher must pass ``creationflags=NO_WINDOW`` (pythonw has no console,
so an unflagged git.exe flashes a visible window), and the commit poll must not
spawn ``git log`` for a repo whose refs have not moved."""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from throughlog import generated, gitlog
from throughlog.proc import NO_WINDOW
from throughlog.sources import fs_git


class _FakePopen:
    def __init__(self, *a, **kw):
        _FakePopen.calls.append(kw)
        self.stdout = None

    def kill(self): pass
    def wait(self, timeout=None): return 0
    def poll(self): return 0
    def communicate(self, *a, **k): return b"", b""


class NoWindowFlag(unittest.TestCase):
    def setUp(self):
        _FakePopen.calls = []

    def test_no_window_constant_matches_platform(self):
        self.assertEqual(NO_WINDOW, getattr(subprocess, "CREATE_NO_WINDOW", 0))

    def test_run_git(self):
        with mock.patch.object(subprocess, "Popen", _FakePopen):
            gitlog.run_git(["git", "log"])
        self.assertEqual(_FakePopen.calls[0].get("creationflags"), NO_WINDOW)

    def test_git_diff_worktree(self):
        with mock.patch.object(subprocess, "Popen", _FakePopen):
            fs_git._git_diff_worktree(".", "x.py", 100)
        self.assertEqual(_FakePopen.calls[0].get("creationflags"), NO_WINDOW)

    def test_check_ignore(self):
        seen = {}

        def fake_run(*a, **kw):
            seen.update(kw)
            return mock.Mock(returncode=1)
        with mock.patch.object(subprocess, "run", fake_run):
            generated._default_check(".", "x.py")
        self.assertEqual(seen.get("creationflags"), NO_WINDOW)


class CommitPollSkipsQuietRepos(unittest.TestCase):
    def test_second_sweep_skips_git_log_until_a_ref_moves(self):
        with tempfile.TemporaryDirectory() as d:
            git = Path(d, ".git"); (git / "refs" / "heads").mkdir(parents=True)
            (git / "HEAD").write_text("ref: refs/heads/main\n")
            ref = git / "refs" / "heads" / "main"; ref.write_text("a" * 40)
            tracker = fs_git.CommitTracker()
            fps: dict = {}
            runs: list = []

            def runner(argv):
                runs.append(argv)
                return ""

            def sweep():
                fs_git.poll_commits_once(mock.Mock(), [d], tracker, runner=runner,
                                         fingerprints=fps)
            sweep()                       # bootstrap: no git
            sweep()                       # first real poll: one git log
            sweep(); sweep()              # quiet: skipped
            self.assertEqual(len(runs), 1)
            ref.write_text("b" * 40)
            os.utime(ref, ns=(1, 2_000_000_000_000_000_000))
            sweep()                       # a ref moved -> polls again
            self.assertEqual(len(runs), 2)

    def test_fingerprint_none_when_git_is_a_file(self):
        with tempfile.TemporaryDirectory() as d:
            Path(d, ".git").write_text("gitdir: elsewhere")
            self.assertIsNone(gitlog.repo_fingerprint(d))


if __name__ == "__main__":
    unittest.main()
