"""Deterministic redactors — secret/credential scrubbing and path normalization.

Pure functions, regex + entropy based, no LLM. Used by the gate (before
persistence) and by egress_check (before any remote send). Conservative by
design: it is fine to over-redact a token; it is never acceptable to leak one.
"""

from __future__ import annotations

import math
import re

_SECRET_NAME = (
    r"client[_\-]?secret"
    r"|(?:api|access|account|auth|refresh|session|secret|private|app|encryption|signing)[_\-]?(?:key|token|secret)"
    r"|password|passwd|passphrase|passcode|pwd|secret|token")
# Quoted (up to the same quote) or bare. Exactly one group takes part in a match.
_VALUE = (r"(?:\\*\"([^\"\\\n]+)|\\*'([^'\\\n]+)|([^\s'\";,&\\]+))")

# --- Secret patterns ---------------------------------------------------------
# (name, compiled regex). Order matters only for reporting; all are applied.
_SECRET_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    # The whole key, not only its first line. A block cut off before END is
    # removed to the end of the text.
    ("private_key_block", re.compile(
        r"-----BEGIN (?:[A-Z]+ )*PRIVATE KEY(?: BLOCK)?-----"
        r"(?:.*?-----END (?:[A-Z]+ )*PRIVATE KEY(?: BLOCK)?-----|.*\Z)", re.S)),
    ("anthropic_key", re.compile(r"sk-ant-[A-Za-z0-9\-_]{20,}")),
    ("openai_key", re.compile(r"\bsk-(?:(?:proj|svcacct|admin|or-v1)-[A-Za-z0-9\-_]{20,}|[A-Za-z0-9]{20,})")),
    ("github_token", re.compile(r"gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{30,}")),
    ("gitlab_token", re.compile(r"\bglpat-[A-Za-z0-9\-_]{16,}")),
    ("aws_access_key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}")),
    ("google_api_key", re.compile(r"AIza[0-9A-Za-z\-_]{30,}")),
    ("slack_token", re.compile(r"\bx(?:ox[abeoprs]|app)-[A-Za-z0-9\-]{10,}")),
    ("stripe_key", re.compile(r"\b[srp]k_(?:live|test)_[A-Za-z0-9]{16,}")),
    ("package_token", re.compile(r"\b(?:npm_|hf_|pypi-)[A-Za-z0-9\-_]{30,}")),
    ("jwt", re.compile(r"eyJ[A-Za-z0-9\-_]{10,}\.[A-Za-z0-9\-_]{10,}\.[A-Za-z0-9\-_]{10,}")),
    ("bearer", re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._\-+/=]{16,}")),
    ("basic_auth", re.compile(r"(?i)\bauthorization['\"]?\s*:\s*['\"]?basic\s+[A-Za-z0-9+/=]{6,}")),
    # `name = value` and `"name": "value"`, including JSON and JSON inside a string.
    # There is deliberately no boundary before the name: DB_PASSWORD, PGPASSWORD and
    # clientSecret all end in one of these words. A quoted value runs to its closing
    # quote, because a passphrase contains spaces.
    ("kv_secret", re.compile(
        r"(?i)(?:" + _SECRET_NAME + r")(?:\\*['\"])?\s*[=:]\s*" + _VALUE)),
    # The same names as command options, where only a space separates the value.
    ("cli_secret", re.compile(
        r"(?i)(?<!\S)--?(?:[a-z0-9]+-)*(?:" + _SECRET_NAME + r"|pass)\s+(?!-)" + _VALUE)),
    ("cli_secret", re.compile(
        r"(?i)\bsetx\s+\S*(?:key|token|secret|password|pwd)\s+" + _VALUE)),
    # Tools whose short password option has no telling name. `mysql -p` takes its
    # value attached; with a space it asks for one, and the next word is a database.
    ("cli_secret", re.compile(
        r"\b(?:mysql\w*|mariadb[\w-]*)(?:\.exe)?\b[^|;&\n]*?\s-p['\"]?([^\s'\"]+)")),
    ("cli_secret", re.compile(
        r"\b(?:sshpass(?:\.exe)?\s+-p\s*|docker(?:\.exe)?\s+login\b[^|;&\n]*?\s-p\s+"
        r"|redis-cli(?:\.exe)?\b[^|;&\n]*?\s-a\s+)" + _VALUE)),
    ("cli_secret", re.compile(
        r"\bcurl(?:\.exe)?\b[^|;&\n]*?\s(?:-u\s*|--user[\s=]+)['\"]?[^\s:'\"]+:([^\s'\"]+)")),
    # password embedded in a URL/connection string:  scheme://user:PASS@host
    ("url_password", re.compile(r"(?i)://[^/\s:@]*:([^\s/]+)@")),
]

