"""Tests for the structural diff digest — what changed, never the code that changed.

The load-bearing assertions are the two in :class:`NeverLeaksCode`. Everything else
is about the digest being *useful* enough to justify existing; those two are about
it being safe enough to be on by default, which is the only reason it is.
"""

from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from throughlog.privacy import diff_digest as dd
from throughlog.privacy import diff_policy as dp
from throughlog.privacy.allowlist import Allowlist
from throughlog.privacy.gate import gate
from throughlog.schema import FILE_CHANGE, GIT_COMMIT, NormalizedEvent, Source, now_iso


def _diff(path: str, body: str) -> str:
    return (f"diff --git a/{path} b/{path}\n"
            f"--- a/{path}\n+++ b/{path}\n" + body)


PY_DIFF = _diff("throughlog/llm/client.py", """\
@@ -12,7 +12,9 @@ def _targets(self):
         hosts = []
-        return [self.cloud]
+        hosts = [self.local]
+        if self.mode == "hybrid":
+            hosts.append(self.cloud)
@@ -40,6 +42,7 @@ def _post(self, payload):
-        timeout = 30
+        timeout = self.local_timeout_sec
""")


class Counting(unittest.TestCase):
    def test_added_and_removed_lines_are_counted(self):
        d = dd.digest_diff(PY_DIFF)
        self.assertEqual(len(d.files), 1)
        self.assertEqual(d.added, 4)
        self.assertEqual(d.removed, 2)

    def test_the_file_header_lines_are_not_counted_as_changes(self):
        # `--- a/x` and `+++ b/x` are prefixed with - and + but are metadata.
        d = dd.digest_diff(_diff("a.py", "@@ -1 +1 @@\n+x = 1\n"))
        self.assertEqual((d.added, d.removed), (1, 0))

    def test_a_diff_with_no_changed_lines_digests_to_nothing(self):
        d = dd.digest_diff(_diff("a.py", "@@ -1,2 +1,2 @@\n context only\n"))
        self.assertTrue(d.is_empty())

    def test_multi_file_counts_are_per_file_and_aggregate(self):
        d = dd.digest_diff(PY_DIFF + _diff("tests/test_client.py",
                                           "@@ -1 +1 @@\n+def test_x():\n"))
        self.assertEqual(len(d.files), 2)
        self.assertEqual((d.added, d.removed), (5, 2))
        self.assertEqual([f.added for f in d.files], [4, 1])


class Symbols(unittest.TestCase):
    def test_hunk_header_context_names_the_enclosing_definition(self):
        # git puts the enclosing def/class after the second @@; it is the single
        # most accurate signal available and costs nothing to read.
        syms = dd.extract_symbols("@@ -12,7 +12,9 @@ class LLMClient:\n context\n")
        self.assertEqual(syms, ("LLMClient",))

    def test_changed_definition_lines_are_named(self):
        d = dd.digest_diff(PY_DIFF)
        self.assertIn("_targets", d.files[0].symbols)
        self.assertIn("_post", d.files[0].symbols)

    def test_context_only_definitions_are_not_named(self):
        # A definition that merely sits in the context window of someone else's
        # edit was not worked on; naming it would describe the file, not the change.
        text = "@@ -1,4 +1,4 @@\n def untouched():\n-    a = 1\n+    a = 2\n"
        self.assertEqual(dd.extract_symbols(text), ())

    def test_javascript_and_go_and_rust_forms(self):
        cases = {
            "+function handleClick(e) {": "handleClick",
            "+const useThing = (a) => {": "useThing",
            "+export const MAX_TRIES = 3": "MAX_TRIES",
            "+func (s *Server) Serve() error {": "Serve",
            "+fn parse_args() -> Result<()> {": "parse_args",
            "+interface Options {": "Options",
        }
        for line, want in cases.items():
            with self.subTest(line=line):
                self.assertIn(want, dd.extract_symbols(line + "\n"))

    def test_a_plain_local_assignment_is_not_a_symbol(self):
        # Without this bound the digest would name every local variable in a hunk,
        # which is noise dressed up as structure.
        self.assertEqual(dd.extract_symbols("+        retries = retries + 1\n"), ())

    def test_symbols_are_deduped_in_first_seen_order(self):
        text = "+def foo():\n+def bar():\n-def foo():\n"
        self.assertEqual(dd.extract_symbols(text), ("foo", "bar"))

    def test_symbols_are_capped_per_file(self):
        text = "".join(f"+def f{i}():\n" for i in range(80))
        self.assertEqual(len(dd.extract_symbols(text)), dd.MAX_SYMBOLS_PER_FILE)


