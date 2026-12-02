import json
import logging
import os
import re
from pathlib import Path

from blocks.finding_ids import static_finding_id
from blocks.llm import is_llm_error
from blocks.targets import MATTERMOST, result_path
from blocks.taxonomy import OWASP_TOP10_2025

logger = logging.getLogger("siftpipe")

# block 3 static code analysis with LLM
# Technical scope for Block 3, based on the OWASP Top 10:2025 standard.
# NOTE: these codes went through two corrections on 2026-07-31. First to fix
# a swap relative to OWASP Top 10 2021 (Injection was tagged "A05", Security
# Misconfiguration "A02"). Then, on realizing OWASP Top 10:2025 was already
# the current official edition (finalized January 2026, before this session),
# to the real 2025 numbering — Injection A03->A05, Security Misconfiguration
# A05->A02. Each key's category name is now pulled from blocks/taxonomy.py's
# OWASP_TOP10_2025 table (the same one B9 uses for correlation) instead of
# being hand-typed a second time here - a KeyError at import time is the
# signal if the two ever drift apart instead of a silent mismatch.
_OWASP_SCOPE_DESCRIPTIONS = {
    "A05": "Identify areas where untrusted user input is directly concatenated into SQL queries (instead of using safe, parameterized queries) or passed directly into system-level commands (e.g., using os.system, exec(), or eval()). This also covers: dynamic SQL built via string formatting/concatenation even inside an ORM's raw-query escape hatch or inside a stored procedure/function body (not just inline application-code queries); NoSQL injection (untrusted input placed directly into a MongoDB-style query object or filter); template injection (untrusted input rendered through a template engine without autoescaping, or passed into a template-compilation function); command/argument injection via subprocess/exec calls built with shell=True or string-concatenated arguments; and unsafe deserialization of untrusted input (pickle.loads, yaml.load without SafeLoader, PHP unserialize(), Java ObjectInputStream) used as an injection vector.",
    "A01": "Inspect route handlers and API endpoints for missing authorization checks - proper role-validation decorators (like @auth or @is_admin) should be applied, and users should not be able to access or modify other users' private data. Beyond missing decorators on routes, ALSO look for: (1) Insecure Direct Object Reference (IDOR) - a handler that takes a user-supplied ID (user_id, team_id, order_id, invoice_id, etc.) and fetches/updates/deletes that resource without verifying the requesting user actually owns it or has rights to it, even if the route itself requires login; (2) permission/role definitions in data structures (maps, tables, RBAC config, permission-bundling lists) that incorrectly grant, imply, or duplicate a sensitive permission alongside an unrelated, less-sensitive one - e.g. a 'view team statistics' permission entry that also silently includes 'view team details', so enabling the former grants the latter even when an admin explicitly disabled it elsewhere; this class of bug lives in plain data/config, not in a route handler, so read permission tables and RBAC maps with the same scrutiny as route decorators; (3) path traversal in any handler that builds a filesystem path from user input (../ sequences reaching outside an intended directory); (4) authorization enforced only in client-side code (a hidden button/route) with no matching server-side check on the endpoint it guards.",
    "A02": "Search the codebase for a hardcoded secret - a real-looking password/API key/token VALUE written directly as a literal string in the source (e.g. API_KEY equals a literal string like \"sk-live-abc123\"). Do NOT flag code that reads a secret from an environment variable or settings object (os.getenv(...), os.environ[...], os.environ.get(...), os.environ.setdefault(...), settings.X) - that is the correct, secure pattern for handling a secret, not a vulnerability, even when the variable name itself looks sensitive. Only flag it if the value assigned is a literal string, not another lookup. Also verify that debugging features (e.g., DEBUG = True) are completely disabled for production and that error handling does not expose raw stack traces to the end user. ALSO look for: overly permissive CORS configuration (Access-Control-Allow-Origin: '*' combined with credentials/cookies enabled); missing security-relevant HTTP response headers on a response-building function (X-Frame-Options, Content-Security-Policy, X-Content-Type-Options) where the framework requires them to be set explicitly; and default/example configuration values (default admin passwords, sample API keys, permissive default file permissions) left active rather than clearly marked as placeholders.",
    "A07": "Review session management for missing inactivity timeouts. Check for improper validation of authentication tokens (like JWTs) or insecure Single Sign-On (SSO) implementations, and ensure sessions are actively destroyed upon logout. ALSO look for: missing rate-limiting or account lockout on login/password-reset endpoints (allowing unlimited brute-force attempts); a password-reset or email-verification token generated with a non-cryptographic random source (math/rand in Go, Python's random module, JavaScript's Math.random()) instead of a CSPRNG, making it guessable; a password-reset token that never expires or isn't invalidated after first use; and passwords stored in plaintext or hashed with a broken/fast algorithm (MD5, SHA-1, unsalted hashes) instead of bcrypt/argon2/scrypt.",
}
OWASP_SCOPE = {
    code: f"{OWASP_TOP10_2025[code]}: {description}" for code, description in _OWASP_SCOPE_DESCRIPTIONS.items()
}

