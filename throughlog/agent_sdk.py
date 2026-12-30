"""ThroughLog agent SDK: let any agent on this machine write itself into the journal.

A small, dependency-free client that builds a schema-v2 ``AGENT_REPORT`` and
leaves it in the local report folder that ``tl capture`` watches. Capture checks
it and passes it through the privacy gate like every other event.

    from throughlog.agent_sdk import AgentReporter

    AgentReporter(identity="agent:claude-code").report(
        summary="refactored the parser; all tests green",
        repo="C:/work/throughlog",      # default: the current folder
        files=["throughlog/categorize.py"], tool="claude-code")

There is deliberately no network transport. A folder on this machine is something
only this user's programs can write to, while anything able to open a socket could
post to an address. It also works when capture is not running: the report waits.

  * ``build_report(...)`` is a pure builder for the dict ``schema.validate`` accepts.
  * ``AgentReporter.send(report)`` writes it and never raises, because an agent's
    main job must not fail when the journal does.

A report is stored only when it comes from a folder of a tracked project, so one that
names no folder is sent with the folder the agent runs in.

No LLM. Standard library only.
"""

from __future__ import annotations

import json
import os
import uuid
from pathlib import Path
from typing import Any

from throughlog.schema import AGENT_REPORT, SCHEMA_VERSION, now_iso


# --------------------------------------------------------------------------- #
# Pure report builder
# --------------------------------------------------------------------------- #
def build_report(*, summary: str, identity: str, tool: str = "",
                 project: str | None = None, repo: str | None = None,
                 files: list[str] | None = None, status: str = "",
                 session_id: str = "", ts_wall: str | None = None,
                 event_type: str = AGENT_REPORT,
                 extra: dict[str, Any] | None = None) -> dict[str, Any]:
    """Build the report dict an agent submits. ``repo``/``files`` drive project
    attribution (path + git-remote signals); ``summary``/``project`` drive keyword
    signals; the prose is what lands in the journal. Always schema-valid."""
    payload: dict[str, Any] = {"summary": str(summary), "tool": tool}
    if files:
        payload["files"] = [str(f) for f in files]
    if repo:
        payload["repo"] = str(repo)
    if project:
        payload["project_hint"] = str(project)
    if status:
        payload["status"] = str(status)
    if extra:
        payload.update(extra)
    return {
        "schema_version": SCHEMA_VERSION,
        "type": event_type,
        "source": {
            "kind": "agent",
            "adapter": tool or "agent_sdk",
            "identity": identity,
            "session_id": session_id,
        },
        "ts_wall": ts_wall or now_iso(),
        "payload": payload,
    }


# --------------------------------------------------------------------------- #
# Result
# --------------------------------------------------------------------------- #
class SendResult:
    """Outcome of a send. ``ok`` means the report is in the folder, not that it has
    been ingested yet."""

    def __init__(self, *, ok: bool, path: str | None = None, error: str = "") -> None:
        self.ok = ok
        self.path = path
        self.error = error

    def __repr__(self) -> str:
        return f"SendResult(ok={self.ok}" + (f", error={self.error!r})" if self.error else ")")


# --------------------------------------------------------------------------- #
# Reporter
# --------------------------------------------------------------------------- #
def default_drop_dir() -> Path:
    """The folder ``tl capture`` watches."""
    from throughlog import config as cfgmod
    return cfgmod.agent_drop_dir()


class AgentReporter:
    """Build agent reports and leave them in the local report folder."""

    def __init__(self, *, identity: str, tool: str = "", session_id: str = "",
                 drop_dir: str | Path | None = None) -> None:
        self.identity = identity
        self.tool = tool
        self.session_id = session_id
        self.drop_dir = Path(drop_dir) if drop_dir else default_drop_dir()

    def report(self, summary: str, **kw: Any) -> SendResult:
        """Build a report from the given fields and send it."""
        if not kw.get("repo") and not any(os.path.isabs(str(f)) for f in kw.get("files") or []):
            kw["repo"] = os.getcwd()
        report = build_report(
            summary=summary, identity=self.identity,
            tool=kw.pop("tool", self.tool),
            session_id=kw.pop("session_id", self.session_id), **kw)
        return self.send(report)

    def send(self, report: dict[str, Any]) -> SendResult:
        """Write ``report`` to the folder. Never raises."""
        name = f"{now_iso().replace(':', '').replace('+', 'p')}_{uuid.uuid4().hex[:8]}"
        tmp = self.drop_dir / f"{name}.tmp"
        try:
            self.drop_dir.mkdir(parents=True, exist_ok=True)
            # The watcher only reads *.json, so it can never pick up half a file.
            tmp.write_text(json.dumps(report, ensure_ascii=False), encoding="utf-8")
            path = tmp.with_suffix(".json")
            os.replace(tmp, path)
            return SendResult(ok=True, path=str(path))
        except (OSError, TypeError, ValueError) as exc:
            return SendResult(ok=False, error=f"{type(exc).__name__}: {exc}")


# --------------------------------------------------------------------------- #
# CLI — used by the drop-in hooks (and handy for a manual report)
#   python -m throughlog.agent_sdk --summary "did X" --identity agent:ci --repo ...
# --------------------------------------------------------------------------- #
def main(argv: list[str] | None = None) -> int:
    import argparse
    import sys

    ap = argparse.ArgumentParser(
        prog="tl-report", description="Leave an agent report in ThroughLog's local report folder.")
    ap.add_argument("--summary", required=True, help="what the agent did (lands in the journal)")
    ap.add_argument("--identity", default="agent:unknown",
                    help="agent identity, e.g. agent:claude-code or agent:ci")
    ap.add_argument("--tool", default="", help="tool name, e.g. claude-code / cursor / ci")
    ap.add_argument("--project", default=None, help="project hint (keyword signal)")
    ap.add_argument("--repo", default=None, help="repo path or git remote (attribution)")
    ap.add_argument("--file", action="append", dest="files", default=None,
                    help="a file the agent touched (repeatable)")
    ap.add_argument("--status", default="", help="optional status, e.g. success/failed")
    ap.add_argument("--session", default="", help="session id to group a run")
    ap.add_argument("--drop-dir", default=None,
                    help="report folder (default: the one capture watches)")
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args(argv)

    reporter = AgentReporter(
        identity=args.identity, tool=args.tool,
        session_id=args.session, drop_dir=args.drop_dir)
    res = reporter.report(
        args.summary, project=args.project, repo=args.repo,
        files=args.files, status=args.status)
    if not args.quiet:
        print(f"[tl-report] {res}", file=sys.stderr)
    return 0 if res.ok else 1


if __name__ == "__main__":
    import sys
    sys.exit(main())
