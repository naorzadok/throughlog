"""Structural digest of a diff — what changed, never the code that changed.

Pure, stdlib-only, deterministic. The input is an **already-scrubbed** diff (the
output of :func:`throughlog.privacy.diff_policy.scrub_diff`), which is the whole
reason this can be on by default while ``capture_diffs`` stays opt-in: by the time
a hunk reaches here, a committed ``.env`` was already dropped by the secrets
denylist, a PEM block was already suppressed whole, every ``key=value`` secret was
already replaced with a placeholder, and the text was already size-capped. The
digest inherits all of that rather than re-deriving it.

It exists because of a real gap: the expensive scrubbing machinery bought the
*journal* nothing. Even with diffs captured, the only thing that reached the
narrative was a bare ``(+diff)`` marker — the scrubbed text lived in a sidecar
that nothing but the auditor ever read. So "changed client.py" could never become
"reworked ``_post`` and ``_targets`` in client.py", which is the difference
between a log and a record of work.

What comes out is deliberately narrow:

* **counts** — ``+N/-M`` per file, derived by counting line prefixes;
* **symbol names** — identifiers only, from git's own ``@@ ... @@`` hunk-header
  context plus definition-shaped lines. A *name*, never the line it came from;
* **kinds** — one coarse tag per file (``test``/``docs``/``config``/``deps``/``code``),
  so "spent the afternoon on tests" is legible without reading a path list.

Three properties hold and are asserted directly in the tests, because each is the
kind of thing that would silently stop being true:

1. **No input line is ever echoed.** Every emitted string is either a number, one
   of a fixed set of kind tags, or an identifier matched by a name-capturing
   group — there is no code path that copies a diff line through.
2. **Every extracted name is re-scrubbed, and a name that changes under scrubbing
   is dropped rather than emitted as a placeholder.** A "symbol" that looks
   credential-shaped is far more likely to be a token that landed in an
   identifier position than a real function called ``sk_live_...``.
3. **It never raises.** Any failure degrades to an empty digest — the same
   contract as ``scrub_diff``, and for the same reason: nothing in the privacy
   path may be able to crash the gate or drop an event.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import PurePosixPath, PureWindowsPath
from typing import Any, Iterable

from throughlog.privacy import redactors

# Caps. Generous enough that a normal commit is described in full, small enough
# that a 200-file vendored-dependency bump cannot bloat an event or a prompt.
MAX_FILES = 40
MAX_SYMBOLS_PER_FILE = 20
MAX_RENDER_SYMBOLS = 8
MAX_SYMBOL_LEN = 60
MAX_DIFF_LINES = 20000          # a scan bound; scrub_diff already caps far tighter


# --------------------------------------------------------------------------- #
# Symbol extraction
# --------------------------------------------------------------------------- #
# Each pattern captures exactly one identifier. That is the structural reason
# nothing but a name can escape: the emitted value is always ``m.group(1)``,
# never the matched line.
#
# Every keyword pattern also requires a *declaration delimiter* after the name.
# Without it, `type`, `class`, `struct`, `module` and friends are ordinary English
# words, and a docstring reading "the type that is returned" digests as a symbol
# called `that` — which is how this was actually caught, on a real commit. A
# declaration is followed by punctuation or a line end; prose is followed by
# another word.
_DELIM = r"(?=\s*(?:[:(){}<=\[]|extends\b|implements\b|$))"

_DEF_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\b(?:async\s+)?def\s+([A-Za-z_]\w*)\s*(?=\()"),            # python
    re.compile(r"\bclass\s+([A-Za-z_]\w*)" + _DELIM),                       # python/ts/java
    re.compile(r"\b(?:async\s+)?function\s*\*?\s*([A-Za-z_$][\w$]*)\s*(?=\()"),  # js/ts/php
    re.compile(r"\bfunc\s+(?:\([^)]*\)\s*)?([A-Za-z_]\w*)\s*(?=\()"),       # go (incl. methods)
    re.compile(r"\bfn\s+([A-Za-z_]\w*)\s*(?=[(<])"),                        # rust
    re.compile(r"\b(?:interface|type|struct|enum|trait|impl|module)\s+([A-Za-z_]\w*)"
               + _DELIM),
    re.compile(r"\bexport\s+(?:default\s+)?(?:const|let|var|class|function|interface|type)"
               r"\s+([A-Za-z_$][\w$]*)" + _DELIM),
    # An arrow function bound to a name is a definition in every codebase that
    # writes them; a plain `let x = 1` is not, so the `=>` is required.
    re.compile(r"\b(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*(?::[^=]+)?=\s*"
               r"(?:async\s*)?(?:\([^)]*\)|[A-Za-z_$][\w$]*)\s*=>"),
    # A module-level constant: `const X =` / `X: type =` at little or no indent.
    # The indent bound is what keeps this from naming every local variable.
    re.compile(r"^[+\-]?\s{0,4}(?:export\s+)?const\s+([A-Za-z_$][\w$]*)\s*[:=]"),
)

# Words a capture group can legitimately match but which name nothing. `impl` for
# a bare `impl Trait for X` and the JS `function (` anonymous form both land here.
_NOT_A_SYMBOL = frozenset({
    "if", "for", "in", "is", "of", "as", "or", "and", "not", "do", "else",
    "return", "self", "this", "new", "def", "class", "function", "func", "fn",
    "const", "let", "var", "export", "default", "type", "interface", "struct",
    "enum", "trait", "impl", "module", "async", "await", "true", "false", "null",
    "none", "undefined",
})


def _clean_symbol(name: str) -> str:
    """Normalize + re-scrub one extracted identifier, or return ``""`` to drop it.

    Dropping (rather than emitting ``[REDACTED:...]``) is the deliberate choice:
    a placeholder in a symbol list would be noise at best, and at worst it would
    advertise that something secret-shaped sat in an identifier position.
    """
    name = (name or "").strip()
    if len(name) < 2 or len(name) > MAX_SYMBOL_LEN:
        return ""
    if name.lower() in _NOT_A_SYMBOL:
        return ""
    cleaned, _ = redactors.scrub(name)
    return name if cleaned == name else ""


def extract_symbols(clean_hunk: str, *, limit: int = MAX_SYMBOLS_PER_FILE) -> tuple[str, ...]:
    """Identifier names defined or touched in one already-scrubbed file hunk.

    Two sources, both name-only. Git's ``@@ -a,b +c,d @@ <context>`` trailer is the
    enclosing definition git itself found, which is the single most accurate signal
    available and costs nothing. Beyond that, only *changed* lines (``+``/``-``) are
    scanned — a definition that merely sits in the context window of someone else's
    edit was not worked on, and listing it would make the digest describe the file
    instead of the change.
    """
    seen: dict[str, None] = {}
    for i, line in enumerate(clean_hunk.split("\n")):
        if i >= MAX_DIFF_LINES or len(seen) >= limit:
            break
        if line.startswith("@@"):
            trailer = line.split("@@", 2)[-1]
            body = trailer
        elif line[:1] in ("+", "-"):
            if line.startswith("+++") or line.startswith("---"):
                continue
            body = line[1:]
        else:
            continue
        if not body.strip():
            continue
        for pat in _DEF_PATTERNS:
            for m in pat.finditer(body):
                name = _clean_symbol(m.group(1))
                if name and name not in seen:
                    seen[name] = None
                    if len(seen) >= limit:
                        break
            if len(seen) >= limit:
                break
    return tuple(seen)


# --------------------------------------------------------------------------- #
# Coarse per-file kind
# --------------------------------------------------------------------------- #
_DEP_FILES = frozenset({
    "package.json", "package-lock.json", "yarn.lock", "pnpm-lock.yaml",
    "poetry.lock", "pipfile", "pipfile.lock", "go.mod", "go.sum",
    "cargo.toml", "cargo.lock", "gemfile", "gemfile.lock", "pyproject.toml",
    "setup.py", "setup.cfg", "composer.json", "composer.lock",
})
_DOC_EXT = frozenset({".md", ".rst", ".txt", ".adoc", ".org"})
_CONFIG_EXT = frozenset({".json", ".toml", ".yaml", ".yml", ".ini", ".cfg",
                         ".conf", ".xml", ".properties", ".tf", ".tfvars"})
_CONFIG_FILES = frozenset({"dockerfile", "makefile", "justfile", "procfile",
                           ".gitignore", ".dockerignore", ".editorconfig"})
_TEST_DIRS = frozenset({"test", "tests", "spec", "specs", "__tests__", "testing"})


def classify_file(path: str) -> str:
    """One coarse tag for a file path: test / docs / config / deps / code.

    Order matters and is chosen for what a reader wants to know. ``deps`` wins over
    ``config`` because a lockfile bump is a different kind of day from editing
    settings; ``test`` wins over ``config`` because ``tests/fixtures/x.json`` is
    test work, not configuration work.
    """
    p = str(path or "")
    if not p:
        return "code"
    base = PureWindowsPath(p).name.lower()
    segs = [s for s in PurePosixPath(p.replace("\\", "/")).parts if s not in ("/", "")]
    parents = {s.lower() for s in segs[:-1]}
    ext = ("." + base.rsplit(".", 1)[-1]) if "." in base[1:] else ""

    stem = base[: -len(ext)] if ext else base
    looks_test = (stem.startswith("test_") or stem in ("test", "tests")
                  or stem.endswith("_test") or stem.endswith("_spec")
                  or ".test." in base or ".spec." in base
                  or bool(parents & _TEST_DIRS))

    if base in _DEP_FILES or base.startswith("requirements"):
        return "deps"
    if looks_test:
        return "test"
    if ext in _DOC_EXT or "docs" in parents or "doc" in parents:
        return "docs"
    if ext in _CONFIG_EXT or base in _CONFIG_FILES or base.startswith(".env"):
        return "config"
    return "code"


# --------------------------------------------------------------------------- #
# Digest structures
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class FileDigest:
    """One file's structural change: a path, two counts, a kind, and names."""
    path: str
    added: int = 0
    removed: int = 0
    kind: str = "code"
    symbols: tuple[str, ...] = ()

    def to_payload(self) -> dict[str, Any]:
        d: dict[str, Any] = {"path": self.path, "add": self.added,
                             "del": self.removed, "kind": self.kind}
        if self.symbols:
            d["symbols"] = list(self.symbols)
        return d


