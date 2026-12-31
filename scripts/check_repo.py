"""Fail if a tracked file holds a key, someone's home folder, or captured activity.

    python scripts/check_repo.py [folder]

This repository is public and the tool it holds records a working day, so the accident worth
guarding against is committing a piece of one. Findings name the file and line, never the value:
the output of this check ends up in a public log too.
"""
from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

_KEYS = re.compile(
    r"sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}"
    r"|\bAKIA[0-9A-Z]{16}|xox[abeprs]-[A-Za-z0-9-]{10,}|\bAIza[A-Za-z0-9_-]{30,}"
    r"|\bhf_[A-Za-z0-9]{30,}|hooks\.slack\.com/services/T[A-Za-z0-9/]{20,}")
_PEM = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----\s*(?:\\n)?\s*[A-Za-z0-9+/=]{40,}")
#: The tests need key-shaped text. Text a person typed to look like a key contains one of these;
#: a random 20-character key practically never does.
_MADE_UP = re.compile(r"1234567890|0123456789|abcdefgh|z{6,}|example|supersecret|secretkey", re.I)

_HOME = re.compile(r"(?:[A-Za-z]:[\\/]+Users[\\/]+|(?<![\w.])/(?:home|Users)/)([A-Za-z0-9_.-]+)")
#: Names the examples use, and shared folders that identify nobody.
_NOBODY = {"dev", "me", "you", "user", "username", "name", "public", "runner", "runneradmin", "..."}

_CAPTURED = re.compile(
    r"(?:^|/)(?:data|journal)/|(?:^|/)(?:config|projects)\.json$|(?:^|/)\.env$"
    r"|\.(?:jsonl|patch|db|sqlite3?|db-wal|db-shm|db\.waiting(?:\.damaged)?)$", re.I)


def check_path(path: str) -> str:
    """Why a file may not be in the repository at all, or ''."""
    return "captured data, or a personal settings file" if _CAPTURED.search(path) else ""


def check_text(text: str) -> list[tuple[int, str]]:
    """(line, what) for each key or home folder in `text`."""
    found = []
    for n, line in enumerate(text.splitlines(), 1):
        if any(not _MADE_UP.search(m.group()) for m in _KEYS.finditer(line)):
            found.append((n, "something shaped like a real key"))
        if any(m.group(1).lower() not in _NOBODY for m in _HOME.finditer(line)):
            found.append((n, "a personal home folder"))
    found += [(text.count("\n", 0, m.start()) + 1, "a private key") for m in _PEM.finditer(text)]
    return found


def check(root: Path) -> list[str]:
    listed = subprocess.run(["git", "ls-files", "-z"], cwd=root, check=True,
                            stdout=subprocess.PIPE).stdout.decode("utf-8")
    problems = []
    for name in filter(None, listed.split("\0")):
        why = check_path(name)
        if why:
            problems.append(f"{name}: {why}")
        try:
            raw = (root / name).read_bytes()
        except OSError:
            continue        # deleted in the working copy
        if b"\0" not in raw[:4096]:
            problems += [f"{name}:{n}: {what}"
                         for n, what in check_text(raw.decode("utf-8", "replace"))]
    return problems


if __name__ == "__main__":
    found = check(Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).resolve().parent.parent)
    print("\n".join(found) if found else "Nothing private found in the tracked files.")
    sys.exit(1 if found else 0)
