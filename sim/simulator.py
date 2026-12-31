"""Scenario simulator — replays declarative case-matrix scenarios through the
REAL bus (gate + persistence) and asserts the expected outcome.

Each scenario file in sim/scenarios/*.json is one case-matrix row. Run:

    python -m sim.simulator --all
    python -m sim.simulator --scenario sim/scenarios/m1_allowlist_drop.json
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from throughlog.schema import NormalizedEvent          # noqa: E402
from throughlog.privacy.allowlist import Allowlist      # noqa: E402
from throughlog.bus import EventBus                      # noqa: E402
from throughlog.store import (                      # noqa: E402
    DB_NAME, Captured, Database, waiting_beside,
)
from throughlog.sources.os_focus import (                # noqa: E402
    FocusSessionizer, FocusSample, Window,
)
from throughlog.sources.proc_monitor import (             # noqa: E402
    LongRunTracker, ProcSample, Proc,
)
from throughlog.sources.fs_git import (                    # noqa: E402
    FileChurnFilter, RawFsEvent, ActorConfig, make_git_commit,
)
from throughlog.sources.agent_ingest import (              # noqa: E402
    ingest_report, AgentIngestConfig,
)
from throughlog.sources.intent_bridge import (             # noqa: E402
    make_narration,
)
from throughlog.timeline import reconcile, save_count      # noqa: E402

SCENARIO_DIR = Path(__file__).resolve().parent / "scenarios"

# Keys under scenario["focus"] that configure the sessionizer (the rest is "ticks").
_FOCUS_CFG_KEYS = ("anchor_timeout_sec", "idle_threshold_sec", "kps_threshold",
                   "periodic_flush_sec", "deep_work_min_sec", "mouse_active_min")
# Keys under scenario["processes"] that configure the LONG_RUN tracker.
_PROC_CFG_KEYS = ("cpu_threshold", "long_run_min_sec")
# Keys under scenario["filesystem"] that configure the churn filter.
_FS_CFG_KEYS = ("coalesce_sec", "burst_window_sec", "burst_threshold")


def _run_focus(focus: dict, bus: EventBus) -> None:
    """Drive declarative focus ticks through the real sessionizer into the bus,
    exactly as the live capture loop would."""
    cfg = {k: focus[k] for k in _FOCUS_CFG_KEYS if k in focus}
    sessionizer = FocusSessionizer(**cfg)
    for tick in focus.get("ticks", []):
        win = tick.get("window")
        sample = FocusSample(
            ts=tick["ts"],
            window=Window(**win) if win else None,
            idle_seconds=tick.get("idle_seconds", 0.0),
            keys=tick.get("keys", 0),
            mouse=tick.get("mouse", 0),
            saves=tick.get("saves", 0),
            uia_value=tick.get("uia_value", ""),
            cmdline=tick.get("cmdline", ""),
            cwd=tick.get("cwd", ""),
            saved_artifact=tick.get("saved_artifact", ""),
            narration=tick.get("narration", ""),
        )
        for ev in sessionizer.feed(sample):
            bus.emit(ev)
    for ev in sessionizer.close():
        bus.emit(ev)


def _run_processes(spec: dict, bus: EventBus) -> None:
    """Drive declarative process scans through the real LongRunTracker into the bus."""
    cfg = {k: spec[k] for k in _PROC_CFG_KEYS if k in spec}
    tracker = LongRunTracker(**cfg)
    for tick in spec.get("ticks", []):
        sample = ProcSample(
            ts=tick["ts"],
            procs=[Proc(**p) for p in tick.get("procs", [])],
            human_present=tick.get("human_present", False),
        )
        for ev in tracker.feed(sample):
            bus.emit(ev)
    for ev in tracker.close():
        bus.emit(ev)


def _run_filesystem(spec: dict, bus: EventBus) -> None:
    """Drive raw fs events through the churn filter and git commits through the
    actor classifier into the bus. A scenario may attach an inline ``diff`` (and a
    commit ``body``/``diffstat``) so the real gate exercises diff capture end-to-end
    — no git binary needed."""
    cfg = {k: spec[k] for k in _FS_CFG_KEYS if k in spec}
    actor_cfg = ActorConfig(**{k: tuple(v) for k, v in spec.get("actor", {}).items()})
    # Declarative stand-in for the live `os.path.exists`: a scenario lists the paths
    # that are still on disk, so delete-vs-overwrite is exercised without a real FS.
    # Absent -> None, i.e. actions are reported exactly as the scenario states them.
    exists_fn = None
    if "existing_paths" in spec:
        existing = set(spec["existing_paths"])
        exists_fn = lambda p: p in existing            # noqa: E731
    # Declarative stand-in for `git check-ignore`, in the same spirit: the scenario
    # states what the repo's .gitignore would say, so the real oracle's *caching and
    # directory-first* logic runs without a git binary or a repo on disk. Absent ->
    # None, i.e. nothing is ever marked and the payload is what it always was.
    generated_fn = None
    if "gitignored_paths" in spec:
        ignored = set(spec["gitignored_paths"])
        from throughlog.generated import GitIgnoreOracle
        generated_fn = GitIgnoreOracle(
            repo_fn=lambda p: spec.get("repo") or None,
            check=lambda repo, path: path.replace("\\", "/") in ignored)
    churn = FileChurnFilter(actor_config=actor_cfg, exists_fn=exists_fn,
                            generated_fn=generated_fn, **cfg)
    for ev in spec.get("events", []):
        if ev.get("kind") == "git_commit":
            commit = make_git_commit(
                repo=ev["repo"], author=ev.get("author", ""),
                message=ev.get("message", ""), ts=ev["ts"],
                files=ev.get("files"), actor_config=actor_cfg)
            for k in ("diff", "body", "diffstat"):
                if k in ev:
                    commit.payload[k] = ev[k]
            bus.emit(commit)
        else:
            raw = RawFsEvent(ts=ev["ts"], path=ev["path"],
                             action=ev.get("action", "modified"),
                             author=ev.get("author", ""),
                             human_active=ev.get("human_active", False),
                             dest_path=ev.get("dest_path", ""))
            for out in churn.feed(raw):
                if "diff" in ev:
                    out.payload["diff"] = ev["diff"]
                bus.emit(out)


def _run_git_watch(spec: dict, bus: EventBus) -> None:
    """Drive the LIVE commit watcher's poll through the real bus.

    Uses the adapter's own ``poll_commits_once`` — parse, build, emit — with only
    ``git`` itself replaced by a canned runner. The point of the row is what a
    *watched* commit persists as, so everything between the log text and the gate
    has to be the real code; re-testing subprocess plumbing is not."""
    from throughlog.gitlog import _FLD, _REC
    from throughlog.sources.fs_git import CommitTracker, poll_commits_once

    log = "".join(
        _REC + _FLD.join([c["sha"], c.get("author", ""), c.get("email", ""),
                          c.get("ts", ""), c.get("subject", "")])
        + ("\n" + "\n".join(c.get("files", [])) if c.get("files") else "")
        for c in spec.get("commits", []))

    def runner(argv: list[str]) -> str:
        if "log" in argv:
            return log
        if "--format=%b" in argv:
            return spec.get("body", "")
        if "--stat" in argv:
            return spec.get("diffstat", "")
        if "--patch" in argv:
            return spec.get("diff", "")
        return ""

    repos = spec.get("repos", [])
    tracker = CommitTracker()
    # Bootstrapped on purpose: first sight of a repo imports nothing, so a scenario
    # that skipped this would assert on an empty log and pass for the wrong reason.
    for r in repos:
        tracker.bootstrap(r, spec.get("since", "2026-06-21T00:00:00+03:00"))
    poll_commits_once(bus, repos, tracker, policy=bus.diff_policy, runner=runner,
                      now=spec.get("now", "2026-06-21T23:59:00+03:00"))


def _run_shell(spec: dict, bus: EventBus) -> None:
    """Drive the terminal adapter's pure core through the real bus.

    The rows here declare *ticks* — what was running when — rather than commands,
    because that is the thing the adapter actually observes and the thing that
    decides whether a command was seen at all. The live driver is skipped for the
    usual reason: it reads psutil, and re-testing psutil proves nothing."""
    from throughlog.sources.shell import CommandTracker, ProcTick, ShellProc

    tracker = CommandTracker(coalesce_sec=spec.get("coalesce_sec", 120.0))
    for tick in spec.get("ticks", []):
        procs = [ShellProc(pid=p.get("pid", 0), parent=p.get("parent", "powershell.exe"),
                           cmdline=p.get("cmd", ""), cwd=p.get("cwd", ""),
                           started=p.get("started", tick.get("ts", "")),
                           argv=tuple(p.get("argv", ()) or ()))
                 for p in tick.get("procs", [])]
        for ev in tracker.feed(ProcTick(ts=tick.get("ts", ""), procs=procs)):
            bus.emit(ev)
    # Capture always stops eventually; whatever was still running is emitted then.
    for ev in tracker.close():
        bus.emit(ev)


def _run_agents(spec: dict, bus: EventBus) -> None:
    """Ingest declarative agent reports (validate -> trust) into the bus.

    ``first_party`` (default false) picks the transport: false is the network path
    (anything untrusted), true is the local drop folder. It is a property of the
    *row*, never of a report, which is what makes the pair of scenarios meaningful —
    the same report over the two transports must land differently.
    """
    cfg = AgentIngestConfig(
        trusted_identities=tuple(spec.get("trusted_identities", [])),
        future_tolerance_sec=spec.get("future_tolerance_sec", 120.0),
    )
    now = spec.get("now")
    first_party = bool(spec.get("first_party", False))
    for raw in spec.get("reports", []):
        bus.emit(ingest_report(raw, now=now, cfg=cfg, first_party=first_party))


def _run_narration(spec: dict, bus: EventBus) -> None:
    """Emit human narration notes (whisper floor) through the gate into the bus."""
    for note in spec.get("notes", []):
        bus.emit(make_narration(note["text"], note["ts"]))


def _run_clipboard(spec: dict, bus: EventBus) -> None:
    """Offer stored-style clipboard events to the gate, which refuses them all."""
    for clip in spec.get("captures", []):
        bus.emit(NormalizedEvent.from_dict({
            "type": "CLIPBOARD", "ts_wall": clip["ts"],
            "source": {"adapter": "clipboard", "identity": "dev", "kind": "human"},
            "payload": {"preview": clip["text"]}}))


def run_scenario(scn: dict) -> tuple[bool, list[str]]:
    """Run one scenario dict. Returns (passed, failure_messages)."""
    from throughlog.privacy.app_policy import AppPolicy, DEFAULT_APP_POLICY, resolve_denylist
    from throughlog.privacy.diff_policy import DiffPolicy

    msgs: list[str] = []
    from throughlog.categorize import title_rule

    allow = Allowlist(scn.get("allowlist", []), scn.get("remotes", []))
    out = Path(tempfile.mkdtemp(prefix="sal_sim_"))
    try:
        if scn.get("database") == "damaged":        # until capture has stopped
            (out / DB_NAME).write_bytes(b"not a database" * 100)
        diff_policy = DiffPolicy(**scn.get("diff_policy", {}))
        # Resolved the same way `config.app_policy_from` does, so a scenario that only
        # says `{"enabled": true}` exercises the *shipped* denylist rather than a
        # hand-written copy of it — the list itself is what needs proving.
        ap_spec = scn.get("app_policy")
        if ap_spec is None:
            app_policy = DEFAULT_APP_POLICY
        else:
            procs, titles = resolve_denylist(ap_spec.get("denylist", []))
            app_policy = AppPolicy(enabled=bool(ap_spec.get("enabled", True)),
                                   processes=procs, titles=titles)
        bus = EventBus(out / "events", allow, diff_policy=diff_policy,
                       app_policy=app_policy, store=Database(out / DB_NAME))
        if scn.get("privacy_mode"):
            inside = title_rule(scn.get("projects", []))
            bus.title_rule = lambda: inside
        for raw in scn.get("events", []):
            rec = dict(raw)
            rec.setdefault("schema_version", 2)
            bus.emit(NormalizedEvent.from_dict(rec))
        if "focus" in scn:
            _run_focus(scn["focus"], bus)
        if "processes" in scn:
            _run_processes(scn["processes"], bus)
        if "filesystem" in scn:
            _run_filesystem(scn["filesystem"], bus)
        if "git_watch" in scn:
            _run_git_watch(scn["git_watch"], bus)
        if "shell" in scn:
            _run_shell(scn["shell"], bus)
        if "agents" in scn:
            _run_agents(scn["agents"], bus)
        if "narration" in scn:
            _run_narration(scn["narration"], bus)
        if "clipboard" in scn:
            _run_clipboard(scn["clipboard"], bus)
        bus.close()

        persisted: list[dict] = []
        text = ""
        if scn.get("database") == "damaged":
            text = waiting_beside(out / DB_NAME).path.read_text(encoding="utf-8")
            (out / DB_NAME).unlink()
            with Database(out / DB_NAME) as db:
                if problem := db.drain():
                    return False, [problem]
        with Captured(out / "events") as captured:
            for day in captured.paths():
                persisted.extend(captured.read(day)[0])
                # Everything stored, not only what a reader shows: a leak is a leak in a
                # record nobody displays, too.
                text += "".join(record + "\n" for record, _ in captured.texts(day))
            if captured.problem:
                return False, [captured.problem]
        for f in sorted((out / "events").glob("*.jsonl")):
            text += f.read_text(encoding="utf-8")
        text += "".join(json.dumps(ev, ensure_ascii=False) + "\n"
                        for ev in persisted)

        return _check(scn.get("expect", {}), bus, persisted, text, msgs), msgs
    finally:
        shutil.rmtree(out, ignore_errors=True)


def _stands_for(ev: dict) -> int:
    """How many captured events this one is: saves of a file come back joined."""
    return save_count(ev.get("payload") or {}) if ev.get("type") == "FILE_CHANGE" else 1


def _check(expect: dict, bus: EventBus, persisted: list[dict], text: str,
           msgs: list[str]) -> bool:
    ok = True

    if "written" in expect and bus.written != expect["written"]:
        ok = False
        msgs.append(f"written={bus.written}, expected {expect['written']}")

    for reason, count in expect.get("dropped", {}).items():
        if bus.dropped.get(reason, 0) != count:
            ok = False
            msgs.append(f"dropped[{reason}]={bus.dropped.get(reason, 0)}, expected {count}")

    for sub in expect.get("persisted_present", []):
        if sub not in text:
            ok = False
            msgs.append(f"expected substring missing from output: {sub!r}")

    for sub in expect.get("persisted_absent", []):
        if sub in text:
            ok = False
            msgs.append(f"LEAK — substring present in output: {sub!r}")

    if "redactions_any" in expect:
        seen: set[str] = set()
        for ev in persisted:
            seen.update((ev.get("privacy") or {}).get("redactions", []))
        for r in expect["redactions_any"]:
            if r not in seen:
                ok = False
                msgs.append(f"redaction {r!r} not recorded (saw {sorted(seen)})")

    if "event_types" in expect:
        counts: dict[str, int] = {}
        for ev in persisted:
            t = ev.get("type", "?")
            counts[t] = counts.get(t, 0) + _stands_for(ev)
        for t, n in expect["event_types"].items():
            if counts.get(t, 0) != n:
                ok = False
                msgs.append(f"event_types[{t}]={counts.get(t, 0)}, expected {n} (saw {counts})")

    if "actor_counts" in expect:
        actors: dict[str, int] = {}
        for ev in persisted:
            p = ev.get("payload") or {}
            if (a := p.get("actor")) is not None:
                actors[a] = actors.get(a, 0) + _stands_for(ev)
        for a, n in expect["actor_counts"].items():
            if actors.get(a, 0) != n:
                ok = False
                msgs.append(f"actor_counts[{a}]={actors.get(a, 0)}, expected {n} (saw {actors})")

    if "action_counts" in expect:
        actions: dict[str, int] = {}
        for ev in persisted:
            p = ev.get("payload") or {}
            if p.get("action") is not None:
                for a, n in (p.get("actions") or {p["action"]: 1}).items():
                    actions[a] = actions.get(a, 0) + n
        for a, n in expect["action_counts"].items():
            if actions.get(a, 0) != n:
                ok = False
                msgs.append(f"action_counts[{a}]={actions.get(a, 0)}, expected {n} (saw {actions})")

    if "trust_counts" in expect:
        trust: dict[str, int] = {}
        for ev in persisted:
            t = ev.get("trust", "validated")
            trust[t] = trust.get(t, 0) + _stands_for(ev)
        for t, n in expect["trust_counts"].items():
            if trust.get(t, 0) != n:
                ok = False
                msgs.append(f"trust_counts[{t}]={trust.get(t, 0)}, expected {n} (saw {trust})")

    if "timeline_order" in expect:
        # Reconcile the persisted log and check the real order by a payload tag.
        spec = expect["timeline_order"]
        key, want = spec["key"], spec["values"]
        got = [(ev.get("payload") or {}).get(key) for ev in reconcile(persisted)]
        got = [g for g in got if g is not None]
        if got != want:
            ok = False
            msgs.append(f"timeline_order by {key!r}: got {got}, expected {want}")

    return ok


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--all", action="store_true", help="run every scenario")
    ap.add_argument("--scenario", help="run a single scenario file")
    args = ap.parse_args(argv)

    if args.scenario:
        files = [Path(args.scenario)]
    else:
        files = sorted(SCENARIO_DIR.glob("*.json"))

    passed = 0
    for f in files:
        scn = json.loads(Path(f).read_text(encoding="utf-8"))
        ok, msgs = run_scenario(scn)
        passed += ok
        print(f"[{'PASS' if ok else 'FAIL'}] {scn.get('name', f.stem)}")
        for m in msgs:
            print(f"         - {m}")

    print(f"\n{passed}/{len(files)} scenarios passed")
    return 0 if passed == len(files) else 1


if __name__ == "__main__":
    sys.exit(main())