class NeverLeaksCode(unittest.TestCase):
    """The two properties that make this safe to have on by default."""

    def test_no_changed_line_is_ever_echoed(self):
        body = "\n".join([
            "@@ -1,6 +1,8 @@ def handler(request):",
            "-    user_email = request.get('naor@example.com')",
            "+    user_email = normalize(request.headers['X-Personal-Note'])",
            "+    ssn = '123-45-6789'   # a comment nobody should read back",
            "+def load_settings(path):",
        ])
        rendered = dd.render_digest(dd.digest_diff(_diff("app.py", body)))
        for line in body.split("\n"):
            stripped = line[1:].strip()
            if line[:1] in "+-" and stripped:
                self.assertNotIn(stripped, rendered)
        # It still did its job: names and counts came through.
        self.assertIn("load_settings", rendered)
        self.assertIn("handler", rendered)
        self.assertIn("+3/-1", rendered)

    def test_a_secret_bearing_diff_digests_with_no_trace_of_the_secret(self):
        # The fixture is deliberately not shaped like any real vendor's key. A
        # convincing `sk_live_…` here reads as a live credential to every secret
        # scanner that ever sees this repo, and a test that gets a push blocked is
        # a test someone eventually deletes. What the scrubber keys on is the
        # `api_key =` assignment, which this still is.
        body = "\n".join([
            "@@ -1,3 +1,9 @@",
            "+api_key = 'notarealkey_4f9c1e7a2b6d8035ae91cf42d7b3'",
            "+-----BEGIN RSA PRIVATE KEY-----",
            "+MIIEowIBAAKCAQEAxGpQfoobarbazquuxCORGEXAMPLEKEYMATERIAL",
            "+-----END RSA PRIVATE KEY-----",
            "+def start_session():",
        ])
        # Digest the diff exactly as the gate does: scrub first, digest the result.
        clean, _ = dp.scrub_diff(_diff("boot.py", body), dp.DiffPolicy(capture_diffs=True))
        rendered = dd.render_digest(dd.digest_diff(clean))
        for forbidden in ("notarealkey", "4f9c1e7a2b6d", "PRIVATE KEY", "MIIEowIBAAK",
                          "api_key", "REDACTED"):
            self.assertNotIn(forbidden, rendered)
        self.assertIn("start_session", rendered)

    def test_a_credential_shaped_identifier_is_dropped_not_placeholdered(self):
        # A "symbol" that scrubs to a placeholder is far more likely to be a token
        # in an identifier position than a real function name.
        self.assertEqual(dd._clean_symbol("AKIAIOSFODNN7EXAMPLE9Q"), "")
        self.assertEqual(dd._clean_symbol("_targets"), "_targets")


class Classification(unittest.TestCase):
    def test_kinds(self):
        cases = {
            "throughlog/llm/client.py": "code",
            "tests/test_client.py": "test",
            "src/app.spec.ts": "test",
            "spec/models/user_spec.rb": "test",
            "README.md": "docs",
            "docs/architecture.rst": "docs",
            "config.example.json": "config",
            "Dockerfile": "config",
            "package-lock.json": "deps",
            "requirements-dev.txt": "deps",
            "pyproject.toml": "deps",
        }
        for path, want in cases.items():
            with self.subTest(path=path):
                self.assertEqual(dd.classify_file(path), want)

    def test_a_test_fixture_is_test_work_not_config_work(self):
        self.assertEqual(dd.classify_file("tests/fixtures/day.json"), "test")

    def test_windows_separators_classify_the_same(self):
        self.assertEqual(dd.classify_file(r"tests\test_x.py"), "test")


class Rendering(unittest.TestCase):
    def test_the_one_line_form(self):
        d = dd.digest_diff(PY_DIFF)
        self.assertEqual(dd.render_digest(d), "+4/-2: _targets, _post; code")

    def test_kinds_are_aggregated_and_sorted(self):
        d = dd.digest_diff(PY_DIFF + _diff("README.md", "@@ -1 +1 @@\n+hello\n"))
        self.assertTrue(dd.render_digest(d).endswith("; code, docs"))

    def test_an_empty_digest_renders_to_nothing(self):
        self.assertEqual(dd.render_digest(dd.DiffDigest()), "")
        self.assertEqual(dd.render_digest(None), "")
        self.assertEqual(dd.render_digest({"files": []}), "")

    def test_rendered_symbols_are_capped_with_a_count(self):
        text = "".join(f"+def f{i}():\n" for i in range(12))
        out = dd.render_digest(dd.digest_diff(_diff("a.py", text)))
        self.assertIn("+4 more", out)
        self.assertEqual(out.count(","), dd.MAX_RENDER_SYMBOLS - 1)

    def test_a_payload_dict_renders_the_same_as_the_object(self):
        d = dd.digest_diff(PY_DIFF)
        self.assertEqual(dd.render_digest(d.to_payload()), dd.render_digest(d))

    def test_render_file_omits_the_path_because_the_caller_has_it(self):
        d = dd.digest_diff(PY_DIFF)
        frag = dd.render_file(d.files[0])
        self.assertTrue(frag.startswith("+4/-2: "))
        self.assertNotIn("client.py", frag)

    def test_merge_by_basename_sums_counts_and_unions_symbols(self):
        a = dd.digest_diff(_diff("pkg/a.py", "@@ -1 +1 @@\n+def one():\n")).to_payload()
        b = dd.digest_diff(_diff("pkg/a.py", "@@ -1 +1 @@\n+def two():\n-x\n")).to_payload()
        merged = dd.merge_by_basename([a, b])
        self.assertEqual(set(merged), {"a.py"})
        self.assertEqual((merged["a.py"].added, merged["a.py"].removed), (2, 1))
        self.assertEqual(merged["a.py"].symbols, ("one", "two"))


