"""The published list of what must be removed and what must be kept.

Every value is made up. Key-like samples are joined from pieces so that no file
in the repository contains something shaped like a real key. Each example goes
through both checks: the gate (before storage) and the egress check (before
anything is sent to a model).
"""
from __future__ import annotations

import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from throughlog.privacy import egress, redactors
from throughlog.privacy.allowlist import Allowlist
from throughlog.privacy.gate import gate
from throughlog.schema import GIT_COMMIT, NARRATION, make_event

PW = "Tr0ub4dor" + "Zx9"
RND = "q7Zk2Vx9Lm4T" + "r8Wb3Np6Yc1H"
HEX40 = "3f9a1c7be2" + "d04856af13" + "9c7b20e5d8" + "4f6a1b3c9e"

# (what it is, text, the part that must be gone)
MUST_REMOVE = [
    ("password in JSON", '{"password": "%s"}' % PW, PW),
    ("password in escaped JSON", '{\\"password\\": \\"%s\\"}' % PW, PW),
    ("mysql long option", "mysql --password %s shop" % PW, PW),
    ("mysql short option", "mysql -u root -p%s shop" % PW, PW),
    ("upper-case setting", "DB_PASSWORD=%s" % PW, PW),
    ("camel-case setting", 'clientSecret: "%s"' % PW, PW),
    ("curl login", "curl -u admin:%s https://example.com" % PW, PW),
    ("sshpass", "sshpass -p %s ssh host" % PW, PW),
    ("docker login", "docker login -u me -p %s" % PW, PW),
    ("password in a URL", "postgres://admin:%s@db.example.com/shop" % PW, PW),
    ("bearer header", "Authorization: Bearer " + RND, RND),
    ("Anthropic key", "sk-" + "ant-api03-" + RND, RND),
    ("OpenAI key", "sk-" + "proj-" + RND, RND),
    ("GitHub token", "ghp" + "_" + RND + RND[:12], RND),
    ("AWS key", "AKIA" + "Q7ZK2VX9LM4TR8WB", "Q7ZK2VX9LM4TR8WB"),
    ("unnamed random key", "use " + RND + " for now", RND),
]

MUST_KEEP = [
    "claude-opus-4-20250514",
    "nvidia/nemotron-3-super-120b-a12b:free",
    "feat/stage-1-foundation-and-import",
    "commit " + HEX40,
    "~/projects/smart-activity-logger/throughlog/privacy/redactors.py",
    "~/cad/ASM-2024-0017-BRKT-R03.SLDASM",
    "~/cad/PRT-10045-HOUSING-LEFT.dwg",
    "~/matlab/run_analysis_2026_12_29.m",
    "~/data/sensor_readings_batch_0042.csv",
    "def login(token: str) -> bool",
]


def _through_gate(text: str) -> str:
    event = make_event(NARRATION, kind="human", adapter="test", payload={"text": text, "note": text})
    return json.dumps(gate(event, Allowlist([])).to_dict()["payload"], ensure_ascii=False)


class PublishedExamples(unittest.TestCase):
    def test_must_remove_before_storage_and_before_sending(self):
        for name, text, secret in MUST_REMOVE:
            with self.subTest(name):
                self.assertNotIn(secret, _through_gate(text))
                self.assertNotIn(secret, egress.egress_check(text)[0])

    def test_must_keep_before_storage_and_before_sending(self):
        for text in MUST_KEEP:
            with self.subTest(text):
                self.assertIn(text, _through_gate(text))
                self.assertEqual(egress.egress_check(text)[0], text)

    def test_cleaning_twice_finds_nothing_new(self):
        for name, text, _ in MUST_REMOVE:
            with self.subTest(name):
                once = redactors.scrub(text)[0]
                self.assertEqual(redactors.scrub(once), (once, []))

    def test_commit_id_survives_storage_and_the_audit(self):
        event = make_event(GIT_COMMIT, kind="fs", adapter="git",
                           payload={"repo": "C:/work/app", "sha": HEX40, "message": "x"})
        stored = json.dumps(gate(event, Allowlist(["C:/work/app"])).to_dict()["payload"])
        self.assertIn(HEX40, stored)
        self.assertEqual(egress.assert_clean(stored), [])

    def test_a_secret_under_the_sha_key_is_still_removed(self):
        event = make_event(GIT_COMMIT, kind="fs", adapter="git",
                           payload={"repo": "C:/work/app", "sha": RND, "message": "x"})
        self.assertNotIn(RND, gate(event, Allowlist(["C:/work/app"])).to_json())

    def test_home_folder_with_doubled_separators(self):
        self.assertNotIn("username", redactors.scrub(r"C:\\Users\\username\\work\\a.py")[0])


if __name__ == "__main__":
    unittest.main()
