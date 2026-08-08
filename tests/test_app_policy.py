"""Sensitive-app denylist: matching, anonymization, and the gate wiring.

The property that matters is *anonymize, never drop* — a denied session must still
account for its minutes, or a private stretch becomes an unexplained gap.
"""

from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from throughlog.config import app_policy_from
from throughlog.privacy.allowlist import Allowlist
from throughlog.privacy.app_policy import (
    ANON_KEEP_KEYS, APP_DENIED, DEFAULT_APP_POLICY, SATELLITE_DENIED, AppPolicy,
    anonymize_focus, filter_satellites, is_denied, resolve_denylist,
)
from throughlog.privacy.gate import gate
from throughlog.schema import DEEP_WORK, FILE_CHANGE, FOCUS_SESSION, make_event

ON = AppPolicy(enabled=True, processes=("whatsapp", "1password"),
               titles=("online banking", "incognito"))


def _focus(title: str, process: str, *, satellites=None, type_=FOCUS_SESSION):
    return make_event(type_, kind="os", adapter="os_focus", payload={
        "anchor": title, "process": process,
        "active_file": "C:/Users/dev/secret-plans.txt",
        "satellites": satellites if satellites is not None else [],
        "duration_sec": 612.5, "activity_score": 300, "mode": "TYPING",
        "intent": {"label": "moving money around", "method": "window_title",
                   "confidence": 0.8},
        "ended": "2026-06-21T09:10:00+03:00",
    })


class Matching(unittest.TestCase):
    def test_disabled_policy_denies_nothing(self):
        self.assertFalse(is_denied("Online Banking", "chrome.exe", DEFAULT_APP_POLICY))

    def test_title_match_under_an_ordinary_process(self):
        # The whole reason the title axis exists: a bank is a tab, not an app.
        self.assertTrue(is_denied("Online Banking — Chrome", "chrome.exe", ON))

    def test_process_match_with_an_uninformative_title(self):
        self.assertTrue(is_denied("", "C:/Program Files/1Password/1Password.exe", ON))

    def test_process_match_is_exact_on_the_stem_not_substring(self):
        # "purchase.exe" must not be caught by a hypothetical "chase" process entry,
        # and a longer name containing a denied stem must not match either.
        self.assertFalse(is_denied("", "whatsapp-bridge.exe", ON))
        self.assertTrue(is_denied("", "WhatsApp.exe", ON))

    def test_ordinary_work_is_untouched(self):
        self.assertFalse(is_denied("bus.py - throughlog - Visual Studio Code",
                                   "Code.exe", ON))

    def test_shipped_defaults_avoid_this_projects_own_vocabulary(self):
        """The default list must not fire on ordinary engineering prose.

        "signal" is a word this repo's README uses constantly, so it may only ever
        appear as a *process* name, never as a title substring.
        """
        procs, titles = resolve_denylist([])
        policy = AppPolicy(enabled=True, processes=procs, titles=titles)
        for benign in ("os-level signal pipeline — README.md - Code",
                       "Fix the message bus - throughlog - Code",
                       "keeper.py - my-app - PyCharm",
                       "Pull request #42: capture the key event - GitHub - Chrome"):
            self.assertFalse(is_denied(benign, "Code.exe", policy), benign)

    def test_shipped_defaults_catch_the_four_categories(self):
        procs, titles = resolve_denylist([])
        policy = AppPolicy(enabled=True, processes=procs, titles=titles)
        cases = [("Bank of America | Online Banking", "chrome.exe"),
                 ("WhatsApp", "WhatsApp.exe"),
                 ("All Vaults - 1Password", "1Password.exe"),
                 ("MyChart - Test Results - Chrome", "chrome.exe"),
                 ("Search - Google Chrome (Incognito)", "chrome.exe")]
        for title, proc in cases:
            self.assertTrue(is_denied(title, proc, policy), title)


class UserDenylist(unittest.TestCase):
    def test_plain_entry_is_additive_on_both_axes(self):
        procs, titles = resolve_denylist(["PokerStars"])
        self.assertIn("pokerstars", procs)
        self.assertIn("pokerstars", titles)

    def test_dash_prefixed_entry_removes_a_shipped_default(self):
        # A payments developer works in Coinbase all day; all-or-nothing is too blunt.
        procs, titles = resolve_denylist(["-coinbase"])
        self.assertNotIn("coinbase", titles)
        self.assertIn("paypal", titles)          # only the named term goes

    def test_blank_entries_are_ignored(self):
        base_p, base_t = resolve_denylist([])
        procs, titles = resolve_denylist(["", "   ", None])
        self.assertEqual((procs, titles), (base_p, base_t))


