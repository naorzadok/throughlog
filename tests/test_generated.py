"""Generated files are marked, never dropped — and never over-marked."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from throughlog import generated, synthesize
from throughlog.schema import FILE_CHANGE, make_event
from throughlog.sources.fs_git import FileChurnFilter, RawFsEvent


class PathRule(unittest.TestCase):
    def test_build_output_is_generated(self):
        for p in ("app/build/intermediates/dex/x.dex",
                  "web/node_modules/react/index.js",
                  "pkg/__pycache__/mod.cpython-312.pyc",
                  "proj/.gradle/caches/x.bin",
                  "repo/.git-rewrite/t/x",
                  "env/.venv/lib/site-packages/foo/bar.py"):
            self.assertTrue(generated.is_generated_path(p), p)

    def test_windows_separators_read_the_same(self):
        self.assertTrue(generated.is_generated_path(
            r"~\Desktop\app\build\intermediates\x.dex"))

    def test_source_is_never_generated(self):
        for p in ("throughlog/synthesize.py", "tests/test_generated.py",
                  "sim/scenarios/a1.json", "README.md", "app/src/Main.kt"):
            self.assertFalse(generated.is_generated_path(p), p)

    def test_a_file_named_like_a_build_dir_is_still_source(self):
        # `build.gradle` and `dist.py` are files people write. Only *folder*
        # segments count, which is why the last segment is excluded.
        for p in ("android/build.gradle", "scripts/dist.py", "src/build",
                  "tools/coverage"):
            self.assertFalse(generated.is_generated_path(p), p)

    def test_generic_words_are_not_on_the_list(self):
        # Measured zero marginal catch, and each names a real source directory.
        for p in ("project/bin/deploy.sh", "svc/out/handler.go",
                  "app/obj/model.rb", "rust/target_notes/plan.md"):
            self.assertFalse(generated.is_generated_path(p), p)

    def test_worktrees_needs_its_tool_prefix(self):
        self.assertTrue(generated.is_generated_path("r/.claude/worktrees/a/x.py"))
        self.assertFalse(generated.is_generated_path("r/worktrees/notes.md"))

    def test_empty_is_not_generated(self):
        self.assertFalse(generated.is_generated_path(""))
        self.assertFalse(generated.is_generated_path(None))


class Oracle(unittest.TestCase):
    def _oracle(self, ignored, calls):
        def check(repo, path):
            calls.append(path)
            return path.replace("\\", "/") in ignored
        return generated.GitIgnoreOracle(repo_fn=lambda p: "/repo", check=check)

    def test_the_directory_is_asked_first_and_settles_the_files_under_it(self):
        calls: list[str] = []
        o = self._oracle({"/repo/out/gen"}, calls)
        self.assertTrue(o("/repo/out/gen/a.js"))
        self.assertTrue(o("/repo/out/gen/b.js"))
        self.assertTrue(o("/repo/out/gen/c.js"))
        # One question about the folder, cached; the files are never asked about.
        self.assertEqual(calls, ["/repo/out/gen"])

    def test_a_file_rule_still_resolves_when_its_folder_is_clean(self):
        calls: list[str] = []
        o = self._oracle({"/repo/src/keys.jks"}, calls)
        self.assertTrue(o("/repo/src/keys.jks"))
        self.assertFalse(o("/repo/src/Main.kt"))

    def test_answers_are_cached_per_path(self):
        calls: list[str] = []
        o = self._oracle(set(), calls)
        for _ in range(5):
            o("/repo/src/Main.kt")
        self.assertEqual(calls, ["/repo/src", "/repo/src/Main.kt"])

    def test_git_failing_means_not_generated_never_an_exception(self):
        def boom(repo, path):
            raise OSError("git is not installed")
        o = generated.GitIgnoreOracle(repo_fn=lambda p: "/repo", check=boom)
        self.assertFalse(o("/repo/src/Main.kt"))

    def test_no_repo_falls_back_to_the_path_rule(self):
        o = generated.GitIgnoreOracle(repo_fn=lambda p: None,
                                      check=lambda r, p: True)
        self.assertFalse(o("/anywhere/src/Main.kt"))
        self.assertTrue(o("/anywhere/node_modules/react/index.js"))

    def test_a_repo_lookup_that_throws_is_not_fatal(self):
        def boom(p):
            raise RuntimeError("no")
        o = generated.GitIgnoreOracle(repo_fn=boom, check=lambda r, p: True)
        self.assertFalse(o("/x/src/Main.kt"))

    def test_the_cache_is_bounded(self):
        o = generated.GitIgnoreOracle(repo_fn=lambda p: "/repo",
                                      check=lambda r, p: False)
        o.MAX_CACHE = 4
        for i in range(50):
            o(f"/repo/src/f{i}.py")
        self.assertLessEqual(len(o._cache), 4)


class Capture(unittest.TestCase):
    def _feed(self, path, **kw):
        f = FileChurnFilter(**kw)
        return f.feed(RawFsEvent(ts="2026-08-09T10:00:00+00:00", path=path))

    # `app/build/...` rather than `node_modules/...`: the latter is already in
    # `_NOISE_DIR_PARTS` and never reaches the mark. Build output surviving the
    # noise filter is the whole reason this mark has to exist.
    def test_without_the_predicate_the_payload_is_untouched(self):
        [e] = self._feed("/repo/app/build/outputs/app-debug.apk")
        self.assertNotIn(generated.PAYLOAD_KEY, e.payload)

    def test_a_generated_file_is_marked_and_still_emitted(self):
        [e] = self._feed("/repo/app/build/outputs/app-debug.apk",
                         generated_fn=lambda p: True)
        self.assertIs(e.payload[generated.PAYLOAD_KEY], True)
        self.assertEqual(e.type, FILE_CHANGE)

    def test_an_ordinary_file_gains_no_key_at_all(self):
        [e] = self._feed("/repo/src/main.py", generated_fn=lambda p: False)
        self.assertNotIn(generated.PAYLOAD_KEY, e.payload)

    def test_a_failing_predicate_never_drops_the_event(self):
        def boom(p):
            raise RuntimeError("git exploded")
        [e] = self._feed("/repo/src/main.py", generated_fn=boom)
        self.assertEqual(e.payload["path"], "/repo/src/main.py")
        self.assertNotIn(generated.PAYLOAD_KEY, e.payload)


ROOT = "~/dev/proj"


class Archive(unittest.TestCase):
    def _fc(self, rel, gen=False):
        p = {"path": f"{ROOT}/{rel}", "action": "modified"}
        if gen:
            p[generated.PAYLOAD_KEY] = True
        return make_event(FILE_CHANGE, kind="fs", adapter="fs_git", payload=p,
                          ts_wall="2026-08-09T10:00:00+00:00")

    def _md(self, events):
        return synthesize.build_archive_section("2026-08-09", events,
                                                rel_to=[ROOT])

    def test_generated_files_leave_the_headline_list(self):
        md = self._md([
            self._fc("throughlog/synthesize.py"),
            self._fc("app/build/intermediates/a.dex", gen=True),
            self._fc("app/build/intermediates/b.dex", gen=True),
        ])
        files = md.split("### Files changed")[1].split("###")[0]
        self.assertIn("throughlog/synthesize.py", files)
        self.assertNotIn(".dex", files)

    def test_they_are_recorded_as_a_folder_rollup_not_dropped(self):
        md = self._md([
            self._fc("app/build/intermediates/a.dex", gen=True),
            self._fc("app/build/intermediates/b.dex", gen=True),
        ])
        self.assertIn("### Generated files: 2", md)
        self.assertIn("- app/build/intermediates — 2 files", md)

    def test_an_unmarked_path_is_still_recognized_on_days_already_written(self):
        # The 34,588 events already on disk carry no flag; the path rule is what
        # makes this apply to them rather than only to future captures.
        md = self._md([self._fc("web/node_modules/react/index.js"),
                       self._fc("src/app.js")])
        self.assertIn("### Generated files: 1", md)
        self.assertIn("- src/app.js", md.split("### Files changed")[1])

    def test_deep_build_trees_roll_up_to_the_subtree(self):
        md = self._md([
            self._fc("app/build/tmp/kotlin-classes/debug/com/x/A.class", gen=True),
            self._fc("app/build/tmp/kotlin-classes/release/com/x/A.class", gen=True),
            self._fc("app/build/intermediates/dex/out/x.dex", gen=True),
        ])
        self.assertIn("- app/build/tmp — 2 files", md)
        self.assertIn("- app/build/intermediates — 1 file", md)

    def test_the_rollup_is_bounded_and_says_so(self):
        md = self._md([self._fc(f"gen/d{i}/sub/f.o", gen=True) for i in range(60)])
        self.assertIn("### Generated files: 60", md)
        body = md.split("### Generated files")[1].split("###")[0]
        bullets = [l for l in body.splitlines() if l.startswith("- ")]
        self.assertEqual(len(bullets), 21)
        self.assertEqual(bullets[-1], "- …and 40 more folders")

    def test_without_rel_to_the_rollup_counts_but_names_no_folder(self):
        # No `rel_to` means the archive was asked for basenames. This section
        # must not become the one place a path gets in anyway.
        md = synthesize.build_archive_section("2026-08-09", [
            self._fc("app/build/intermediates/a.dex", gen=True)])
        self.assertIn("### Generated files: 1", md)
        self.assertNotIn("app/build", md)

    def test_the_llm_never_sees_them(self):
        self.assertEqual(
            synthesize.summarize_event(self._fc("app/build/x.dex", gen=True)), "")
        self.assertNotEqual(
            synthesize.summarize_event(self._fc("throughlog/synthesize.py")), "")

    def test_a_day_of_only_generated_files_has_no_files_changed_section(self):
        md = self._md([self._fc("app/build/a.dex", gen=True)])
        self.assertNotIn("### Files changed", md)
        self.assertIn("### Generated files: 1", md)


class NoRegression(unittest.TestCase):
    def test_a_day_with_no_generated_files_is_byte_identical(self):
        ev = [make_event(FILE_CHANGE, kind="fs", adapter="fs_git",
                         payload={"path": "throughlog/synthesize.py",
                                  "action": "modified"},
                         ts_wall="2026-08-09T10:00:00+00:00")]
        md = synthesize.build_archive_section("2026-08-09", ev)
        self.assertNotIn("Generated files", md)
        self.assertIn("- synthesize.py", md)


if __name__ == "__main__":
    unittest.main()
