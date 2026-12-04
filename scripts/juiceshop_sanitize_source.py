"""
scripts/juiceshop_sanitize_source.py - builds the sanitized Juice Shop source
copy that B3 (blocks/static_scanner.py) scans (Phase 3).

Juice Shop is a real vulnerable web shop wrapped in a capture-the-flag game.
B3 must see the shop, not the game: the game's bookkeeping names each
vulnerability and often contains the exploit itself
(challengeUtils.solveIf(challenges.weakPasswordChallenge, ... 'admin123')),
which would hand B3 the answers. This script removes the game layer and
leaves the vulnerable code untouched. The rules were fixed (user decisions,
2026-12-04) before any B3 run against Juice Shop and must not be tuned
after seeing results.

SCOPE - which files are copied at all:
  - .ts files under routes/, lib/, models/, frontend/src/app/, plus server.ts
    and app.ts at the repo root: the code the server and the browser run.
  - minus *.spec.ts (tests), and minus any file whose path contains
    "challenge", "score-board", "code-snippet" or "hacking-instructor": the
    CTF machinery (challenge tracking, score board, coding-challenge UI).
  - minus CTF_ONLY_FILES below: game-only files whose names don't say so,
    found by measuring what the rules above left behind (user decision,
    2026-12-04, still before any B3 run). None holds a ground-truth
    vuln-line. continueCode/restoreProgress implement the game's own
    save/restore feature, which is itself one challenge's target
    (continueCodeChallenge) - Phase 4 therefore counts that challenge as
    out of scan scope, not as missed.
  - never copied: data/ (data/static/codefixes/ IS the answer key), test/,
    rsn/, tooling and docs.

CONTENT RULES - applied per line; line count is always preserved (removed
lines become empty lines), so a line number in the original source is the
same line number in the sanitized copy and in Phase 4's answer key:
  R1 strip "// vuln-code-snippet ..." marker comments.
  R2 blank challenge-bookkeeping statements - a statement starting with
     challengeUtils.* (multi-line calls included, until brackets balance).
  R3 blank "solved-check" blocks - an `if` whose condition calls
     challengeUtils.notSolved(...): the block only detects whether an attack
     succeeded, which a real application would never do.
  R4 replace a feature switch `utils.isChallengeEnabled(challenges.X)` with
     `true`: it gates a real vulnerable feature (zip extraction, YAML
     parsing, SSTI ...), which must stay visible, in its "switched on" state.
  R5 drop `challenges` from import lists (blank the import if nothing else
     is left) and blank `import ... challengeUtils` lines.
  R6 remove comments that mention "challenge" (comments aren't code, so
     behavior is unchanged; e.g. "Checks for challenges solved by abusing
     SSTi and SSRF bugs" names the bugs outright).
  R7 blank statements that call or define a function named *Challenge(s)
     (e.g. app.use('/support/logs', verify.accessControlChallenges())) -
     the wiring of the game's attack detection into the server.

SAFETY: a line carrying a vuln-code-snippet vuln-line marker (a ground-truth
vulnerable line) is never blanked - if any rule would blank one, the script
aborts instead of silently deleting a real vulnerability.

Usage: python scripts/juiceshop_sanitize_source.py <juice-shop src> <output dir>
"""

import os
import re
import shutil
import sys

SCOPE_DIRS = ("routes", "lib", "models", "frontend/src/app")
SCOPE_ROOT_FILES = ("server.ts", "app.ts")
CTF_PATH_RE = re.compile(r"challenge|score-board|code-snippet|hacking-instructor", re.IGNORECASE)
CTF_ONLY_FILES = frozenset(
    {
        "routes/verify.ts",  # detects whether each attack succeeded
        "lib/antiCheat.ts",  # flags too-fast challenge solving
        "lib/accuracy.ts",  # scores coding-challenge answers
        "routes/vulnCodeSnippet.ts",  # serves the vulnerable-snippet answers
        "routes/vulnCodeFixes.ts",  # serves the code-fix answers
        "routes/repeatNotification.ts",  # re-sends "challenge solved" notifications
        "routes/continueCode.ts",  # game-progress save codes
        "routes/restoreProgress.ts",  # game-progress restore
    }
)