# Mattermost's own values - kept as this function's defaults so any caller
# that doesn't pass extensions/exclude_dirs/relevant_dirs (every caller
# before target-awareness existed) behaves the same way. Derived directly
# from blocks/targets.py's MATTERMOST profile (source_extensions/
# source_exclude_dirs/source_relevant_dirs) instead of a second hand-typed
# copy - that profile is now the single source of truth for what
# "Mattermost's tech stack looks like on disk" means to the pipeline.
#
# Both sets were recalibrated against a real scan of the live mattermost-src
# tree (2026-08-26), not just guessed - see MATTERMOST's own definition in
# blocks/targets.py for the full rationale:
#   - The old RELEVANT_DIRS matched by directory NAME appearing ANYWHERE in
#     the path. With "server" in that set, 2012 of 2057 matched files came
#     from server/ alone, while webapp/ (the entire React frontend - where
#     e.g. utils/text_formatting.tsx's mention-escaping logic lives)
#     contributed only 16, and every one of those 16 was an accidental match
#     on a folder literally named "store" (Redux boilerplate) - not one real
#     component/action/util file was ever reachable, because none of
#     webapp's actual logic folders (components, actions, utils, selectors,
#     reducers, hooks, plugins, client) were in the set at all.
#   - Meanwhile, three non-application directories were passing the filter
#     and eating scan budget: top-level api/ (OpenAPI doc-generation
#     tooling, not the real REST handlers - those live at
#     server/channels/api4/), e2e-tests/ (Cypress+Playwright test
#     infrastructure, matched via "server" appearing inside
#     e2e-tests/playwright/lib/src/server/), and tools/ (dev tooling).
#     EXCLUDE_DIRS only excluded a folder literally named "tests", not
#     "e2e-tests", so none of this was caught.
DEFAULT_EXTENSIONS = MATTERMOST.source_extensions
DEFAULT_EXCLUDE_DIRS = MATTERMOST.source_exclude_dirs
DEFAULT_RELEVANT_DIRS = MATTERMOST.source_relevant_dirs
DEFAULT_EXCLUDE_FILE_SUFFIXES = MATTERMOST.source_exclude_file_suffixes


