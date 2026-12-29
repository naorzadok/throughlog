import os
import sys
import unittest
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from throughlog.schema import FILE_CHANGE, GIT_COMMIT
from throughlog.sources.fs_git import (
    is_noise, is_transient_write, FileChurnFilter, RawFsEvent, ActorConfig,
    classify_author, attribute_actor, make_git_commit,
)

ROOT = "C:/proj/repo"
T0 = "2026-06-21T16:00:00+03:00"


def _ts(sec: int) -> str:
    return (datetime.fromisoformat(T0) + timedelta(seconds=sec)).isoformat()


class Noise(unittest.TestCase):
    def test_office_lock(self):
        self.assertTrue(is_noise(f"{ROOT}/~$Report.docx"))

    def test_hex_temp(self):
        self.assertTrue(is_noise(f"{ROOT}/3F2A1B9C"))

    def test_backup_and_ignored_exts(self):
        self.assertTrue(is_noise(f"{ROOT}/a.bak"))
        self.assertTrue(is_noise(f"{ROOT}/x.pyc"))
        self.assertTrue(is_noise(f"{ROOT}/server.log"))

    def test_noise_dirs(self):
        self.assertTrue(is_noise(f"{ROOT}/__pycache__/x.py"))
        self.assertTrue(is_noise(f"{ROOT}/node_modules/lib/index.js"))

    def test_real_file_is_not_noise(self):
        self.assertFalse(is_noise(f"{ROOT}/src/app.py"))
        self.assertFalse(is_noise(f"{ROOT}/cad/Assembly.sldasm"))


class TransientWrite(unittest.TestCase):
    """Atomic write-then-rename scratch (`<name>.tmp.<pid>.<nonce>`) and the common
    editor scratch shapes are not real edits — they polluted the journal's "Files
    changed" section and burned entry-prompt tokens."""

    # The exact names observed in the 2026-08-06 journal entry.
    OBSERVED = [
        "client.py.tmp.4264.99be50a2c890",
        "appconfig.py.tmp.4264.bc54b0c66419",
        "local.py.tmp.4264.221564bfad9e",
        "test_local.py.tmp.4264.c088a1b88d90",
        "config.example.json.tmp.4264.aaaf3032a5d4",
    ]

    def test_observed_atomic_save_scratch(self):
        for name in self.OBSERVED:
            with self.subTest(name=name):
                self.assertTrue(is_transient_write(f"{ROOT}/throughlog/{name}"))
                self.assertTrue(is_noise(f"{ROOT}/throughlog/{name}"))

    def test_atomic_shape_is_general_not_tool_specific(self):
        for name in ("app.py.tmp.991.deadbeef",      # pid + hex
                     "app.py.tmp.deadbeef",          # nonce only
                     "app.py.temp.12345",            # .temp spelling
                     "app.py.TMP.4264.AB12CD",       # case-insensitive
                     "app.py.tmp.a1b2-c3d4",         # dash-joined tail
                     "app.py.tmp3f2a",               # glued nonce
                     "app.py.99be50a2c890",          # bare hex nonce tail
                     "package.json.sb-1a2b3c-Xy9Q",  # npm/macOS safe write
                     "App.java___jb_tmp___",         # JetBrains safe write
                     "settings.json.vsctmp"):        # VS Code safe write
            with self.subTest(name=name):
                self.assertTrue(is_transient_write(f"{ROOT}/{name}"))

    def test_editor_backup_and_lock_shapes(self):
        for name in ("app.py~", ".#app.py", "#app.py#", ".goutputstream-A1B2C3"):
            with self.subTest(name=name):
                self.assertTrue(is_transient_write(f"{ROOT}/{name}"))
                self.assertTrue(is_noise(f"{ROOT}/{name}"))

    def test_real_files_survive(self):
        """The filter must not widen into real work: these are all ordinary files
        that happen to sit near the matched shapes."""
        for name in ("client.py", "config.example.json", "Makefile", "README",
                     ".env.example", "notes.md", "report.2026", "data.temperature",
                     "tmp.py", "temp_helpers.py", "my.tmpl", "Assembly.sldasm"):
            with self.subTest(name=name):
                self.assertFalse(is_transient_write(f"{ROOT}/{name}"))
                self.assertFalse(is_noise(f"{ROOT}/{name}"))

    def test_bare_name_accepted(self):
        """Judged from the basename alone, so it works on a path the watcher reports
        after the scratch file has already been unlinked."""
        self.assertTrue(is_transient_write("client.py.tmp.4264.99be50a2c890"))
        self.assertFalse(is_transient_write("client.py"))
        self.assertFalse(is_transient_write(""))


