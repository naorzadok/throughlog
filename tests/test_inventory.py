"""The data inventory: what the store holds, measured — and never its contents.

Two properties carry the whole feature, so they are what the tests are about. The
inventory must report **key names only**, because it is rendered into a web page and
into `--audit` output; and it must be derived from what is actually on disk, because
a schema-derived list would agree with the documentation by construction and so could
never catch the one thing worth catching — a key the gate failed to strip.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from throughlog.privacy.inventory import (
    Inventory, KEY_MEANING, SHOULD_NEVER_PERSIST, observe, render_text, rows,
    scan_events, scan_events_dir,
)


def _ev(etype: str = "FOCUS_SESSION", payload=None, ts: str = "2026-08-08T10:00:00+03:00",
        redactions=None):
    return {"schema_version": 2, "event_id": "e1", "type": etype, "ts_wall": ts,
            "payload": payload if payload is not None else {},
            "privacy": {"redactions": list(redactions or [])}}


class Observing(unittest.TestCase):
    def test_counts_events_types_and_days(self):
        inv = observe([_ev(payload={"anchor": "x"}),
                       _ev("FILE_CHANGE", {"path": "~/p/a.py"},
                           ts="2026-08-09T10:00:00+03:00")])
        self.assertEqual(inv.events, 2)
        self.assertEqual(inv.types, {"FOCUS_SESSION": 1, "FILE_CHANGE": 1})
        self.assertEqual(inv.days, {"2026-08-08", "2026-08-09"})

    def test_keys_are_counted_per_event_type(self):
        inv = observe([_ev(payload={"anchor": "a", "process": "code.exe"}),
                       _ev(payload={"anchor": "b"}),
                       _ev("GIT_COMMIT", {"repo": "~/p", "message": "fix"})])
        self.assertEqual(inv.keys["FOCUS_SESSION"], {"anchor": 2, "process": 1})
        self.assertEqual(inv.keys["GIT_COMMIT"], {"repo": 1, "message": 1})

    def test_no_value_is_ever_recorded(self):
        """The property that makes this safe to render anywhere."""
        secret = "Bank of Somewhere - statement.pdf"
        inv = observe([_ev(payload={"anchor": secret, "process": "chrome.exe"})])
        blob = json.dumps({"types": inv.types, "keys": inv.keys,
                           "days": sorted(inv.days), "unexpected": inv.unexpected})
        self.assertNotIn("Bank", blob)
        self.assertNotIn("chrome", blob)
        self.assertNotIn(secret, render_text(inv))

    def test_a_present_but_empty_key_is_not_collection(self):
        inv = observe([_ev(payload={"anchor": "", "satellites": [], "intent": None,
                                    "process": "code.exe"})])
        self.assertEqual(inv.keys["FOCUS_SESSION"], {"process": 1})

    def test_zero_and_false_still_count_as_present(self):
        """A `duration_sec: 0` is a recorded fact, unlike an absent key."""
        inv = observe([_ev(payload={"duration_sec": 0, "meaningful": False})])
        self.assertEqual(inv.keys["FOCUS_SESSION"], {"duration_sec": 1, "meaningful": 1})

    def test_redactions_are_tallied(self):
        inv = observe([_ev(redactions=["home_path", "app_denied"]),
                       _ev(redactions=["home_path"])])
        self.assertEqual(inv.redactions, {"home_path": 2, "app_denied": 1})

    def test_a_key_the_gate_should_have_stripped_is_flagged(self):
        """The bug report this exists to produce."""
        inv = observe([_ev("FILE_CHANGE", {"path": "~/p/a.py", "diff": "+ x = 1"})])
        self.assertEqual(inv.unexpected, {"diff": 1})
        self.assertIn("should have stripped", render_text(inv))

    def test_a_clean_store_flags_nothing(self):
        inv = observe([_ev("FILE_CHANGE", {"path": "~/p/a.py", "action": "modified"})])
        self.assertEqual(inv.unexpected, {})
        self.assertNotIn("!!", render_text(inv))

    def test_every_should_never_persist_key_is_detected(self):
        for key in SHOULD_NEVER_PERSIST:
            inv = observe([_ev("FILE_CHANGE", {key: "value"})])
            self.assertIn(key, inv.unexpected, key)

    def test_malformed_rows_are_skipped_not_fatal(self):
        inv = observe(["nonsense", None, 7, _ev(payload={"anchor": "a"}),
                       {"type": "FOCUS_SESSION", "payload": "not-a-dict"}])
        self.assertEqual(inv.events, 2)          # the two dicts
        self.assertEqual(inv.keys["FOCUS_SESSION"], {"anchor": 1})

    def test_accumulates_across_calls(self):
        inv = Inventory()
        observe([_ev(payload={"anchor": "a"})], inv)
        observe([_ev(payload={"anchor": "b"})], inv)
        self.assertEqual(inv.keys["FOCUS_SESSION"]["anchor"], 2)

    def test_all_keys_merges_across_types(self):
        inv = observe([_ev(payload={"actor": "human"}),
                       _ev("FILE_CHANGE", {"actor": "agent", "path": "~/p"})])
        self.assertEqual(inv.all_keys(), {"actor": 2, "path": 1})


class Rows(unittest.TestCase):
    def test_busiest_type_first_then_commonest_key(self):
        inv = observe([_ev("FILE_CHANGE", {"path": "p", "action": "modified"}),
                       _ev("FILE_CHANGE", {"path": "p"}),
                       _ev("FOCUS_SESSION", {"anchor": "a"})])
        got = [(t, k) for t, k, _n, _m in rows(inv)]
        self.assertEqual(got, [("FILE_CHANGE", "path"), ("FILE_CHANGE", "action"),
                               ("FOCUS_SESSION", "anchor")])

    def test_rows_carry_the_plain_english_gloss(self):
        inv = observe([_ev(payload={"anchor": "a"})])
        self.assertEqual(rows(inv)[0][3], KEY_MEANING["anchor"])

    def test_an_unglossed_key_is_shown_not_hidden(self):
        """An unexplained key beats a silently omitted one."""
        inv = observe([_ev(payload={"brand_new_field": 1})])
        self.assertEqual(rows(inv), [("FOCUS_SESSION", "brand_new_field", 1, "")])

    def test_empty_inventory_renders_without_crashing(self):
        self.assertEqual(rows(Inventory()), [])
        self.assertIn("no events", render_text(Inventory()))


class Scanning(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="tl_inventory_"))
        self.events = self.tmp / "events"
        self.events.mkdir(parents=True)

    def _write(self, name: str, *rows_: dict):
        (self.events / name).write_text(
            "".join(json.dumps(r) + "\n" for r in rows_), encoding="utf-8")

    def test_reads_jsonl_day_files(self):
        self._write("20260807.jsonl", _ev(payload={"anchor": "a"}))
        self._write("20260808.jsonl", _ev("FILE_CHANGE", {"path": "~/p"}))
        inv = scan_events_dir(self.events)
        self.assertEqual(inv.events, 2)
        self.assertEqual(sorted(inv.types), ["FILE_CHANGE", "FOCUS_SESSION"])

    def test_limit_days_takes_the_most_recent(self):
        self._write("20260101.jsonl", _ev(payload={"anchor": "old"}))
        self._write("20260808.jsonl", _ev("FILE_CHANGE", {"path": "~/p"}))
        inv = scan_events_dir(self.events, limit_days=1)
        self.assertEqual(list(inv.types), ["FILE_CHANGE"])

    def test_a_bad_line_is_skipped_not_fatal(self):
        (self.events / "20260808.jsonl").write_text(
            json.dumps(_ev(payload={"anchor": "a"})) + "\nnot json\n\n"
            + json.dumps({**_ev(payload={"anchor": "b"}), "event_id": "e2"}) + "\n", encoding="utf-8")
        self.assertEqual(scan_events_dir(self.events).events, 2)

    def test_a_missing_directory_is_empty_not_an_error(self):
        self.assertEqual(scan_events_dir(self.tmp / "nope").events, 0)

    def test_an_unreadable_file_is_skipped(self):
        self._write("20260808.jsonl", _ev(payload={"anchor": "a"}))
        inv = scan_events([self.events / "20260808.jsonl", self.events / "gone.jsonl"])
        self.assertEqual(inv.events, 1)

    def test_scanning_writes_nothing(self):
        self._write("20260808.jsonl", _ev(payload={"anchor": "a"}))
        path = self.events / "20260808.jsonl"
        before = path.read_bytes()
        scan_events_dir(self.events)
        self.assertEqual(path.read_bytes(), before)


class SettingsCard(unittest.TestCase):
    """The web rendering inherits the key-names-only property — assert it does."""

    def test_the_card_shows_field_names_and_never_values(self):
        from throughlog.server import capture_inventory_html
        inv = observe([_ev(payload={"anchor": "WhatsApp - Mum", "process": "chrome.exe"})])
        out = capture_inventory_html(inv)
        self.assertIn("anchor", out)
        self.assertIn(KEY_MEANING["anchor"], out)
        self.assertNotIn("WhatsApp", out)
        self.assertNotIn("chrome", out)

    def test_an_empty_store_says_so_rather_than_rendering_a_bare_table(self):
        from throughlog.server import capture_inventory_html
        self.assertIn("Nothing captured yet", capture_inventory_html(Inventory()))

    def test_a_stripped_key_is_surfaced_to_the_user_too(self):
        from throughlog.server import capture_inventory_html
        inv = observe([_ev("FILE_CHANGE", {"path": "~/p", "diff": "+x"})])
        self.assertIn("should have stripped", capture_inventory_html(inv))

    def test_key_names_are_escaped(self):
        from throughlog.server import capture_inventory_html
        inv = observe([_ev(payload={"<script>": 1})])
        out = capture_inventory_html(inv)
        self.assertNotIn("<script>", out)
        self.assertIn("&lt;script&gt;", out)


if __name__ == "__main__":
    unittest.main()