def scan_and_save_files(
    source_dir,
    output_file="results/files_list.txt",
    extensions=DEFAULT_EXTENSIONS,
    exclude_dirs=DEFAULT_EXCLUDE_DIRS,
    relevant_dirs=DEFAULT_RELEVANT_DIRS,
    exclude_file_suffixes=DEFAULT_EXCLUDE_FILE_SUFFIXES,
):
    """
    relevant_dirs=None means "no directory-name filter at all" - just
    extension + exclude_dirs. Needed for NaViQ: Mattermost's Go-monorepo
    convention (api/handlers/store/...) has no Django equivalent that isn't
    project-specific and arbitrary (blog/, users/, evaluation/, ...), so
    filtering by extension alone is the correct generalization there rather
    than inventing a fake allowlist.

    exclude_file_suffixes catches test files colocated with production code
    (foo_test.go, foo.test.tsx, tests.py) that exclude_dirs can't - those
    live in the same directory as real application code, not their own
    "tests/" folder. See TargetProfile.source_exclude_file_suffixes in
    blocks/targets.py for why this matters: with MAX_FILES capping B3's
    scan to 10 files (blocks/static_scanner.py), test scaffolding was
    silently eating half that budget.
    """
    source_files = []

    os.makedirs(os.path.dirname(output_file), exist_ok=True)

    for root, dirs, files in os.walk(source_dir):
        dirs[:] = [d for d in dirs if d not in exclude_dirs]
        for file in files:
            if file.endswith(extensions) and not file.endswith(tuple(exclude_file_suffixes)):
                # Only include files located under relevant application directories
                if relevant_dirs is None or any(part in relevant_dirs for part in Path(root).parts):
                    source_files.append(os.path.join(root, file))

    with open(output_file, "w", encoding="utf-8") as f:
        for path in source_files:
            f.write(path + "\n")

    return source_files


def load_files_list(file_path):
    """Load the list of files saved to disk if it exists."""
    if not os.path.exists(file_path):
        return None

    with open(file_path, encoding="utf-8") as f:
        return [line.strip() for line in f if line.strip()]


def number_lines(content):
    """
    Prefix every line with its 1-based line number ("  12| code"), so the LLM
    can copy the real number into its "line" field instead of counting lines
    itself - LLMs are unreliable at counting, real gap found live against
    NaViQ: reported lines were off by 20+. Split on "\\n" only (not
    str.splitlines(), which also breaks on \\x0c/\\u2028 that editors don't
    count as line breaks), so numbers match what an editor shows. Pure.
    """
    lines = content.split("\n")
    if lines and lines[-1] == "":
        lines.pop()  # trailing newline is not an extra line
    width = len(str(len(lines)))
    return "\n".join(f"{n:>{width}}| {line}" for n, line in enumerate(lines, start=1))


def get_analysis_prompt(file_content):
    """`file_content` is expected to already carry number_lines() prefixes."""
    prompt = f"""You are a security auditor. Analyze the provided code for OWASP vulnerabilities.

FOCUS ONLY ON:
{json.dumps(OWASP_SCOPE, indent=2)}

CRITICAL INSTRUCTIONS:
1. You MUST respond with ONLY a valid JSON array.
2. Absolutely no explanations, no conversational text, and no markdown formatting (do NOT wrap the output in ```json).
3. If you find vulnerabilities, return an array of objects using EXACTLY this format:
[
  {{
    "vulnerability": "Name",
    "category": "AXX",
    "cwe_id": "CWE-XX",
    "line": 12,
    "evidence": "exact code snippet",
    "explanation": "1-2 sentences on why this specific code is exploitable",
    "confidence": "high"
  }}
]
   "cwe_id" must be a real CWE identifier matching the vulnerability and category above
   (e.g. CWE-89 for SQL Injection, CWE-78 for OS Command Injection, CWE-22 for Path
   Traversal, CWE-284 for Broken/Missing Access Control, CWE-798 for Hardcoded
   Credentials, CWE-16 for Security Misconfiguration, CWE-287 for Broken Authentication).
   If none of these fit precisely, use your best-fit real CWE identifier instead of omitting the field.
   "explanation" must describe the actual attack this specific line enables (e.g. what an
   attacker-controlled value reaches and what it lets them do), in plain language a
   non-security reviewer can follow. Never just restate the vulnerability name or category,
   and never describe the category in the abstract - ground it in this exact evidence.
4. If you find nothing, return an empty array EXACTLY like this:
[]
5. Never include a placeholder entry that just states a category wasn't found - e.g. do NOT return
   {{"vulnerability": "Broken Access Control", "evidence": "No clear authorization checks found in the provided code snippet", "line": 0, "confidence": "medium"}}.
   That is not a finding. "evidence" must always be an exact snippet of code that IS actually present
   and IS actually the problem, at its real "line" number (never 0). If a category has nothing wrong,
   omit it from the array entirely instead of describing its own absence.
6. Every line of the code below starts with its line number and a "|" separator (e.g. "12| x = 1").
   Set "line" to the number shown on the line where the problem is. Do NOT count lines yourself.
   Do NOT include the "N| " prefix in "evidence" - quote only the code itself.

CODE TO ANALYZE (each line prefixed with its line number):
{file_content}
"""
    return prompt