# Names whose captured value is replaced; the rest of the match stays readable.
_VALUE_ONLY = {"kv_secret", "cli_secret", "url_password"}

_REDACTED = "[REDACTED:{}]"

# Two captured "values" that cannot be credentials, and the reason it is worth
# saying so explicitly.
#
# `gate.py --audit` re-scrubs a store the gate already scrubbed and treats any
# finding as a gate bug — so a scrubber that reports something on clean text does
# not produce a harmless duplicate, it produces a false accusation on the one
# command whose entire value is being believed. Over a real store it printed
# "LEAKS PRESENT - gate bug" ten times, and none of them were secrets. That is not
# the safe direction for a mistake: it teaches the reader to ignore the line that
# would matter on the day it is real.
#
# 1. **Our own placeholder.** The value-group patterns re-capture their own output
#    (`token = [REDACTED:kv_secret]` matches `token\s*=\s*(...)` all over again).
#    Skipping it cannot suppress anything, because re-substituting a placeholder is
#    a no-op — the text is byte-identical either way and only the report changes.
# 2. **A value with no alphanumeric character.** `\s*` around the separator spans a
#    newline, so a key at end of line captures the first token of the *next* line:
#    in a patch, `token:` above a removed line captured the bare `-`. A credential
#    always contains letters or digits, so this only ever discards punctuation the
#    pattern reached across a line break to find — and it deliberately does *not*
#    narrow `\s*` itself, which would give up the real `password:\n  hunter2` case
#    that same span exists to catch.
#
# Both rules describe values that could not be secrets, so neither can hide one. A
# value that merely *contains* a placeholder ("[REDACTED:kv_secret]extra") is not
# covered by either, and is redacted as usual.
_PLACEHOLDER = re.compile(r"\[REDACTED:[a-z_]+\]")


# A declaration (`token: str`) or an unset field, not a credential.
_NOT_VALUES = {"str", "string", "none", "null", "undefined", "true", "false", "bool",
               "boolean", "int", "number", "bytes", "any", "optional"}


def _cannot_be_a_secret(value: str) -> bool:
    if value.strip("()[]{}<>|.").lower() in _NOT_VALUES:
        return True
    return not any(c.isalnum() for c in _PLACEHOLDER.sub("", value, count=1)) \
        if _PLACEHOLDER.match(value) else not any(c.isalnum() for c in value)

# --- Unknown secrets ----------------------------------------------------------
# A long run of letters and digits with no telling name might be a key, or might be
# a branch, a folder, a drawing number or a model name. Randomness alone cannot
# separate them (`stage-1-foundation` scores as high as a short key), so the
# question asked is whether a person could have written it. Anything that cannot be
# read as words, numbers and short codes is removed: when unsure, remove.
_TOKEN_CANDIDATE = re.compile(r"\b[A-Za-z0-9+/=_\-]{16,}\b")

