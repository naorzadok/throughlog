import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from throughlog.schema import (make_event, NormalizedEvent, FILE_CHANGE, GIT_COMMIT,
                        NARRATION, AGENT_REPORT)
from throughlog.privacy.allowlist import Allowlist
from throughlog.privacy.gate import gate, Dropped
from throughlog.privacy import redactors, egress
from throughlog.privacy.diff_policy import DiffPolicy

ALLOW = Allowlist(["C:/Users/dev/Desktop/projects/throughlog"])
INSIDE = "C:/Users/dev/Desktop/projects/throughlog/throughlog/bus.py"
REPO = "C:/Users/dev/Desktop/projects/throughlog"
ON = DiffPolicy(diff_digest=True, commit_body=True, diffstat=True)


def _diff(path: str, *body: str) -> str:
    head = (f"diff --git a/{path} b/{path}\n--- a/{path}\n"
            f"+++ b/{path}\n@@ -1,1 +1,2 @@\n import os\n")
    return head + "".join(line + "\n" for line in body)


class AllowlistGate(unittest.TestCase):
    def test_drops_outside(self):
        e = make_event(FILE_CHANGE, kind="fs", adapter="fs_git",
                       payload={"path": "C:/Windows/System32/x.dll"})
        self.assertIsInstance(gate(e, ALLOW), Dropped)

    def test_passes_inside_and_normalizes_home(self):
        e = make_event(FILE_CHANGE, kind="fs", adapter="fs_git", payload={"path": INSIDE})
        r = gate(e, ALLOW)
        self.assertIsInstance(r, NormalizedEvent)
        self.assertNotIn("Users", r.to_json())  # home prefix normalized to ~
        self.assertIn("path", r.privacy.redactions)

    def test_missing_path_dropped(self):
        e = make_event(FILE_CHANGE, kind="fs", adapter="fs_git", payload={})
        self.assertIsInstance(gate(e, ALLOW), Dropped)


class SecretRedaction(unittest.TestCase):
    def test_secret_scrubbed(self):
        e = make_event(NARRATION, kind="intent", adapter="intent_bridge",
                       payload={"note": "key sk-ant-api03-ABCDEFGHIJ1234567890abcdef here"})
        r = gate(e, ALLOW)
        self.assertNotIn("sk-ant-api03", r.to_json())
        self.assertIn("anthropic_key", r.privacy.redactions)

    def test_password_kv(self):
        out, found = redactors.redact_secrets("password=hunter2SuperSecret;")
        self.assertNotIn("hunter2SuperSecret", out)
        self.assertIn("kv_secret", found)

    def test_egress_catches_secret(self):
        self.assertIn("aws_access_key", egress.assert_clean("key AKIA1234567890ABCDEF"))


class ScrubbingTwiceReportsOnce(unittest.TestCase):
    """Re-scanning already-scrubbed text must report clean.

    `gate.py --audit` re-scrubs a store that the gate already scrubbed, and treats
    any finding as a gate bug. So a scrubber that re-detects its own placeholder
    doesn't produce a harmless duplicate — it produces a false accusation on the one
    command whose whole value is being believed.
    """

    def test_a_placeholder_is_not_a_finding(self):
        clean, _ = redactors.redact_secrets("token = hunter2SuperSecret")
        again, found = redactors.redact_secrets(clean)
        self.assertEqual(again, clean)        # text was always idempotent
        self.assertEqual(found, [])           # the report now is too

    def test_every_placeholder_name_survives_a_re_scan(self):
        # Locks in the property for names that don't trip the pattern today either
        # (the entropy backstop needs a digit, and no placeholder name has one) so a
        # future secret type named `oauth2_token` can't quietly reintroduce this.
        for name, _pat in redactors._SECRET_PATTERNS:
            with self.subTest(name=name):
                text = f"token = [REDACTED:{name}]"
                self.assertEqual(redactors.redact_secrets(text), (text, []))

    def test_a_real_secret_beside_a_placeholder_is_still_caught(self):
        out, found = redactors.redact_secrets(
            "token = [REDACTED:kv_secret]\npassword = hunter2SuperSecret")
        self.assertIn("kv_secret", found)
        self.assertNotIn("hunter2SuperSecret", out)

    def test_a_value_merely_containing_a_placeholder_is_not_exempt(self):
        out, found = redactors.redact_secrets("token = [REDACTED:kv_secret]andmore")
        self.assertIn("kv_secret", found)
        self.assertNotIn("andmore", out)

    def test_a_key_at_end_of_line_does_not_claim_the_next_lines_marker(self):
        # `\s*` spans the newline, so in a patch `token:` above a removed line used
        # to capture the bare `-` — a finding, and a mangled diff line.
        text = "   token:\n-    value = 1\n"
        self.assertEqual(redactors.redact_secrets(text), (text, []))

    def test_but_a_value_on_the_next_line_is_still_caught(self):
        # The reason the fix rejects the *value* instead of narrowing `\s*`: this
        # YAML shape is exactly what spanning the newline exists to catch.
        out, found = redactors.redact_secrets("password:\n  hunter2SuperSecret\n")
        self.assertIn("kv_secret", found)
        self.assertNotIn("hunter2SuperSecret", out)


class HomePath(unittest.TestCase):
    def test_normalize(self):
        out = redactors.normalize_home_paths(r"C:\Users\dev\Desktop\x")
        self.assertNotIn("Users", out)  # user-specific segment collapsed away
        self.assertTrue(out.startswith("~"))