MAX_FILES = 10  # could scan more but it would consume a lot of tokens during development, so we limit it for now. In production, you might want to remove this limit or set it higher.

# Path substrings suggesting security-relevant logic (auth, permissions,
# secrets, uploads, ...) - files matching one of these get scanned before
# anything else. With MAX_FILES this small, which 10 files get picked
# matters far more than the arbitrary order os.walk()/the filesystem happens
# to return them in - real gap found 2026-09-05: Mattermost's scan was
# landing on whatever sorted first alphabetically in server/channels/api4/
# (access_control_test.go, ai_bridge_test_helper.go, ...), not on anything
# chosen for being likely to contain a real vulnerability.
SECURITY_RELEVANT_KEYWORDS = (
    "auth",
    "permission",
    "session",
    "login",
    "password",
    "token",
    "admin",
    "upload",
    "download",
    "payment",
    "webhook",
    "exec",
    "sql",
    "inject",
    "crypto",
    "secret",
    "access_control",
    "sanitiz",
    "validat",
    "escape",
    # "decorator" added 2026-09-06: real gap found live against NaViQ -
    # Django's convention puts view-wrapping access-control gates (e.g.
    # navitools/decorators.py's `not settings.NAVITOOLS_LIVE and not
    # request.user.is_staff` staff check) in a file literally named
    # decorators.py, which none of the keywords above matched at all - it
    # ranked 69th of 109 candidate files, nowhere near MAX_FILES=10,
    # regardless of the admin.py-repetition issue the basename-dedup below
    # fixes separately.
    "decorator",
)


def rank_by_security_relevance(files):
    """
    3-tier stable ordering - each tier keeps its own original relative
    order: (1) security-relevant files, first occurrence of a given
    basename only, (2) security-relevant files whose basename repeats,
    (3) everything else. Pure and easy to unit test on its own, separate
    from the actual file-reading/LLM-calling loop below.

    The basename-dedup tier is a real gap found live 2026-09-06 against
    NaViQ: a Django project names one near-boilerplate registration file
    "admin.py" in every single app, and "admin" is one of
    SECURITY_RELEVANT_KEYWORDS - with MAX_FILES=10, 7 identical-purpose
    admin.py files filled the budget before navitools/decorators.py (the
    actual staff-gating access-control logic) was ever reached, at rank 69
    of 109 candidates. Demoting repeats of an already-seen filename keeps
    the keyword's real signal (still first in line, still ahead of
    everything unrelated) without letting one repeated filename crowd out
    a different, more specific security-relevant file.
    """
    unique_relevant, repeated_relevant, everything_else = _path_tiers(files)
    return unique_relevant + repeated_relevant + everything_else


def _path_tiers(files):
    """The three path-only groups rank_by_security_relevance concatenates, kept separate so
    rank_by_content can reuse them as a small bonus."""
    seen_basenames = set()
    unique_relevant, repeated_relevant, everything_else = [], [], []
    for file_path in files:
        path_lower = file_path.lower()
        if not any(kw in path_lower for kw in SECURITY_RELEVANT_KEYWORDS):
            everything_else.append(file_path)
            continue
        basename = os.path.basename(file_path)
        if basename in seen_basenames:
            repeated_relevant.append(file_path)
        else:
            seen_basenames.add(basename)
            unique_relevant.append(file_path)
    return unique_relevant, repeated_relevant, everything_else