# Letter pairs common in English and in software names. About four in five pairs of
# a real word are here, against one in four of a random string.
_PAIRS = frozenset((
    "th he in er an re on at en nd ti es or te of ed is it al ar st to nt ng se ha as ou io le "
    "ve co me de hi ri ro ic ne ea ra ce li ch ll be ma si om ur ca el ta la ns di fo ho pe ec "
    "pr no ct us ac ot il tr ly nc et ut ss so rs un lo wa ge ie wh ee wi em ad ol rt po we na "
    "ul ni ts mo ow pa im mi ai sh ir su id os iv ia am fi ci vi pl ig tu ev ld ry mp fe bl ab "
    "gh ty op wo sa ay ex ke ui fr oo av ag if ap gr od bo sp rd do uc bu ei ov by rm ep tt oc "
    "fa ef cu rn sc gi da yo cr cl du ga qu ue ff ba ey ls va um pp ua up lu go ht ru ug ds lt "
    "pi rc rr eg au ck ew mu br bi pt ak pu ui rk ks my nk ob ok og ki ip lp py lib js sy ys ym "
    "nv fl gl ft lf mb rl dl db xt iz ze za sk nn mm dd rg rv lv ws ph gn dr sm sn tw ek ik"
).split())

_WORDS = re.compile(r"[A-Z]?[a-z]+|[A-Z]+(?![a-z])|[A-Z]|[0-9]+")
# A number with a short tag: v2, R03, 120b, a12b, M8x40, REV2A.
_CODE = re.compile(r"(?:[a-z]{0,3}|[A-Z]{0,3})\d{1,8}(?:[a-z]{0,2}|[A-Z]{0,2})|M\d+x\d+")
# A full commit id is as random as a key, so it is kept only where the text says it
# is one. A bare 40-character hex string stays removed: some services issue those.
_COMMIT_WORD = re.compile(
    r"(?i)(?:\b(?:commits?|sha|revert|parent|merge|checkout|cherry-pick|show|reset(?: --\w+)?)['\"\s:/=]+"
    r"|\.\.)$")
_COMMIT_ID = re.compile(r"[0-9a-f]{40}")


def is_commit_id(text: str) -> bool:
    return bool(_COMMIT_ID.fullmatch(text))


def _part_is_readable(part: str) -> bool:
    if part.isdigit():
        return len(part) <= 14
    if len(part) <= 3 or _CODE.fullmatch(part):
        return True
    if part.isalpha() and len(part) <= 5 and (part.isupper() or part[1:].islower()):
        return True
    chunks = _WORDS.findall(part)
    if len(part) / len(chunks) < 3:           # changes kind every character or two
        return False
    pairs = [w[i:i + 2].lower() for w in chunks if w.isalpha() for i in range(len(w) - 1)]
    # A long run with digits in it is the usual shape of a key, so it has to read better.
    needed = 0.75 if len(part) >= 20 and not part.isalpha() else 0.6
    return len(pairs) >= 3 and sum(p in _PAIRS for p in pairs) / len(pairs) >= needed


def _is_readable(name: str) -> bool:
    """Could a person have written this name? One short unreadable part is allowed:
    tools append a few random characters to branches and folders."""
    bad = [p for p in re.split(r"[-_+=]+", name) if p and not _part_is_readable(p)]
    return not bad or (len(bad) == 1 and len(bad[0]) <= 8 and len(bad[0]) * 3 <= len(name))


def _looks_random(tok: str) -> bool:
    if not any(c.isalpha() for c in tok):
        return False
    if any(c.isdigit() for c in tok):
        return _shannon_entropy(tok) >= 3.0
    # Without a digit, only a long mixture of capitals and small letters.
    return len(tok) >= 24 and _shannon_entropy(tok) >= 3.5 \
        and any(c.isupper() for c in tok) and any(c.islower() for c in tok)


def _shannon_entropy(s: str) -> float:
    if not s:
        return 0.0
    counts: dict[str, int] = {}
    for ch in s:
        counts[ch] = counts.get(ch, 0) + 1
    n = len(s)
    return -sum((c / n) * math.log2(c / n) for c in counts.values())


