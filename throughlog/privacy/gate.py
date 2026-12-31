"""The privacy gate — the mandatory chokepoint before persistence/egress.

gate(event, allowlist, policy=DEFAULT_POLICY, app_policy=DEFAULT_APP_POLICY, inside=None)
    -> NormalizedEvent (stamped) | Dropped

Deterministic. Runs:
  0. consume the ``_first_party`` transient (see FIRST_PARTY_KEY),
  1. allowlist check on path-bearing event types,
  1a. the same check on agent reports, by the folders or files they name,
  1b. (opt-in, default OFF) sensitive-app denylist — a denied focus/deep-work
      session is anonymized to a duration-only time block rather than dropped,
  2. refuse CLIPBOARD events: clipboard capture was removed, so nothing from a
     clipboard is stored (events stored earlier still load and render),
  2b. discard gate-derived claims (``diff_digest``/``diff_ref``/...) from every
      AGENT_REPORT — the gate makes those claims, senders do not,
  3a. (opt-in by policy) digest/body/diffstat capture — per-file scrub for
      FILE_CHANGE/GIT_COMMIT, plus a *first-party* AGENT_REPORT. A diff is only
      read to derive the structural ``diff_digest`` (names + counts, never a code
      line); its text is never stored,
  3. content-field stripping (metadata-by-default) for everything not kept above,
  4. recursive redaction of every remaining string (secrets + home paths): the payload's
     values and key names, and the source fields,
  4b. (privacy mode, default OFF) windows outside the tracked projects keep only their
      app and time (``privacy/titles.py``),
  5. privacy audit stamp.

The agent-report trust split is by **transport, not by content**: a report read
from the local drop folder (a path only local processes can write) is treated like
a local commit, and any other report is fully stripped. Nothing in the payload
participates in that decision.

With the DEFAULT (capture-off) policies, steps 1b and 3a are no-ops and behavior is
byte-identical to before those features existed: any ``diff``/``body`` field is
stripped, and no title is anonymized.
"""

from __future__ import annotations

import os
import uuid
from dataclasses import dataclass
from pathlib import PureWindowsPath
from typing import Any

from throughlog.schema import (NormalizedEvent, Privacy, Source, now_iso, AGENT_REPORT, CLIPBOARD,
                               DEEP_WORK, FILE_CHANGE, FOCUS_SESSION, GIT_COMMIT,
                               LONG_RUN, SHELL_COMMAND)
from throughlog.privacy.allowlist import Allowlist
from throughlog.privacy import redactors
from throughlog.privacy import app_policy as ap
from throughlog.privacy import diff_digest as dd
from throughlog.privacy import diff_policy as dp
from throughlog.privacy import titles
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
# reduce to an anonymous time block. A long run has no title, but its command line says
# as much (`viewer.exe "tax return.pdf"`), so it counts as one here.
_ANONYMIZABLE_TYPES = frozenset({FOCUS_SESSION, DEEP_WORK, LONG_RUN})

# Only first-party local events may ever retain a diff/body. These two are
# first-party by construction — they are produced by an adapter running on this
# machine, so there is no sender to distrust.
_DIFF_AWARE_TYPES = frozenset({FILE_CHANGE, GIT_COMMIT})

# An AGENT_REPORT is the spoof surface, so it joins them ONLY when the ingest path
# marked it first-party (see FIRST_PARTY_KEY) — that marker is set by the local
# drop-folder reader and by nothing else, so any other report falls through to
# the content strip.
#
# The transient the ingest path uses to say "this arrived over a local transport".
# A transient (`_`-prefixed) key is the right channel because `schema.to_dict`
# refuses to serialize one and `schema.from_dict` refuses to deserialize one, so
# it is *provably* process-local: a sender cannot put it in a report, which is the
# difference between a trust decision and a field an attacker controls. The gate
# consumes it — it is popped before anything else runs, so it can never be
# persisted even by a future writer that forgets the transient rule.
FIRST_PARTY_KEY = "_first_party"