# ── Content-aware ranking ─────────────────────────────────────────────────────
# Path names alone can't see where a codebase's real logic lives: Django names its
# important files views.py/forms.py in every app, so on NaViQ only 8 of 109 candidates
# matched a path keyword and 7 of those were near-empty admin.py registration files -
# the other MAX_FILES slots went to manage.py and apps.py. Each signal group below
# mirrors an OWASP category B3 already asks the LLM about (OWASP_SCOPE above), matched
# with cheap regexes on the same first SCAN_HEAD_CHARS characters B3 would send. This
# only decides *which* files win the limited slots; the LLM still makes every judgment.
SCAN_HEAD_CHARS = 15000
MIN_MEANINGFUL_CHARS = 150  # below this a file can't hold real logic (empty __init__.py, one-line urls.py)
TINY_FILE_PENALTY = 3.0  # larger than any path bonus, so trivia never outranks a real file
UNIQUE_RELEVANT_PATH_BONUS = 2.5
REPEATED_RELEVANT_PATH_BONUS = 0.5

# Plain substring checks, not regexes: this runs over every candidate file (3,682 for
# Mattermost) on each B3 run, and alternation regexes over 15k characters took over a minute.
# Deliberately absent: tokens that appear in almost every file (an ORM's objects.filter(,
# model .save(, Go's .Exec(), because a signal that always fires ranks nothing.
#
# (signal name, weight, case-sensitive substrings, lower-case substrings matched case-insensitively).
# A file's score adds each group's weight once, however often it matches. Every token is text
# to look for inside the scanned source (e.g. "eval("); nothing here is ever executed.
CONTENT_SIGNALS = (
    # A05 injection: raw SQL and command execution
    (
        "injection_sinks",
        3,
        (
            "cursor.execute",
            ".raw(",
            ".extra(",
            "RawSQL",
            "subprocess.",
            "os.system",
            "os.popen",
            "exec.Command",
            "child_process",
            "shell=True",
            "Runtime.getRuntime",
            "execSync",
        ),
        (),
    ),
    # A05 injection: unsafe deserialization/eval and unescaped output (XSS, template injection)
    (
        "unsafe_eval_or_output",
        2,
        (
            "eval(",
            "pickle.load",
            "yaml.load(",
            "marshal.loads",
            "unserialize",
            "ObjectInputStream",
            "mark_safe",
            "|safe",
            "innerHTML",
            "dangerouslySetInnerHTML",
            "template.HTML(",
            "Markup(",
            "autoescape off",
            "document.write",
        ),
        (),
    ),
    # attack surface: code that reads attacker-controlled input or defines routes
    (
        "request_input",
        3,
        (
            "request.GET",
            "request.POST",
            "request.FILES",
            "request.body",
            "request.data",
            "request.args",
            "request.form",
            "request.json",
            "request.COOKIES",
            "request.META",
            "request.query_params",
            "r.FormValue",
            "r.URL.Query",
            "r.Body",
            "c.Query(",
            "c.Param(",
            "c.PostForm",
            "c.Params.",
            "getParameter",
            "req.body",
            "req.query",
            "req.params",
            "mux.Vars",
            "@app.route",
            "@api_view",
            "HandleFunc",
        ),
        (),
    ),
    # A01 access control: authorization decorators and permission checks
    (
        "access_control",
        3,
        (
            "login_required",
            "permission_required",
            "is_staff",
            "is_superuser",
            "has_perm",
            "HasPermission",
            "IsAuthenticated",
            "AllowAny",
            "csrf_exempt",
            "get_object_or_404",
            "Authorize(",
            "user_passes_test",
            "RequireUserId",
        ),
        ("rbac",),
    ),
    # path traversal / SSRF / open redirect / uploads
    (
        "file_and_network",
        2,
        (
            "open(",
            "os.path.join",
            "send_file",
            "FileResponse",
            "os.Open",
            "ioutil.",
            "filepath.Join",
            "requests.get(",
            "requests.post(",
            "requests.put(",
            "requests.request(",
            "urlopen(",
            "http.Get(",
            "http.Post(",
            "redirect(",
            "HttpResponseRedirect",
            "shutil.",
            "tempfile.",
        ),
        ("upload",),
    ),
    # A02 misconfiguration and hardcoded secrets
    (
        "secrets_and_config",
        2,
        (),
        (
            "secret",
            "api_key",
            "apikey",
            "passwd",
            "credential",
            "debug = true",
            "debug=true",
            "allowed_hosts",
            "verify=false",
            "verify = false",
            "insecureskipverify",
            "cors_allow_all",
            "cors_origin",
            "secure_ssl",
            "secure_hsts",
            "secure_proxy",
            "x_frame",
        ),
    ),
    # A07 authentication, sessions, tokens and weak crypto
    (
        "auth_and_crypto",
        2,
        (),
        (
            "check_password",
            "set_password",
            "authenticate(",
            "jwt",
            "bearer",
            "session",
            "make_password",
            "md5",
            "sha1",
            "rc4",
            "math/rand",
            "math.random",
            "random.randint",
            "random.choice",
            "random.random",
        ),
    ),
)