class Anonymization(unittest.TestCase):
    def test_keeps_only_the_keep_list_plus_the_private_marker(self):
        out = anonymize_focus({"anchor": "x", "process": "y", "duration_sec": 60.0,
                               "mode": "TYPING", "ended": "t", "cmdline": "z"})
        self.assertEqual(set(out), set(ANON_KEEP_KEYS) | {"private"})

    def test_an_unknown_future_key_is_discarded_by_construction(self):
        """The keep-list is the point: a drop-list would leak this."""
        out = anonymize_focus({"duration_sec": 1.0, "screenshot_path": "C:/x.png"})
        self.assertNotIn("screenshot_path", out)


class Satellites(unittest.TestCase):
    def test_a_denied_background_window_costs_only_itself(self):
        sats = [{"title": "WhatsApp", "process": "WhatsApp.exe"},
                {"title": "bus.py - Code", "process": "Code.exe"}]
        kept, removed = filter_satellites(sats, ON)
        self.assertEqual(removed, 1)
        self.assertEqual([s["title"] for s in kept], ["bus.py - Code"])

    def test_malformed_satellites_never_raise(self):
        self.assertEqual(filter_satellites("not-a-list", ON), ([], 0))
        self.assertEqual(filter_satellites(None, ON), ([], 0))


class GateWiring(unittest.TestCase):
    def setUp(self):
        self.allow = Allowlist(["C:/Users/dev/proj"])

    def test_default_policy_leaves_the_event_untouched(self):
        ev = gate(_focus("Online Banking", "chrome.exe"), self.allow)
        self.assertEqual(ev.payload["anchor"], "Online Banking")
        self.assertNotIn(APP_DENIED, ev.privacy.redactions)

    def test_denied_session_is_anonymized_not_dropped(self):
        ev = gate(_focus("Online Banking — Chrome", "chrome.exe"), self.allow,
                  app_policy=ON)
        self.assertEqual(ev.type, FOCUS_SESSION)                 # not Dropped
        self.assertEqual(ev.payload["duration_sec"], 612.5)      # the day still adds up
        self.assertTrue(ev.payload["private"])
        for gone in ("anchor", "process", "active_file", "satellites", "intent",
                     "activity_score"):
            self.assertNotIn(gone, ev.payload)
        self.assertIn(APP_DENIED, ev.privacy.redactions)

    def test_deep_work_is_anonymized_too(self):
        ev = gate(_focus("1Password", "1Password.exe", type_=DEEP_WORK), self.allow,
                  app_policy=ON)
        self.assertTrue(ev.payload["private"])

    def test_allowed_session_keeps_everything_but_the_denied_satellite(self):
        ev = gate(_focus("bus.py - Code", "Code.exe",
                         satellites=[{"title": "WhatsApp", "process": "WhatsApp.exe"},
                                     {"title": "docs - Chrome", "process": "chrome.exe"}]),
                  self.allow, app_policy=ON)
        self.assertEqual(ev.payload["anchor"], "bus.py - Code")
        self.assertEqual([s["title"] for s in ev.payload["satellites"]],
                         ["docs - Chrome"])
        self.assertIn(SATELLITE_DENIED, ev.privacy.redactions)
        self.assertNotIn(APP_DENIED, ev.privacy.redactions)

    def test_non_focus_types_are_never_anonymized(self):
        ev = make_event(FILE_CHANGE, kind="fs", adapter="fs_git",
                        payload={"path": "C:/Users/dev/proj/whatsapp.py"})
        out = gate(ev, self.allow, app_policy=ON)
        self.assertIn("whatsapp.py", out.payload["path"])


class ConfigResolution(unittest.TestCase):
    def test_privacy_default_is_on_even_though_the_dataclass_default_is_off(self):
        """The asymmetry is deliberate: a denylist that defaults off is a hole."""
        self.assertFalse(DEFAULT_APP_POLICY.enabled)
        self.assertTrue(app_policy_from({}).enabled)

    def test_explicit_opt_out_is_honored(self):
        self.assertFalse(app_policy_from({"privacy": {"deny_sensitive_apps": False}}).enabled)

    def test_user_entries_reach_the_resolved_policy(self):
        pol = app_policy_from({"privacy": {"app_denylist": ["pokerstars", "-paypal"]}})
        self.assertIn("pokerstars", pol.titles)
        self.assertNotIn("paypal", pol.titles)


if __name__ == "__main__":
    unittest.main()