# The transient that says "this event came in as a report", whatever type it claims.
# For the stub of a malformed report it is a dict of the folders the report named.
REPORTED_KEY = "_reported"
REPORT_FOLDER_KEYS = ("repo", "cwd")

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
    """Recursively scrub every string in a JSON-like structure, key names included: an
    agent chooses the keys of its report."""
    if isinstance(obj, str):
        cleaned, reds = redactors.scrub(obj)
        found.update(reds)
        return cleaned
    if isinstance(obj, dict):
        out: dict[Any, Any] = {}
        for k, v in obj.items():
            # A commit id is as random as a key; the field name is what says it isn't one.
            plain = k == "sha" and isinstance(v, str) and redactors.is_commit_id(v)
            name = base = _redact_walk(k, found) if isinstance(k, str) else k
            n = 1
            while name != k and (name in out or name in obj):
                n += 1                      # two keys that now read the same are still two
                name = f"{base} {n}"
            out[name] = v if plain else _redact_walk(v, found)
        return out
    if isinstance(obj, list):
        return [_redact_walk(v, found) for v in obj]
    return obj


def _scrub_source(source: dict[str, Any], found: set[str]) -> dict[str, Any]:
    """The fields that say who sent an event. A session id is random by design, and two
    sessions must stay two, so there only the known kinds of secret are removed."""
    out = _redact_walk({k: v for k, v in source.items() if k != "session_id"}, found)
    if "session_id" in source:
        session = source["session_id"]
        if isinstance(session, str):
            session, reds = redactors.scrub(session, unknown=False)
            found.update(reds)
        else:
            session = _redact_walk(session, found)
        out["session_id"] = session
    return out


def _capture_diff(event: NormalizedEvent, policy: DiffPolicy,
                  redactions: set[str]) -> None:
    """Step 3a (opt-in). Per-file scrub the ``diff`` field and derive a structural
    digest (``diff_digest``) from the *scrubbed* text. The ``diff`` itself is always
    removed from the payload here. A committed secret-file hunk inside a multi-file
    diff is dropped by the secrets denylist / ignore globs before it is read.

    Deriving the digest *after* the scrub, inside the same loop, is the whole safety
    argument for it being on by default: it can only ever see text that already
    survived the denylist, the PEM suppression, the secret redactors and the size
    cap. It cannot re-widen anything, because it never sees the wider input.
    """
    raw = event.payload.get("diff")
    if not isinstance(raw, str) or not raw:
        return
    del event.payload["diff"]
    digests: list[dd.FileDigest] = []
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
    if digests:
        event.payload["diff_digest"] = dd.DiffDigest(
            files=tuple(digests), truncated=truncated).to_payload()
        redactions.add(dp.DIFF_DIGESTED)


def _is_absolute(path: str) -> bool:
    return bool(PureWindowsPath(path).root)       # also true for a POSIX "/path"


def _report_outside(payload: dict[str, Any], reported: Any,
                    allowlist: Allowlist) -> str:
    """Why an agent report may not be stored, or "". Removes the files of a storable
    report that lie outside every tracked project.

    Every folder the report names must be tracked. One that names no folder is judged by
    its files; one that names neither cannot be placed, so it is refused like any other
    event without a path. The stub of a malformed report carries the folders it claimed
    in ``reported``, and is kept only when it claimed none or a tracked one."""
    stub = isinstance(reported, dict)
    claims = reported if stub else payload
    folders = [claims[k] for k in REPORT_FOLDER_KEYS if claims.get(k)]
    base = ""
    for folder in folders:
        if not isinstance(folder, str):
            return "not_in_allowlist"
        if _is_absolute(folder):
            if not allowlist.allows(folder):
                return "not_in_allowlist"
            base = base or folder
        elif not allowlist.allows_remote(folder):
            return "not_in_allowlist"

    listed = claims.get("files")
    files = [listed] if isinstance(listed, str) else (
        [f for f in listed if isinstance(f, str)] if isinstance(listed, list) else [])
    absolute = [f for f in files if _is_absolute(f)]
    if not folders:
        if not any(allowlist.allows(f) for f in absolute):
            return "not_in_allowlist" if absolute else "" if stub else "missing_path"

    if files and not stub:
        def inside(f: str) -> bool:
            if _is_absolute(f):
                return allowlist.allows(f)
            if base:
                return allowlist.allows(os.path.join(base, f))
            return ".." not in PureWindowsPath(f).parts

        payload["files"] = [f for f in files if inside(f)]
    return ""