# SQL assembled from pieces (the actual injection pattern), as opposed to merely running SQL.
_STRING_BUILT_SQL = re.compile(
    r"(?:select|insert into|update|delete from)\b[^\n]{0,200}(?:%s|%d|\{\w|\"\s*\+|sprintf|\.format\()", re.IGNORECASE
)
_SQL_HINTS = ("select ", "insert into", "update ", "delete from")


def content_signals(content):
    """[(signal_name, weight), ...] for every signal group present in `content`. Pure."""
    lowered = content.lower()
    found = []
    for name, weight, case_sensitive, case_insensitive in CONTENT_SIGNALS:
        hit = any(token in content for token in case_sensitive) or any(token in lowered for token in case_insensitive)
        if not hit and name == "injection_sinks":
            hit = any(hint in lowered for hint in _SQL_HINTS) and _STRING_BUILT_SQL.search(content) is not None
        if hit:
            found.append((name, weight))
    return found


# Path components that mark scaffolding rather than shipped application logic. Test helpers
# (Mattermost's storetest/, testlib) are dense in SQL and auth calls, so without this they
# outrank the real handlers; tooling directories (scripts/, migrations/) are one-off code.
TEST_PATH_PENALTY = 3.0
TOOLING_PATH_PENALTY = 1.5
_TEST_DIRS = frozenset(
    {
        "test",
        "tests",
        "testing",
        "testdata",
        "testutil",
        "testutils",
        "testlib",
        "storetest",
        "mocks",
        "mock",
        "fixtures",
        "fixture",
        "e2e",
        "cypress",
        "spec",
        "specs",
        "__tests__",
    }
)
_TOOLING_DIRS = frozenset({"scripts", "tools", "examples", "migrations", "demo", "docs"})


def path_penalty(path, root=None):
    """TEST_PATH_PENALTY for test scaffolding, TOOLING_PATH_PENALTY for dev tooling, else 0.
    Components are taken relative to `root` (the target's source dir) so a checkout that
    happens to live under a folder called "tests" doesn't penalize every file."""
    relative = os.path.relpath(path, root) if root else path
    parts = re.split(r"[\\/]", relative.lower())
    directories, stem = parts[:-1], os.path.splitext(parts[-1])[0]
    if (
        any(part in _TEST_DIRS for part in directories)
        or stem.startswith("test_")
        or stem.endswith(("_test", "_tests", "_mock", "_mocks"))
        or "testutil" in stem
        or "test_util" in stem
        or "test_helper" in stem
    ):
        return TEST_PATH_PENALTY
    if any(part in _TOOLING_DIRS for part in directories):
        return TOOLING_PATH_PENALTY
    return 0.0


