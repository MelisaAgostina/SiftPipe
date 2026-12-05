import base64
import hashlib
import json
import os
import re
from urllib.parse import parse_qsl, unquote_plus, urlsplit

from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
from playwright.sync_api import sync_playwright

from blocks.crawler import is_same_origin
from blocks.human_review import drop_destructive
from blocks.idor_probe import run_idor_probe
from blocks.mattermost_auth import find_working_selector
from blocks.targets import MATTERMOST, evidence_dir, result_path
from blocks.taxonomy import infer_taxonomy

PLAYWRIGHT_HEADLESS = os.getenv("PLAYWRIGHT_HEADLESS", "false").lower() == "true"

# SQLi/command-injection/misconfiguration marker detection previously ran as
# three separate `any(m in bl for m in markers)` passes, each re-scanning the
# same lowercased response body from scratch. Combined into one regex
# alternation scanned once per response (_scan_response_body_markers) -
# marker text/behavior is unchanged, only how many times `bl` gets walked.
_SQLI_BODY_MARKERS = ("syntax error", "sqlstate", "sql error", "database error")
_COMMAND_INJECTION_BODY_MARKERS = (
    "command not found",
    "sh:",
    "/bin/",
    "uid=",
    "root:",
    "permission denied",
    "no such file",
)
_MISCONFIGURATION_BODY_MARKERS = ("traceback", "exception", "stack trace", "ora-", "server error")

_BODY_MARKER_CATEGORY = {
    marker: category
    for category, markers in (
        ("sqli", _SQLI_BODY_MARKERS),
        ("command_injection", _COMMAND_INJECTION_BODY_MARKERS),
        ("misconfiguration", _MISCONFIGURATION_BODY_MARKERS),
    )
    for marker in markers
}
_BODY_MARKER_PATTERN = re.compile("|".join(re.escape(marker) for marker in _BODY_MARKER_CATEGORY))


def _scan_response_body_markers(body_lower):
    """One pass over `body_lower` returning the set of marker categories
    ("sqli", "command_injection", "misconfiguration") found in it, instead
    of a separate any(...) loop re-scanning the string per category."""
    return {_BODY_MARKER_CATEGORY[match.group()] for match in _BODY_MARKER_PATTERN.finditer(body_lower)}


# Response bodies never come from a submission — a stylesheet/script/image
# fetched incidentally around the same time as the real submit shouldn't be
# mistaken for it. Kept as a second filter alongside method=="POST" (browsers
# don't POST to fetch static assets in practice, but defense in depth is
# cheap here) — MULTI_TARGET_PLAN.md Phase 3, Task 3.2.
_STATIC_ASSET_EXTENSIONS = (
    ".css",
    ".js",
    ".mjs",
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".svg",
    ".ico",
    ".woff",
    ".woff2",
    ".ttf",
    ".eot",
    ".map",
)

# Never auto-filled by _fill_sibling_fields()'s generic text/select handling:
# hidden fields carry server-set values (CSRF tokens, foreign keys) that must
# survive untouched; submit/button/reset/image aren't data fields. File
# inputs used to be in this set too, but a *required* file field left empty
# blocks the whole submission (browser-level "This field is required.")
# before the payload field is ever processed - same bug class as the
# sibling-field gap this function already exists to close, found live
# against NaViQ's navitools tools (confirmed via a screenshot showing that
# exact message with the payload still sitting unsent in the field next to
# it). File inputs now get a dummy PNG via set_input_files() instead (see
# the field_type == "file" branch below). B7's separate skip of
# fileUploadInput as an injection *target* in run_payloads() is unrelated -
# that's about not generating payloads for the file field itself, not about
# satisfying its required-ness as a sibling.
_SKIP_FIELD_TYPES = {"hidden", "submit", "button", "reset", "image"}

# A real, minimal 1x1 transparent PNG (67 bytes) - not a stub, since
# navitools' own client-side validation checks file type (and size) before
# ever hitting the server, so an arbitrary byte string wouldn't pass it.
_DUMMY_PNG_BYTES = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00"
    b"\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc\x00\x01\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
)

# Content-based file-upload attack payloads (CWE-434/CWE-79: the upload is
# well-formed under its declared type, but a reader that trusts that type
# without sanitizing content executes the embedded script). Unlike the
# filename-shaped attacks above (where only the *name* matters and the bytes
# stay an inert placeholder), these two the bytes themselves ARE the attack -
# so, unlike every other payload class in this file, they are not built from
# build_prompt()'s free-form LLM output. generate_payloads.py's
# _FILE_UPLOAD_ATTACK_RULE instead asks the model for one of these two exact,
# exact-vocabulary token strings when (and only when) the weakness actually
# concerns file *content* validation rather than the filename - the model
# picks *whether* this attack class fits, never *what bytes* get sent.
# Keeping the bytes hand-built and reviewed here, not LLM-generated, is the
# same reasoning blocks/idor_probe.py's hand-built _IdorSpec entries use:
# this file sends real network/filesystem traffic, so what it sends has to
# be something a human actually read, not something an LLM improvised live.
#
# Both scripts are deliberately inert (they only set document.title) - this
# probe proves "the server/renderer executes embedded script from an
# uploaded file", which is the real vulnerability, without needing a
# destructive payload to do it. If it fires, it only fires inside this run's
# own Playwright-controlled browser context (checking our own seeded
# account's view), never against a third party.
CONTENT_SVG_XSS = "SIFTPIPE_CONTENT_SVG_XSS"
CONTENT_GIF_JS_POLYGLOT = "SIFTPIPE_CONTENT_GIF_JS_POLYGLOT"

_SVG_XSS_BYTES = (
    b'<?xml version="1.0" encoding="UTF-8"?>\n'
    b'<svg xmlns="http://www.w3.org/2000/svg" width="1" height="1">'
    b'<script>document.title="SIFTPIPE_XSS_MARKER_SVG"</script>'
    b"</svg>"
)

# A real, minimal 1x1 transparent GIF (the same well-known tracking-pixel
# bytes used across the web, here decoded from its standard base64 form
# rather than hand-typed hex) with a <script> tag appended after the GIF's
# own trailer byte (0x3B). This is the classic "GIF/JS polyglot" technique
# (see e.g. OWASP's file-upload testing guide): an image decoder stops
# reading at the trailer and never sees the trailing bytes, so the file is
# a fully valid GIF - but a browser that gets tricked into rendering it as
# HTML (e.g. because the server serves it without Content-Disposition or a
# nosniff header) does not require a leading <html> tag to find and execute
# a <script> tag anywhere in the byte stream, polyglot garbage included.
_GIF_JS_POLYGLOT_BYTES = (
    base64.b64decode("R0lGODlhAQABAAAAACH5BAEKAAEALAAAAAABAAEAAAICTAEAOw==")
    + b"\n<script>document.title='SIFTPIPE_XSS_MARKER_GIF'</script>\n"
)

_CONTENT_UPLOAD_PAYLOADS = {
    CONTENT_SVG_XSS: {"name": "probe.svg", "mimeType": "image/svg+xml", "buffer": _SVG_XSS_BYTES},
    CONTENT_GIF_JS_POLYGLOT: {"name": "probe.gif", "mimeType": "image/gif", "buffer": _GIF_JS_POLYGLOT_BYTES},
}


def _file_upload_args(payload):
    """
    What to actually hand Playwright's set_input_files() for a file-type
    attack target: one of the two hand-built content payloads above when
    `payload` names one by its exact token, otherwise the original
    filename-attack behavior unchanged - `payload` itself as the filename,
    with the harmless dummy PNG bytes B7 has always sent (the attack is the
    name, not the content, for every other file-upload payload).
    """
    return _CONTENT_UPLOAD_PAYLOADS.get(payload) or {
        "name": payload,
        "mimeType": "image/png",
        "buffer": _DUMMY_PNG_BYTES,
    }


# Keyword match against name/id/placeholder first (more specific than the
# HTML type, e.g. a plain text input named "phone"), falls back to the type
# itself, then a generic value. Deliberately simple string heuristics, not
# an LLM call — this is filling out *other* fields to get past ordinary
# "required field" validation, not generating the security-relevant value,
# and an LLM call per sibling field per payload would burn through B5's
# already-tight Anthropic budget for no real benefit here.
_KEYWORD_PLACEHOLDERS = [
    ("email", "test@example.com"),
    ("phone", "1234567890"),
    ("tel", "1234567890"),
    ("url", "https://example.com"),
    ("website", "https://example.com"),
    ("zip", "12345"),
    ("postal", "12345"),
    ("city", "Testville"),
    ("country", "Testland"),
    ("address", "123 Test St"),
    ("company", "Test Co"),
    ("subject", "Test subject"),
    ("message", "Test message"),
    ("name", "Test User"),
]