def gate(event: NormalizedEvent, allowlist: Allowlist,
         policy: DiffPolicy = DEFAULT_POLICY,
         app_policy: AppPolicy = DEFAULT_APP_POLICY,
         inside: titles.Inside | None = None) -> NormalizedEvent | Dropped:
    redactions: set[str] = set()

    # 0. Consume the transient. Popped first and unconditionally: it must not
    #    reach step 4's redaction walk or any writer, on any return path including
    #    an early Dropped — and reading it here (rather than from a parameter) is
    #    what keeps the gate's signature, and every custom `gate_fn` and test
    #    emitter, unchanged.
    first_party = event.payload.pop(FIRST_PARTY_KEY, False) is True

    # 1. Allowlist — path-gated event types must resolve to an allowed path.
    path_key = _PATH_GATED.get(event.type)
    if path_key is not None:
        path = event.payload.get(path_key)
        if not path:
            return Dropped("missing_path", event)
        if not allowlist.allows(str(path)):
            return Dropped("not_in_allowlist", event)

    # 1a. Agent reports follow the project list like everything else. A report from a
    #     folder that is not tracked stores nothing, not even that it arrived.
    reported = event.payload.pop(REPORTED_KEY, None)
    if reported is not None or event.type == AGENT_REPORT:
        reason = _report_outside(event.payload, reported, allowlist)
        if reason:
            return Dropped(reason, event)

    # 1b. Sensitive-app denylist. A denied session is anonymized, never dropped, so
    #     the day still adds up to its real hours and a private stretch reads as
    #     "deliberately not recorded" rather than an unexplained gap. A denied window
    #     seen only in the *background* costs that one satellite, not the session.
    if app_policy.enabled and event.type in _ANONYMIZABLE_TYPES:
        if ap.is_denied(str(event.payload.get("anchor") or event.payload.get("cmdline", "")),
                        str(event.payload.get("process", "")), app_policy):
            event.payload = ap.anonymize_focus(event.payload)
            redactions.add(ap.APP_DENIED)
        else:
            kept, removed = ap.filter_satellites(event.payload.get("satellites"),
                                                 app_policy)
            if removed:
                event.payload["satellites"] = kept
                redactions.add(ap.SATELLITE_DENIED)

    # 2. Clipboard capture was removed: whatever still sends one is refused.
    if event.type == CLIPBOARD:
        return Dropped("clipboard_removed", event)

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

    # 3a. Opt-in digest/body/diffstat capture. First-party events only: the two local
    #     adapter types always, and an agent report only when the ingest path marked
    #     it first-party — a local hook writing to the drop folder is as trustworthy
    #     as the commit watcher, and treating it like an anonymous remote sender was
    #     defeating the product's own agent-oversight goal.
    #     With DEFAULT_POLICY this whole block is skipped -> identical to before.
    kept_keys: set[str] = set()
    if policy.diff_aware and (event.type in _DIFF_AWARE_TYPES
                              or (first_party and event.type == AGENT_REPORT)):
        body = event.payload.get("body")
        if policy.commit_body and isinstance(body, str) and body:
            cleaned, reds = redactors.scrub(body)
            event.payload["body"] = cleaned
            redactions.add(dp.COMMIT_BODY_CAPTURED)
            redactions.update(reds)
            kept_keys.add("body")
        stat = event.payload.get("diffstat")
        if policy.diffstat and isinstance(stat, str) and stat:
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

    # 4. Redact every remaining string (secrets + home paths), and who sent it.
    event.payload = _redact_walk(event.payload, redactions)
    event.source = Source.from_dict(_scrub_source(event.source.to_dict(), redactions))

    # 4b. Privacy mode: outside the tracked projects only the app and the time stay.
    #     After the scrub, so the title is judged as it would be stored.
    if inside is not None:
        kept = titles.trim(event.type, event.payload, inside)
        if kept is not event.payload:
            event.payload = kept
            redactions.add(titles.TITLE_NOT_KEPT)

    # 5. Stamp the audit trail.
    event.privacy = Privacy(gate_version=GATE_VERSION,
                            redactions=sorted(redactions),
                            passed_at=now_iso())
    return event


def noted(privacy: dict[str, Any]) -> set[str]:
    """What an old event says was taken out of it. Old lines can hold anything there."""
    had = privacy.get("redactions")
    return {r for r in had if isinstance(r, str)} if isinstance(had, list) else set()