def _read_head(file_path):
    try:
        with open(file_path, encoding="utf-8", errors="ignore") as f:
            return f.read(SCAN_HEAD_CHARS)
    except OSError:
        return None


def rank_by_content(files, read_head=_read_head, root=None):
    """
    Orders `files` by how likely they are to hold something worth an LLM call:
    [(path, score, [signal names]), ...], best first. Score = content signals + a small
    bonus when the path also matches SECURITY_RELEVANT_KEYWORDS (see rank_by_security_relevance),
    minus TINY_FILE_PENALTY for near-empty files and path_penalty() for test scaffolding and
    dev tooling. Ties go to the larger file (more code to go wrong), then to the original
    order, so the result is deterministic.

    Nothing is dropped: a small project with fewer files than MAX_FILES still scans them all,
    and an unreadable file just sorts last (the scan loop reports the real error itself).
    `read_head` is injectable so this stays testable without touching the filesystem; `root` is
    the target's source dir, so path_penalty() only looks at directories inside it.
    """
    unique_relevant, repeated_relevant, _ = _path_tiers(files)
    path_bonus = {path: UNIQUE_RELEVANT_PATH_BONUS for path in unique_relevant}
    path_bonus.update({path: REPEATED_RELEVANT_PATH_BONUS for path in repeated_relevant})

    scored = []
    for index, path in enumerate(files):
        head = read_head(path) or ""
        signals = content_signals(head)
        score = sum(weight for _, weight in signals) + path_bonus.get(path, 0.0) - path_penalty(path, root)
        if len(head) < MIN_MEANINGFUL_CHARS:
            score -= TINY_FILE_PENALTY
        scored.append((path, score, [name for name, _ in signals], len(head), index))

    scored.sort(key=lambda entry: (-entry[1], -entry[3], entry[4]))
    return [(path, score, signals) for path, score, signals, _, _ in scored]


# At or above this share of failed files, B3's result is "error" rather than
# "partial": a scan where half the files were never analyzed can't be trusted
# to say the code is clean.
B3_ERROR_FAILURE_RATIO = 0.5


def scan_status(failed, total):
    """ "complete" when every file was analyzed, "error" when the failure share
    reaches B3_ERROR_FAILURE_RATIO, "partial" in between."""
    if failed == 0:
        return "complete"
    if failed / total >= B3_ERROR_FAILURE_RATIO:
        return "error"
    return "partial"


