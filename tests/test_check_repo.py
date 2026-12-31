"""scripts/check_repo.py: one of each thing it exists to stop, planted in a real git repository."""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import check_repo  # noqa: E402

# Joined at run time, or this file would fail the check it tests.
KEY = "sk-" + "or-v1-9f3kQ7tLw2XbR8mZc4Vn6Yp1"
HOME = "C:/" + "Users/" + "somebody/notes.txt"


class PlantedProblems(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        subprocess.run(["git", "init", "-q"], cwd=self.root, check=True)

    def plant(self, name, text):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        subprocess.run(["git", "add", "-f", name], cwd=self.root, check=True,
                       stderr=subprocess.DEVNULL)

    def run_check(self):
        done = subprocess.run([sys.executable, str(ROOT / "scripts" / "check_repo.py"), str(self.root)],
                              capture_output=True, text=True, stdin=subprocess.DEVNULL)
        return done.returncode, done.stdout

    def test_a_clean_repository_passes(self):
        self.plant("a.py", "x = 'C:/" + "Users/dev/app'\nk = 'sk-ant-SECRET1234567890abcdef'\n")
        self.assertEqual(self.run_check()[0], 0)

    def test_a_key_fails_and_is_not_repeated(self):
        self.plant("a.py", f"\nkey = '{KEY}'\n")
        code, out = self.run_check()
        self.assertEqual(code, 1)
        self.assertIn("a.py:2", out)
        self.assertNotIn(KEY, out)

    def test_a_personal_path_fails(self):
        for text in (HOME, HOME.replace("/", "\\"), HOME.replace("/", "\\\\"), "/home/" + "somebody/x"):
            with self.subTest(text):
                self.assertTrue(check_repo.check_text(text))
        self.plant("a.md", HOME)
        self.assertEqual(self.run_check()[0], 1)

    def test_a_captured_file_fails(self):
        self.plant("old/20260506.jsonl", "{}\n")
        self.assertEqual(self.run_check()[0], 1)

    def test_personal_files_and_stores_fail_by_name(self):
        for name in ("config.json", "projects.json", "data/throughlog.db", "journal/daily.md",
                     "copy.db.waiting", "copy.db.waiting.damaged", "x/.env", "ab.patch"):
            with self.subTest(name):
                self.assertTrue(check_repo.check_path(name))
        for name in ("config.example.json", "sim/scenarios/a1.json", "throughlog/journal_view.py"):
            with self.subTest(name):
                self.assertFalse(check_repo.check_path(name))


@unittest.skipUnless((ROOT / ".git").exists(), "not a git checkout")
class ThisRepository(unittest.TestCase):
    def test_nothing_private_is_tracked(self):
        self.assertEqual(check_repo.check(ROOT), [])


if __name__ == "__main__":
    unittest.main()
