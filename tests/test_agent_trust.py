"""Phase 2.4 — the agent-report trust split is by transport, and only by transport.

Before this, `gate.py` stripped diff/body from every `AGENT_REPORT` alike, so your
own Claude Code hook writing to a local folder was treated exactly like an
anonymous sender on the network. That is a real cost — agent oversight is one of
the three stated purposes of the journal, and it was the one purpose the privacy
posture quietly defeated.

The split is safe only because of *where* the trust flag comes from. These tests
pin both halves down: that a local report is upgraded, that a remote one is not,
and — the load-bearing part — that a sender cannot promote itself, because the
channel carrying the flag is one that provably cannot survive serialization.
"""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from throughlog.bus import EventBus
from throughlog.privacy import diff_policy as dp
from throughlog.privacy.allowlist import Allowlist
from throughlog.privacy.gate import FIRST_PARTY_KEY, gate
from throughlog.schema import AGENT_REPORT, NormalizedEvent, SCHEMA_VERSION
from throughlog.sources.agent_ingest import ingest_drop_folder, ingest_report
from throughlog.store import DB_NAME, Database

NOW = "2026-06-21T12:00:00+03:00"

# One added function, one committed secret. Both matter: the digest must name the
# symbol and must not carry the key, which is only true because it is derived from
# already-scrubbed text.
DIFF = (
    "diff --git a/throughlog/llm/local.py b/throughlog/llm/local.py\n"
    "@@ -10,6 +10,9 @@\n"
    "+def _loopback_host(endpoint):\n"
    '+    api_key = "sk-ant-api03-LEAK1234567890abcdefGHIJ"\n'
    "+    return True\n"
)

REPO = os.path.join(os.sep, "repo")
CAPTURE_ON = dp.DiffPolicy(diff_digest=True, commit_body=True)


def _report(**payload_extra) -> dict:
    payload = {"summary": "tightened the local-endpoint check", "repo": REPO,
               "body": "Reject a non-loopback local_endpoint at resolution time.",
               "diff": DIFF}
    payload.update(payload_extra)
    return {
        "schema_version": SCHEMA_VERSION,
        "type": AGENT_REPORT,
        "source": {"kind": "agent", "adapter": "agent_ingest", "identity": "agent:claude-1"},
        "ts_wall": "2026-06-21T11:30:00+03:00",
        "payload": payload,
    }


def _gated(raw: dict, *, first_party: bool, policy=CAPTURE_ON) -> NormalizedEvent:
    out = gate(ingest_report(raw, now=NOW, first_party=first_party), Allowlist([REPO]), policy)
    assert isinstance(out, NormalizedEvent), out
    return out


class TransportDecidesRetention(unittest.TestCase):
    """The same report, byte for byte, under the same policy — two transports."""

    def test_a_local_report_keeps_its_body_and_gets_a_real_digest(self):
        out = _gated(_report(), first_party=True)
        self.assertIn("non-loopback local_endpoint", out.payload["body"])
        self.assertIn("_loopback_host",
                      json.dumps(out.payload["diff_digest"], ensure_ascii=False))
        self.assertIn(dp.AGENT_LOCAL_TRANSPORT, out.privacy.redactions)

    def test_the_same_report_over_the_network_keeps_nothing(self):
        out = _gated(_report(), first_party=False)
        self.assertNotIn("body", out.payload)
        self.assertNotIn("diff", out.payload)
        self.assertNotIn("diff_digest", out.payload)
        self.assertNotIn(dp.AGENT_LOCAL_TRANSPORT, out.privacy.redactions)
        # What an agent report is actually for still survives.
        self.assertEqual(out.payload["summary"], "tightened the local-endpoint check")

    def test_the_upgrade_is_still_the_diff_policy_talking(self):
        # first_party is permission, not a bypass: with the shipped library default
        # (capture off) a local report is stripped exactly like a remote one. This
        # is the guardrail — DEFAULT_POLICY did not move.
        out = _gated(_report(), first_party=True, policy=dp.DEFAULT_POLICY)
        self.assertNotIn("body", out.payload)
        self.assertNotIn("diff_digest", out.payload)

    def test_a_local_report_never_carries_the_diff_text_itself(self):
        # The digest tier is on; the content tier is not. A committed key in a diff
        # a local agent sent us must still not reach disk in any form.
        out = _gated(_report(), first_party=True)
        blob = json.dumps(out.to_dict(), ensure_ascii=False)
        self.assertNotIn("sk-ant-api03-LEAK", blob)
        self.assertNotIn("return True", blob)
        self.assertNotIn("diff_ref", out.payload)
        self.assertNotIn("_diff_clean", out.payload)

    def test_a_demoted_report_is_not_upgraded_even_from_the_drop_folder(self):
        # Both halves are required: a local transport AND no reason to doubt the
        # report. A far-future timestamp is a reason to doubt it.
        raw = _report()
        raw["ts_wall"] = "2027-01-01T00:00:00+03:00"
        ev = ingest_report(raw, now=NOW, first_party=True)
        self.assertEqual(ev.trust, "low_trust")
        self.assertNotIn(FIRST_PARTY_KEY, ev.payload)


