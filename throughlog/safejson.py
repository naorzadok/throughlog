"""Read and save the user's JSON settings files without ever losing them.

Every settings writer here is read-modify-write, and each used to read a file it
could not parse as *empty* and then save over it. One stray comma in a hand-edited
``projects.json`` and the next click in the dashboard replaced the whole registry
with a single project; the same path could wipe Claude Code's own settings file,
which is not even ours.

So "missing" and "unreadable" are two different answers. Missing (``None``) means
start new. Unreadable raises :class:`UnreadableFile`, whose message names the file,
and the caller writes nothing. It is a ``ValueError`` because that is what the
dashboard already renders as a refused edit, and what a caller tolerant of bad JSON
already catches.

A leaf module: it imports nothing from the package.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any


class UnreadableFile(ValueError):
    """The file exists but its content cannot be used, so it must not be replaced."""

    def __init__(self, path: str | Path, reason: str) -> None:
        self.path = Path(path)
        super().__init__(f"{self.path} could not be read ({reason}). "
                         "It was left unchanged. Fix the file, then try again.")


def read_object(path: str | Path) -> dict[str, Any] | None:
    """The JSON object in ``path``, or ``None`` when there is no such file."""
    p = Path(path)
    try:
        # -sig: Notepad and PowerShell 5.1 save a byte-order mark; that is not damage.
        data = json.loads(p.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return None
    except json.JSONDecodeError as exc:
        raise UnreadableFile(p, f"invalid JSON at line {exc.lineno}") from exc
    except UnicodeDecodeError as exc:
        raise UnreadableFile(p, "it is not valid UTF-8 text") from exc
    except RecursionError as exc:
        raise UnreadableFile(p, "it is nested too deeply") from exc
    except OSError as exc:
        raise UnreadableFile(p, exc.strerror or type(exc).__name__) from exc
    if not isinstance(data, dict):
        raise UnreadableFile(p, "it does not contain a JSON object")
    return data


def read_projects(path: str | Path) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """``(whole file, its projects)``; both empty when the file is missing.

    A file without its ``projects`` list is damaged, not empty: "no projects" makes every
    window title one outside a project, and those are deleted. An empty list does mean none."""
    data = read_object(path)
    if data is None:
        return {}, []
    projects = data.get("projects")
    if not isinstance(projects, list) or not all(isinstance(p, dict) for p in projects):
        raise UnreadableFile(path, '"projects" is not a list of projects')
    return data, projects


def write_atomic(path: str | Path, data: dict[str, Any]) -> None:
    """Save through a temporary file, so a crash leaves the old file or the new one."""
    p = Path(os.path.realpath(path))      # a symlinked settings file stays a symlink
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(json.dumps(data, indent=2, ensure_ascii=False) + "\n")
        f.flush()
        os.fsync(f.fileno())
    tmp.replace(p)
