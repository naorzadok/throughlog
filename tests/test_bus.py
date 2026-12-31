import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from throughlog.bus import EventBus
from throughlog.schema import make_event, FILE_CHANGE, FOCUS_SESSION
from throughlog.store import DB_NAME, Database, read_captured
from throughlog.privacy.allowlist import Allowlist
from throughlog.privacy.diff_policy import DiffPolicy
from throughlog.privacy.gate import gate

REPO = "C:/Users/dev/Desktop/projects/throughlog"
ALLOW = Allowlist([REPO])
ON = DiffPolicy(diff_digest=True)


def _fc(diff: str):
    return make_event(FILE_CHANGE, kind="fs", adapter="fs_git",
                      payload={"path": f"{REPO}/throughlog/app.py", "diff": diff})


def _diff(*body: str) -> str:
    head = ("diff --git a/throughlog/app.py b/throughlog/app.py\n--- a/throughlog/app.py\n"
            "+++ b/throughlog/app.py\n@@ -1 +1,2 @@\n import os\n")
    return head + "".join(line + "\n" for line in body)


def _lines(out: Path):
    return [json.loads(l) for f in sorted(out.glob("*.jsonl"))
            for l in f.read_text(encoding="utf-8").splitlines() if l.strip()]


def _bus(folder, **kwargs) -> EventBus:
    """A bus on a data folder, with its database, as capture builds it."""
    return EventBus(Path(folder) / "events", ALLOW, store=Database(Path(folder) / DB_NAME),
                    **kwargs)


def _stored(folder) -> list[dict]:
    return read_captured(Path(folder) / "events" / "20260105.jsonl")[0]


def _window(n: int):
    return make_event(FOCUS_SESSION, kind="os", adapter="os_focus",
                      ts_wall="2026-01-05T10:00:00+00:00",
                      payload={"anchor": f"window {n}", "duration_sec": 5})


def _evt(n: int):
    return make_event(FILE_CHANGE, kind="fs", adapter="fs_git",
                      ts_wall="2026-01-05T10:00:00+00:00",
                      payload={"path": f"{REPO}/f{n}.py", "action": "modified"})


# Confirms each event on stdout only after emit() returned, then waits to be killed.
_WRITER = """
import sys, time
sys.path.insert(0, sys.argv[1])
from tests.test_bus import _bus, _window
bus = _bus(sys.argv[2])
for n in range(20):
    assert bus.emit(_window(n))
    print(n, flush=True)
print("done", flush=True)
time.sleep(60)
"""


class Durability(unittest.TestCase):
    def test_killed_writer_loses_no_confirmed_event(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with tempfile.TemporaryDirectory() as d:
            p = subprocess.Popen([sys.executable, "-c", _WRITER, root, d],
                                 stdout=subprocess.PIPE, text=True)
            try:
                seen = []
                for line in p.stdout:
                    if line.strip() == "done":
                        break
                    seen.append(int(line))
            finally:
                p.kill()
                p.wait()
                p.stdout.close()
            self.assertEqual(len(seen), 20)
            self.assertEqual(len(_stored(d)), 20)

    def test_cut_off_last_line_does_not_swallow_the_next_event(self):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "20260105.jsonl"
            f.write_text('{"event_id": "a"}\n{"event_id": "b', encoding="utf-8")
            with EventBus(d, ALLOW) as bus:
                bus.emit(_evt(1))
            lines = f.read_text(encoding="utf-8").splitlines()
            self.assertEqual(lines[1], '{"event_id": "b')
            self.assertEqual(json.loads(lines[2])["type"], FILE_CHANGE)
            self.assertEqual(len(lines), 3)

    def test_intact_file_gains_no_blank_line(self):
        with tempfile.TemporaryDirectory() as d:
            for n in range(2):
                with EventBus(d, ALLOW) as bus:
                    bus.emit(_evt(n))
            text = (Path(d) / "20260105.jsonl").read_text(encoding="utf-8")
            self.assertEqual(text.count("\n"), 2)

    def test_sync_is_forced_once_the_interval_passes(self):
        now, synced = [0.0], []
        with tempfile.TemporaryDirectory() as d:
            bus = EventBus(d, ALLOW, sync_interval_sec=5, clock=lambda: now[0],
                           fsync=synced.append)
            bus.emit(_evt(1))
            self.assertEqual(len(synced), 0)
            now[0] = 6.0
            bus.emit(_evt(2))
            self.assertEqual(len(synced), 1)
            bus.sync()                       # nothing new since: nothing to do
            self.assertEqual(len(synced), 1)
            bus.emit(_evt(3))
            bus.sync()
            self.assertEqual(len(synced), 2)
            bus.close()

    def test_write_failure_is_retried_on_a_fresh_handle(self):
        class Broken:
            def write(self, s): raise OSError("disk")
            def close(self): pass
        with tempfile.TemporaryDirectory() as d:
            with EventBus(d, ALLOW) as bus:
                bus._handles["20260105"] = Broken()
                self.assertTrue(bus.emit(_evt(1)))
            self.assertEqual(len(_lines(Path(d))), 1)


class Auditor(unittest.TestCase):
    """``--audit`` is idempotency-based: redaction placeholders and an older event's
    ``diff_ref`` content hash are NOT miscounted as leaks, but a genuine residual
    secret still fails the audit."""

    def _store(self, d) -> Path:
        """A gated event in an old day file."""
        gated = gate(_fc(_diff('+API_KEY = "sk-ant-api03-LEAK1234567890abcdefGHIJ"')),
                     ALLOW, ON)
        out = Path(d) / "events" / "20260105.jsonl"
        out.parent.mkdir()
        out.write_text(gated.to_json() + "\n", encoding="utf-8")
        return out

    def test_clean_store_audits_clean(self):
        from throughlog.privacy.gate import _audit_main
        with tempfile.TemporaryDirectory() as d:
            evfile = self._store(d)
            ev = _lines(evfile.parent)[0]
            ev["payload"]["diff_ref"] = "a" * 64      # as an earlier version stored it
            evfile.write_text(json.dumps(ev) + "\n", encoding="utf-8")
            self.assertEqual(_audit_main(["--audit", str(evfile)]), 0)

    def test_planted_raw_secret_fails_audit(self):
        from throughlog.privacy.gate import _audit_main
        with tempfile.TemporaryDirectory() as d:
            evfile = self._store(d)
            ev = _lines(evfile.parent)[0]
            ev["payload"]["note"] = "key AKIA1234567890ABCDEF"    # simulating a gate bug
            evfile.write_text(json.dumps(ev) + "\n", encoding="utf-8")
            self.assertEqual(_audit_main(["--audit", str(evfile)]), 1)


if __name__ == "__main__":
    unittest.main()
