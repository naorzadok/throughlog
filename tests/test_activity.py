"""Phase 2.6 — naming the half of the day that is not code.

Two properties are worth more than the rule list itself, and both have a test class
of their own:

  * **A host, never a URL.** `extract_domain` feeds the categorizer's `signal_domain`
    and the journal, so a path or a query string escaping into it would put "which
    invoice / which patient / which search" where the docs promise "which site".
  * **It reads, it never captures.** Classification happens at synthesis time from
    the `anchor` an event already carries, so it adds no payload key, works on days
    already on disk, and cannot see anything the gate did not already keep.
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from throughlog import activity
from throughlog.activity import DOCS, MEETING, REVIEW, classify, extract_domain
from throughlog.categorize import _event_signals
from throughlog.privacy.app_policy import AppPolicy, anonymize_focus
from throughlog.schema import FOCUS_SESSION, make_event
from throughlog.synthesize import build_archive_section, summarize_event

TS = "2026-06-21T10:00:00+03:00"


def _focus(anchor: str, process: str = "chrome.exe", secs: int = 600):
    return make_event(FOCUS_SESSION, kind="os", adapter="os_focus", ts_wall=TS,
                      payload={"anchor": anchor, "process": process,
                               "duration_sec": secs, "mode": "READING"})


class Meetings(unittest.TestCase):
    def test_a_dedicated_conferencing_process_is_a_meeting_whatever_the_title(self):
        self.assertEqual(classify("Zoom", "Zoom.exe").kind, MEETING)
        self.assertEqual(classify("", "webex.exe").kind, MEETING)

    def test_a_call_in_a_browser_tab_is_caught_on_the_title(self):
        self.assertEqual(classify("Meet - abc-defg-hij - Google Meet", "chrome.exe").kind,
                         MEETING)

    def test_chat_first_apps_are_not_meetings_by_process(self):
        # The deliberate omission: matching `teams`/`slack` on the process axis would
        # file a whole day of messaging as time in meetings, and that number is one
        # someone repeats out loud in a standup.
        self.assertEqual(classify("general | Acme | Slack", "slack.exe").kind, "")
        self.assertEqual(classify("Chat | Microsoft Teams", "ms-teams.exe").kind, "")

    def test_but_an_actual_call_in_one_of_them_is(self):
        self.assertEqual(classify("Huddle in #backend | Slack", "slack.exe").kind, MEETING)
        self.assertEqual(
            classify("Sprint sync | Microsoft Teams Meeting", "ms-teams.exe").kind, MEETING)


class ReviewAndDocs(unittest.TestCase):
    def test_a_pull_request_is_review_not_browsing(self):
        title = "Scope the clipboard preview by #128 · naor/throughlog · Pull Request"
        self.assertEqual(classify(title, "chrome.exe").kind, REVIEW)

    def test_a_merge_request_counts_too(self):
        self.assertEqual(classify("Draft: fix retry !44 · Merge requests", "firefox.exe").kind,
                         REVIEW)

    def test_the_bare_word_review_is_not_a_signal(self):
        # "review the docs", "performance review" — the term names the surface, not
        # the activity, and a false positive here inflates a reported number.
        self.assertEqual(classify("Q3 performance review notes", "chrome.exe").kind, "")

    def test_document_surfaces_are_first_class_work(self):
        self.assertEqual(classify("Architecture RFC - Google Docs", "chrome.exe").kind, DOCS)
        self.assertEqual(classify("weekly-notes", "obsidian.exe").kind, DOCS)
        self.assertEqual(classify("Roadmap - Notion", "chrome.exe").kind, DOCS)

    def test_ordinary_coding_gets_no_kind_at_all(self):
        # The common case, and it needs no label: the file and the project already
        # say everything. `""` is the answer, not a fallback.
        act = classify("client.py - throughlog - Visual Studio Code", "code.exe")
        self.assertEqual(act.kind, "")
        self.assertEqual(act.method, "")


class AHostNeverAUrl(unittest.TestCase):
    def test_a_url_is_reduced_to_its_host(self):
        self.assertEqual(extract_domain("https://github.com/naor/throughlog/pull/12"),
                         "github.com")

    def test_a_query_string_never_survives(self):
        got = extract_domain("https://mail.example.com/inbox?id=99&token=abc#msg")
        self.assertEqual(got, "mail.example.com")

    def test_credentials_and_ports_are_dropped_not_trimmed(self):
        self.assertEqual(extract_domain("http://dev:hunter2@staging.acme.io:8443/health"),
                         "staging.acme.io")

    def test_www_is_stripped_so_one_site_is_one_name(self):
        self.assertEqual(extract_domain("Docs — www.Python.org/3/library"), "python.org")

    def test_a_source_filename_is_never_a_domain(self):
        # `.py` is Paraguay, `.rs` is Serbia, `.sh` is Saint Helena. In a window
        # title they are files every time, which is why the TLD list omits them.
        for title in ("client.py - Code", "main.rs - RustRover", "build.sh - vim",
                      "README.md - Obsidian", "package.json - Code", "app.tsx - Code"):
            with self.subTest(title=title):
                self.assertIsNone(extract_domain(title))

    def test_a_windows_path_is_never_a_domain(self):
        self.assertIsNone(extract_domain(r"retry.py - C:\Users\dev\projects\app - Cursor"))

    def test_a_self_hostable_product_name_is_never_mapped(self):
        # A self-hosted GitLab labelled `gitlab.com` would misattribute work, because
        # this feeds `signal_domain`. It still resolves when a real URL is present.
        self.assertIsNone(extract_domain("Issue #4 · infra · GitLab"))
        self.assertEqual(extract_domain("https://git.acme.internal/infra/-/issues/4"),
                         "git.acme.internal")

    def test_a_non_self_hostable_product_name_resolves(self):
        self.assertEqual(extract_domain("Fix the gate · naor/throughlog · GitHub"),
                         "github.com")

    def test_a_product_name_needs_a_word_boundary(self):
        self.assertIsNone(extract_domain("linearize the loop - notes"))
        self.assertIsNone(extract_domain("npmjs-clone design"))


class ItReadsItNeverCaptures(unittest.TestCase):
    def test_classification_adds_no_payload_key(self):
        # The whole reason this lives at synthesis time: nothing new reaches disk,
        # so this phase needed no gate change and no denylist keep-list change.
        ev = _focus("Sprint sync - Zoom Meeting", "zoom.exe")
        self.assertEqual(sorted(ev.payload), ["anchor", "duration_sec", "mode", "process"])

    def test_a_private_session_contributes_to_nothing(self):
        # A denylisted session keeps duration only, so it has no anchor and no
        # process to classify — private time stays private and stays uncounted.
        anon = anonymize_focus({"anchor": "WhatsApp", "process": "whatsapp.exe",
                                "duration_sec": 900, "mode": "READING", "ended": TS})
        self.assertEqual(activity.rollup([(anon.get("anchor", ""),
                                           anon.get("process", ""),
                                           anon["duration_sec"])]), {})
        self.assertTrue(AppPolicy().enabled is False)   # the dataclass default is a no-op

    def test_the_site_reaches_the_categorizer_as_a_host(self):
        sig = _event_signals(_focus("Fix the gate · naor/throughlog · GitHub"))
        self.assertIn("github.com", sig["blob"])
        self.assertNotIn("/pull/", sig["blob"])

    def test_the_summary_line_names_the_kind_and_the_site(self):
        out = summarize_event(_focus("Backend sync - Google Meet"))
        self.assertIn("kind: meeting", out)
        self.assertIn("site: meet.google.com", out)

    def test_the_archive_can_finally_say_three_hours_in_meetings(self):
        events = [_focus("Sprint sync - Zoom Meeting", "zoom.exe", 5400),
                  _focus("Standup - Zoom Meeting", "zoom.exe", 5400),
                  _focus("#128 · Pull Request", "chrome.exe", 1500),
                  _focus("client.py - Code", "code.exe", 7200)]
        out = build_archive_section("2026-06-21", events)
        self.assertIn("### Time by activity", out)
        self.assertIn("- meeting: 3h 0m", out)
        self.assertIn("- review: 25m", out)

    def test_a_day_of_plain_coding_grows_no_new_section(self):
        out = build_archive_section("2026-06-21", [_focus("client.py - Code", "code.exe")])
        self.assertNotIn("Time by activity", out)


class Rollup(unittest.TestCase):
    def test_unclassified_time_is_omitted_not_bucketed(self):
        got = activity.rollup([("client.py - Code", "code.exe", 3600),
                               ("Zoom", "zoom.exe", 600)])
        self.assertEqual(got, {MEETING: 600.0})

    def test_a_junk_duration_never_raises(self):
        self.assertEqual(activity.rollup([("Zoom", "zoom.exe", None)]), {MEETING: 0.0})
        self.assertEqual(activity.rollup([("Zoom", "zoom.exe", -5)]), {MEETING: 0.0})


if __name__ == "__main__":
    unittest.main()