def run_static_analysis(pipeline_results, ask_llm, target_profile=None):
    """
    B3's scan loop, LLM calls, and result-filtering - moved here from
    main.py so this module (like blocks/generate_payloads.py,
    blocks/analyze_results.py, etc.) owns its own block's actual logic
    instead of just file-listing/prompt-building. `ask_llm` is taken as a
    parameter rather than imported, same pattern already used by
    blocks/analyze_results.py and blocks/correlate_results.py, so a caller
    can substitute a fake/mock for it without patching this module directly.
    """
    target_profile = target_profile or MATTERMOST
    logger.info(f"Executing B3: Static Analysis (target={target_profile.name})...")

    # Target-scoped cache filename - a real bug found live 2026-08-10:
    # a single shared "results/files_list.txt" meant whichever target ran
    # B3 first got cached forever, and every other target silently reused
    # its (wrong-tech-stack) file list instead of ever scanning its own.
    files_list_path = f"results/{target_profile.name}_files_list.txt"
    files = load_files_list(files_list_path) or scan_and_save_files(
        target_profile.source_dir,
        output_file=files_list_path,
        extensions=target_profile.source_extensions,
        exclude_dirs=target_profile.source_exclude_dirs,
        relevant_dirs=target_profile.source_relevant_dirs,
        exclude_file_suffixes=target_profile.source_exclude_file_suffixes,
    )
    logger.info(f"Total files listed: {len(files)}")

    ranked = rank_by_content(files, root=target_profile.source_dir)[:MAX_FILES]
    logger.info(
        "B3 file selection (score, signals): "
        + "; ".join(
            f"{os.path.basename(path)} ({score:g}: {', '.join(signals) or 'none'})" for path, score, signals in ranked
        )
    )

    results = []
    # Files that produced no usable analysis (LLM call failed, unparsable or
    # wrongly-shaped answer, unreadable file). Tracked separately from `results`
    # because "0 findings" and "0 files were actually analyzed" mean opposite
    # things, and the saved status has to tell them apart.
    failed_files = []

    files_to_scan = [path for path, _, _ in ranked]
    total_files = len(files_to_scan)
    for index, file_path in enumerate(files_to_scan, start=1):
        try:
            with open(file_path, encoding="utf-8", errors="ignore") as f:
                content = f.read()[:SCAN_HEAD_CHARS]  # safety truncation

            logger.info(f"Analyzing ({index}/{total_files}): {os.path.basename(file_path)}...")
            prompt = get_analysis_prompt(number_lines(content))
            llm_response = ask_llm(prompt)
            logger.debug(f"RAW LLM RESPONSE: {llm_response}")

            if is_llm_error(llm_response):
                reason = f"{llm_response['vulnerability']}: {llm_response.get('evidence', '')}"
                logger.error(f"[-] LLM call failed for {file_path} - {reason}")
                failed_files.append({"file": file_path, "reason": reason})
                continue

            # It must be a list (array), as the prompt asks
            if isinstance(llm_response, list):
                for finding in llm_response:
                    # Filter 1: a valid vulnerability was detected
                    if finding.get("vulnerability") not in ["None", "None/Detected", None]:
                        # Filter 1b: a genuine finding always cites a real line number
                        # (the prompt's own format spec requires it). "line": 0/missing
                        # means the model fabricated a "not found" placeholder entry
                        # instead of omitting the category, despite the prompt saying
                        # not to - real bug found live 2026-08-10 against NaViQ's
                        # run_batch_evaluations.py: {"vulnerability": "Broken Access
                        # Control", "evidence": "No clear authorization checks found...",
                        # "line": 0, "confidence": "medium"} - a real vulnerability name/
                        # confidence pair that's actually describing its own absence.
                        if not finding.get("line"):
                            logger.debug(f"[-] Skipped placeholder 'not found' entry: {finding.get('vulnerability')}")
                            continue

                        # Filter 2: only keep confidence 'high' or 'medium'
                        confianza = finding.get("confidence", "").lower()
                        if confianza in ["high", "medium"]:
                            finding["file"] = file_path
                            # Stable identity so a dynamic attempt can name the
                            # exact finding it tested (blocks/finding_ids.py).
                            finding["finding_id"] = static_finding_id(finding)
                            results.append(finding)
                            logger.info(f"[+] Saved: {finding.get('vulnerability')} ({confianza})")
            else:
                logger.warning(f"[-] Unexpected format from LLM for {file_path}")
                failed_files.append({"file": file_path, "reason": "unexpected response format from LLM"})

        except Exception as e:
            logger.error(f"Error processing {file_path}: {e}")
            failed_files.append({"file": file_path, "reason": str(e)})

    status = scan_status(len(failed_files), total_files)
    if status != "complete":
        logger.warning(f"B3 {status}: {len(failed_files)} of {total_files} files could not be analyzed.")

    # Store in the central results dict
    pipeline_results["B3"] = {
        "status": status,
        "total_scanned": total_files,
        "failed_files": len(failed_files),
        "failures": failed_files,
        "findings": results,
    }

    # Persist the JSON output to /results for the UI
    os.makedirs("results", exist_ok=True)
    with open(result_path(target_profile.name, "B3_static.json"), "w", encoding="utf-8") as f:
        json.dump(pipeline_results["B3"], f, indent=4)

    logger.info(f"B3 finalized. Findings detected: {len(results)}")
    # Returned so api.py's step loop can stop the run on status "error" instead
    # of carrying an empty result on into the paid B5-B9 blocks.
    return pipeline_results["B3"]