class NeverRaises(unittest.TestCase):
    def test_junk_input_degrades_to_an_empty_digest(self):
        for junk in (None, 12, b"bytes", "", "   ", {"not": "a diff"}, ["x"]):
            with self.subTest(junk=junk):
                self.assertTrue(dd.digest_diff(junk).is_empty())          # type: ignore[arg-type]
                self.assertEqual(dd.render_digest(junk), "")

    def test_a_malformed_stored_payload_renders_to_nothing_rather_than_raising(self):
        for bad in ({"files": "nope"}, {"files": [None, 3]},
                    {"files": [{"add": "many", "del": None}]}):
            with self.subTest(bad=bad):
                self.assertEqual(dd.render_digest(bad), "")

    def test_digest_file_returns_none_rather_than_raising(self):
        self.assertIsNone(dd.digest_file("a.py", None))                   # type: ignore[arg-type]
        self.assertIsNone(dd.digest_file("a.py", ""))


class ThroughTheGate(unittest.TestCase):
    """The digest is derived inside the gate, post-scrub — the safety argument."""

    def setUp(self):
        self.allow = Allowlist([os.path.join(os.sep, "repo")])
        self.src = Source(adapter="fs_git", identity="test", kind="human")

    def _event(self, etype: str, payload: dict) -> NormalizedEvent:
        return NormalizedEvent(event_id="e1", type=etype, ts_wall=now_iso(),
                               source=self.src, payload=dict(payload))

    def _gated(self, policy: dp.DiffPolicy, payload: dict, etype: str = FILE_CHANGE):
        out = gate(self._event(etype, payload), self.allow, policy)
        self.assertIsInstance(out, NormalizedEvent)
        return out

    def test_default_policy_produces_no_digest_and_no_diff(self):
        out = self._gated(dp.DEFAULT_POLICY,
                          {"path": os.path.join(os.sep, "repo", "a.py"), "diff": PY_DIFF})
        self.assertNotIn("diff_digest", out.payload)
        self.assertNotIn("diff", out.payload)
        self.assertNotIn("_diff_clean", out.payload)

    def test_digest_without_capture_diffs_keeps_structure_and_no_diff_text(self):
        out = self._gated(dp.DiffPolicy(diff_digest=True),
                          {"path": os.path.join(os.sep, "repo", "a.py"), "diff": PY_DIFF})
        self.assertIn("diff_digest", out.payload)
        self.assertNotIn("_diff_clean", out.payload)
        self.assertNotIn("diff", out.payload)
        self.assertIn(dp.DIFF_DIGESTED, out.privacy.redactions)
        self.assertIn("_targets", dd.render_digest(out.payload["diff_digest"]))

    def test_the_audit_trail_does_not_claim_a_capture_that_did_not_happen(self):
        # scrub_diff always reports diff_captured, because it always runs — the
        # digest is derived from its output. Retention is a separate decision, and
        # the audit trail has to say which one actually happened.
        digest_only = self._gated(
            dp.DiffPolicy(diff_digest=True),
            {"path": os.path.join(os.sep, "repo", "a.py"), "diff": PY_DIFF})
        self.assertNotIn(dp.DIFF_CAPTURED, digest_only.privacy.redactions)
        both = self._gated(
            dp.DiffPolicy(diff_digest=True, capture_diffs=True),
            {"path": os.path.join(os.sep, "repo", "a.py"), "diff": PY_DIFF})
        self.assertIn(dp.DIFF_CAPTURED, both.privacy.redactions)

    def test_a_committed_secret_file_is_absent_from_the_digest(self):
        # The .env hunk is dropped by the secrets denylist before the digest runs,
        # so the digest cannot name it even by accident.
        combined = PY_DIFF + _diff(".env", "@@ -1 +1 @@\n+STRIPE_KEY=abc123\n")
        out = self._gated(dp.DiffPolicy(diff_digest=True),
                          {"repo": os.path.join(os.sep, "repo"), "message": "x",
                           "diff": combined}, etype=GIT_COMMIT)
        payload = out.payload["diff_digest"]
        paths = [f["path"] for f in payload["files"]]
        self.assertEqual(paths, ["throughlog/llm/client.py"])
        self.assertNotIn("STRIPE_KEY", str(payload))
        self.assertIn(dp.DIFF_SUPPRESSED_IGNORED, out.privacy.redactions)

    def test_an_agent_report_never_gets_a_digest_even_with_the_toggle_on(self):
        # AGENT_REPORT is the spoof surface; it is not in _DIFF_AWARE_TYPES, so the
        # whole opt-in block is skipped and the diff falls through to the strip.
        ev = NormalizedEvent(event_id="a1", type="AGENT_REPORT", ts_wall=now_iso(),
                             source=Source(adapter="agent", identity="claude", kind="agent"),
                             payload={"summary": "did work", "diff": PY_DIFF})
        out = gate(ev, self.allow, dp.DiffPolicy(diff_digest=True))
        self.assertIsInstance(out, NormalizedEvent)
        self.assertNotIn("diff_digest", out.payload)
        self.assertNotIn("diff", out.payload)

    def test_body_still_rides_along_with_capture_diffs_alone(self):
        # capture_diffs was the only switch before commit_body existed; an upgrading
        # config that had it on must not silently lose the body it already had.
        out = self._gated(dp.DiffPolicy(capture_diffs=True),
                          {"repo": os.path.join(os.sep, "repo"), "message": "x",
                           "body": "why it changed"}, etype=GIT_COMMIT)
        self.assertEqual(out.payload["body"], "why it changed")

    def test_commit_body_alone_keeps_the_body_without_keeping_any_diff(self):
        out = self._gated(dp.DiffPolicy(commit_body=True),
                          {"repo": os.path.join(os.sep, "repo"), "message": "x",
                           "body": "why it changed", "diff": PY_DIFF}, etype=GIT_COMMIT)
        self.assertEqual(out.payload["body"], "why it changed")
        self.assertNotIn("_diff_clean", out.payload)
        self.assertNotIn("diff_digest", out.payload)


