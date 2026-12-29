"""`.jsonl` data files are recorded, and ThroughLog never records itself."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from throughlog.bus import EventBus
from throughlog.privacy.diff_policy import DiffPolicy
from throughlog.privacy.gate import Allowlist
from throughlog.sources import fs_git
from throughlog.sources.fs_git import (
    FileChurnFilter, RawFsEvent, make_excluder, should_capture_diff, watch_live,
)

try:
    import watchdog  # noqa: F401
    HAVE_WATCHDOG = True
except ImportError:
    HAVE_WATCHDOG = False


def _save(path: str, second: int, action: str = "modified") -> RawFsEvent:
    return RawFsEvent(ts=f"2026-06-21T16:{second // 60:02d}:{second % 60:02d}+03:00",
                      path=path, action=action)


class DataFiles(unittest.TestCase):
    def test_a_data_file_is_recorded_by_name_and_time_only(self):
        policy = DiffPolicy(capture_diffs=True)
        churn = FileChurnFilter(diff_fn=lambda p: "+secret row", policy=policy)
        [event] = churn.feed(_save("C:/data/run/results.jsonl", 0))
        self.assertEqual(set(event.payload), {"path", "action", "actor"})
        self.assertFalse(should_capture_diff("results.jsonl", policy))

    def test_a_job_appending_for_minutes_is_one_save_a_minute(self):
        churn = FileChurnFilter()
        n = sum(len(churn.feed(_save("C:/data/results.jsonl", s))) for s in range(0, 300, 3))
        self.assertEqual(n, 5)

    def test_deleting_it_just_after_a_save_is_still_recorded(self):
        churn = FileChurnFilter()
        churn.feed(_save("C:/data/results.jsonl", 0))
        self.assertEqual(len(churn.feed(_save("C:/data/results.jsonl", 10, "deleted"))), 1)

    def test_log_files_stay_ignored(self):
        self.assertEqual(FileChurnFilter().feed(_save("C:/data/run.log", 0)), [])


class OwnFolder(unittest.TestCase):
    def test_excluded_by_location_not_by_neighbouring_name(self):
        with tempfile.TemporaryDirectory() as tmp:
            own = Path(tmp) / "data"
            excluded = make_excluder([own])
            self.assertTrue(excluded(own / "events" / "20260621.jsonl"))
            self.assertFalse(excluded(Path(tmp) / "data2" / "rows.jsonl"))
            self.assertFalse(make_excluder([])(own / "x.jsonl"))

    @unittest.skipUnless(HAVE_WATCHDOG, "needs watchdog")
    def test_saving_events_inside_a_tracked_folder_creates_no_more_events(self):
        with tempfile.TemporaryDirectory() as tmp:
            # Windows keeps temp folders under AppData, which the watcher skips.
            patch = mock.patch.object(fs_git, "_NOISE_DIR_PARTS",
                                      fs_git._NOISE_DIR_PARTS - {"appdata"})
            patch.start()
            self.addCleanup(patch.stop)
            root = Path(tmp).resolve()
            own = root / "tl_data"
            (own / "events").mkdir(parents=True)
            bus = EventBus(own / "events", Allowlist([str(root)]))
            stop = threading.Event()
            t = threading.Thread(target=watch_live, args=(bus, [str(root)]),
                                 kwargs={"stop": stop, "exclude": [own]}, daemon=True)
            t.start()

            def stored():
                return [json.loads(line) for f in (own / "events").glob("*.jsonl")
                        for line in f.read_text(encoding="utf-8").splitlines()]
            try:
                deadline = time.monotonic() + 5
                n = 0
                while not stored() and time.monotonic() < deadline:
                    n += 1                              # retried: the watch may not be up yet
                    (root / f"rows{n}.jsonl").write_text('{"a": 1}\n', encoding="utf-8")
                    time.sleep(0.3)
                time.sleep(1.0)                         # a loop would keep growing here
                events = stored()
            finally:
                stop.set()
                t.join(10)
                close = getattr(bus, "close", None)
                if close:
                    close()
            self.assertTrue(events, "the data file was not recorded")
            names = [Path(e["payload"]["path"].replace("\\", "/")).name for e in events]
            self.assertTrue(all(name.startswith("rows") for name in names), names)


if __name__ == "__main__":
    unittest.main()