class DiffCapture(unittest.TestCase):
    """Step 3a — what is derived from a diff is kept; the diff text never is."""

    def _fc(self, path: str, diff: str):
        return make_event(FILE_CHANGE, kind="fs", adapter="fs_git",
                          payload={"path": f"{INSIDE.rsplit('/', 1)[0]}/{path}", "diff": diff})

    @staticmethod
    def _digested(event) -> list[str]:
        return [x["path"] for x in event.payload.get("diff_digest", {}).get("files", [])]

    def test_default_off_strips_diff(self):
        e = self._fc("app.py", _diff("throughlog/app.py", '+print("hi")'))
        r = gate(e, ALLOW)                      # DEFAULT_POLICY
        self.assertNotIn("diff", r.payload)
        self.assertNotIn("diff_digest", r.payload)
        self.assertIn("content_stripped", r.privacy.redactions)

    def test_on_keeps_the_digest_and_no_code(self):
        e = self._fc("app.py", _diff("throughlog/app.py", '+print("hi")'))
        r = gate(e, ALLOW, ON)
        self.assertEqual(self._digested(r), ["throughlog/app.py"])
        self.assertNotIn("print(", r.to_json())
        self.assertNotIn("diff", r.payload)
        self.assertIn("diff_digested", r.privacy.redactions)

    def test_secret_in_diff_absent(self):
        e = self._fc("app.py", _diff("throughlog/app.py",
                     '+API_KEY = "sk-ant-abcdefghij0123456789KLMNOPqrst"'))
        r = gate(e, ALLOW, ON)
        self.assertNotIn("sk-ant-abcdefghij0123456789KLMNOPqrst", str(r.payload))
        self.assertIn("diff_scrubbed", r.privacy.redactions)

    def test_env_file_change_yields_no_digest(self):
        e = self._fc(".env", _diff(".env", "+SECRET=hunter2value"))
        r = gate(e, ALLOW, ON)
        self.assertNotIn("diff_digest", r.payload)
        self.assertIn("diff_suppressed_ignored", r.privacy.redactions)

    def test_multi_file_commit_drops_env_hunk(self):
        # V-01 — a committed .env hunk inside an allowed multi-file diff is dropped,
        # the ordinary hunk is digested.
        multi = (_diff("throughlog/app.py", '+x = 1')
                 + "diff --git a/.env b/.env\n--- a/.env\n+++ b/.env\n"
                   "@@ -1 +1 @@\n+OPENAI_KEY=sk-ant-zzzzzzzzzzzzzzzzzzzzzzzz\n")
        e = make_event(GIT_COMMIT, kind="git", adapter="fs_git",
                       payload={"repo": REPO, "diff": multi})
        r = gate(e, ALLOW, ON)
        self.assertEqual(self._digested(r), ["throughlog/app.py"])
        self.assertNotIn("sk-ant-zzzz", r.to_json())
        self.assertIn("diff_suppressed_ignored", r.privacy.redactions)

    def test_ignore_glob_suppresses(self):
        pol = DiffPolicy(diff_digest=True, ignore_globs=("*.py",))
        e = self._fc("app.py", _diff("throughlog/app.py", "+x = 1"))
        r = gate(e, ALLOW, pol)
        self.assertNotIn("diff_digest", r.payload)
        self.assertIn("diff_suppressed_ignored", r.privacy.redactions)

    def test_non_string_diff_never_crashes(self):
        for junk in (123, {"a": 1}, ["x"], None):
            e = make_event(FILE_CHANGE, kind="fs", adapter="fs_git",
                           payload={"path": INSIDE, "diff": junk})
            r = gate(e, ALLOW, ON)
            self.assertIsInstance(r, NormalizedEvent)
            self.assertNotIn("diff", r.payload)

    def test_commit_body_and_diffstat_kept_when_on(self):
        e = make_event(GIT_COMMIT, kind="git", adapter="fs_git",
                       payload={"repo": REPO, "body": "Full message\n\nDetails here.",
                                "diffstat": " throughlog/app.py | 2 +-\n 1 file changed"})
        r = gate(e, ALLOW, ON)
        self.assertEqual(r.payload.get("body"), "Full message\n\nDetails here.")
        self.assertIn("commit_body_captured", r.privacy.redactions)
        self.assertIn("diffstat_captured", r.privacy.redactions)

    def test_body_stripped_when_off(self):
        e = make_event(GIT_COMMIT, kind="git", adapter="fs_git",
                       payload={"repo": REPO, "body": "Full message"})
        r = gate(e, ALLOW)                      # default off
        self.assertNotIn("body", r.payload)

    def test_agent_report_body_diff_always_stripped(self):
        # V-07 — the spoof surface never gets the retention upgrade, even capture-on.
        e = make_event(AGENT_REPORT, kind="agent", adapter="agent_ingest",
                       payload={"repo": REPO, "summary": "did work",
                                "body": "should be stripped",
                                "diff": _diff("throughlog/app.py", "+secret_stuff = 1")})
        r = gate(e, ALLOW, ON)
        self.assertNotIn("body", r.payload)
        self.assertNotIn("diff", r.payload)
        self.assertNotIn("diff_digest", r.payload)
        self.assertNotIn("secret_stuff", r.to_json())


if __name__ == "__main__":
    unittest.main()
