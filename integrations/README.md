# ThroughLog agent integrations — the journal + audit trail for your AI agents

Any agent on this machine can write itself into your work journal by leaving one
JSON file in a folder. This is the wedge: **add one hook and your AI tools record what
they did**, trust-classified and attributed to the right project, in the same
private journal as your own work.

Everything here is a thin wrapper over the one contract below: a JSON file in the
drop folder (`data/agent_drop/`), which `tl capture` watches. ThroughLog opens no
network address for reports.

## The report contract

Write a JSON object (schema v2) to a `.json` file. Minimum viable report:

```json
{
  "schema_version": 2,
  "type": "AGENT_REPORT",
  "source": { "kind": "agent", "adapter": "claude-code", "identity": "agent:claude-code" },
  "ts_wall": "2026-06-24T15:04:05+03:00",
  "payload": { "summary": "refactored the parser; tests green", "repo": "C:/work/app" }
}
```

- **`payload.summary`** is what lands in the journal.
- **`payload.repo`** (the project folder, or a git remote like `github.com/me/app`)
  says where the work happened. **It must belong to a tracked project**: a report from
  any other folder is deleted and nothing about it is stored. Without `repo`, a full
  path in **`payload.files`** inside a tracked folder also counts.
- `repo` and `files` drive project attribution — the same deterministic signal
  stack as every other source. `payload.project_hint` adds a keyword signal.
- ThroughLog **decides trust** (you can't self-certify): a malformed report is
  rejected as an audit stub, a well-formed but suspicious one is demoted to
  `low_trust`, and `recv_ts` is stamped at intake so a late/out-of-order report
  still lands at its real time on the timeline. A report from a tracked project
  is **never dropped**.

## Where the file goes

Reports go into `agent_drop/` inside the data folder (`paths.data_dir` in
`config.json` moves both together), which is the folder `tl capture` watches. A
report waits there when capture isn't running.

## Clients

- **Python** — `throughlog.agent_sdk`:
  ```python
  from throughlog.agent_sdk import AgentReporter
  AgentReporter(identity="agent:ci").report(
      "deployed v1.2.3", repo="github.com/me/app", status="success")
  ```
  or as a CLI (used by hooks): `python -m throughlog.agent_sdk --summary "did X" --repo ...`.
- **Anything else** — write the JSON above to a new file in the drop folder. Write
  it under another name first and rename it to `.json`, so capture never reads half
  a file.

## Drop-in hooks

The fastest way to install either hook is the built-in installer — it safely
merges into whatever's already in the settings file (never clobbers unrelated
hooks) and is idempotent (re-running replaces a stale path instead of
duplicating):

```bash
python -m throughlog.cli hook enable claude-code   # -> ~/.claude/settings.json
python -m throughlog.cli hook enable cursor        # -> ~/.cursor/hooks.json
python -m throughlog.cli hook status  claude-code|cursor
python -m throughlog.cli hook disable claude-code|cursor
# --scope project installs into ./.claude/ or ./.cursor/ instead of the user config
```

- **Claude Code** — [`claude_code/tl_hook.py`](claude_code/tl_hook.py). Reads the
  hook payload on stdin and writes an `AGENT_REPORT`. It **never blocks Claude Code**
  (always exits 0). What `tl hook enable claude-code` writes to `settings.json`
  (or wire it in by hand):
  ```json
  {
    "hooks": {
      "PostToolUse": [
        { "matcher": "Edit|Write|MultiEdit",
          "hooks": [ { "type": "command",
            "command": "python /ABS/PATH/throughlog/integrations/claude_code/tl_hook.py" } ] }
      ],
      "Stop": [
        { "hooks": [ { "type": "command",
          "command": "python /ABS/PATH/throughlog/integrations/claude_code/tl_hook.py" } ] }
      ]
    }
  }
  ```
- **Cursor** — [`cursor/tl_hook.py`](cursor/tl_hook.py). Same contract, adapted to
  Cursor's [hooks](https://cursor.com/docs/hooks) payload (`afterFileEdit`,
  `stop`). What `tl hook enable cursor` writes to `hooks.json`:
  ```json
  {
    "version": 1,
    "hooks": {
      "afterFileEdit": [
        { "command": "python /ABS/PATH/throughlog/integrations/cursor/tl_hook.py" }
      ],
      "stop": [
        { "command": "python /ABS/PATH/throughlog/integrations/cursor/tl_hook.py" }
      ]
    }
  }
  ```
Not covered yet: **Aider** has no hook/webhook mechanism, but its auto-commits
are already captured by the existing deterministic git-commit watcher; **Antigravity**
has a hooks system but is new enough that its payload shape isn't build-worthy yet.

## Verify it end-to-end

```bash
# 1) start capture (watches the drop folder)
python -m throughlog.cli capture

# 2) from anywhere on this machine, write a report
python -m throughlog.agent_sdk --summary "smoke from the SDK" --repo "$(pwd)"

# 3) synthesize + view — the agent report appears in the journal/timeline
python -m throughlog.cli synthesize
python -m throughlog.cli serve
```