_MARKER_RE = re.compile(r"\s*//\s*vuln-code-snippet\b.*$")
_VULN_LINE_RE = re.compile(r"//\s*vuln-code-snippet\s+vuln-line\b")
_BOOKKEEPING_STMT_RE = re.compile(r"^\s*(?:void\s+|await\s+|return\s+)?challengeUtils\.")
_SOLVED_CHECK_RE = re.compile(r"^\s*if\s*\(.*\bchallengeUtils\.notSolved\(")
_FEATURE_SWITCH_RE = re.compile(r"\b(?:utils\.)?isChallengeEnabled\(\s*challenges\.\w+\s*\)")
_IMPORT_CHALLENGE_UTILS_RE = re.compile(r"^\s*import\b.*\bchallengeUtils\b")
_IMPORT_LIST_RE = re.compile(r"^(\s*import\s*\{)([^}]*)(\}.*)$")
_CHALLENGE_FN_RE = re.compile(r"\b\w+Challenges?\s*\(")
_MENTIONS_CHALLENGE_RE = re.compile(r"challenge", re.IGNORECASE)


def _comment_start(code):
    """Index where a trailing // comment starts (outside string/regex literals), or None."""
    return _scan_code(code)[1]


def _strip_challenge_comment(line):
    """R6 for one line: the line without a comment that mentions "challenge".
    A comment-only line becomes empty, except that a block comment's opening
    `/*` or closing `*/` is kept so the surrounding comment stays well-formed."""
    s = line.strip()
    if s.startswith(("/*", "*")):
        if not _MENTIONS_CHALLENGE_RE.search(s):
            return line
        if s.startswith("/*") and "*/" not in s:
            return "/*"
        if s.endswith("*/") and not s.startswith("/*"):
            return "*/"
        return ""
    start = _comment_start(line)
    if start is not None and _MENTIONS_CHALLENGE_RE.search(line[start:]):
        return line[:start].rstrip()
    return line


def in_scope(rel_path):
    """True if a repo-relative path (forward slashes) is copied into the sanitized tree."""
    if not rel_path.endswith(".ts") or rel_path.endswith(".spec.ts"):
        return False
    if CTF_PATH_RE.search(rel_path) or rel_path in CTF_ONLY_FILES:
        return False
    return rel_path in SCOPE_ROOT_FILES or any(rel_path.startswith(d + "/") for d in SCOPE_DIRS)


# A "/" after one of these (or at line start) opens a regex literal, not a
# division - same heuristic JS tokenizers use for the common cases.
_REGEX_PRECEDERS = set("(,=:[!&|?{};+-*%<>~^")


def _scan_code(code):
    """
    Walks one line of TypeScript and returns (code_only, comment_start):
    code_only has string, template and regex literals and any // comment
    removed (for bracket counting); comment_start is the index of a trailing
    // comment, or None. Regex literals matter: `/^https?:\\/\\//` contains
    "//", which a string-only scanner mistakes for a comment and then
    miscounts brackets (real bug, caught by the collateral check against
    routes/updateUserProfile.ts before any B3 run).
    """
    out, i, quote, last = [], 0, None, ""
    while i < len(code):
        ch = code[i]
        if quote:
            if ch == "\\":
                i += 2
                continue
            if ch == quote:
                quote = None
            i += 1
            continue
        if ch in "'\"`":
            quote, last = ch, ch
        elif code.startswith("//", i):
            return "".join(out), i
        elif ch == "/" and not code.startswith("/*", i) and (last == "" or last in _REGEX_PRECEDERS):
            i += 1
            in_class = False
            while i < len(code):
                c = code[i]
                if c == "\\":
                    i += 2
                    continue
                if c == "[":
                    in_class = True
                elif c == "]":
                    in_class = False
                elif c == "/" and not in_class:
                    break
                i += 1
            last = "/"
        else:
            out.append(ch)
            if not ch.isspace():
                last = ch
        i += 1
    return "".join(out), None


def _strip_strings_and_comments(code):
    """Code with string/template/regex literals and // comments removed, for bracket counting only."""
    return _scan_code(code)[0]


def _bracket_delta(code, opening="([{", closing=")]}"):
    c = _strip_strings_and_comments(code)
    return sum(c.count(o) for o in opening) - sum(c.count(x) for x in closing)


def _statement_end(lines, start):
    """Index of the last line of the statement starting at `start` (brackets balanced)."""
    depth = 0
    for j in range(start, len(lines)):
        depth += _bracket_delta(lines[j])
        if depth <= 0:
            return j
    return len(lines) - 1