@dataclass(frozen=True)
class DiffDigest:
    """A whole diff, digested. ``truncated`` means the file cap bit."""
    files: tuple[FileDigest, ...] = ()
    truncated: bool = False

    def is_empty(self) -> bool:
        return not self.files

    @property
    def added(self) -> int:
        return sum(f.added for f in self.files)

    @property
    def removed(self) -> int:
        return sum(f.removed for f in self.files)

    def to_payload(self) -> dict[str, Any]:
        d: dict[str, Any] = {"files": [f.to_payload() for f in self.files]}
        if self.truncated:
            d["truncated"] = True
        return d


def _count_changes(clean_hunk: str) -> tuple[int, int]:
    added = removed = 0
    for i, line in enumerate(clean_hunk.split("\n")):
        if i >= MAX_DIFF_LINES:
            break
        if line.startswith("+++") or line.startswith("---"):
            continue
        if line.startswith("+"):
            added += 1
        elif line.startswith("-"):
            removed += 1
    return added, removed


def digest_file(path: str, clean_hunk: str) -> FileDigest | None:
    """Digest one already-scrubbed file hunk, or ``None`` if there is nothing to say.

    Never raises — see the module docstring.
    """
    try:
        if not isinstance(clean_hunk, str) or not clean_hunk.strip():
            return None
        added, removed = _count_changes(clean_hunk)
        if not (added or removed):
            return None
        rel = str(path or "").strip()
        cleaned, _ = redactors.scrub(rel)
        return FileDigest(path=cleaned, added=added, removed=removed,
                          kind=classify_file(rel),
                          symbols=extract_symbols(clean_hunk))
    except Exception:
        return None


