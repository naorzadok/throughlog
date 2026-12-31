"""How a synthesis run is *launched*, bounded, and reported on.

Three places start a run — the tray's "Synthesize now", the dashboard button, and
the in-process nightly timer — and every one of them used to do the same two
things wrong, in the same two ways, invisibly:

  * **Unbounded.** Each spawned a bare ``tl synthesize``, which globs *every*
    ``data/events/*.jsonl``. At 42 day-files that is 42 days of LLM entry calls
    on every press, so the run that was supposed to record today never finished.
  * **Silent.** All three spawn under ``pythonw.exe``, where ``sys.stdout`` is
    ``None`` and every ``print()`` is a no-op, and all three wrapped the spawn in
    ``except Exception: pass``. A button press that failed and a button press that
    succeeded were indistinguishable — and the honest answer to "why is my
    journal empty" lived nowhere on disk.

So this module owns the launch: which days a run covers (:func:`select_window`),
whether one is already going (:func:`is_running`), where its output goes
(:func:`append_log`), and what the dashboard says about it (:func:`status_line`).
The decisions are pure and the driver is thin, the repo's usual split.

**The status file is the lock.** There is no separate lockfile, because a lock
that outlives a crash is worse than no lock — the button would be dead until
someone found the file. Instead ``synth_status.json`` records ``pid`` and
``started``, and a run counts as live only while that pid is genuinely alive
*and* younger than :data:`STALE_AFTER_SEC`. A killed run therefore frees the
button on the next press, with no cleanup step anyone has to know about.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Sequence

from throughlog.proc import NO_WINDOW

#: Written under ``data/``, alongside ``daemon_status.json`` and for the same
#: reason: the dashboard and the next spawn both need to know what happened, and
#: neither of them shares memory with the process that did it.
STATUS_NAME = "synth_status.json"
LOG_NAME = "synthesize.log"

#: How much of the run log to keep. A synthesis run writes a few dozen lines, so
#: this is weeks of history; the cap exists only so an unattended daemon cannot
#: grow a file without bound.
LOG_MAX_BYTES = 256 * 1024

#: A "running" status older than this is treated as dead even if a pid with that
#: number is alive — pids are recycled, and being wrong in this direction costs a
#: duplicate run, while being wrong in the other direction disables the button
#: forever. Synthesis over the default window is minutes; six hours is generous.
STALE_AFTER_SEC = 6 * 60 * 60

#: Days covered when nothing says otherwise. The point of a default window is that
#: the *automatic* run is cheap enough to actually finish; a backfill is an
#: explicit ``--days N`` / ``--all`` / ``--date``.
DEFAULT_WINDOW_DAYS = 3
DEFAULT_CATCH_UP_DAYS = 3

_DAY_RE = re.compile(r"^\d{8}$")


# --------------------------------------------------------------------------- #
# Which days a run covers (pure)
# --------------------------------------------------------------------------- #
def window_days(config: dict[str, Any] | None = None) -> int:
    """Configured ``synthesis.run_window_days``; ``0`` means "every day on disk".

    Junk and negatives resolve to the default rather than to "all", because the
    failure mode of a typo here is the exact stall this module exists to prevent.
    """
    syn = ((config or {}).get("synthesis") or {})
    if "run_window_days" not in syn:
        return DEFAULT_WINDOW_DAYS
    try:
        n = int(syn.get("run_window_days"))
    except (TypeError, ValueError):
        return DEFAULT_WINDOW_DAYS
    return n if n >= 0 else DEFAULT_WINDOW_DAYS


def catch_up_days(config: dict[str, Any] | None = None) -> int:
    """Configured ``synthesis.catch_up_days``: how many older, unfinished days a default
    run goes back for. ``0`` turns it off; junk and negatives take the default."""
    syn = ((config or {}).get("synthesis") or {})
    try:
        n = int(syn.get("catch_up_days", DEFAULT_CATCH_UP_DAYS))
    except (TypeError, ValueError):
        return DEFAULT_CATCH_UP_DAYS
    return n if n >= 0 else DEFAULT_CATCH_UP_DAYS


def select_window(paths: Sequence[Path], days: int) -> list[Path]:
    """The most recent ``days`` captured days out of ``paths`` (all of them when ``days``
    is 0 or larger than the corpus).

    Windowing is by the ``YYYYMMDD`` *filename*, not by mtime: an old
    day file's mtime says when something last wrote to it, and a day in the database
    has none, while the name says which day the events belong to — and that is the thing a
    "last 3 days" window means. A file not named for a day is never windowed out,
    since we cannot place it in time and dropping it would silently lose a corpus
    someone pointed us at.
    """
    ordered = sorted(paths, key=lambda p: p.name)
    if days <= 0:
        return list(ordered)
    dated = [p for p in ordered if _DAY_RE.match(p.stem)]
    undated = [p for p in ordered if not _DAY_RE.match(p.stem)]
    return sorted(undated + dated[-days:], key=lambda p: p.name)


# --------------------------------------------------------------------------- #
# Status file
# --------------------------------------------------------------------------- #
def status_path(data_dir: str | Path) -> Path:
    return Path(data_dir) / STATUS_NAME


def read_status(data_dir: str | Path) -> dict[str, Any]:
    """The last recorded run state, or ``{}`` when there is none / it is unreadable.

    Unreadable is deliberately indistinguishable from absent: every caller's
    correct response to "I cannot tell what the last run did" is the same as to
    "there was no last run" — say so, and allow a new one.
    """
    try:
        data = json.loads(status_path(data_dir).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def write_status(data_dir: str | Path, **fields: Any) -> dict[str, Any]:
    """Merge ``fields`` into the status file and return the merged dict.

    Atomic tmp+``replace``, matching ``daemon_status.json``: the dashboard reads
    this file from another process and must never catch a half-written one. A
    write failure is swallowed — losing the status of a run is bad, failing the
    run because we could not describe it is worse.
    """
    merged = read_status(data_dir)
    merged.update(fields)
    p = status_path(data_dir)
    tmp = p.with_suffix(p.suffix + ".tmp")
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(merged, indent=2, ensure_ascii=False) + "\n",
                       encoding="utf-8")
        tmp.replace(p)
    except OSError:
        pass
    return merged


def _pid_alive(pid: int) -> bool:
    """Whether a process with this pid exists, WITHOUT signalling it.

    On Windows ``os.kill(pid, 0)`` does not probe — CPython maps it onto
    ``TerminateProcess`` with the signal number as the exit code, so the textbook
    POSIX liveness check *kills the process it is asking about*. That would make
    this function silently abort the very run it was checking on, so Windows goes
    through ``OpenProcess``/``GetExitCodeProcess`` instead.
    """
    if pid <= 0:
        return False
    if sys.platform == "win32":
        import ctypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        k32 = ctypes.windll.kernel32
        handle = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            if not k32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == STILL_ACTIVE
        finally:
            k32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True                      # exists, owned by someone else
    except OSError:
        return False
    return True


def is_running(status: dict[str, Any], *, now: datetime | None = None,
               alive_fn=None) -> bool:
    """Whether a run is genuinely in flight — state says so, its pid is alive, and
    it started recently enough not to be a corpse. Pure given ``alive_fn``."""
    if (status or {}).get("state") != "running":
        return False
    alive = alive_fn or _pid_alive
    try:
        pid = int(status.get("pid") or 0)
    except (TypeError, ValueError):
        pid = 0
    if pid and not alive(pid):
        return False
    started = _parse_ts(status.get("started"))
    if started is not None:
        age = ((now or datetime.now()) - started).total_seconds()
        if age > STALE_AFTER_SEC:
            return False
    return True


def _parse_ts(value: Any) -> datetime | None:
    try:
        return datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None


# --------------------------------------------------------------------------- #
# Run log
# --------------------------------------------------------------------------- #
def log_path(data_dir: str | Path) -> Path:
    return Path(data_dir) / LOG_NAME


def append_log(data_dir: str | Path, message: str) -> None:
    """Append one timestamped line to ``data/synthesize.log``.

    Independent of stdout on purpose: the spawning parents are all ``pythonw``
    processes where ``sys.stdout`` is ``None``, so this file is the only place a
    scheduled run can say what it did. Every failure is swallowed for the same
    reason ``write_status`` swallows its own.
    """
    p = log_path(data_dir)
    stamp = datetime.now().isoformat(timespec="seconds")
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        if p.exists() and p.stat().st_size > LOG_MAX_BYTES:
            tail = p.read_text(encoding="utf-8", errors="replace")[-LOG_MAX_BYTES // 2:]
            p.write_text(tail[tail.find("\n") + 1:], encoding="utf-8")
        with p.open("a", encoding="utf-8") as fh:
            fh.write(f"[{stamp}] {message}\n")
    except OSError:
        pass


# --------------------------------------------------------------------------- #
# Rendering (pure)
# --------------------------------------------------------------------------- #
def model_problems(run: Any, client: Any) -> tuple[int, str | None]:
    """``(failed model calls, last reason)`` for a finished run; ``(0, None)`` if clean.

    Two sources, because neither sees everything: the client counts calls the provider
    never answered, and only the writer knows about an answer that arrived unusable
    (empty, an echo of the prompt, a day left out). They overlap, so the larger of the
    two is reported rather than a sum that counts one failure twice. What is said of
    the store (``daystatus.SAID``) says nothing about the model."""
    from throughlog.daystatus import SAID, clean_reason
    if client is None:
        return 0, None                      # no model is a choice, not a failure
    problems = [p for p in getattr(run, "problems", None) or []
                if not any(said in p for said in SAID)]
    try:
        degraded = int(client.metrics_summary()["degraded"])
    except (AttributeError, KeyError, TypeError, ValueError):
        degraded = 0
    count = max(degraded, len(problems))
    if not count:
        return 0, None
    reason = problems[-1] if problems else next(
        (r.error for r in reversed(getattr(client, "calls", None) or [])
         if getattr(r, "error", "")), "")
    return count, clean_reason(reason) or "the model did not answer"


def status_line(status: dict[str, Any], *, now: datetime | None = None) -> str:
    """One human sentence about the last/current run, for the dashboard and the log.

    Returns ``""`` when nothing has ever run, so a first-run dashboard shows no
    stale furniture.
    """
    st = status or {}
    state = st.get("state")
    if not state:
        return ""
    when = _parse_ts(st.get("started"))
    hhmm = when.strftime("%H:%M") if when else "?"
    window = st.get("window")
    scope = f" ({window})" if window else ""
    if is_running(st, now=now):
        return f"synthesizing since {hhmm}{scope}…"
    if state == "running":
        # The state says running but the pid is gone — a kill, a reboot, a crash.
        # Say so plainly rather than showing a spinner that will never resolve.
        return f"last run started {hhmm}{scope} and did not finish"
    done = _parse_ts(st.get("finished"))
    at = done.strftime("%H:%M") if done else hhmm
    if state == "error":
        return f"last run {at} failed: {st.get('last_error') or 'unknown error'}"
    written = st.get("days_written")
    skipped = st.get("days_skipped")
    bits = []
    if isinstance(written, int):
        bits.append(f"{written} day{'s' if written != 1 else ''} written")
    facts = st.get("days_facts_only")
    if isinstance(facts, int) and facts:
        bits.append(f"{facts} saved as facts only")
    failed = st.get("days_failed")
    if isinstance(failed, int) and failed:
        bits.append(f"{failed} day{'s' if failed != 1 else ''} failed")
    if isinstance(skipped, int) and skipped:
        bits.append(f"{skipped} unchanged")
    detail = f" — {', '.join(bits)}" if bits else ""
    if state == "incomplete":
        n = st.get("failed_calls")
        calls = f"{n} failed model call{'s' if n != 1 else ''}" if n else "model calls failed"
        return (f"last run {at}{scope} incomplete{detail}{', ' if detail else ' — '}{calls}: "
                f"{st.get('last_reason') or 'unknown reason'}")
    return f"last run {at}{scope}{detail}"


# --------------------------------------------------------------------------- #
# The driver: launch a run
# --------------------------------------------------------------------------- #
def build_argv(extra: Sequence[str] | None = None) -> list[str]:
    return [sys.executable, "-m", "throughlog.cli", "synthesize", *(extra or [])]


def spawn(base_dir: str | Path, data_dir: str | Path, *,
          extra_args: Sequence[str] | None = None,
          wait: bool = False) -> tuple[bool, str]:
    """Start a synthesis run. Returns ``(started, message)``.

    Refuses while one is already in flight — the three trigger sites are all
    one-click, and stacking runs turns an expensive job into an unkillable pile of
    them. The child's stdio goes to the run log rather than being inherited,
    because inheriting ``pythonw``'s handles is what made every previous failure
    invisible; a spawn that cannot even start is *recorded*, not swallowed.
    """
    status = read_status(data_dir)
    if is_running(status):
        return False, "a synthesis run is already in progress"

    argv = build_argv(extra_args)
    started = datetime.now().isoformat(timespec="seconds")
    window = " ".join(extra_args or []) or "default window"
    append_log(data_dir, f"launch: {' '.join(argv[2:])}")
    try:
        fh = log_path(data_dir).open("a", encoding="utf-8")
    except OSError:
        fh = None
    try:
        proc = subprocess.Popen(
            argv, cwd=str(base_dir),
            stdout=fh or subprocess.DEVNULL, stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL, creationflags=NO_WINDOW)
    except Exception as exc:                     # noqa: BLE001 — recorded, not hidden
        if fh is not None:
            fh.close()
        append_log(data_dir, f"launch FAILED: {exc}")
        write_status(data_dir, state="error", started=started,
                     finished=datetime.now().isoformat(timespec="seconds"),
                     window=window, last_error=f"could not start: {exc}")
        return False, f"could not start synthesis: {exc}"

    write_status(data_dir, state="running", started=started, finished=None,
                 window=window, pid=proc.pid, last_error=None,
                 days_written=None, days_skipped=None, days_failed=None,
                 days_facts_only=None, failed_calls=None, last_reason=None)

    def _reap() -> None:
        try:
            code = proc.wait()
        finally:
            if fh is not None:
                try:
                    fh.close()
                except OSError:
                    pass
        # The child owns the success status (it knows what it wrote). The parent
        # only steps in when the child died without recording anything — a crash,
        # an OOM kill — so a run can never be left showing "running" forever.
        if code != 0:
            cur = read_status(data_dir)
            if cur.get("state") == "running" and int(cur.get("pid") or 0) == proc.pid:
                append_log(data_dir, f"run exited with code {code}")
                write_status(data_dir, state="error",
                             finished=datetime.now().isoformat(timespec="seconds"),
                             last_error=f"exited with code {code}")

    if wait:
        _reap()
    else:
        threading.Thread(target=_reap, name="tl-synth-reap", daemon=True).start()
    return True, f"synthesis started ({window})"