def rescrub(ev: dict[str, Any], app_policy: AppPolicy = DEFAULT_APP_POLICY
            ) -> dict[str, Any] | None:
    """An old stored event under today's rules for secrets, private programs and the
    clipboard, for ``importer.py``. The same object when nothing had to change, and None
    for a clipboard event, which is no longer kept.

    The folder allowlist is not asked: it says what may be captured now, and a folder taken
    off it since is no reason to lose its past. Title age is the caller's."""
    kind = ev.get("type")
    if kind == CLIPBOARD:
        return None
    payload = ev.get("payload") or {}
    privacy = ev.get("privacy") if isinstance(ev.get("privacy"), dict) else {}
    before = noted(privacy)
    found: set[str] = set()
    new = dict(payload)
    if app_policy.enabled and kind in _ANONYMIZABLE_TYPES:
        if ap.is_denied(str(new.get("anchor") or new.get("cmdline", "")),
                        str(new.get("process", "")), app_policy):
            new = ap.anonymize_focus(new)
            found.add(ap.APP_DENIED)
        else:
            kept, removed = ap.filter_satellites(new.get("satellites"), app_policy)
            if removed:
                new["satellites"] = kept
                found.add(ap.SATELLITE_DENIED)
    for k in _CONTENT_DROP_KEYS:
        # A commit body is there because the user asked for it, and the gate noted that.
        if k in new and not (k == "body" and dp.COMMIT_BODY_CAPTURED in before):
            del new[k]
            found.add("content_stripped")
    new = _redact_walk(new, found)
    source = ev.get("source")
    sender = _scrub_source(source, found) if isinstance(source, dict) else source
    if new == payload and sender == source:
        return ev
    out = {**ev, "payload": new,
           "privacy": {**privacy, "gate_version": GATE_VERSION,
                       "redactions": sorted(before | found), "passed_at": now_iso()}}
    if "source" in ev:
        out["source"] = sender
    return out


_ID_MAX = 200


def usable_id(event_id: Any) -> bool:
    """Whether the id a report came with can be used. It is stored as it is, so it must not
    be a place for a secret."""
    return isinstance(event_id, str) and 0 < len(event_id) <= _ID_MAX \
        and not redactors.scrub(event_id, unknown=False)[1]


def clean_report(report: Any) -> Any:
    """A kept copy of an agent report under today's rules, whatever its shape: copies kept
    by an older version are as the agent sent them. The same object when nothing had to
    change. Its id stays, because that is how ``forget`` and retention find it, unless it
    could not have been stored: then the event has another one, and so does the copy."""
    if not isinstance(report, dict):
        new = _redact_walk(report, set())
        return report if new == report else new
    out = report
    if isinstance(report.get("payload"), dict):
        out = rescrub(report)
        if out is None:                     # a clipboard event, which is no longer kept
            out = {**report, "payload": {}}
    # A payload that is a dict went through ``rescrub``, which knows its fields.
    done = {"event_id", "source"} | ({"payload"} if isinstance(out.get("payload"), dict)
                                     else set())
    rest = {k: v for k, v in out.items() if k not in done}
    clean = _redact_walk(rest, set())
    if "source" in out:
        source = out["source"]
        clean["source"] = _scrub_source(source, set()) if isinstance(source, dict) \
            else _redact_walk(source, set())
    if out.get("event_id") is not None:
        eid = out["event_id"]
        clean["event_id"] = eid if usable_id(eid) else uuid.uuid4().hex
    if all(k in out and out[k] == v for k, v in clean.items()):
        return out
    return {**{k: v for k, v in out.items() if k not in rest}, **clean}