def digest_diff(clean_diff: str) -> DiffDigest:
    """Digest a whole already-scrubbed (possibly multi-file) diff.

    Splits with the same ``diff --git`` decomposition the gate uses, so a caller
    that already has per-file hunks can use :func:`digest_file` directly and get
    an identical result. Never raises.
    """
    try:
        from throughlog.privacy import diff_policy as dp

        if not isinstance(clean_diff, str) or not clean_diff.strip():
            return DiffDigest()
        out: list[FileDigest] = []
        overflow = False
        for rel, hunk in dp.split_diff_by_file(clean_diff):
            fd = digest_file(rel, hunk)
            if fd is None:
                continue
            if len(out) >= MAX_FILES:
                overflow = True
                break
            out.append(fd)
        return DiffDigest(files=tuple(out), truncated=overflow)
    except Exception:
        return DiffDigest()


# --------------------------------------------------------------------------- #
# Rendering
# --------------------------------------------------------------------------- #
def _coerce(d: Any) -> DiffDigest:
    """Accept a :class:`DiffDigest` or the payload dict it serializes to.

    The journal reads digests back off disk, so the dict form is the common one;
    accepting both keeps callers from having to know which they hold.
    """
    if isinstance(d, DiffDigest):
        return d
    if not isinstance(d, dict):
        return DiffDigest()
    files: list[FileDigest] = []
    for raw in (d.get("files") or [])[:MAX_FILES]:
        if not isinstance(raw, dict):
            continue
        syms = [str(s) for s in (raw.get("symbols") or []) if isinstance(s, str)]
        try:
            files.append(FileDigest(path=str(raw.get("path", "")),
                                    added=int(raw.get("add", 0) or 0),
                                    removed=int(raw.get("del", 0) or 0),
                                    kind=str(raw.get("kind", "code")),
                                    symbols=tuple(syms[:MAX_SYMBOLS_PER_FILE])))
        except (TypeError, ValueError):
            continue
    return DiffDigest(files=tuple(files), truncated=bool(d.get("truncated")))


