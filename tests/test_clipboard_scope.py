"""Phase 2.5 — the clipboard preview is scoped to tracked projects.

The clipboard is the one signal in this product with no natural boundary. A file
change is bounded by its path, a commit by its repo, a command by its cwd — every
one of them lands in the allowlist by construction. A clipboard is a single global
resource that every app on the machine writes to, so an unscoped preview would
reach further than anything else here: further than the app denylist even, which
carefully anonymizes a bank window's *title* while the account number copied out
of it went straight to disk.

Two halves, tested separately because they are separate jobs:

  * `resolve_focus_scope` — the adapter's answer to "where was the user?". Pure,
    two rungs, and allowed to say "I don't know".
  * the gate — the only thing that decides whether that answer is a tracked
    project. It runs the adapter's claim through the same `Allowlist` that governs
    FILE_CHANGE, so there is exactly one copy of the boundary.
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from throughlog.privacy.allowlist import Allowlist
from throughlog.privacy.diff_policy import DiffPolicy
from throughlog.privacy.gate import FOCUS_PATH_KEY, gate
from throughlog.schema import CLIPBOARD
from throughlog.sources.intent_bridge import ClipboardCapture, resolve_focus_scope

ROOT = "C:/Users/dev/Desktop/projects/smart-activity-logger"
ROOTS = [ROOT]
ALLOW = Allowlist(ROOTS)
PREVIEW = DiffPolicy(clipboard_preview=True, clipboard_preview_chars=60)

TS = "2026-06-21T16:00:00+03:00"


class ResolveFocusScope(unittest.TestCase):
    """Rung by rung. Every 'None' here is a preview the user does not get, so the
    interesting cases are the ones that must NOT resolve."""

    def test_an_absolute_path_in_the_title_wins_outright(self):
        title = r"retry.py - C:\Users\dev\Desktop\projects\smart-activity-logger - Cursor"
        self.assertEqual(resolve_focus_scope(title, ROOTS),
                         r"C:\Users\dev\Desktop\projects\smart-activity-logger")

    def test_a_terminal_titled_with_its_directory_resolves(self):
        # The reason this rung is not `os_focus.extract_active_file`: that one needs
        # a file extension, so it never sees the window we are surest about.
        self.assertEqual(
            resolve_focus_scope(r"dev - C:\Users\dev\Desktop\projects - Windows Terminal", []),
            r"C:\Users\dev\Desktop\projects")
        self.assertEqual(resolve_focus_scope("nvim - /home/dev/proj - kitty", []),
                         "/home/dev/proj")

    def test_a_bare_drive_or_root_is_not_a_scope(self):
        # "C:\" is the whole machine, not a location. It would fail the allowlist
        # anyway; not claiming it is the honest version.
        self.assertIsNone(resolve_focus_scope(r"shell - C:\ - cmd", []))
        self.assertIsNone(resolve_focus_scope("shell - / - sh", []))

    def test_the_workspace_name_resolves_the_common_editor_case(self):
        # No path anywhere in this title — the folder name is the only link, and it
        # is the case that actually fires all day in a real editor.
        title = "client.py - smart-activity-logger - Visual Studio Code"
        self.assertEqual(resolve_focus_scope(title, ROOTS), ROOT)

    def test_an_ambiguous_workspace_name_resolves_to_nothing(self):
        # Two tracked projects both called `api`: we do not know which, and guessing
        # would file one project's clipboard under the other.
        roots = ["C:/work/api", "C:/personal/api"]
        self.assertIsNone(resolve_focus_scope("routes.py - api - Code", roots))

    def test_a_short_root_name_is_never_matched_from_a_title(self):
        # "db" as a whole title segment is prose, not a project reference.
        self.assertIsNone(resolve_focus_scope("how to - db - Stack Overflow", ["C:/x/db"]))

    def test_an_unrelated_window_resolves_to_nothing(self):
        for title in ("Chase - Personal Banking", "WhatsApp", "Inbox (12) - Gmail", ""):
            with self.subTest(title=title):
                self.assertIsNone(resolve_focus_scope(title, ROOTS))

    def test_a_substring_of_a_segment_is_not_a_match(self):
        # The rule is whole-segment, like `is_secret_file` is basename-scoped: a
        # blog post about the project is not the project.
        title = "Why smart-activity-logger is slow - my blog - Firefox"
        self.assertIsNone(resolve_focus_scope(title, ROOTS))

    def test_no_roots_means_no_scope_rather_than_any_scope(self):
        self.assertIsNone(resolve_focus_scope("x.py - smart-activity-logger - Code", []))


class TheAdapterClaimsTheGateDecides(unittest.TestCase):
    def test_the_scope_rides_the_transient_namespace(self):
        ev = ClipboardCapture().observe("copied text", TS, focus_path=ROOT)
        self.assertEqual(ev.payload[FOCUS_PATH_KEY], ROOT)
        # ...and therefore cannot be serialized, forged, or replayed from disk.
        self.assertNotIn("_focus_path", ev.to_json())

    def test_no_scope_means_no_key_at_all(self):
        ev = ClipboardCapture().observe("copied text", TS)
        self.assertEqual(list(ev.payload), ["content"])

    def test_a_stale_or_overwide_adapter_claim_cannot_widen_the_gate(self):
        # The adapter's roots and the gate's allowlist are read from the same place
        # live, but if they ever drifted the gate is still the one enforcing. A
        # scope the allowlist does not cover earns nothing.
        ev = ClipboardCapture().observe("copied text", TS, focus_path="C:/somewhere/else")
        out = gate(ev, ALLOW, PREVIEW)
        self.assertNotIn("preview", out.payload)
        self.assertIn("clipboard_out_of_scope", out.privacy.redactions)

    def test_end_to_end_a_copy_inside_a_tracked_project_keeps_its_preview(self):
        title = "retry.py - smart-activity-logger - Visual Studio Code"
        scope = resolve_focus_scope(title, ROOTS)
        out = gate(ClipboardCapture().observe("for attempt in range(3):", TS, scope),
                   ALLOW, PREVIEW)
        self.assertEqual(out.payload["preview"], "for attempt in range(3):")
        self.assertIn("clipboard_preview", out.privacy.redactions)

    def test_end_to_end_the_same_copy_from_a_bank_tab_does_not(self):
        scope = resolve_focus_scope("Chase - Personal Banking - Chrome", ROOTS)
        out = gate(ClipboardCapture().observe("4012 8888 8888 1881", TS, scope),
                   ALLOW, PREVIEW)
        self.assertNotIn("preview", out.payload)
        self.assertNotIn("4012", out.to_json())
        # The copy is still *recorded* — anonymizing beats erasing here for the same
        # reason a denied focus session becomes a time block instead of a gap.
        self.assertEqual(out.type, CLIPBOARD)
        self.assertEqual(out.payload["kind"], "text")


class DedupIsUnchangedByScoping(unittest.TestCase):
    def test_is_new_agrees_with_observe(self):
        cap = ClipboardCapture()
        self.assertTrue(cap.is_new("hello"))
        self.assertIsNotNone(cap.observe("hello", TS))
        self.assertFalse(cap.is_new("hello"))
        self.assertIsNone(cap.observe("hello", TS))
        self.assertFalse(cap.is_new("   "))

    def test_a_repeat_is_still_dropped_even_with_a_new_scope(self):
        cap = ClipboardCapture()
        cap.observe("hello", TS, ROOT)
        self.assertIsNone(cap.observe("hello", TS, "C:/other"))


if __name__ == "__main__":
    unittest.main()