class AtomicSaveChurn(unittest.TestCase):
    """The scratch file is dropped, but the rename that lands on the real name is
    still ONE FILE_CHANGE for the final filename."""

    TMP = f"{ROOT}/throughlog/llm/client.py.tmp.4264.99be50a2c890"
    REAL = f"{ROOT}/throughlog/llm/client.py"

    def test_full_save_sequence_yields_one_event_on_final_name(self):
        f = FileChurnFilter(coalesce_sec=2)
        evs = []
        evs += f.feed(RawFsEvent(_ts(0), self.TMP, action="created"))
        evs += f.feed(RawFsEvent(_ts(0), self.TMP, action="modified"))
        evs += f.feed(RawFsEvent(_ts(1), self.TMP, action="moved", dest_path=self.REAL))
        evs += f.feed(RawFsEvent(_ts(1), self.REAL, action="modified"))
        evs += f.feed(RawFsEvent(_ts(2), self.TMP, action="deleted"))
        self.assertEqual([e.type for e in evs], [FILE_CHANGE])
        self.assertEqual(evs[0].payload["path"], self.REAL)

    def test_temp_name_never_reaches_the_payload(self):
        f = FileChurnFilter()
        evs = f.feed(RawFsEvent(_ts(0), self.TMP, action="moved", dest_path=self.REAL))
        self.assertEqual(len(evs), 1)
        self.assertNotIn(".tmp.", evs[0].payload["path"])

    def test_rename_to_a_noise_name_is_dropped(self):
        """Renaming a real file OUT to a backup name is not an edit of anything."""
        f = FileChurnFilter()
        evs = f.feed(RawFsEvent(_ts(0), self.REAL, action="moved",
                                dest_path=f"{ROOT}/throughlog/llm/client.py.bak"))
        self.assertEqual(evs, [])

    def test_ordinary_rename_registers_on_the_target(self):
        f = FileChurnFilter()
        evs = f.feed(RawFsEvent(_ts(0), f"{ROOT}/src/old.py", action="moved",
                                dest_path=f"{ROOT}/src/new.py"))
        self.assertEqual(evs[0].payload["path"], f"{ROOT}/src/new.py")

    def test_coalescing_keys_off_the_destination(self):
        """Two atomic saves of the same file 1s apart are one save, even though the
        two scratch names differ."""
        f = FileChurnFilter(coalesce_sec=2)
        evs = []
        evs += f.feed(RawFsEvent(_ts(0), f"{self.REAL}.tmp.1.aaaaaaaa",
                                 action="moved", dest_path=self.REAL))
        evs += f.feed(RawFsEvent(_ts(1), f"{self.REAL}.tmp.2.bbbbbbbb",
                                 action="moved", dest_path=self.REAL))
        self.assertEqual(len(evs), 1)