class InTheJournal(unittest.TestCase):
    def test_summarize_event_renders_the_digest_instead_of_the_bare_marker(self):
        from throughlog.synthesize import summarize_event
        ev = NormalizedEvent(
            event_id="e1", type=FILE_CHANGE, ts_wall="2026-08-08T14:22:00+03:00",
            source=Source(adapter="fs_git", identity="t", kind="human"),
            payload={"path": "~/proj/client.py", "action": "modified",
                     "diff_digest": dd.digest_diff(PY_DIFF).to_payload()})
        line = summarize_event(ev)
        self.assertIn("(+4/-2: _targets, _post; code)", line)

    def test_the_bare_marker_survives_for_events_captured_before_the_digest(self):
        from throughlog.synthesize import summarize_event
        ev = NormalizedEvent(
            event_id="e1", type=FILE_CHANGE, ts_wall="2026-08-08T14:22:00+03:00",
            source=Source(adapter="fs_git", identity="t", kind="human"),
            payload={"path": "~/proj/client.py", "diff_ref": "a" * 64})
        self.assertIn("(+diff)", summarize_event(ev))

    def test_the_archive_files_changed_list_carries_the_digest(self):
        from throughlog.synthesize import build_archive_section
        ev = NormalizedEvent(
            event_id="e1", type=FILE_CHANGE, ts_wall="2026-08-08T14:22:00+03:00",
            source=Source(adapter="fs_git", identity="t", kind="human"),
            payload={"path": "~/proj/throughlog/llm/client.py",
                     "diff_digest": dd.digest_diff(PY_DIFF).to_payload()})
        out = build_archive_section("2026-08-08", [ev])
        self.assertIn("- client.py (+4/-2: _targets, _post)", out)

    def test_an_undigested_file_still_appears_as_a_bare_name(self):
        from throughlog.synthesize import build_archive_section
        ev = NormalizedEvent(
            event_id="e1", type=FILE_CHANGE, ts_wall="2026-08-08T14:22:00+03:00",
            source=Source(adapter="fs_git", identity="t", kind="human"),
            payload={"path": "~/proj/notes.md"})
        self.assertIn("- notes.md\n", build_archive_section("2026-08-08", [ev]))


if __name__ == "__main__":
    unittest.main()