def _block_end(lines, start):
    """Index of the line closing the { } block opened on/after `start`, or None if
    that line also continues the statement (`} else {`), which blanking would break."""
    depth, opened = 0, False
    for j in range(start, len(lines)):
        delta = _bracket_delta(lines[j], "{", "}")
        depth += delta
        opened = opened or depth > 0
        if opened and depth <= 0:
            rest = _strip_strings_and_comments(lines[j]).strip()
            return j if re.fullmatch(r"[}\s);]*", rest) else None
    return None


def sanitize_text(text):
    """
    Applies R1-R5 to one file's text. Returns (sanitized_text, stats). Line
    count and line endings are preserved. Raises ValueError if a ground-truth
    vuln-line would be blanked (see SAFETY in the module docstring).
    """
    raw = text.splitlines(keepends=True)
    endings = [line[len(line.rstrip("\r\n")) :] for line in raw]
    lines = [line.rstrip("\r\n") for line in raw]
    vuln_lines = {i for i, line in enumerate(lines) if _VULN_LINE_RE.search(line)}
    stats = {
        "markers": 0,
        "comments": 0,
        "bookkeeping": 0,
        "solved_check_lines": 0,
        "detection_wiring": 0,
        "feature_switches": 0,
        "imports": 0,
    }

    # R1 - markers first, then R6 comments, so later rules see plain code.
    for i, line in enumerate(lines):
        stripped = _MARKER_RE.sub("", line)
        if stripped != line:
            stats["markers"] += 1
        uncommented = _strip_challenge_comment(stripped)
        if uncommented != stripped:
            stats["comments"] += 1
        lines[i] = uncommented

    blank = set()
    i = 0
    while i < len(lines):
        line = lines[i]
        if _SOLVED_CHECK_RE.search(line):  # R3
            end = _block_end(lines, i)
            if end is not None:
                blank.update(range(i, end + 1))
                stats["solved_check_lines"] += end - i + 1
                i = end + 1
                continue
        if _BOOKKEEPING_STMT_RE.search(line):  # R2
            end = _statement_end(lines, i)
            blank.update(range(i, end + 1))
            stats["bookkeeping"] += end - i + 1
            i = end + 1
            continue
        if _CHALLENGE_FN_RE.search(line):  # R7
            end = _statement_end(lines, i)
            blank.update(range(i, end + 1))
            stats["detection_wiring"] += end - i + 1
            i = end + 1
            continue
        i += 1

    hit = sorted(blank & vuln_lines)
    if hit:
        raise ValueError(f"refusing to blank ground-truth vuln-line(s) at line(s) {[n + 1 for n in hit]}")

    for i, line in enumerate(lines):
        if i in blank:
            lines[i] = ""
            continue
        new, n = _FEATURE_SWITCH_RE.subn("true", line)  # R4
        stats["feature_switches"] += n
        if _IMPORT_CHALLENGE_UTILS_RE.search(new):  # R5
            new = ""
            stats["imports"] += 1
        else:
            m = _IMPORT_LIST_RE.match(new)
            if m and re.search(r"\bchallenges\b", m.group(2)):
                names = [x.strip() for x in m.group(2).split(",") if x.strip() and x.strip() != "challenges"]
                new = f"{m.group(1)} {', '.join(names)} {m.group(3)}" if names else ""
                stats["imports"] += 1
        lines[i] = new

    return "".join(line + end for line, end in zip(lines, endings, strict=True)), stats


def build(src_root, out_root):
    """Copies every in-scope file from src_root to out_root, sanitized. Returns totals."""
    if os.path.basename(os.path.normpath(out_root)) != "sanitized-src":
        raise ValueError(f"output dir must be named 'sanitized-src' (refusing to wipe {out_root})")
    if os.path.isdir(out_root):
        shutil.rmtree(out_root)
    totals = {"files": 0}
    for dirpath, dirnames, filenames in os.walk(src_root):
        dirnames[:] = [d for d in dirnames if d not in ("node_modules", ".git")]
        for name in filenames:
            src = os.path.join(dirpath, name)
            rel = os.path.relpath(src, src_root).replace(os.sep, "/")
            if not in_scope(rel):
                continue
            with open(src, encoding="utf-8", newline="") as fh:
                text = fh.read()
            try:
                sanitized, stats = sanitize_text(text)
            except ValueError as e:
                raise ValueError(f"{rel}: {e}") from e
            dst = os.path.join(out_root, *rel.split("/"))
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            with open(dst, "w", encoding="utf-8", newline="") as fh:
                fh.write(sanitized)
            totals["files"] += 1
            for k, v in stats.items():
                totals[k] = totals.get(k, 0) + v
    return totals


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    print(build(sys.argv[1], sys.argv[2]))