def _symbol_phrase(names: Iterable[str]) -> str:
    seen = list(dict.fromkeys(n for n in names if n))
    if not seen:
        return ""
    shown = seen[:MAX_RENDER_SYMBOLS]
    more = len(seen) - len(shown)
    return ", ".join(shown) + (f" +{more} more" if more else "")


def render_digest(d: Any) -> str:
    """The one-line, LLM-facing form: ``+34/-8: _post, _targets; code, test``.

    Aggregated across files on purpose. A per-file breakdown belongs in the
    archive (see :func:`render_file`); the summary line that feeds a prompt wants
    the shape of the change, not an inventory of it.
    """
    dig = _coerce(d)
    if dig.is_empty():
        return ""
    head = f"+{dig.added}/-{dig.removed}"
    syms = _symbol_phrase([s for f in dig.files for s in f.symbols])
    kinds = ", ".join(sorted({f.kind for f in dig.files if f.kind}))
    out = head
    if syms:
        out += f": {syms}"
    if kinds:
        out += f"; {kinds}"
    if dig.truncated:
        out += f"; +{MAX_FILES}+ files"
    return out


def render_file(fd: FileDigest | dict[str, Any]) -> str:
    """One file's fragment: ``+34/-8: _post, _targets`` (no path — the caller has it)."""
    if isinstance(fd, dict):
        wrapped = _coerce({"files": [fd]})
        if wrapped.is_empty():
            return ""
        fd = wrapped.files[0]
    out = f"+{fd.added}/-{fd.removed}"
    syms = _symbol_phrase(fd.symbols)
    if syms:
        out += f": {syms}"
    return out


def merge_by_basename(payloads: Iterable[Any]) -> dict[str, FileDigest]:
    """Fold many event ``diff_digest`` payloads into one entry per file *basename*.

    Basename rather than path because that is the key the deterministic archive's
    "Files changed" list already uses; matching it means the digest can be attached
    to the existing lines instead of introducing a second, differently-keyed list
    of the same files. Counts add up across the day; symbol names union, so a file
    touched in four commits reads as everything worked on in it.
    """
    acc: dict[str, FileDigest] = {}
    for payload in payloads:
        for f in _coerce(payload).files:
            base = PureWindowsPath(f.path).name or f.path
            if not base:
                continue
            prev = acc.get(base)
            if prev is None:
                acc[base] = f
                continue
            merged = list(dict.fromkeys(prev.symbols + f.symbols))
            acc[base] = FileDigest(path=prev.path,
                                   added=prev.added + f.added,
                                   removed=prev.removed + f.removed,
                                   kind=prev.kind or f.kind,
                                   symbols=tuple(merged[:MAX_SYMBOLS_PER_FILE]))
    return acc