_TYPE_PLACEHOLDERS = {
    "email": "test@example.com",
    "tel": "1234567890",
    "url": "https://example.com",
    "number": "1",
    "date": "2000-01-01",
    "password": "Passw0rd!1",
}


def _numeric_sibling_value(min_attr, max_attr):
    """A sibling number field with a real `min` (e.g. Juice Shop's mobile
    number field, min="1000000") rejects the generic placeholder "1" -
    Angular's own client-side validator keeps the field (and the whole
    form) invalid, the submit button stays disabled, and the injected
    payload in every OTHER field of that same form never reaches a real
    POST. Confirmed live in Juice Shop's Phase 5 measured run (2026-12-04):
    this was the majority failure cause once the selector-drift bug (see
    _build_selector()) was fixed and fills actually started succeeding.
    Picks a value inside [min, max] when either bound is given; "1" stays
    the default for the common unconstrained case."""
    try:
        lo = int(min_attr) if min_attr not in (None, "") else None
    except ValueError:
        lo = None
    try:
        hi = int(max_attr) if max_attr not in (None, "") else None
    except ValueError:
        hi = None
    if lo is not None:
        return str(lo)
    if hi is not None:
        return str(min(hi, 1))
    return "1"


def _guess_placeholder_value(field_type, name=None, field_id=None, placeholder=None, min_attr=None, max_attr=None):
    """
    Picks a plausible value for a sibling field B7 isn't targeting with the
    payload, so a server-side "this field is required" rejection doesn't
    stop the injected field from ever reaching real validation/processing
    logic. Real gap found live: NaViQ's contact form has 3 required fields
    (name/email/message), only one of which B7 was ever filling — the other
    two being empty made the server reject the whole submission before the
    payload field was genuinely processed, an undercount indistinguishable
    from "not vulnerable" in B7's own output.
    """
    haystack = " ".join(filter(None, [name, field_id, placeholder])).lower()
    for keyword, value in _KEYWORD_PLACEHOLDERS:
        if keyword in haystack:
            return value
    if (field_type or "").lower() == "number":
        return _numeric_sibling_value(min_attr, max_attr)
    return _TYPE_PLACEHOLDERS.get((field_type or "").lower(), "test")


# Proxy every non-target request is sent to - see _chromium_launch_args().
# .invalid is reserved (RFC 6761) and never resolves, so nothing can answer.
_DEAD_PROXY_HOST = "siftpipe-egress-blocked.invalid"


def _chromium_launch_args(target):
    """
    Extra Chromium launch args for target.restrict_browser_to_own_origin
    targets (Juice Shop only) - forces every hostname except the target's
    own to fail DNS resolution outright (~NOTFOUND, not an IP literal like
    0.0.0.0 - connecting to 0.0.0.0 can resolve to localhost/loopback on
    some systems, which would make "blocked" actually reach services on
    the browser's own container; a resolution failure has no such
    ambiguity), so Chromium can never even open a TCP connection to
    anything else, regardless of request type.

    This is the fix for a real gap _restrict_context_to_target_origin()
    (context.route()) alone left open, found live 2026-12-03: Juice Shop's
    own "/redirect?to=..." link is a same-origin request that responds with
    a server-side redirect to an external site - Playwright's route API
    does not re-invoke the handler for that redirect's main-frame
    navigation the way it does for ordinary subresource requests, so a
    routed-only restriction let the browser's top-level navigation reach
    the external site anyway. DNS-level blocking catches navigations and
    subresources alike, since nothing can connect at all once the hostname
    fails to resolve - confirmed live against this exact redirect.

    The DNS rule alone left two things open (review follow-up, 2026-12-04):
    it allows the target's whole hostname, so a redirect to another port on
    that same host still connected (seen live in a probe); and whether it
    governs a URL that is already an IP literal (e.g.
    http://169.254.169.254/...) is a Chromium implementation detail rather
    than something the flag promises. The second pair of args removes
    both: every request, whatever its host, is sent through a proxy that
    cannot be reached, and only the target's own host:port bypasses it.
    The proxy decision is made per request in Chromium's network stack,
    redirect hops and IP literals included, so any of those fails with
    ERR_PROXY_CONNECTION_FAILED instead of connecting. Chromium never falls
    back to a direct connection when a fixed --proxy-server fails.
      - The proxy host uses the reserved .invalid TLD (RFC 6761: never
        resolves), and the DNS rule above also maps it to ~NOTFOUND, so
        there are two independent reasons nothing can answer on it. That
        doesn't depend on a port happening to be closed, as 127.0.0.1:<port>
        would.
      - <-loopback> removes Chromium's built-in "never proxy localhost /
        127.0.0.1 / [::1]" exception. Without it, a redirect to
        http://127.0.0.1:8000 would reach siftpipe-api's own listener inside
        the browser's container.
      - The bypass entry carries the port when base_url has one, so even
        another port on the target's own host goes through the dead proxy.
      - Consequence: base_url must use a non-loopback hostname (Juice Shop
        is always http://juiceshop:3000). Chromium won't exempt "localhost"
        once <-loopback> is set, so a localhost base_url would block the
        target itself - it fails closed, not open.

    _navigated_cross_origin() stays as a detection backstop in case any of
    this ever stops holding (e.g. a Chromium behavior change).

    No-op (empty list) for every target that doesn't opt in - no behavior
    change for Mattermost/NaViQ's browser launches.
    """
    if not target.restrict_browser_to_own_origin:
        return []
    parts = urlsplit(target.base_url)
    hostname = parts.hostname or ""
    bypass_host = f"{hostname}:{parts.port}" if parts.port else hostname
    return [
        f"--host-resolver-rules=MAP * ~NOTFOUND,EXCLUDE {hostname}",
        f"--proxy-server=http://{_DEAD_PROXY_HOST}:1",
        f"--proxy-bypass-list={bypass_host};<-loopback>",
    ]


def _navigated_cross_origin(page, target):
    """
    True if page.url has left target.base_url's origin, for a target that
    opted into restrict_browser_to_own_origin (Juice Shop only) - a
    detection backstop behind the preventive layers
    (_restrict_context_to_target_origin's context.route(),
    _chromium_launch_args's --host-resolver-rules and dead --proxy-server).
    Added 2026-12-03 for a redirect straight to an IP literal, which
    context.route() doesn't see (Playwright doesn't re-invoke the route
    handler for a redirected main-frame navigation) and the DNS rule isn't
    guaranteed to govern; since 2026-12-04 the proxy layer blocks that case
    too, so this should never fire - it is kept so that a future Chromium
    or Playwright change that weakens a preventive layer shows up as a
    flagged anomaly instead of passing silently. This never blocks anything by itself; callers use it to
    flag a navigation that still got through as an anomaly instead of
    ordinary "visited/attacked the target" output. False (never checked)
    for every target that doesn't opt in.
    """
    if not target.restrict_browser_to_own_origin:
        return False
    return not is_same_origin(page.url, target.base_url)


def _restrict_context_to_target_origin(context, target):
    """
    When target.restrict_browser_to_own_origin is set (Juice Shop only -
    security-review mitigation, 2026-12-03), aborts every request this
    context makes that isn't same-origin with target.base_url, so the
    browser attacking a deliberately vulnerable target can never reach the
    sidecar or any other internal host, regardless of what that target's
    own pages try to load or redirect to (confirmed live: Juice Shop's own
    "/redirect?to=..." link sends the browser to an external third-party
    site - a plain allowlist of "known-sensitive" hosts to block would
    have to anticipate that too; restricting to "only the thing being
    attacked" doesn't need to). No-op for every other target (the default,
    False) - no behavior change for Mattermost/NaViQ, whose pages may
    legitimately load cross-origin assets (fonts, CDN scripts) this would
    otherwise break.
    """
    if not target.restrict_browser_to_own_origin:
        return

    def _block_other_origins(route):
        if is_same_origin(route.request.url, target.base_url):
            route.continue_()
        else:
            route.abort()

    context.route("**/*", _block_other_origins)


def _dismiss_pre_login_dialogs(page, target):
    """
    Best-effort click-through for TargetProfile.pre_login_dismiss_selectors,
    in order - Juice Shop's cookie-consent banner and welcome modal both
    cover the login form on first load (verified live 2026-12-03); empty
    for Mattermost/NaViQ, so this is a no-op for them. A selector that
    doesn't match (already dismissed, or a target with none at all) is
    skipped, same "one uncooperative element shouldn't stop the rest"
    pattern as _fill_sibling_fields().
    """
    for selector in target.pre_login_dismiss_selectors:
        try:
            page.locator(selector).click(timeout=2000)
        except Exception:
            continue