def redact_secrets(text: str) -> tuple[str, list[str]]:
    """Return (scrubbed_text, sorted list of secret-type names found)."""
    if not text:
        return text, []
    found: set[str] = set()

    for name, pat in _SECRET_PATTERNS:
        def _sub(m: re.Match[str], name: str = name) -> str:
            if name not in _VALUE_ONLY:
                found.add(name)
                return _REDACTED.format(name)
            group = m.lastindex or 0
            # Nothing is reported for a value that could not be a secret (see
            # _cannot_be_a_secret), so clean text is reported as clean.
            if _cannot_be_a_secret(m.group(group)):
                return m.group(0)
            found.add(name)
            # By position: the value may also occur inside the name.
            s, e = m.start(group) - m.start(), m.end(group) - m.start()
            whole = m.group(0)
            return whole[:s] + _REDACTED.format(name) + whole[e:]
        text = pat.sub(_sub, text)

    def _maybe_token(m: re.Match[str]) -> str:
        tok = m.group(0)
        if not _looks_random(tok):
            return tok
        if is_commit_id(tok) and _COMMIT_WORD.search(m.string[max(0, m.start() - 24):m.start()]):
            return tok
        # A path is judged one folder at a time, so one random folder costs only
        # itself. A key can contain slashes too: mostly unreadable means not a path.
        folders = tok.split("/")
        bad = [f for f in folders if not _is_readable(f)]
        if not bad:
            return tok
        hidden = _REDACTED.format("high_entropy_token")
        if len("".join(bad)) * 2 > len(tok):
            found.add("high_entropy_token")
            return hidden
        out = [hidden if len(f) >= 12 and not _is_readable(f) else f for f in folders]
        if hidden in out:
            found.add("high_entropy_token")
        return "/".join(out)

    text = _TOKEN_CANDIDATE.sub(_maybe_token, text)
    return text, sorted(found)


# --- Path normalization ------------------------------------------------------
# Strip the user-identifying prefix `<drive>:\Users\<name>` -> `~`, keeping the
# structure below it (useful for project attribution, no PII).
# Separators may be doubled: that is how a path looks inside JSON. A name stops at a
# character no folder can contain, so the rest of a sentence is not taken with it.
_USER_PREFIX = re.compile(r"(?i)\b[A-Za-z]:[\\/]+Users[\\/]+[^\\/\"<>|:*?\n]+")
_POSIX_HOME = re.compile(r"(?i)/(?:home|Users)/[^\\/\"<>|:*?\n]+")


def normalize_home_paths(text: str) -> str:
    if not text:
        return text
    text = _USER_PREFIX.sub("~", text)
    text = _POSIX_HOME.sub("~", text)
    return text


def scrub(text: str) -> tuple[str, list[str]]:
    """Full scrub: home-path normalization + secret redaction.

    Returns (clean_text, redaction_types). 'path' is included in the redaction
    list whenever a home prefix was normalized away.
    """
    if not text:
        return text, []
    normalized = normalize_home_paths(text)
    reds: list[str] = []
    if normalized != text:
        reds.append("path")
    cleaned, secrets = redact_secrets(normalized)
    reds.extend(secrets)
    return cleaned, reds


# --- Clipboard classification ------------------------------------------------
_URL_RE = re.compile(r"https?://([^/\s]+)")
_CODE_HINT = re.compile(r"[{};=]|def |class |function |=>|</")


def is_credential_shaped(text: str) -> bool:
    """True if clipboard text looks like a secret/credential that must be dropped."""
    if not text:
        return False
    _, found = redact_secrets(text)
    if found:
        return True
    stripped = text.strip()
    # A lone high-entropy blob with no spaces is very likely a token/password.
    if " " not in stripped and 12 <= len(stripped) <= 256 \
            and _shannon_entropy(stripped) >= 3.5 \
            and any(c.isdigit() for c in stripped) and any(c.isalpha() for c in stripped):
        return True
    return False


def classify_clipboard(text: str) -> dict[str, object]:
    """Return a TYPED SUMMARY of clipboard content — never the raw content.

    kind: credential | url | code_snippet | text
    Credential-shaped content carries no preview and is meant to be dropped.
    """
    raw = text or ""
    length = len(raw)

    if is_credential_shaped(raw):
        return {"kind": "credential", "length": length}

    m = _URL_RE.search(raw)
    if m:
        return {"kind": "url", "length": length, "host": m.group(1)}

    if "\n" in raw or _CODE_HINT.search(raw):
        return {"kind": "code_snippet", "length": length}

    return {"kind": "text", "length": length}
