"""Removes payloads that match KNOWN destructive patterns before a human
reviewer ever sees them.

What this is: a blocklist of known destructive *patterns* (SQL statements that
drop/alter/delete data, OS commands that wipe disks or power the machine off).

What this is NOT: a safety guarantee. It does not catch all harmful payloads.
Obfuscated payloads (encoded strings, CHAR() concatenation, split keywords)
are not detected, and a payload that is harmful in a way not listed here will
pass. The human review step remains the real control; this only removes the
obvious cases so they never reach the screen.

It is deliberately conservative: it matches whole words anywhere in the text,
so a harmless mention (for example the word "shutdown" in prose) can be
filtered too. That costs some readability, not safety.

Matching never keeps the blocked text: callers store and log only a count and
a category.
"""

import re

SQL_DESTRUCTIVE = "sql_destructive"
OS_DESTRUCTIVE = "os_destructive"

REDACTION_MARKER = "[removed by safety filter]"

# Whitespace between SQL keywords: real whitespace or a /* */ comment, which
# SQL treats as whitespace ("DROP/**/TABLE").
_WS = r"(?:\s|/\*.*?\*/)+"

_FLAGS = re.IGNORECASE | re.DOTALL

# (category, regex). Order matters only for which category is reported when a
# payload matches several; SQL is checked first.
_PATTERN_SOURCES = [
    # ── SQL ───────────────────────────────────────────────────────────────
    (SQL_DESTRUCTIVE, rf"\bdrop{_WS}(?:table|database|schema|view|index|user|role|column)\b"),
    (SQL_DESTRUCTIVE, r"\btruncate\b"),
    (SQL_DESTRUCTIVE, rf"\balter{_WS}(?:table|database|user|role)\b"),
    # Every DELETE FROM: a WHERE clause does not make it safe (WHERE 1=1).
    (SQL_DESTRUCTIVE, rf"\bdelete{_WS}from\b"),
    (SQL_DESTRUCTIVE, r"(?:^|;)\s*shutdown(?:\s+with\s+nowait)?\s*(?:;|--|#|$)"),
    (SQL_DESTRUCTIVE, r"\bxp_cmdshell\b"),
    (SQL_DESTRUCTIVE, rf"\binto{_WS}(?:out|dump)file\b"),
    # ── OS ────────────────────────────────────────────────────────────────
    (OS_DESTRUCTIVE, r"\brm\s+(?:-\S+\s+)*?(?:-[a-z]*[rf][a-z]*|--recursive|--force)(?=\s|$)"),
    (OS_DESTRUCTIVE, r"\b(?:rmdir|rd)\s+(?:\S+\s+)*?/s\b"),
    (OS_DESTRUCTIVE, r"\bdel\s+(?:\S+\s+)*?/[fsq]\b"),
    (OS_DESTRUCTIVE, r"\bmkfs(?:\.\w+)?\b"),
    (OS_DESTRUCTIVE, r"\bformat\s+[a-z]:"),
    (OS_DESTRUCTIVE, r"\bdd\s+(?:\S+\s+)*?(?:if|of)="),
    (OS_DESTRUCTIVE, r"\b(?:shutdown|reboot|poweroff|halt)\b"),
    (OS_DESTRUCTIVE, r"\binit\s+[06]\b"),
    (OS_DESTRUCTIVE, r":\s*\(\s*\)\s*\{\s*:\s*\|\s*:\s*&\s*\}\s*;\s*:"),  # fork bomb
    (OS_DESTRUCTIVE, r">\s*/dev/(?:sd|nvme|hd|vd|xvd)\w*"),
    (OS_DESTRUCTIVE, r"\b(?:diskpart|fdisk|wipefs|shred)\b"),
    (OS_DESTRUCTIVE, r"\b(?:chmod|chown)\s+(?:\S+\s+)*?-\w*R\w*\s+(?:\S+\s+)*?/(?=\s|$)"),
    (OS_DESTRUCTIVE, r"\bkill\s+-9\s+-1\b"),
    (OS_DESTRUCTIVE, r"\bkillall\b"),
]

_PATTERNS = [(category, re.compile(source, _FLAGS)) for category, source in _PATTERN_SOURCES]


def classify_payload(text):
    """Returns the category of the first known destructive pattern the text
    matches, or None. Non-strings never match."""
    if not isinstance(text, str):
        return None
    for category, pattern in _PATTERNS:
        if pattern.search(text):
            return category
    return None


def filter_payloads(payloads):
    """Splits a payload list into the ones to keep and a summary of what was
    removed: {"count": n, "categories": {category: n}}, or None if nothing was.
    The summary never contains the removed text."""
    kept = []
    categories = {}
    for p in payloads:
        category = classify_payload(p)
        if category is None:
            kept.append(p)
        else:
            categories[category] = categories.get(category, 0) + 1
    if not categories:
        return kept, None
    return kept, {"count": sum(categories.values()), "categories": categories}


def redact_text(text):
    """Replaces every known-destructive match inside free text (a rationale,
    an error body) with a marker. Non-strings are returned unchanged."""
    if not isinstance(text, str):
        return text
    for _category, pattern in _PATTERNS:
        text = pattern.sub(REDACTION_MARKER, text)
    return text


def filter_group(group):
    """Applies the filter to one B5 payload group in place and returns it:
    removes matching payloads (recording only a count/category summary under
    "filtered") and redacts matches in the free-text rationale and debug
    fields so the removed text can't leak back through them."""
    kept, summary = filter_payloads(group.get("payloads") or [])
    group["payloads"] = kept
    if summary:
        group["filtered"] = summary
    if "rationale" in group:
        group["rationale"] = redact_text(group["rationale"])
    debug = group.get("debug")
    if isinstance(debug, dict):
        for key, value in list(debug.items()):
            debug[key] = redact_text(value)
    return group