class SendersCannotPromoteThemselves(unittest.TestCase):
    """The whole split rests on the flag being unforgeable. Prove it, don't assume."""

    def test_a_report_claiming_first_party_is_not_believed(self):
        out = _gated(_report(**{FIRST_PARTY_KEY: True}), first_party=False)
        self.assertNotIn("body", out.payload)
        self.assertNotIn("diff_digest", out.payload)
        self.assertNotIn(dp.AGENT_LOCAL_TRANSPORT, out.privacy.redactions)

    def test_the_transient_namespace_does_not_survive_deserialization(self):
        # The structural reason the test above passes: `to_dict` refuses to write a
        # `_` key and `from_dict` refuses to read one, so the namespace is
        # process-local by construction rather than by anyone remembering to pop it.
        ev = NormalizedEvent.from_dict({
            "type": AGENT_REPORT,
            "source": {"kind": "agent", "adapter": "x", "identity": "y"},
            "ts_wall": NOW,
            "payload": {"summary": "ok", FIRST_PARTY_KEY: True,
                        "_diff_clean": "unscrubbed text that would land in a sidecar"},
        })
        self.assertEqual(ev.payload, {"summary": "ok"})

    def test_an_injected_transient_never_reaches_disk(self):
        d = tempfile.mkdtemp()
        bus = EventBus(os.path.join(d, "events"), Allowlist([REPO]),
                       store=Database(os.path.join(d, DB_NAME)))
        bus.emit(ingest_report(_report(_diff_clean="AKIA1234567890ABCDEF"), now=NOW))
        bus.close()
        written = b"".join(p.read_bytes() for p in Path(d).rglob("*") if p.is_file())
        self.assertIn(b"AGENT_REPORT", written)
        self.assertNotIn(b"AKIA1234567890ABCDEF", written)

    def test_the_marker_is_consumed_and_never_persisted(self):
        out = _gated(_report(), first_party=True)
        self.assertNotIn(FIRST_PARTY_KEY, out.payload)
        self.assertNotIn(FIRST_PARTY_KEY, out.to_json())


class GateDerivedClaimsAreNeverTheSenders(unittest.TestCase):
    """A digest is the gate's statement about text it scrubbed. Once persisted, a
    forged one is indistinguishable from a real one — so no agent report keeps the
    one it arrived with, whatever its transport."""

    SPOOF = {"files": [{"path": "totally/made/up.py", "add": 9999, "del": 0,
                        "kind": "code", "symbols": ["spoofed_symbol"]}]}

    def test_a_remote_digest_is_discarded(self):
        out = _gated(_report(diff_digest=self.SPOOF), first_party=False)
        self.assertNotIn("diff_digest", out.payload)
        self.assertIn(dp.AGENT_CLAIM_DISCARDED, out.privacy.redactions)

    def test_a_local_digest_is_replaced_by_the_derived_one(self):
        out = _gated(_report(diff_digest=self.SPOOF), first_party=True)
        rendered = json.dumps(out.payload["diff_digest"], ensure_ascii=False)
        self.assertNotIn("spoofed_symbol", rendered)
        self.assertNotIn("totally/made/up.py", rendered)
        self.assertIn("_loopback_host", rendered)

    def test_a_digest_with_no_diff_to_re_derive_from_is_simply_gone(self):
        # The case a strip-only-when-we-rewrite rule would miss: send a digest and
        # no diff, and there is nothing in step 3a to overwrite it.
        raw = _report(diff_digest=self.SPOOF)
        del raw["payload"]["diff"]
        for fp in (True, False):
            with self.subTest(first_party=fp):
                self.assertNotIn("diff_digest", _gated(raw, first_party=fp).payload)

    def test_a_forged_diff_ref_cannot_point_at_someone_elses_sidecar(self):
        out = _gated(_report(diff_ref="a" * 64), first_party=False)
        self.assertNotIn("diff_ref", out.payload)


class DropFolderIsTheLocalTransport(unittest.TestCase):
    def test_the_drop_folder_marks_what_it_reads_first_party(self):
        d = tempfile.mkdtemp()
        with open(os.path.join(d, "r.json"), "w", encoding="utf-8") as f:
            json.dump(_report(), f)
        got: list[NormalizedEvent] = []
        emitter = type("E", (), {"emit": lambda _s, e: got.append(e)})()

        ingest_drop_folder(emitter, d)
        self.assertTrue(got[0].payload.get(FIRST_PARTY_KEY))

    def test_a_drop_folder_on_untrusted_storage_can_opt_out(self):
        # It is a parameter, not a constant, because the folder is configurable and
        # a network share is a different transport wearing a filesystem path.
        d = tempfile.mkdtemp()
        with open(os.path.join(d, "r.json"), "w", encoding="utf-8") as f:
            json.dump(_report(), f)
        got: list[NormalizedEvent] = []
        emitter = type("E", (), {"emit": lambda _s, e: got.append(e)})()

        ingest_drop_folder(emitter, d, first_party=False)
        self.assertNotIn(FIRST_PARTY_KEY, got[0].payload)

    def test_ingest_report_is_untrusted_unless_told_otherwise(self):
        # Every caller that has not thought about transport gets the safe answer.
        self.assertNotIn(FIRST_PARTY_KEY, ingest_report(_report(), now=NOW).payload)


if __name__ == "__main__":
    unittest.main()