def _audit_main(argv: list[str] | None = None) -> int:
    """Audit one captured day: re-run the egress check over every event to
    prove nothing in the store would leak if sent to a model, and inventory what the
    store actually holds — key names and frequencies, never values.

    A captured day is named by the path of its old day file, whether or not there is one:
    its records in the database beside that folder are checked as well. Nothing captured is
    printed, leaks included: a finding says where it is, not what it says.

        python -m throughlog.privacy.gate --audit data/events_replay/20260506.jsonl

    The inventory is the half that answers "what is collected?", which the leak check
    never could. Derived from the store rather than from the schema on purpose: a
    schema-derived list agrees with the documentation by construction, so it would
    catch neither a key the gate failed to strip nor one the docs promise and nothing
    ever emits.
    """
    import argparse
    import json
    from throughlog import schema
    from throughlog.privacy import inventory as inv_mod
    from throughlog.privacy import redactors

    from pathlib import Path
    from throughlog.store import Captured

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
                    help="a captured day (data/events/YYYYMMDD.jsonl, also when it is "
                         "only in the database) or a JSONL file of events")
    ap.add_argument("--show", type=int, default=5, help="say where the first N leaks are")
    ap.add_argument("--no-inventory", action="store_true",
                    help="skip the what-is-collected inventory")
    args = ap.parse_args(argv)

    day = Path(args.audit)
    with Captured(day.parent) as captured:
        in_database = captured.texts(day)
        try:
            events, _ = captured.read(day)
        except OSError:
            print(f"Nothing could be read for {day.name}.")
            if captured.problem:
                print(captured.problem)
            return 2
        problem = captured.problem
    lines = list(iter_lines(day.read_bytes())) if day.exists() else []

    leaks = shown = damaged = 0
    leak_types: dict[str, int] = {}
    red_hist: dict[str, int] = {}
    raw_keys: dict[str, int] = {}

    def _check(where: str, text: str, ev: dict | None) -> None:
        nonlocal leaks, shown
        payload = (ev or {}).get("payload")
        fields: list[str] = []
        if ev is None or not isinstance(payload, dict):
            found = _residual(text)
        else:
            # diff_ref is a content-address (sha256), not content — exclude it.
            payload = {k: v for k, v in payload.items() if k != "diff_ref"}
            found = _residual(json.dumps(payload, ensure_ascii=False))
            if found:
                # A field name is only repeated when it is one of ours: a sender chooses
                # the keys of a report, and its id.
                fields = sorted({k if k in inv_mod.KEY_MEANING else "another field"
                                 for k, v in payload.items()
                                 if _residual(json.dumps({k: v}, ensure_ascii=False))})
        if not found:
            return
        leaks += 1
        for t in found:
            leak_types[t] = leak_types.get(t, 0) + 1
        if shown < args.show:
            print(f"LEAK {where}: {found}" + (f" in {', '.join(fields)}" if fields else ""))
            shown += 1

    def _kind(ev: dict) -> str:
        return ev["type"] if ev.get("type") in schema.EVENT_TYPES else "event"

    for n, (raw, ev) in enumerate(lines, 1):
        if ev is None:
            # Unreadable as an event, still readable as text by whoever opens the
            # file, so it is scanned like everything else.
            damaged += 1
            _check(f"damaged line {n}", raw.decode("utf-8", errors="replace"), None)
            continue
        _check(f"line {n} ({_kind(ev)})", "", ev)
        for r in (ev.get("privacy") or {}).get("redactions", []):
            red_hist[r] = red_hist.get(r, 0) + 1
        for key in set(inv_mod.SHOULD_NEVER_PERSIST) & set(ev.get("payload") or {}):
            raw_keys[key] = raw_keys.get(key, 0) + 1
    for n, (text, ev) in enumerate(in_database, 1):
        _check(f"database record {n}" + (f" ({_kind(ev)})" if ev else ""), text, ev)

    inv = inv_mod.observe(events)
    for key, n in raw_keys.items():       # a stretch of saves shows only its last save's
        inv.unexpected[key] = max(n, inv.unexpected.get(key, 0))
    total = inv.events
    print(f"audited events     : {total}")
    if damaged:
        print(f"damaged lines      : {damaged} (scanned as plain text)")
    if in_database:
        print(f"database records   : {len(in_database)} (the same day, checked as well)")
    print(f"redaction histogram: {red_hist}")
    print(f"egress leaks found : {leaks}  {leak_types}")
    if not args.no_inventory:
        print(inv_mod.render_text(inv))
    if problem:
        print(f"RESULT: INCOMPLETE - {problem}")
        return 1 if leaks else 2
    print("RESULT: " + ("CLEAN - nothing in the store would leave the machine"
                         if leaks == 0 else "LEAKS PRESENT - gate bug"))
    return 0 if leaks == 0 else 1


if __name__ == "__main__":
    import sys
    sys.exit(_audit_main())