def _wait_for_login_redirect(page, login_path, timeout_ms=15000, poll_interval_ms=200):
    """
    Confirms a post-login redirect by polling page.url directly - the same
    plain string-containment check _still_authenticated() (blocks/
    dynamic_analysis.py) already relies on for every target - instead of
    page.wait_for_url(lambda url: login_path not in url, timeout=...).

    Real gap found live 2026-12-03 against Juice Shop (Angular, hash-based
    routing): after a genuinely successful login, page.url updated to
    .../#/search within 0.5s (confirmed by reading page.url directly), but
    the predicate-based wait_for_url still timed out at 15s regardless.
    Playwright's wait_for_url waits for a real navigation event (CDP
    Page.frameNavigated with a committed navigation); a pure client-side
    hash change via the History API doesn't fire one, even though the URL
    itself is already correct and readable the whole time. Mattermost and
    NaViQ both do a real server-redirect-driven navigation, which still
    fires that event - but polling page.url is exactly equivalent for them
    too (a login_path substring disappearing from page.url, however it got
    there), so this is a strictly more general check, not a narrower one.
    """
    # Iteration-count-bounded, not time.time()-bounded: page.wait_for_timeout()
    # is what actually spends the real time, in both directions - a real
    # Playwright page genuinely sleeps poll_interval_ms per call (so
    # max_polls * poll_interval_ms is still the real timeout budget), while
    # a test double whose wait_for_timeout() is a no-op finishes every
    # iteration instantly instead of this function itself spinning on
    # time.time() for the full real timeout_ms regardless of what the page
    # double does. Gating on time.time() here directly caused a real
    # regression found live: 28 existing tests (none of which cared how
    # _login()'s url settles) each burned a genuine 15 real seconds before
    # this was fixed.
    max_polls = max(1, timeout_ms // poll_interval_ms)
    for attempt in range(max_polls + 1):
        if login_path not in page.url:
            return
        if attempt < max_polls:
            page.wait_for_timeout(poll_interval_ms)
    raise PlaywrightTimeoutError(f"Still on {login_path} {timeout_ms // 1000}s after submitting the login form")


def _login(page, target=None):
    """
    Authenticate into `target` (a blocks.targets.TargetProfile; defaults to
    Mattermost for zero behavior change on existing callers) using its
    selectors/submit strategy from Phase 1 instead of Mattermost-only calls
    — MULTI_TARGET_PLAN.md Phase 3, Task 3.1. Field selectors themselves
    fall back through find_working_selector() if the primary ids ever
    change, same as B4.
    """
    target = target or MATTERMOST
    page.goto(target.login_url, wait_until="domcontentloaded")
    _dismiss_pre_login_dialogs(page, target)

    login_selector = find_working_selector(page, target.login_id_selectors, timeout=30000)
    password_selector = find_working_selector(page, target.password_selectors, timeout=10000)

    page.fill(login_selector, target.username)
    page.fill(password_selector, target.password)

    login_clicked = False

    for submit_selector in target.submit_selectors:
        try:
            btn = page.locator(submit_selector)
            btn.wait_for(state="visible", timeout=5000)
            if not btn.get_attribute("disabled"):
                btn.click()
                login_clicked = True
                break
        except Exception:
            continue

    if not login_clicked:
        page.press(password_selector, "Enter")

    # Same layout-agnostic check as B4's _still_authenticated()/
    # discover_target.py: a real session redirects away from login_path
    # regardless of page layout, so no per-target DOM selector is needed.
    # Replaces the old target.authenticated_selectors wait, which crashed
    # for any discovered target — that field is always empty. Polls page.url
    # directly (_wait_for_login_redirect) rather than Playwright's
    # predicate-based wait_for_url, which can miss a pure client-side
    # hash-route change (see that function's docstring).
    _wait_for_login_redirect(page, target.login_path, timeout_ms=15000)
    print("[B7] Login successful.")


def _is_submission_response(response, base_url):
    """
    Target-agnostic replacement for the old Mattermost-only URL-suffix check
    (MULTI_TARGET_PLAN.md Phase 3, Task 3.2: was method == "POST" and URL
    ending in "/api/v4/posts" or "/api/v4/commands/execute"). True for the
    next same-origin, non-static-asset POST response after the submit
    action — covers both Mattermost's fetch/XHR-based chat API and NaViQ's
    classic Django full-page POST-redirect forms alike:
    page.expect_response() fires for a navigation's own response too, not
    just XHR/fetch, so no target-specific endpoint knowledge is needed.
    method == "POST" alone already excludes Mattermost's GETs like
    /api/v4/posts/{id}/thread that fire right after a new post renders
    (the original concern the old suffix check defended against).
    """
    if response.request.method != "POST":
        return False
    if not is_same_origin(response.url, base_url):
        return False
    path = urlsplit(response.url).path.lower()
    if path.endswith(_STATIC_ASSET_EXTENSIONS):
        return False
    return True


def _normalize_payload_text(value):
    """Browsers turn "\n" in a textarea into "\r\n" on submit, and chat/form
    apps often trim; compare on a normalised form so that alone never makes a
    real reply look unrelated."""
    return value.replace("\r\n", "\n").strip()


def _json_string_values(obj, depth=0):
    """Every string value inside parsed JSON, including JSON that was itself
    stored inside a string value (Mattermost's `props` does this)."""
    if isinstance(obj, str):
        yield obj
        if depth < 3 and obj[:1] in ("{", "["):
            try:
                inner = json.loads(obj)
            except ValueError:
                return
            yield from _json_string_values(inner, depth + 1)
    elif isinstance(obj, dict):
        for value in obj.values():
            yield from _json_string_values(value, depth)
    elif isinstance(obj, list):
        for value in obj:
            yield from _json_string_values(value, depth)


def _multipart_boundary(text, content_type):
    """The "--boundary" delimiter string multipart/form-data parts were split
    on, or None if `text` isn't multipart at all - shared by
    _multipart_text_values() and _multipart_filenames()."""
    match = re.search(r"boundary=([^;]+)", content_type or "", re.IGNORECASE)
    if match:
        return "--" + match.group(1).strip().strip('"')
    if text.startswith("--"):
        return text.split("\r\n", 1)[0].strip()
    return None


def _multipart_text_values(text, content_type):
    """Text of each part of a multipart/form-data body (best effort)."""
    boundary = _multipart_boundary(text, content_type)
    if boundary is None:
        return []
    values = []
    for part in text.split(boundary):
        if "\r\n\r\n" not in part:
            continue
        values.append(part.split("\r\n\r\n", 1)[1].rstrip("\r\n").removesuffix("--").rstrip("\r\n"))
    return values


def _multipart_filenames(text, content_type):
    """
    The filename="..." of each file part of a multipart/form-data body (best
    effort) - the counterpart to _multipart_text_values() for a file-upload
    attempt, where the attempt's payload is the chosen filename, not a text
    field's value. Without this, _request_carries_payload() could never tie
    a file-upload submission back to its attempt (the filename lives in the
    part's Content-Disposition header, before the "\r\n\r\n" split
    _multipart_text_values() reads after - a file part's value there is the
    uploaded bytes, not the name), so every file-upload result would read as
    an unverifiable "error", never a real confirmed/discarded.
    """
    boundary = _multipart_boundary(text, content_type)
    if boundary is None:
        return []
    names = []
    for part in text.split(boundary):
        if "\r\n\r\n" not in part:
            continue
        header_section = part.split("\r\n\r\n", 1)[0]
        match = re.search(r'filename="([^"]*)"', header_section)
        if match:
            names.append(match.group(1))
    return names


def _match_text_for_payload(payload):
    """
    What should actually show up in the real request body for this payload -
    `payload` itself for every ordinary attack, but the real filename
    ("probe.svg"/"probe.gif") for the two content-attack tokens, since
    _file_upload_args() sends that filename over the wire, never the literal
    token text. Without this, _request_carries_payload() would search a real
    multipart body for the string "SIFTPIPE_CONTENT_SVG_XSS" and never find
    it - found live verifying this feature against NaViQ's real upload
    endpoint, where both attempts came back `inconclusive` for exactly that
    reason before this existed.
    """
    content_args = _CONTENT_UPLOAD_PAYLOADS.get(payload)
    return content_args["name"] if content_args else payload


def _request_carries_payload(request, payload):
    """
    True only if this request's body, once decoded, holds the attempt's
    payload as a whole value - raw, JSON (escapes and JSON-inside-a-string
    included), URL-encoded form or multipart. This is what ties a reply to
    the attempt: a background request (a status poll, a typing indicator)
    that fires around the same time has a body with no such value, so it can
    never be mistaken for the reply. Whole-value equality (not "contains"), so
    a short payload can't match by accident inside an unrelated field.
    """
    want = _normalize_payload_text(_match_text_for_payload(payload) or "")
    if not want:
        return False
    try:
        raw = request.post_data_buffer
    except Exception:
        return False
    if not raw:
        return False
    text = raw.decode("utf-8", errors="replace")
    try:
        content_type = (request.headers or {}).get("content-type", "")
    except Exception:
        content_type = ""

    candidates = [text]
    try:
        candidates.extend(_json_string_values(json.loads(text)))
    except ValueError:
        pass
    candidates.extend(value for _key, value in parse_qsl(text, keep_blank_values=True))
    candidates.extend(_multipart_text_values(text, content_type))
    candidates.extend(_multipart_filenames(text, content_type))

    for candidate in candidates:
        if _normalize_payload_text(candidate) == want:
            return True
        if _normalize_payload_text(unquote_plus(candidate)) == want:
            return True
    return False


def _is_reply_to_attempt(response, base_url, payload):
    """A same-origin, non-static POST reply whose request carried this
    attempt's own payload. Replaces taking the first POST reply that arrives
    (_is_submission_response alone), which in a real Mattermost run was an
    unrelated online-status update every time."""
    return _is_submission_response(response, base_url) and _request_carries_payload(response.request, payload)


_REDIRECT_STATUSES = (301, 302, 303, 307, 308)
_MAX_REDIRECT_HOPS = 10


def _resolve_reply(page, response, base_url):
    """
    Turns the tied POST reply into the reply to read. A normal reply is used
    as is. A redirect (Django-style POST -> 302 -> page) has no readable body,
    so the page the browser was sent to is used - but only by walking the
    request's own redirect chain (request.redirected_to), which is created by
    the server's redirect to *this* POST. A later GET that merely arrives
    afterwards is never in that chain, so it's never used.
    Returns (reply_response_or_None, chain, problem_or_None).
    """
    chain = [{"status": response.status, "url": response.url}]
    current = response
    hops = 0
    while current.status in _REDIRECT_STATUSES:
        if hops == 0:
            try:
                page.wait_for_load_state("domcontentloaded", timeout=8000)
            except Exception:
                pass  # chain is checked below either way
        if hops >= _MAX_REDIRECT_HOPS:
            return None, chain, "redirect chain too long"
        try:
            nxt_request = current.request.redirected_to
            nxt = nxt_request.response() if nxt_request is not None else None
        except Exception as e:
            return None, chain, f"redirect chain unreadable: {e}"
        if nxt is None:
            return None, chain, f"redirect chain broken after HTTP {current.status}: no follow-up response"
        if not is_same_origin(nxt.url, base_url):
            return None, chain, "redirect chain left the target origin"
        chain.append({"status": nxt.status, "url": nxt.url})
        current = nxt
        hops += 1
    return current, chain, None


def _reply_fingerprint(status, body):
    """Identifies exactly which reply a verdict was based on."""
    return hashlib.sha256(f"{status}\n{body}".encode("utf-8", errors="replace")).hexdigest()


def _disable_client_validation(page, input_selector):
    """
    Sets noValidate=true on the injected field's enclosing <form>, if any.
    B7 only fills the one field it's targeting — a form with other required
    fields and no novalidate of its own blocks the whole submit client-side
    (the browser's own "Please fill out this field" popup) before any
    request is ever sent, which looks identical to "the target didn't
    respond" in B7's own output. Found live against NaViQ's contact form
    (email/name/message all required) during Phase 4 — confirmed via a
    real screenshot showing the block, not a guess. _fill_sibling_fields()
    (below) now fabricates plausible values for the other fields, so in
    practice this mostly stays a safety net for whatever that doesn't
    handle (custom JS validation, file inputs) rather than the only thing
    standing between "blocked client-side" and a real request.
    """
    try:
        page.locator(input_selector).locator("xpath=ancestor::form").first.evaluate(
            "form => { form.noValidate = true; }"
        )
    except Exception:
        pass


def _fill_sibling_fields(page, input_selector):
    """
    Fills every other empty field in the injected field's <form> with a
    plausible placeholder (_guess_placeholder_value) before submit.
    Complements, doesn't replace, _disable_client_validation(): that's a
    safety net for whatever this doesn't handle (custom JS validation, file
    inputs); this is what actually gets the request past ordinary
    server-side "required field" checks so the payload field has a real
    shot at being processed instead of the whole submission bouncing on an
    unrelated empty field. No-ops cleanly (via the outer try/except) for
    fields with no enclosing <form> at all — e.g. Mattermost's post_textbox,
    same case _submit()'s Enter-key fallback already handles — and for any
    page/locator shape this doesn't recognize, since a sibling-filling
    failure must never take down the actual injection.
    """
    try:
        target = page.locator(input_selector).first
        if target.count() == 0:
            return
        form = target.locator("xpath=ancestor::form").first
        if form.count() == 0:
            return

        not_target = f":not({input_selector})"
        fields = form.locator(f"input{not_target}, select{not_target}, textarea{not_target}")

        for i in range(fields.count()):
            field = fields.nth(i)
            try:
                # Real bug found live against NaViQ's own contact form: it has
                # a spam honeypot (`name="website"`, ordinary type="text",
                # kept off-screen via `position:absolute; left:-9999px` and
                # `aria-hidden="true"` rather than `type="hidden"`).
                # Playwright's own is_visible() doesn't catch off-screen
                # positioning (confirmed live: True for this exact field), so
                # a real user never sees or fills it, but a naive "just check
                # the type attribute" pass would - and filling it would get
                # this submission treated as bot traffic by the target,
                # silently defeating the whole point of this feature. The
                # aria-hidden ancestor check is what actually catches it.
                if field.evaluate("el => !!el.closest('[aria-hidden=\"true\"]')"):
                    continue
                if not field.is_visible():
                    continue

                field_type = (field.get_attribute("type") or "").lower()
                tag = field.evaluate("el => el.tagName.toLowerCase()")

                if tag == "select":
                    if field.evaluate("el => !!el.value"):
                        continue
                    option = field.locator("option[value]:not([value=''])").first
                    if option.count() > 0:
                        field.select_option(option.get_attribute("value"))
                    continue

                if field_type in _SKIP_FIELD_TYPES:
                    continue

                if field_type in ("checkbox", "radio"):
                    # Only required boxes get checked - an optional one
                    # (e.g. "subscribe to our newsletter") isn't blocking
                    # anything, so leave it as a real user would.
                    if field.evaluate("el => el.required && !el.checked"):
                        field.check()
                    continue

                if field_type == "file":
                    # Same treatment as required checkboxes above: only a
                    # *required* file field blocks the submission, so leave
                    # an optional one alone. set_input_files() takes an
                    # in-memory buffer directly - no temp file needed.
                    if field.evaluate("el => el.required"):
                        field.set_input_files(
                            {
                                "name": "test.png",
                                "mimeType": "image/png",
                                "buffer": _DUMMY_PNG_BYTES,
                            }
                        )
                    continue

                if field.input_value():
                    continue  # already has a value (server default etc.) - don't clobber it

                name = field.get_attribute("name")
                field_id = field.get_attribute("id")
                placeholder = field.get_attribute("placeholder")
                min_attr = field.get_attribute("min")
                max_attr = field.get_attribute("max")
                field.fill(
                    _guess_placeholder_value(field_type or "text", name, field_id, placeholder, min_attr, max_attr)
                )
            except Exception:
                continue  # one uncooperative field shouldn't stop the rest
    except Exception:
        pass


def _submit(page, input_selector):
    """
    Triggers submission after a payload has been filled into
    input_selector. Tries a real submit button first, scoped to the same
    <form> as the injected field (the common case for classic multi-field
    forms, e.g. NaViQ's Django forms — confirmed live during Task 0.2 that
    its forms are plain POST, not fetch/XHR) via Playwright's locator
    chaining, not a bare page-wide selector that could click an unrelated
    button elsewhere on the page. Falls back to pressing Enter on the field
    itself when no such button resolves — Mattermost's post_textbox isn't
    inside a <form> with a submit button at all; Enter is how its chat UI
    submits by design, and this fallback preserves that exactly.
    """
    _disable_client_validation(page, input_selector)
    try:
        submit_btn = (
            page.locator(input_selector)
            .locator("xpath=ancestor::form//button[@type='submit'] | ancestor::form//input[@type='submit']")
            .first
        )
        submit_btn.click(timeout=3000)
        return
    except Exception:
        pass
    page.keyboard.press("Enter")


def _execute_one(
    browser, storage_state, page_url, input_selector, payload, pid, target_profile, run_id, field_type=None
):
    """
    Runs one payload in its own browser context — logged in via `storage_state`
    captured once at the start of the run, instead of a fresh login — so each
    payload gets its own video recording alongside its own screenshot, instead
    of one shared clip for the whole run. Navigate to page_url, inject payload
    into input_selector, auto-fill any other empty fields in the same form
    with plausible placeholders (_fill_sibling_fields — otherwise an
    unrelated required field left empty gets the whole submission rejected
    before the payload field is ever really processed), submit it (_submit()
    — a real button when the field is inside a <form>, Enter otherwise) and
    capture the resulting response.

    field_type == "file": the target field itself is a file upload, so
    `payload` (build_prompt()'s filename-shaped string — see
    generate_payloads.py's _FILE_UPLOAD_ATTACK_RULE) is sent as the
    uploaded file's *name* via set_input_files(), not as fill() text, which
    Playwright flatly refuses on a file input ("Input of type "file" cannot
    be filled"). The uploaded bytes stay the same harmless placeholder
    _fill_sibling_fields() already uses for a file field that isn't the
    target - only the name is the attack.
    Uses page.expect_response() scoped to the submit action itself, instead
    of a page-wide listener + fixed sleep — that gave no real correlation
    between "this payload's submission" and "whatever same-origin response
    happened to arrive in the next 2s".
    Screenshot/video paths are scoped under evidence_dir(target_profile.name,
    run_id) (blocks/targets.py) so running two targets back to back, or the
    same target twice, doesn't overwrite one run's evidence files with
    another's — pid alone (e.g. "1_1") is only unique within a single run.
    Returns a result dict.
    """
    base = evidence_dir(target_profile.name, run_id)
    result = {
        "payload_id": pid,
        "status_code": None,
        "response_body": "",
        "content_type": "",
        "screenshot_path": f"{base}/dynamic/screenshot_{pid}.png",
        "video_path": None,
        "error": None,
        # Proof the saved reply belongs to this attempt (see _is_reply_to_attempt /
        # _resolve_reply). reply_verified is True only when a reply was tied to
        # this attempt's own request AND its body could be read.
        "reply_verified": False,
        "reply_url": None,
        "reply_via_redirect": False,
        "reply_chain": [],
        "reply_sha256": None,
        # Detection net, not prevention - see _navigated_cross_origin()'s own
        # docstring (security-review follow-up, 2026-12-03). Only ever True
        # for a target that opted into restrict_browser_to_own_origin.
        "navigated_cross_origin": False,
    }

    context = browser.new_context(storage_state=storage_state, record_video_dir=f"{base}/videos/")
    _restrict_context_to_target_origin(context, target_profile)
    # Same landing-page skip as B4 (blocks/dynamic_analysis.py) — belt-and-suspenders
    # alongside storage_state, in case a Playwright version doesn't carry
    # localStorage over in storage_state.
    context.add_init_script("localStorage.setItem('__landingPageSeen__', 'true');")
    page = context.new_page()

    try:
        page.goto(page_url, wait_until="domcontentloaded", timeout=15000)
        # state="attached" (not the default "visible") - a target can be a real,
        # server-trusted field that's just not on-screen (e.g. Juice Shop's
        # `<input hidden type="text" id="userId">`: type="text", so B5's
        # _UNFILLABLE_FIELD_TYPES check on the `type` attribute doesn't catch
        # it, but the HTML `hidden` attribute still makes it permanently
        # non-"visible" to Playwright). That kind of field is itself a real
        # attack target for mass-assignment/IDOR payloads - a real attacker
        # edits it via devtools or a raw request, not by typing into a visible
        # box - so it's fillable here instead of being excluded as out of
        # scope or timing out trying to satisfy a visibility check that will
        # never pass.
        page.wait_for_selector(input_selector, state="attached", timeout=8000)
        if field_type == "file":
            page.set_input_files(input_selector, _file_upload_args(payload))
        elif page.is_visible(input_selector):
            page.fill(input_selector, payload, timeout=8000)
        else:
            page.eval_on_selector(
                input_selector,
                "(el, value) => { el.value = value; "
                "el.dispatchEvent(new Event('input', { bubbles: true })); "
                "el.dispatchEvent(new Event('change', { bubbles: true })); }",
                payload,
            )
        _fill_sibling_fields(page, input_selector)

        # Eagerly read the body of a matching reply the instant Playwright's
        # "response" event fires - before resuming the Python code below,
        # and crucially before the SPA's own success handler (its subscribe/
        # then callback) gets a chance to run and navigate away. Real bug
        # found live in Juice Shop's Phase 5 measured run (2026-12-04): a
        # genuine 201 Created from the address form (POST /api/Addresss/)
        # was lost reading reply.text() a few lines later, after
        # _submit()'s click had already let the app's own "address created,
        # go to the address list" handler run and evict Chromium's
        # per-frame network buffer first - "Protocol error
        # (Network.getResponseBody): No resource with given identifier
        # found". Keyed by id(response): the response object itself, not
        # its URL (a retried or redirected request can share a URL).
        body_cache = {}

        def _eager_capture_body(response):
            if _is_reply_to_attempt(response, target_profile.base_url, payload):
                try:
                    body_cache[id(response)] = response.text()
                except Exception:
                    pass  # the later, explicit .text() retry below reports why, if it also fails

        page.on("response", _eager_capture_body)
        try:
            try:
                with page.expect_response(
                    lambda r: _is_reply_to_attempt(r, target_profile.base_url, payload), timeout=8000
                ) as response_info:
                    _submit(page, input_selector)
                posted = response_info.value
                reply, chain, problem = _resolve_reply(page, posted, target_profile.base_url)
                result["reply_chain"] = chain
                if reply is None:
                    # The POST was tied to this attempt but nothing readable
                    # follows from it - not tested, never fall back to some other reply.
                    result["error"] = f"Reply could not be tied to this attempt: {problem}"
                else:
                    result["status_code"] = reply.status
                    result["reply_url"] = reply.url
                    result["reply_via_redirect"] = reply is not posted
                    try:
                        result["content_type"] = reply.headers.get("content-type", "")
                    except Exception:
                        pass  # content_type just stays "" - only used to sharpen XSS detection, never load-bearing
                    cached_body = body_cache.get(id(reply))
                    try:
                        result["response_body"] = cached_body if cached_body is not None else reply.text()
                        result["reply_verified"] = True
                        result["reply_sha256"] = _reply_fingerprint(reply.status, result["response_body"])
                    except Exception as body_err:
                        result["error"] = f"Could not read response body: {body_err}"
            except PlaywrightTimeoutError:
                # Surfaced explicitly instead of silently leaving status_code/response_body
                # empty, which looked identical to "submitted cleanly, nothing to report".
                result["error"] = "No matching same-origin POST response carrying this payload observed within 8s"
        finally:
            page.remove_listener("response", _eager_capture_body)

        if _navigated_cross_origin(page, target_profile):
            result["navigated_cross_origin"] = True
            result["error"] = (result["error"] or "") + f" | Navigated cross-origin to {page.url}"

        page.wait_for_timeout(500)  # let the UI settle before the screenshot
        os.makedirs(f"{base}/dynamic", exist_ok=True)
        page.screenshot(path=result["screenshot_path"])

    except Exception as e:
        result["error"] = str(e)
        print(f"[B7]   Error en payload {pid}: {e}")
        # Screenshot on the failure path too - previously only the happy
        # path (line ~369 above) ever took one, so every failed/timed-out
        # attack (the case you most want to see) left screenshot_path
        # pointing at a file that was never written, while the video
        # (recorded unconditionally via record_video_dir) always existed.
        # Best-effort: the page may already be unusable depending on what
        # failed, so a screenshot error here shouldn't shadow the real one.
        try:
            os.makedirs(f"{base}/dynamic", exist_ok=True)
            page.screenshot(path=result["screenshot_path"])
        except Exception:
            pass

    finally:
        # Video only finalizes to disk once the context is closed, so resolve
        # page.video.path() after context.close() and give it this payload's
        # id instead of Playwright's generated UUID filename — same naming
        # scheme as the screenshot above.
        context.close()
        try:
            video_path = page.video.path() if page.video else None
        except Exception:
            video_path = None
        if video_path and os.path.exists(video_path):
            final_path = f"{base}/videos/{pid}.webm"
            try:
                if os.path.exists(final_path):
                    os.remove(final_path)
                os.rename(video_path, final_path)
                result["video_path"] = final_path
            except Exception as e:
                print(f"[B7]   Could not save video for {pid}: {e}")

    return result


def _check_action_link(browser, link_url, pid, target_profile, run_id):
    """
    Anonymous GET against a same-origin, action-shaped link B4 discovered
    (select_action_links(), blocks/crawler.py — a numeric id in the path,
    e.g. /consultas/leido/5) — no storage_state at all, so this checks
    whether the link enforces auth on its own. There's no field to fill or
    submit and no form to react to, so this doesn't reuse _execute_one:
    the navigation's own response status is the whole signal. Evidence
    dir/screenshot handling mirrors _execute_one's for consistency with
    every other B7 finding.

    Also records `final_url` (page.url right after navigation) - real bug
    found live 2026-09-06 against NaViQ: Playwright's page.goto() silently
    follows HTTP redirects and returns the *final* response, so a protected
    page that correctly redirects an anonymous visitor to /login/ (which
    itself renders fine) still reports status_code 200 - the login page's
    own status, not the original request's. Every one of that run's
    "confirmed" Broken_Access_Control findings turned out to be exactly
    this: the evidence screenshot showed NaViQ's real login form, not the
    protected page, proving access was actually denied correctly. The
    caller below now also checks final_url against target_profile.login_path
    before treating a 200 as a real finding, the same "were we bounced back
    to login" signal blocks/dynamic_analysis.py's _still_authenticated()
    already uses elsewhere in this codebase.
    """
    base = evidence_dir(target_profile.name, run_id)
    result = {
        "status_code": None,
        "final_url": None,
        "screenshot_path": f"{base}/dynamic/screenshot_{pid}.png",
        "error": None,
        # Detection net, not prevention - see _navigated_cross_origin()'s own
        # docstring (security-review follow-up, 2026-12-03). Only ever True
        # for a target that opted into restrict_browser_to_own_origin.
        "navigated_cross_origin": False,
    }
    context = browser.new_context()
    _restrict_context_to_target_origin(context, target_profile)
    page = context.new_page()
    try:
        response = page.goto(link_url, wait_until="domcontentloaded", timeout=15000)
        result["status_code"] = response.status if response else None
        result["final_url"] = page.url
        result["navigated_cross_origin"] = _navigated_cross_origin(page, target_profile)
        os.makedirs(f"{base}/dynamic", exist_ok=True)
        page.screenshot(path=result["screenshot_path"])
    except Exception as e:
        result["error"] = str(e)
    finally:
        context.close()
    return result


_AUTOGENERATED_ID_RE = re.compile(r"^mat-[a-z-]+-\d+$")


def _is_autogenerated_id(field_id):
    """Angular Material's _IdGenerator hands out ids like "mat-input-3" from
    a single counter for the whole running app, not one scoped to a page's
    own DOM - it keeps counting across every Material component instantiated
    earlier in that app's lifecycle (other routes visited first, a shared
    navbar, etc). A number B4's crawl recorded for one page load can land on
    a different element - or no element at all - once B7 opens the same
    route as a fresh page later."""
    return bool(field_id) and bool(_AUTOGENERATED_ID_RE.match(field_id))


_SIGNAL_FORMS_NAME_RE = re.compile(r"^ng\.form\d+\.(.+)$")


def _name_selector(field_name):
    """A field_name is not automatically stable either - Juice Shop's
    address form (address-create.component.html) sets no `name` in its
    template at all; it uses Angular's newer Signal Forms `[formField]`
    directive, which writes its own `name="ng.form<N>.<path>"` from a
    per-app-lifecycle form-instance counter. Confirmed live in the same
    Phase 5 run: B4 recorded "ng.form1.fullName" for the fullName field;
    B7 later found the live element at "ng.form0.mobileNum" - the index
    moved, same as the mat-input ids above, but <path> is written from the
    form model's own field structure and stays correct regardless of the
    index, so match on that suffix instead of the whole autogenerated
    string. A plain, template-written name (no "ng.formN." prefix - every
    NaViQ/Mattermost field seen so far) still gets an exact match."""
    m = _SIGNAL_FORMS_NAME_RE.match(field_name or "")
    if m:
        return f"[name$='.{m.group(1)}']"
    return f"[name='{field_name}']"


def _build_selector(field_id, field_name):
    """
    Pure selector-building logic, extracted for testability. Real bug found
    live during Phase 4 Task 4.2's verification run against NaViQ: B4's
    extract_forms() (blocks/dynamic_analysis.py) uses the literal string
    "unknown" as its sentinel for "this element has no id/name attribute"
    (`field.get_attribute("id") or "unknown"`), which B5 passes straight
    through into validated_payloads.json. The old inline version guarded
    `field_name != "unknown"` but not `field_id != "unknown"` — so any
    field without a real id produced the selector "#unknown", which can
    never match a real element. Nearly every NaViQ form field lacks an id
    (confirmed in Phase 2's Task 2.2 review), so this silently broke almost
    every payload run against it: 15/15 timed out in the run that caught
    this, all against the bogus "#unknown" selector. Mattermost's fields
    mostly do have real ids (post_textbox, input_loginId, ...), which is
    why this went unnoticed until a target without that habit showed up.

    Second real bug, caught live in Juice Shop's Phase 5 measured run
    (2026-12-04): a *present*, non-"unknown" field_id isn't automatically
    trustworthy - see _is_autogenerated_id()'s docstring. One payload aimed
    at the "fullName" field (recorded id "mat-input-3") was delivered to the
    mobileNum field instead, and 34 of 80 other attempts timed out waiting
    for a "mat-input-N" selector absent from the page B7 actually loaded.
    When the id looks autogenerated and a real field_name is available, the
    name wins; the id is still the last resort when no usable name exists,
    since a stale id beats no selector at all.
    """
    has_id = bool(field_id) and field_id != "unknown"
    has_name = bool(field_name) and field_name != "unknown"
    if has_id and not (has_name and _is_autogenerated_id(field_id)):
        return f"#{field_id}"
    if has_name:
        return _name_selector(field_name)
    if has_id:
        return f"#{field_id}"
    return "textarea"


_XSS_SYNTAX_MARKERS = ("<", ">", "javascript:", "onerror=", "onload=", "onclick=")


def _looks_like_xss_payload(payload):
    """
    A payload with no HTML/JS-significant syntax at all can't demonstrate
    reflected XSS just by being echoed back verbatim. Real bug found in this
    project's own run history (siftpipe_history.db, runs 6 and 8): SQLi/
    command-injection test payloads — 'SELECT * FROM users WHERE id = 1',
    "ls -l; echo 'Command Injection'" — got tagged XSS_reflected purely
    because Mattermost's chat legitimately echoes back whatever you post,
    which every payload does regardless of shape. Gating on the payload's
    own syntax closes that off without needing to know anything target-
    specific.
    """
    pl = (payload or "").lower()
    return any(marker in pl for marker in _XSS_SYNTAX_MARKERS)


def _looks_like_html_response(content_type, body):
    """
    A payload reflected inside a JSON API response isn't reflected XSS in
    the traditional sense - a browser doesn't parse/execute JSON as HTML.
    Real gap this closes: Mattermost's POST /api/v4/posts returns the
    message you just sent as a JSON field on every single post, so any
    <script>-shaped payload sent to it would otherwise trigger XSS_reflected
    purely from that expected, harmless echo - the exact same false-positive
    class as _looks_like_xss_payload above, just from the response side
    instead of the payload side. Prefers the Content-Type header when
    present; falls back to sniffing whether the body itself starts like HTML
    when the header is missing or unhelpful (e.g. a fake/test response).
    """
    ct = (content_type or "").lower()
    if "json" in ct:
        return False
    if "html" in ct:
        return True
    return body.lstrip().startswith("<")


def run_payloads(validated_payloads_path, pipeline_results, target_profile=None, run_id=None):
    """
    Reads validated_payloads.json (output of B6) and executes every payload
    via Playwright using a single authenticated browser session against
    `target_profile` (defaults to Mattermost for zero behavior change).
    Named `target_profile`, not `target` — the loop below already uses
    `target` for each payload's own semantic label (e.g. "post_textbox"),
    read straight from validated_payloads.json; reusing the name would
    silently shadow the profile with a string partway through the loop.
    `run_id` (blocks/run_history.py's row id, already known before B7 runs —
    see main.py/api.py) scopes this run's evidence directory so it survives
    later runs of the same target instead of being overwritten by them;
    defaults to "adhoc" for direct/test callers that don't track run history.
    """
    target_profile = target_profile or MATTERMOST
    run_id = run_id if run_id is not None else "adhoc"

    if not os.path.exists(validated_payloads_path):
        raise FileNotFoundError(f"Not found: {validated_payloads_path}")

    with open(validated_payloads_path, encoding="utf-8") as f:
        raw = json.load(f)

    # Support both {payloads: [...]} wrapper and a direct list
    if isinstance(raw, dict):
        validated = raw.get("payloads", [])
    else:
        validated = raw

    # Files saved before the safety filter existed can reach here unchecked
    # (replay, or resume straight into B7), so re-check at execution time too.
    # Known destructive patterns only - not a guarantee about what remains.
    validated, removed = drop_destructive(validated)
    if removed:
        print(f"[B7] {removed} payload(s) matched known destructive patterns and were not run.")

    base = evidence_dir(target_profile.name, run_id)
    os.makedirs(f"{base}/dynamic", exist_ok=True)

    findings = []
    total = 0
    anomalies = 0

    os.makedirs(f"{base}/videos", exist_ok=True)

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=PLAYWRIGHT_HEADLESS, args=_chromium_launch_args(target_profile))
        try:
            # Authenticate once in a throwaway context, then hand its cookies/session
            # to every per-payload context below via storage_state — one login, but
            # each payload still gets its own isolated context (and thus its own
            # video recording), instead of sharing a single context for the whole run.
            login_context = browser.new_context()
            _restrict_context_to_target_origin(login_context, target_profile)
            login_context.add_init_script("localStorage.setItem('__landingPageSeen__', 'true');")
            login_page = login_context.new_page()
            _login(login_page, target_profile)
            storage_state = login_context.storage_state()
            login_context.close()

            for idx, item in enumerate(validated, start=1):
                # ── FIX: guard against flat string items (B6 format mismatch) ──
                if not isinstance(item, dict):
                    print(
                        f"[B7] Warning: item {idx} is a string, not a dict. Skipping it. "
                        f"Check the format of {validated_payloads_path}."
                    )
                    continue

                if item.get("mechanism") == "idor_probe":
                    total += 1
                    idor_finding = run_idor_probe(item, target_profile, run_id)
                    # Not setdefault(): run_idor_probe()'s failure-path returns
                    # explicitly set "payload_id": None (missing/malformed seed,
                    # missing post_text), and setdefault() only fills in a key
                    # that's ABSENT, never one already present with value None -
                    # so the fallback id would never actually apply in exactly
                    # the cases it exists for, leaving the log line and the
                    # saved evidence filename showing the literal text "None".
                    if not idor_finding.get("payload_id"):
                        idor_finding["payload_id"] = f"{idx}_idor"
                    # Printed AFTER the fallback is applied, reading
                    # idor_finding["payload_id"] itself (not the pre-resolution
                    # f"{idx}_idor" local) - same pattern as anon_pid/pid/
                    # link_pid elsewhere in this function: compute the id once,
                    # then use that same value for both the log line and the
                    # saved filename below, so they always agree.
                    print(f"[B7] [{idor_finding['payload_id']}] IDOR probe {item.get('page_url')}")
                    if idor_finding.get("anomaly_detected"):
                        anomalies += 1
                    findings.append(idor_finding)
                    with open(f"{base}/dynamic/b7_{idor_finding['payload_id']}.json", "w", encoding="utf-8") as fh:
                        json.dump(idor_finding, fh, indent=4)
                    continue

                page_url = item.get("page_url") or item.get("action") or item.get("target") or ""
                target = item.get("target") or page_url
                field_id = item.get("field_id")
                field_name = item.get("field_name")
                field_type = item.get("field_type")
                payload_list = item.get("payloads") or []

                selector = _build_selector(field_id, field_name)

                # ── Broken-access-control probe: same submission, no session at all ──
                # Runs once per field (not per payload — this tests whether the
                # endpoint enforces auth, independent of which value is sent), using
                # _execute_one with storage_state=None so browser.new_context() gets
                # neither cookies nor localStorage (JWT-in-localStorage targets are
                # covered too, not just cookie-session ones). A benign probe value
                # (not a real SQLi/XSS payload) keeps this signal clean from the
                # other detection rules below. B4 only discovers pages while
                # authenticated, so this can and does fire on legitimately public
                # forms it also finds (NaViQ's contact form, e.g.) — deliberately
                # left for B8's LLM judgment to sort real gaps from intentionally
                # open endpoints, same as every other rule-based B7 detection.
                total += 1
                anon_pid = f"{idx}_anon"
                # A file field still needs a filename-shaped probe value
                # (set_input_files() is keyed by _execute_one's own
                # field_type branch, not by what this string looks like) -
                # ".png" keeps it a plausible upload rather than an
                # extension-less name some validators reject outright before
                # the access-control question is even reached.
                anon_probe_value = "siftpipe_probe.png" if field_type == "file" else "siftpipe_probe"
                print(f"[B7] [{anon_pid}] auth-probe {field_id or selector} @ {page_url}")
                anon_r = _execute_one(
                    browser, None, page_url, selector, anon_probe_value, anon_pid, target_profile, run_id, field_type
                )
                anon_status = anon_r.get("status_code")
                # navigated_cross_origin excluded here too (defense in depth,
                # see _navigated_cross_origin()'s docstring) - reply_verified
                # alone already requires a same-origin reply
                # (_is_submission_response()), but the page itself could still
                # have moved cross-origin after that reply was captured.
                if (
                    anon_status is not None
                    and 200 <= anon_status < 300
                    and anon_r.get("reply_verified")
                    and not anon_r.get("navigated_cross_origin")
                ):
                    anomalies += 1
                    vuln_taxonomy = infer_taxonomy({"vulnerability": "Broken_Access_Control"})
                    anon_finding = {
                        "payload_id": anon_pid,
                        "target": target,
                        "endpoint": page_url,
                        "field_id": field_id,
                        "payload": anon_probe_value,
                        "static_finding_id": item.get("static_finding_id"),
                        "vulnerability": "Broken_Access_Control",
                        "cwe_id": vuln_taxonomy["cwe_id"],
                        "owasp_category": vuln_taxonomy["owasp_category"],
                        "status_code": anon_status,
                        "anomaly_detected": True,
                        "detections": ["Broken_Access_Control"],
                        "evidence": f"Submission succeeded (HTTP {anon_status}) with no authenticated session at all",
                        "screenshot_path": anon_r.get("screenshot_path"),
                        "video_path": anon_r.get("video_path"),
                        "error": anon_r.get("error"),
                    }
                    findings.append(anon_finding)
                    with open(f"{base}/dynamic/b7_{anon_pid}.json", "w", encoding="utf-8") as fh:
                        json.dump(anon_finding, fh, indent=4)

                for subidx, payload in enumerate(payload_list, start=1):
                    if not isinstance(payload, str):
                        payload = str(payload)

                    total += 1
                    pid = f"{idx}_{subidx}"
                    print(f"[B7] [{pid}] {field_id or selector} @ {page_url} | {repr(payload)[:60]}")

                    raw_r = _execute_one(
                        browser, storage_state, page_url, selector, payload, pid, target_profile, run_id, field_type
                    )

                    # ── Detection rules ──
                    detections = []
                    body = raw_r.get("response_body", "") or ""
                    status = raw_r.get("status_code")
                    content_type = raw_r.get("content_type", "")
                    bl = body.lower()
                    body_markers = _scan_response_body_markers(bl)

                    # Detection net, not prevention - see _navigated_cross_origin()'s
                    # own docstring (security-review follow-up, 2026-12-03). Only
                    # ever set for a target that opted into
                    # restrict_browser_to_own_origin; checked first so it's never
                    # masked by an unrelated detection also firing on the same attempt.
                    if raw_r.get("navigated_cross_origin"):
                        detections.append("Cross_Origin_Navigation")

                    if status == 500 or "sqli" in body_markers:
                        detections.append("SQLi")

                    if (
                        payload
                        and payload in body
                        and _looks_like_xss_payload(payload)
                        and _looks_like_html_response(content_type, body)
                    ):
                        detections.append("XSS_reflected")

                    shell_syms = [";", "&&", "|", "`", "$()"]
                    if any(s in payload for s in shell_syms) and "command_injection" in body_markers:
                        detections.append("Command_Injection")

                    # "document" and "etc/passwd" used to both be in this
                    # marker list. "document" was a real false positive found
                    # live 2026-09-06 against NaViQ - it matches almost any
                    # HTML page, so a ".." payload against an ordinary form
                    # that just re-rendered normally always tripped it.
                    # "etc/passwd" turned out to be worse, found live the
                    # same day against NaViQ's navitools tools: it's a
                    # substring of the payload itself ("../../etc/passwd"),
                    # so a form that simply echoes back what you typed - the
                    # completely normal thing Django does when re-rendering a
                    # form after a *different*, unfilled required field fails
                    # validation (e.g. navitools' required image upload) -
                    # trips it purely from that echo, with no file ever read.
                    # "root:x:" is the one marker left that can't be faked
                    # this way: it's real /etc/passwd content (a line like
                    # "root:x:0:0:root:/root:/bin/bash"), never a substring
                    # of any traversal payload, so reflection alone can't
                    # produce it.
                    if ".." in payload and "root:x:" in bl:
                        detections.append("Path_Traversal")

                    if status == 401:
                        detections.append("Broken_Authentication")
                    if status == 403 or any(k in bl for k in ("not authorized", "forbidden")):
                        detections.append("Broken_Access_Control")

                    if "misconfiguration" in body_markers:
                        detections.append("Security_Misconfiguration")
                        detections.append("Information_Disclosure")

                    detections = list(dict.fromkeys(detections))  # dedup, preserve order
                    if detections:
                        anomalies += 1

                    # status is only ever None when _execute_one never got a real
                    # response to judge (goto()/wait_for_selector()/fill() failed,
                    # or expect_response() itself timed out) - every one of those
                    # paths already sets "error". Without this flag that state is
                    # indistinguishable downstream from "submitted cleanly, no
                    # anomaly found" - real bug found live 2026-09-16: a
                    # resource-starved run had every payload against one field
                    # fail this way (Playwright's own goto() timeout, screenshot
                    # showing Mattermost's loading skeleton, not the real page),
                    # and it silently reported as "0 anomalies" instead of
                    # "N attempts never reached the target".
                    # Also inconclusive when a reply was tied to the attempt but
                    # its body couldn't be read: nothing to judge, so it must not
                    # fall through to "no anomaly -> discarded" downstream.
                    inconclusive = status is None or not raw_r.get("reply_verified")

                    # Map to vulnerability label for B8/B9 matching
                    if "SQLi" in detections:
                        vuln = "Injection"
                    elif "XSS_reflected" in detections:
                        vuln = "XSS"
                    elif detections:
                        vuln = detections[0]
                    else:
                        vuln = "Unknown"

                    vuln_taxonomy = infer_taxonomy({"vulnerability": vuln})

                    # Short evidence snippet
                    evidence = ""
                    if status == 500:
                        evidence = "HTTP 500 returned by target"
                    elif "syntax error" in bl:
                        i = bl.find("syntax error")
                        evidence = body[max(0, i - 80) : i + 200]
                    elif body:
                        evidence = body[:200]

                    finding = {
                        "payload_id": pid,
                        "target": target,
                        "endpoint": page_url,
                        "field_id": field_id,
                        "payload": payload,
                        "static_finding_id": item.get("static_finding_id"),
                        "vulnerability": vuln,
                        "cwe_id": vuln_taxonomy["cwe_id"],
                        "owasp_category": vuln_taxonomy["owasp_category"],
                        "status_code": status,
                        "anomaly_detected": bool(detections),
                        "detections": detections,
                        "evidence": evidence,
                        "inconclusive": inconclusive,
                        "reply_verified": bool(raw_r.get("reply_verified")),
                        "reply_url": raw_r.get("reply_url"),
                        "reply_via_redirect": bool(raw_r.get("reply_via_redirect")),
                        "reply_chain": raw_r.get("reply_chain", []),
                        "reply_sha256": raw_r.get("reply_sha256"),
                        "screenshot_path": raw_r.get("screenshot_path"),
                        "video_path": raw_r.get("video_path"),
                        "error": raw_r.get("error"),
                    }

                    findings.append(finding)

                    # Partial save per payload for inspection
                    with open(f"{base}/dynamic/b7_{pid}.json", "w", encoding="utf-8") as fh:
                        json.dump(finding, fh, indent=4)

            # ── Action-link probe: bare GET links B4 found that look like a
            # resource action (numeric id in the path — select_action_links(),
            # blocks/crawler.py), tested unauthenticated the same way each
            # field's auth-probe above tests forms. No form/payload involved:
            # this is "does this link enforce auth on its own", independent
            # of B5/B6 entirely (there's nothing here for a human to review —
            # it's a structural check, not a generated attack payload), same
            # as the per-field probe. Real gap this closes: a link like
            # /consultas/leido/5 has no form to discover it through at all.
            attack_surface_path = result_path(target_profile.name, "attack_surface.json")
            action_links = []
            if os.path.exists(attack_surface_path):
                with open(attack_surface_path, encoding="utf-8") as f:
                    action_links = json.load(f).get("action_links", [])

            for link_idx, link_url in enumerate(action_links, start=1):
                total += 1
                link_pid = f"link_{link_idx}_anon"
                print(f"[B7] [{link_pid}] auth-probe GET {link_url}")
                link_r = _check_action_link(browser, link_url, link_pid, target_profile, run_id)
                link_status = link_r.get("status_code")
                redirected_to_login = target_profile.login_path in (link_r.get("final_url") or "")
                navigated_cross_origin = link_r.get("navigated_cross_origin")
                # Sibling-path parity fix (security review, 2026-12-03):
                # _check_action_link() already computes navigated_cross_origin
                # (see its own docstring), but this condition never read it -
                # the same exclusion the auth-probe and payload-loop paths
                # already apply was missing here, so a GET that reached
                # another origin could still be misread as a real
                # Broken_Access_Control finding against THIS target.
                if (
                    link_status is not None
                    and 200 <= link_status < 300
                    and not redirected_to_login
                    and not navigated_cross_origin
                ):
                    anomalies += 1
                    vuln_taxonomy = infer_taxonomy({"vulnerability": "Broken_Access_Control"})
                    link_finding = {
                        "payload_id": link_pid,
                        "target": link_url,
                        "endpoint": link_url,
                        "field_id": None,
                        "payload": None,
                        "vulnerability": "Broken_Access_Control",
                        "cwe_id": vuln_taxonomy["cwe_id"],
                        "owasp_category": vuln_taxonomy["owasp_category"],
                        "status_code": link_status,
                        "anomaly_detected": True,
                        "detections": ["Broken_Access_Control"],
                        "evidence": f"GET {link_url} succeeded (HTTP {link_status}) with no authenticated session at all",
                        "screenshot_path": link_r.get("screenshot_path"),
                        "video_path": None,
                        "error": link_r.get("error"),
                    }
                    findings.append(link_finding)
                    with open(f"{base}/dynamic/b7_{link_pid}.json", "w", encoding="utf-8") as fh:
                        json.dump(link_finding, fh, indent=4)
                elif navigated_cross_origin:
                    # Recorded as its own anomaly, same shape as the payload
                    # loop's "Cross_Origin_Navigation" detection - never
                    # folded into Broken_Access_Control, which would
                    # misreport what actually happened (this GET never
                    # confirmed anything about the link's own access
                    # control; it left the target entirely).
                    anomalies += 1
                    cross_origin_taxonomy = infer_taxonomy({"vulnerability": "Cross_Origin_Navigation"})
                    link_finding = {
                        "payload_id": link_pid,
                        "target": link_url,
                        "endpoint": link_url,
                        "field_id": None,
                        "payload": None,
                        "vulnerability": "Cross_Origin_Navigation",
                        "cwe_id": cross_origin_taxonomy["cwe_id"],
                        "owasp_category": cross_origin_taxonomy["owasp_category"],
                        "status_code": link_status,
                        "anomaly_detected": True,
                        "detections": ["Cross_Origin_Navigation"],
                        "evidence": f"GET {link_url} navigated to {link_r.get('final_url')}, outside the target's own origin",
                        "screenshot_path": None,  # redacted - may show the destination's own content, not this target's
                        "video_path": None,
                        "error": link_r.get("error"),
                    }
                    findings.append(link_finding)
                    with open(f"{base}/dynamic/b7_{link_pid}.json", "w", encoding="utf-8") as fh:
                        json.dump(link_finding, fh, indent=4)
        finally:
            # Guarantees the Chromium process always exits, even if a
            # payload/selector error interrupts the loop — otherwise it lingers holding
            # file handles on evidence/*, which could block a concurrent
            # cleanup of that folder (WinError 5 on Windows).
            # Each payload's own context (and video) is already closed inside
            # _execute_one, so there's nothing left to finalize here.
            browser.close()

    final = {
        "status": "complete",
        "total_executed": total,
        "anomalies_found": anomalies,
        "findings": findings,
    }

    pipeline_results["B7"] = final
    with open(result_path(target_profile.name, "B7_dynamic_attacks.json"), "w", encoding="utf-8") as f:
        json.dump(final, f, indent=4)

    print(f"[B7] Finalized - executed: {total} | anomalies: {anomalies}")
    return final