class DeleteVsOverwrite(unittest.TestCase):
    """Windows reports an atomic replace as delete-then-rename on the same target, and
    the delete lands first — so a save was being journaled as a deletion. A `deleted`
    whose file is still on disk is really an overwrite; a genuine deletion is not."""

    REAL = f"{ROOT}/src/app.py"
    TMP = f"{ROOT}/src/app.py.tmp.4264.99be50a2c890"

    def _filter(self, exists):
        return FileChurnFilter(coalesce_sec=2, exists_fn=exists)

    def test_delete_of_still_present_file_becomes_modified(self):
        f = self._filter(lambda p: True)
        evs = f.feed(RawFsEvent(_ts(0), self.REAL, action="deleted"))
        self.assertEqual(evs[0].payload["action"], "modified")

    def test_genuine_deletion_stays_deleted(self):
        f = self._filter(lambda p: False)
        evs = f.feed(RawFsEvent(_ts(0), self.REAL, action="deleted"))
        self.assertEqual(evs[0].payload["action"], "deleted")

    def test_no_exists_fn_leaves_action_untouched(self):
        """Default (None) must be byte-identical to before the correction existed."""
        f = FileChurnFilter()
        evs = f.feed(RawFsEvent(_ts(0), self.REAL, action="deleted"))
        self.assertEqual(evs[0].payload["action"], "deleted")

    def test_other_actions_are_never_rewritten(self):
        f = self._filter(lambda p: True)
        for i, action in enumerate(("created", "modified", "moved")):
            evs = f.feed(RawFsEvent(_ts(i * 300), f"{ROOT}/src/a{i}.py", action=action))
            self.assertEqual(evs[0].payload["action"], action)

    def test_exists_fn_raising_never_drops_or_rewrites(self):
        def _boom(_p):
            raise OSError("stat failed")
        f = self._filter(_boom)
        evs = f.feed(RawFsEvent(_ts(0), self.REAL, action="deleted"))
        self.assertEqual(len(evs), 1)                      # event survives
        self.assertEqual(evs[0].payload["action"], "deleted")

    def test_windows_atomic_replace_sequence(self):
        """The real firehose: scratch created, target 'deleted', scratch renamed onto
        the target. Exactly one event, on the real name, labelled as a save."""
        f = self._filter(lambda p: p == self.REAL)
        evs = []
        evs += f.feed(RawFsEvent(_ts(0), self.TMP, action="created"))
        evs += f.feed(RawFsEvent(_ts(1), self.REAL, action="deleted"))
        evs += f.feed(RawFsEvent(_ts(1), self.TMP, action="moved", dest_path=self.REAL))
        self.assertEqual(len(evs), 1)
        self.assertEqual(evs[0].payload["path"], self.REAL)
        self.assertEqual(evs[0].payload["action"], "modified")

    def test_correction_uses_the_rename_destination(self):
        """A move is judged by where it lands, so the existence check must be too."""
        seen = []
        f = self._filter(lambda p: seen.append(p) or True)
        f.feed(RawFsEvent(_ts(0), self.TMP, action="deleted", dest_path=self.REAL))
        self.assertEqual(seen, [self.REAL])


class Churn(unittest.TestCase):
    def test_repeats_coalesced(self):
        f = FileChurnFilter(coalesce_sec=2)
        evs = []
        evs += f.feed(RawFsEvent(_ts(0), f"{ROOT}/a.py"))
        evs += f.feed(RawFsEvent(_ts(1), f"{ROOT}/a.py"))   # within window -> coalesced
        evs += f.feed(RawFsEvent(_ts(300), f"{ROOT}/a.py"))  # later -> new save
        self.assertEqual([e.type for e in evs], [FILE_CHANGE, FILE_CHANGE])

    def test_noise_dropped(self):
        f = FileChurnFilter()
        self.assertEqual(f.feed(RawFsEvent(_ts(0), f"{ROOT}/~$a.docx")), [])
        self.assertEqual(f.feed(RawFsEvent(_ts(0), f"{ROOT}/3F2A1B9C")), [])


class Author(unittest.TestCase):
    CFG = ActorConfig(human_ids=("naorzadok",), agent_ids=("claude", "[bot]"))

    def test_classify(self):
        self.assertEqual(classify_author("claude[bot] <x@y>", self.CFG), "agent")
        self.assertEqual(classify_author("Naor <naorzadok@gmail.com>", self.CFG), "human")
        self.assertIsNone(classify_author("Stranger <s@s.com>", self.CFG))

    def test_priority_author_beats_everything(self):
        actor, method, _ = attribute_actor("claude[bot]", human_active=True,
                                           burst_size=1, cfg=self.CFG, burst_threshold=5)
        self.assertEqual((actor, method), ("agent", "git_author"))

    def test_human_input(self):
        actor, method, _ = attribute_actor("", human_active=True,
                                           burst_size=1, cfg=self.CFG, burst_threshold=5)
        self.assertEqual((actor, method), ("human", "input"))

    def test_machine_burst(self):
        actor, method, _ = attribute_actor("", human_active=False,
                                           burst_size=6, cfg=self.CFG, burst_threshold=5)
        self.assertEqual((actor, method), ("agent", "burst"))

    def test_no_human_default_agent(self):
        actor, method, _ = attribute_actor("", human_active=False,
                                           burst_size=1, cfg=self.CFG, burst_threshold=5)
        self.assertEqual((actor, method), ("agent", "no_human"))


class GitCommit(unittest.TestCase):
    def test_actor_from_author(self):
        cfg = ActorConfig(human_ids=("naorzadok",), agent_ids=("claude", "[bot]"))
        e = make_git_commit(ROOT, "claude[bot] <bot@x>", "gen", _ts(0), actor_config=cfg)
        self.assertEqual(e.type, GIT_COMMIT)
        self.assertEqual(e.payload["actor"], "agent")
        self.assertEqual(e.payload["repo"], ROOT)


if __name__ == "__main__":
    unittest.main()
