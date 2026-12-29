"""The privacy gate — the mandatory chokepoint before persistence/egress.

gate(event, allowlist, policy=DEFAULT_POLICY, app_policy=DEFAULT_APP_POLICY)
    -> NormalizedEvent (stamped) | Dropped

Deterministic. Runs:
  0. consume the ``_first_party`` / ``_focus_path`` transients (see FIRST_PARTY_KEY,
     FOCUS_PATH_KEY),
  1. allowlist check on path-bearing event types,
  1b. (opt-in, default OFF) sensitive-app denylist — a denied focus/deep-work
      session is anonymized to a duration-only time block rather than dropped,
  2. clipboard typing (never store raw; drop credential-shaped) + an optional
     preview, kept only when ``_focus_path`` lands inside the same allowlist,
  2b. discard gate-derived claims (``diff_digest``/``diff_ref``/...) from every
      AGENT_REPORT — the gate makes those claims, senders do not,
  3a. (opt-in, default OFF) diff/digest/body/diffstat capture — per-file scrub for
      FILE_CHANGE/GIT_COMMIT, plus a *first-party* AGENT_REPORT; the structural
      ``diff_digest`` (names + counts, never a code line) and the scrubbed diff
      itself are separately switchable, and the diff is parked on the transient
      ``_diff_clean`` key for the bus to sidecar,
  3. content-field stripping (metadata-by-default) for everything not kept above,
  4. recursive redaction of every remaining string value (secrets + home paths),
  5. privacy audit stamp.

The agent-report trust split is by **transport, not by content**: a report read
from the local drop folder (a path only local processes can write) is treated like
a local commit, and a report that arrived over HTTP/relay/sync is fully stripped —
the relay gates with DEFAULT_POLICY and never honors a sender toggle. Nothing in
the payload participates in that decision.

With the DEFAULT (capture-off) policies, steps 1b and 3a are no-ops and behavior is
byte-identical to before those features existed: any ``diff``/``body`` field is
stripped exactly as before, and no title is anonymized.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from throughlog.schema import (NormalizedEvent, Privacy, now_iso, AGENT_REPORT, CLIPBOARD,
                               DEEP_WORK, FILE_CHANGE, FOCUS_SESSION, GIT_COMMIT,
                               SHELL_COMMAND)
from throughlog.privacy.allowlist import Allowlist
from throughlog.privacy import redactors
from throughlog.privacy import app_policy as ap
from throughlog.privacy import diff_digest as dd
from throughlog.privacy import diff_policy as dp
from throughlog.privacy.app_policy import AppPolicy, DEFAULT_APP_POLICY
from throughlog.privacy.diff_policy import DiffPolicy, DEFAULT_POLICY
from throughlog.store import iter_lines

GATE_VERSION = "1"

# Event types whose primary path MUST be inside the allowlist to be persisted.
# SHELL_COMMAND is gated on the directory the command ran in, which is the entire
# reason the terminal adapter observes processes rather than a shell history file:
# a history line has no cwd, so it could only ever be gated after the fact, by
# guessing. Here the boundary is the same one that governs file changes.
_PATH_GATED: dict[str, str] = {FILE_CHANGE: "path", GIT_COMMIT: "repo",
                               SHELL_COMMAND: "cwd"}

# Event types carrying a window title/process, i.e. the ones the app denylist can
# reduce to an anonymous time block. LONG_RUN is deliberately absent: it is an
# unattended background process, not something a person is looking at.
_ANONYMIZABLE_TYPES = frozenset({FOCUS_SESSION, DEEP_WORK})

# Only first-party local events may ever retain a diff/body. These two are
# first-party by construction — they are produced by an adapter running on this
# machine, so there is no sender to distrust.
_DIFF_AWARE_TYPES = frozenset({FILE_CHANGE, GIT_COMMIT})

# An AGENT_REPORT is the spoof surface, so it joins them ONLY when the ingest path
# marked it first-party (see FIRST_PARTY_KEY) — that marker is set by the local
# drop-folder reader and by nothing else, so a report over HTTP/relay/sync falls
# through to the content strip exactly as it always did.
#
# The transient the ingest path uses to say "this arrived over a local transport".
# A transient (`_`-prefixed) key is the right channel because `schema.to_dict`
# refuses to serialize one and `schema.from_dict` refuses to deserialize one, so
# it is *provably* process-local: a sender cannot put it in a report, which is the
# difference between a trust decision and a field an attacker controls. The gate
# consumes it — it is popped before anything else runs, so it can never be
# persisted even by a future writer that forgets the transient rule.
FIRST_PARTY_KEY = "_first_party"

# The transient the clipboard adapter uses to say "the window focused when this was
# copied resolved to <path>". Same channel and same reasoning as FIRST_PARTY_KEY: it
# is process-local by construction, so it cannot be forged and cannot be persisted.
#
# The gate — not the adapter — decides what it means, by running it through the very
# same `allowlist` that governs FILE_CHANGE and SHELL_COMMAND. That is the whole
# design: the adapter answers "where was the user", the allowlist answers "is that a
# tracked project", and nothing needs a second, weaker copy of the boundary.
#
# Absent or unresolvable means OUT of scope, never "unrestricted". A missing focus
# probe (no `uiautomation`, an unsupported desktop, a test emitter that never set it)
# must cost a preview, not grant one.
FOCUS_PATH_KEY = "_focus_path"

# Raw content fields that are stripped entirely (metadata-by-default).
_CONTENT_DROP_KEYS = ("content", "file_contents", "diff", "body", "text_full", "snippet_full")

# Payload keys the GATE writes itself, as its own claim about content it scrubbed.
# On an AGENT_REPORT they are sender-supplied by definition and, once persisted,
# indistinguishable from the real thing — a spoofed `diff_digest` reads as a
# verified structural summary, a spoofed `diff_ref` points at somebody else's
# sidecar. They are discarded from every agent report; a first-party one gets a
# genuine digest back in step 3a, derived from a diff this gate scrubbed itself.
_GATE_DERIVED_KEYS = ("diff_digest", "diff_ref", "diff_lines", "diff_truncated")


@dataclass
class Dropped:
    reason: str
    event: NormalizedEvent


def _redact_walk(obj: Any, found: set[str]) -> Any:
    """Recursively scrub every string value in a JSON-like structure."""
    if isinstance(obj, str):
        cleaned, reds = redactors.scrub(obj)
        found.update(reds)
        return cleaned
    if isinstance(obj, dict):
        # A commit id is as random as a key; the field name is what says it isn't one.
        return {k: v if k == "sha" and isinstance(v, str) and redactors.is_commit_id(v)
                else _redact_walk(v, found) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_redact_walk(v, found) for v in obj]
    return obj


def _capture_diff(event: NormalizedEvent, policy: DiffPolicy,
                  redactions: set[str]) -> None:
    """Step 3a (opt-in). Per-file scrub the ``diff`` field, then take two separately
    switchable things from the *scrubbed* text: a structural digest (``diff_digest``,
    a real payload key) and/or the clean diff itself, parked on the transient
    ``_diff_clean`` key for the bus to write to a sidecar. The raw ``diff`` is always
    removed from the payload here. A committed secret-file hunk inside a multi-file
    diff is dropped by the secrets denylist / ignore globs before either runs.

    Deriving the digest *after* the scrub, inside the same loop, is the whole safety
    argument for it being on by default: it can only ever see text that already
    survived the denylist, the PEM suppression, the secret redactors and the size
    cap. It cannot re-widen anything, because it never sees the wider input.
    """
    raw = event.payload.get("diff")
    if not isinstance(raw, str) or not raw:
        return
    del event.payload["diff"]
    kept: list[str] = []
    digests: list[dd.FileDigest] = []
    total_lines = 0
    truncated = False
    for file_rel, hunk in dp.split_diff_by_file(raw):
        if dp.is_secret_file(file_rel) or dp.path_ignored(file_rel, policy.ignore_globs):
            redactions.add(dp.DIFF_SUPPRESSED_IGNORED)
            continue
        clean, codes = dp.scrub_diff(hunk, policy)
        redactions.update(codes)
        if dp.DIFF_TRUNCATED in codes:
            truncated = True
        if clean is None:
            continue
        if policy.diff_digest and len(digests) < dd.MAX_FILES:
            fd = dd.digest_file(file_rel, clean)
            if fd is not None:
                digests.append(fd)
        if policy.capture_diffs:
            kept.append(clean)
            total_lines += clean.count("\n") + 1
    if kept:
        event.payload["_diff_clean"] = "\n".join(kept)   # transient -> bus sidecar
        event.payload["diff_lines"] = total_lines
        event.payload["diff_truncated"] = truncated
    if digests:
        event.payload["diff_digest"] = dd.DiffDigest(
            files=tuple(digests), truncated=truncated).to_payload()
        redactions.add(dp.DIFF_DIGESTED)
    if not policy.capture_diffs:
        # `scrub_diff` reports what *it* did, and it runs either way — the digest is
        # derived from its output. But an audit trail claiming `diff_captured` when
        # nothing was retained reads as a leak that did not happen, so drop the code
        # the retention step never earned. `diff_scrubbed` stays: it is true, and it
        # is the reason the digest is safe.
        redactions.discard(dp.DIFF_CAPTURED)


def gate(event: NormalizedEvent, allowlist: Allowlist,
         policy: DiffPolicy = DEFAULT_POLICY,
         app_policy: AppPolicy = DEFAULT_APP_POLICY) -> NormalizedEvent | Dropped:
    redactions: set[str] = set()

    # 0. Consume the transients. Popped first and unconditionally: they must not
    #    reach step 4's redaction walk or any writer, on any return path including
    #    an early Dropped — and reading them here (rather than from parameters) is
    #    what keeps the gate's signature, and every custom `gate_fn` and test
    #    emitter, unchanged.
    first_party = event.payload.pop(FIRST_PARTY_KEY, False) is True
    focus_path = event.payload.pop(FOCUS_PATH_KEY, None)

    # 1. Allowlist — path-gated event types must resolve to an allowed path.
    path_key = _PATH_GATED.get(event.type)
    if path_key is not None:
        path = event.payload.get(path_key)
        if not path:
            return Dropped("missing_path", event)
        if not allowlist.allows(str(path)):
            return Dropped("not_in_allowlist", event)

    # 1b. Sensitive-app denylist. A denied session is anonymized, never dropped, so
    #     the day still adds up to its real hours and a private stretch reads as
    #     "deliberately not recorded" rather than an unexplained gap. A denied window
    #     seen only in the *background* costs that one satellite, not the session.
    if app_policy.enabled and event.type in _ANONYMIZABLE_TYPES:
        if ap.is_denied(str(event.payload.get("anchor", "")),
                        str(event.payload.get("process", "")), app_policy):
            event.payload = ap.anonymize_focus(event.payload)
            redactions.add(ap.APP_DENIED)
        else:
            kept, removed = ap.filter_satellites(event.payload.get("satellites"),
                                                 app_policy)
            if removed:
                event.payload["satellites"] = kept
                redactions.add(ap.SATELLITE_DENIED)

    # 2. Clipboard — replace raw content with a typed summary; drop credentials.
    if event.type == CLIPBOARD:
        raw = event.payload.get("content", "")
        summary = redactors.classify_clipboard(raw)
        if summary.get("kind") == "credential":
            return Dropped("clipboard_credential", event)
        # Preserve any non-content metadata the adapter attached, then overlay summary.
        meta = {k: v for k, v in event.payload.items() if k != "content"}
        event.payload = {**meta, **summary}
        redactions.add("clipboard_typed")
        # The preview is scoped, not just switched on: it is kept only when the copy
        # happened inside a tracked project. A clipboard is a single global resource
        # shared by every app on the machine, so an unscoped preview would quietly
        # reach further than any other signal here — further than the *denylist*
        # even, which anonymizes a bank window's title while its copied account
        # number sailed past. Scoping it to the allowlist is what makes it safe
        # enough to ship on (see `config.example.json`).
        if policy.clipboard_preview:
            if not allowlist.allows(str(focus_path) if focus_path else None):
                redactions.add(dp.CLIPBOARD_OUT_OF_SCOPE)
            else:
                preview, preds = dp.make_clipboard_preview(raw, policy)
                if preview:
                    event.payload["preview"] = preview
                    redactions.update(preds)

    # 2b. An agent report never keeps a claim the gate is supposed to make about it.
    #     This runs for EVERY agent report, first-party or not, and before step 3a —
    #     so a first-party report's digest is the one derived below from a diff this
    #     gate scrubbed, and an untrusted report simply has none. Unconditional
    #     because a `diff_digest` on a report with no `diff` would otherwise sail
    #     past step 3a untouched.
    if event.type == AGENT_REPORT:
        if any(k in event.payload for k in _GATE_DERIVED_KEYS):
            for k in _GATE_DERIVED_KEYS:
                event.payload.pop(k, None)
            redactions.add(dp.AGENT_CLAIM_DISCARDED)
        if first_party:
            redactions.add(dp.AGENT_LOCAL_TRANSPORT)

    # 3a. Opt-in diff/body/diffstat capture. First-party events only: the two local
    #     adapter types always, and an agent report only when the ingest path marked
    #     it first-party — a local hook writing to the drop folder is as trustworthy
    #     as the commit watcher, and treating it like an anonymous remote sender was
    #     defeating the product's own agent-oversight goal.
    #     With DEFAULT_POLICY this whole block is skipped -> identical to before.
    kept_keys: set[str] = set()
    if policy.diff_aware and (event.type in _DIFF_AWARE_TYPES
                              or (first_party and event.type == AGENT_REPORT)):
        body = event.payload.get("body")
        if policy.wants_body and isinstance(body, str) and body:
            cleaned, reds = redactors.scrub(body)
            event.payload["body"] = cleaned
            redactions.add(dp.COMMIT_BODY_CAPTURED)
            redactions.update(reds)
            kept_keys.add("body")
        stat = event.payload.get("diffstat")
        if policy.wants_diffstat and isinstance(stat, str) and stat:
            cleaned, reds = redactors.scrub(stat)
            event.payload["diffstat"] = cleaned
            redactions.add(dp.DIFFSTAT_CAPTURED)
            redactions.update(reds)
        _capture_diff(event, policy, redactions)

    # 3. Strip raw content fields entirely (except any kept above).
    for k in _CONTENT_DROP_KEYS:
        if k in event.payload and k not in kept_keys:
            del event.payload[k]
            redactions.add("content_stripped")

    # 4. Redact every remaining string value (secrets + home paths). The already-
    #    scrubbed transient diff is held out (it's large and clean) and restored.
    clean_diff = event.payload.pop("_diff_clean", None)
    event.payload = _redact_walk(event.payload, redactions)
    if clean_diff is not None:
        event.payload["_diff_clean"] = clean_diff

    # 5. Stamp the audit trail.
    event.privacy = Privacy(gate_version=GATE_VERSION,
                            redactions=sorted(redactions),
                            passed_at=now_iso())
    return event


def _audit_main(argv: list[str] | None = None) -> int:
    """Audit a persisted v2 events file: re-run the egress check over every event to
    prove nothing in the store would leak if sent to a model, and inventory what the
    store actually holds — key names and frequencies, never values.

        python -m throughlog.privacy.gate --audit data/events_replay/20260506.jsonl

    The inventory is the half that answers "what is collected?", which the leak check
    never could. Derived from the store rather than from the schema on purpose: a
    schema-derived list agrees with the documentation by construction, so it would
    catch neither a key the gate failed to strip nor one the docs promise and nothing
    ever emits.
    """
    import argparse
    import json
    from throughlog.privacy import inventory as inv_mod
    from throughlog.privacy import redactors

    from pathlib import Path

    # A *residual* leak: scrubbing actually changes the text, i.e. a real secret
    # survived. This is idempotent-safe — re-scrubbing an already-redacted
    # `KEY="[REDACTED:...]"` line leaves it unchanged, so a redaction placeholder is
    # not miscounted as a leak (unlike a raw `assert_clean`, which re-matches the
    # retained key prefix). Content-addressing hashes (`diff_ref`) are excluded by
    # the caller, since a sha256 is high-entropy but reveals nothing.
    def _residual(text: str) -> list[str]:
        clean, names = redactors.scrub(text)
        return names if clean != text else []

    ap = argparse.ArgumentParser(description=_audit_main.__doc__)
    ap.add_argument("--audit", required=True, metavar="FILE",
                    help="persisted v2 JSONL events file to audit")
    ap.add_argument("--show", type=int, default=5, help="sample N leaks if any")
    ap.add_argument("--diffs", metavar="DIR", default=None,
                    help="also audit every diff sidecar (*.patch) under DIR")
    ap.add_argument("--no-inventory", action="store_true",
                    help="skip the what-is-collected inventory")
    args = ap.parse_args(argv)

    total = leaks = shown = damaged = 0
    leak_types: dict[str, int] = {}
    red_hist: dict[str, int] = {}
    inv = inv_mod.Inventory()
    for raw, ev in iter_lines(Path(args.audit).read_bytes()):
        if ev is None:
            # Unreadable as an event, still readable as text by whoever opens the
            # file, so it is scanned like everything else.
            damaged += 1
            text = raw.decode("utf-8", errors="replace")
            found = _residual(text)
            if found:
                leaks += 1
                for t in found:
                    leak_types[t] = leak_types.get(t, 0) + 1
                if shown < args.show:
                    print(f"LEAK damaged line: {found} :: {text[:160]}")
                    shown += 1
            continue
        total += 1
        inv_mod.observe([ev], inv)
        for r in (ev.get("privacy") or {}).get("redactions", []):
            red_hist[r] = red_hist.get(r, 0) + 1
        # diff_ref is a content-address (sha256), not content — exclude it.
        payload = {k: v for k, v in (ev.get("payload") or {}).items() if k != "diff_ref"}
        blob = json.dumps(payload, ensure_ascii=False)
        found = _residual(blob)
        if found:
            leaks += 1
            for t in found:
                leak_types[t] = leak_types.get(t, 0) + 1
            if shown < args.show:
                print(f"LEAK {ev.get('event_id')}: {found} :: {blob[:160]}")
                shown += 1

    diff_files = 0
    if args.diffs:
        for patch in sorted(Path(args.diffs).glob("*.patch")):
            diff_files += 1
            body = patch.read_text(encoding="utf-8", errors="replace")
            found = _residual(body)
            if found:
                leaks += 1
                for t in found:
                    leak_types[t] = leak_types.get(t, 0) + 1
                if shown < args.show:
                    print(f"LEAK {patch.name}: {found} :: {body[:160]}")
                    shown += 1

    print(f"audited events     : {total}")
    if damaged:
        print(f"damaged lines      : {damaged} (scanned as plain text)")
    if args.diffs:
        print(f"audited diff files : {diff_files}")
    print(f"redaction histogram: {red_hist}")
    print(f"egress leaks found : {leaks}  {leak_types}")
    if not args.no_inventory:
        print(inv_mod.render_text(inv))
    print("RESULT: " + ("CLEAN - nothing in the store would leave the machine"
                         if leaks == 0 else "LEAKS PRESENT - gate bug"))
    return 0 if leaks == 0 else 1


if __name__ == "__main__":
    import sys
    sys.exit(_audit_main())
