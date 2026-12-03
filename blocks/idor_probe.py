"""
blocks/idor_probe.py

Candidate generation and live execution for the IDOR (insecure direct object
reference) probe. Spec-driven: each real CWE-639 static finding this probe
can test live is one _IdorSpec entry in _SPECS, not a separately hand-written
function per finding. build_idor_probe_group()/run_idor_probe(), the two
public entry points B5/B7 already call generically, loop over every spec
whose target matches and build/run whichever ones this run's static findings
and seed data actually support - so more than one real finding on the same
target can each get its own live-testable candidate in the same run, not
just one hardcoded "the" probe.

Three specs today, across two targets:
- Mattermost "mattermost_post_unread": api4/post.go line 364 - GETs account
  A's unread-posts list as account B.
- Mattermost "mattermost_incoming_webhook": api4/webhook.go line 269 - GETs
  an incoming webhook account A owns, as account B. Added to prove the
  generalization on a genuinely different finding, not just a second copy
  of the first: a different HTTP resource, a different Mattermost
  permission check (team-wide webhook-management permission plus a
  same-user-or-"manage others" ownership check, rather than post.go's
  per-channel session check).
- NaViQ "naviq_evaluation": evaluation/utils.py line 246 (get_api_result() -
  reached only via pregunta_siguiente(), which already checks ownership
  before reaching it) - GETs account A's evaluation via the
  question-and-options URL as account B. Logs in via NaViQ's Django/allauth
  HTML login form (session cookie + CSRF token, not a token API), unlike
  Mattermost's JSON token API.

Every spec is pure to build (no network, no Playwright, no LLM). Every
runner judges exposure on response content, never on status code alone, and
calls the Anthropic API zero times - this whole feature is a deterministic
HTTP check, not an LLM judgment.
"""

import json
import os
import urllib.parse
from collections.abc import Callable
from dataclasses import dataclass

import requests

from blocks.finding_ids import static_finding_id
from blocks.payload_filter import filter_group
from blocks.targets import MATTERMOST, NAVIQ, idor_seed_path
from blocks.taxonomy import infer_taxonomy

MECHANISM = "idor_probe"


def load_idor_seed(target_profile=None):
    target_profile = target_profile or MATTERMOST
    path = idor_seed_path(target_profile.name)
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        # OSError covers FileNotFoundError plus permission/IO errors beyond
        # it; ValueError covers json.JSONDecodeError and UnicodeDecodeError
        # (both are ValueError subclasses) - any of these means "no usable
        # seed data", never a crash.
        return None


def _usable_seed(seed):
    """
    True only if `seed` has non-empty string user_id/channel_id/post_text -
    the keys the "mattermost_post_unread" spec needs. A seed file that's
    valid JSON but wrongly shaped (a list instead of a dict, a missing key, a
    non-string value) must be treated the same as "no seed data" by every
    caller, not crash deep inside build_idor_probe_group()/run_idor_probe() -
    which, for run_idor_probe() specifically, would abort the whole of B7's
    run (its loop has no per-item try/except), not just this one payload.
    """
    if not isinstance(seed, dict):
        return False
    return all(isinstance(seed.get(key), str) and seed.get(key) for key in ("user_id", "channel_id", "post_text"))


def _usable_webhook_seed(seed):
    """
    True only if `seed` additionally has non-empty string hook_id/
    webhook_marker - the "mattermost_incoming_webhook" spec's own keys,
    alongside (not instead of) _usable_seed()'s keys, since both Mattermost
    specs share one idor_seed.json file. Written by seed.py's optional,
    separately-failing webhook step - a box where incoming webhooks are
    disabled, or where that step hasn't run yet, simply has no usable
    webhook seed, which this spec treats as "don't build this candidate",
    the same as a missing seed file entirely.
    """
    if not isinstance(seed, dict):
        return False
    return all(isinstance(seed.get(key), str) and seed.get(key) for key in ("hook_id", "webhook_marker"))


def _usable_naviq_seed(seed):
    """
    True only if `seed` is shaped the way naviq_create_idor_seed()
    (blocks/environment.py) promises on disk: a dict with a non-empty string
    marker_title and an evaluation_id that is (or safely parses as) a
    non-negative integer. Anything else - including a well-formed Mattermost
    seed sitting at this same path - must be treated as "no usable seed",
    never crash deep inside build_idor_probe_group()/run_idor_probe().
    """
    if not isinstance(seed, dict):
        return False
    if not isinstance(seed.get("marker_title"), str) or not seed.get("marker_title"):
        return False
    evaluation_id = seed.get("evaluation_id")
    if isinstance(evaluation_id, bool):
        return False
    if isinstance(evaluation_id, int):
        return True
    return isinstance(evaluation_id, str) and evaluation_id.strip().isdigit()


@dataclass(frozen=True)
class _IdorSpec:
    """
    One live-testable IDOR candidate: which static finding it answers,
    whether this run's seed data supports it, how to build its endpoint, and
    how its runner should judge exposure. build_idor_probe_group()/
    run_idor_probe() loop over _SPECS so each real CWE-639 finding present in
    a run - not just one hardcoded finding per target - can get its own
    candidate.
    """

    name: str  # Stable id, stashed on the built candidate as "idor_spec" so
    # run_idor_probe() can look the same spec back up later, after the
    # candidate's round trip through validated_payloads.json / human
    # review - the same way static_finding_id/cwe_id/owasp_category already
    # survive that round trip.
    target_name: str
    file_suffix: str
    line: int
    cwe_id: str
    is_seed_usable: Callable[[object], bool]
    build_endpoint: Callable[[dict], str]
    payload_id: Callable[[dict], str]
    marker: Callable[[dict], str]
    content_desc: str  # What account A's seeded content actually is (e.g.
    # "post", "evaluation", "incoming webhook") - generates the
    # rationale/evidence text generically instead of a hand-written sentence
    # per spec.
    substitution_desc: str  # e.g. "substituting the first account's user_id"


_MATTERMOST_POST_SPEC = _IdorSpec(
    name="mattermost_post_unread",
    target_name=MATTERMOST.name,
    # "api4/post.go" (not bare "post.go") is deliberate: against the real
    # Mattermost source tree, a bare "post.go" suffix also matches app/post.go,
    # model/post.go, model/compliance_post.go, model/temporary_post.go,
    # pluginapi/post.go, and every scheduled_post.go - any of which could
    # coincidentally carry a finding at line 364. "api4/post.go" is the actual
    # route handler file this probe targets and nothing else in the tree.
    file_suffix="api4/post.go",
    line=364,
    cwe_id="CWE-639",
    is_seed_usable=_usable_seed,
    build_endpoint=lambda seed: f"/api/v4/users/{seed['user_id']}/channels/{seed['channel_id']}/posts/unread",
    payload_id=lambda seed: f"idor_{seed['user_id'][:8]}",
    marker=lambda seed: seed["post_text"],
    content_desc="post",
    substitution_desc="substituting the first account's user_id",
)

_MATTERMOST_WEBHOOK_SPEC = _IdorSpec(
    name="mattermost_incoming_webhook",
    target_name=MATTERMOST.name,
    # getIncomingHook() in api4/webhook.go - checks a team-wide webhook
    # permission plus "is this your own hook, or do you have the separate
    # 'manage others' permission" (api4/webhook.go:297-307). A real,
    # differently-shaped ownership check from post.go's, found live reading
    # the Mattermost source the same way post.go's was verified before.
    file_suffix="api4/webhook.go",
    line=269,
    cwe_id="CWE-639",
    is_seed_usable=lambda seed: _usable_seed(seed) and _usable_webhook_seed(seed),
    build_endpoint=lambda seed: f"/api/v4/hooks/incoming/{seed['hook_id']}",
    payload_id=lambda seed: f"idor_wh_{seed['hook_id'][:8]}",
    marker=lambda seed: seed["webhook_marker"],
    content_desc="incoming webhook",
    substitution_desc="substituting the first account's hook_id",
)

_NAVIQ_SPEC = _IdorSpec(
    name="naviq_evaluation",
    target_name=NAVIQ.name,
    # get_api_result() itself has no ownership check - its one real caller
    # (pregunta_siguiente, evaluation/views.py:890) already enforces one via
    # get_evaluation_or_404() before ever reaching it. "evaluation/utils.py"
    # (not bare "utils.py") because NaViQ's tree has more than one utils.py
    # (navitools/utils.py included) that could coincidentally carry a
    # finding at line 246.
    file_suffix="evaluation/utils.py",
    line=246,
    cwe_id="CWE-639",
    is_seed_usable=_usable_naviq_seed,
    build_endpoint=lambda seed: f"/naviq/evaluation/{seed['evaluation_id']}/question/0/",
    payload_id=lambda seed: f"idor_naviq_{seed['evaluation_id']}",
    marker=lambda seed: seed["marker_title"],
    content_desc="evaluation",
    substitution_desc="substituting the first account's evaluation_id",
)

_SPECS = (_MATTERMOST_POST_SPEC, _MATTERMOST_WEBHOOK_SPEC, _NAVIQ_SPEC)
_SPECS_BY_NAME = {spec.name: spec for spec in _SPECS}
_SPECS_BY_TARGET = {}
for _spec in _SPECS:
    _SPECS_BY_TARGET.setdefault(_spec.target_name, []).append(_spec)


def _find_spec_finding(static_findings, spec):
    """
    Generic matcher behind find_idor_probe_finding()/
    find_naviq_idor_probe_finding(): file suffix + line + the finding's own
    resolved CWE, all three required. file+line alone isn't a unique key -
    if B3 reports two different findings at the same file:line (e.g. two LLM
    passes, or a resubmission), this makes sure only the one actually
    classified as the right CWE is ever linked to a probe.
    """
    for finding in static_findings or []:
        if not isinstance(finding, dict):
            continue
        file = str(finding.get("file") or "").replace("\\", "/")
        if not file.endswith(spec.file_suffix):
            continue
        # Compared as strings: an LLM's JSON output can come back with
        # "line" as a string ("364") rather than an int, and `== 364` would
        # silently reject a real match in that case.
        if str(finding.get("line")).strip() != str(spec.line):
            continue
        if infer_taxonomy(finding).get("cwe_id") != spec.cwe_id:
            continue
        return finding
    return None


def find_idor_probe_finding(static_findings):
    """Kept as its own name: existing tests/call sites use it directly."""
    return _find_spec_finding(static_findings, _MATTERMOST_POST_SPEC)


def find_naviq_idor_probe_finding(static_findings):
    """Kept as its own name: existing tests/call sites use it directly."""
    return _find_spec_finding(static_findings, _NAVIQ_SPEC)


def _build_spec_group(spec, static_findings, target_profile):
    finding = _find_spec_finding(static_findings, spec)
    if finding is None:
        return None
    seed = load_idor_seed(target_profile)
    if not spec.is_seed_usable(seed):
        return None
    endpoint = spec.build_endpoint(seed)
    taxonomy = infer_taxonomy(finding)
    group = {
        "target": endpoint,
        "target_desc": endpoint,
        "page_url": endpoint,
        "action": endpoint,
        "field_id": None,
        "field_name": None,
        "mechanism": MECHANISM,
        "idor_spec": spec.name,
        "static_finding_id": static_finding_id(finding),
        "cwe_id": taxonomy["cwe_id"],
        "owasp_category": taxonomy["owasp_category"],
        "payloads": [f"GET {endpoint} as the second seeded account, {spec.substitution_desc}"],
        "rationale": f"Checks whether a second account can read another user's {spec.content_desc}.",
    }
    return filter_group(group)


def build_idor_probe_group(static_findings, target_profile=None):
    """
    Every IDOR-probe candidate this run's static findings and seed data
    support - one list entry per spec (see _IdorSpec) whose finding is
    present in static_findings AND whose seed data is usable, not just the
    first one found. Returns [] (never None) when nothing matches, so B5
    (generate_payloads.py) can always extend its payload list with the
    result.

    A target can have more than one spec - Mattermost now has two
    (post.go, webhook.go) - so more than one real CWE-639 finding can each
    get its own live-testable candidate in the same run, instead of only
    ever surfacing one regardless of how many real findings are present.
    """
    target_profile = target_profile or MATTERMOST
    groups = []
    for spec in _SPECS_BY_TARGET.get(target_profile.name, ()):
        group = _build_spec_group(spec, static_findings, target_profile)
        if group is not None:
            groups.append(group)
    return groups


def _spec_for_item(item, default_spec):
    """
    Which _IdorSpec `item` belongs to - looked up by the "idor_spec" name
    build_idor_probe_group() stashes on the candidate, which survives the
    validated_payloads.json round trip the same way static_finding_id/
    cwe_id/owasp_category already do. Falls back to default_spec when the
    key is absent - true for every item built before this generalization (a
    validated_payloads.json already saved on a real box, or a test's
    hand-built item), so an old item keeps testing the same single probe it
    always did, never a different one picked by surprise.
    """
    return _SPECS_BY_NAME.get(item.get("idor_spec"), default_spec)


def _same_origin_target_url(base_url, page_url):
    """
    Defense-in-depth guard for run_idor_probe: page_url normally comes only
    from build_idor_probe_group's own fixed, relative template, but it
    travels through validated_payloads.json on disk first, and one review
    path (human_review.py) lets a person hand-edit that file before this
    reads it. If page_url were ever an absolute URL or otherwise
    host-confusable, plain string concatenation with base_url could point
    the live bearer-token GET at an attacker-controlled host.

    Returns the safe, same-origin absolute URL to request, or None if
    page_url fails the check - callers must treat None as "don't make the
    request", not raise.
    """
    if (
        not isinstance(page_url, str)
        or not page_url.startswith("/")
        or "@" in page_url
        or "//" in page_url[1:]
        or "\r" in page_url
        or "\n" in page_url
    ):
        return None

    url = urllib.parse.urljoin(base_url, page_url)
    if urllib.parse.urlsplit(url).netloc != urllib.parse.urlsplit(base_url).netloc:
        return None
    return url


def _idor_result(
    item,
    cwe_id,
    owasp_category,
    payload_id,
    status_code,
    anomaly_detected,
    inconclusive,
    deterministic_result,
    evidence,
    error,
    reply_verified=False,
):
    """Shared result shape for both targets' runners - same keys/semantics
    either way, so B8 (analyze_results.py) never has to know which target an
    idor_probe result came from."""
    return {
        "payload_id": payload_id,
        "target": item.get("target") or item.get("page_url"),
        "endpoint": item.get("page_url"),
        "field_id": None,
        "payload": item["payloads"][0] if item.get("payloads") else None,
        "static_finding_id": item.get("static_finding_id"),
        "vulnerability": "Broken_Access_Control",
        "cwe_id": cwe_id,
        "owasp_category": owasp_category,
        "status_code": status_code,
        "anomaly_detected": anomaly_detected,
        "inconclusive": inconclusive,
        "deterministic_result": deterministic_result,
        "evidence": evidence,
        "error": error,
        # A direct GET reply really was verified (we judged real response
        # content, not a guess) - set True only for branches that actually
        # got a tested reply; every "couldn't even test it" branch leaves
        # this at its False default.
        "reply_verified": reply_verified,
    }


def _idor_fallback_taxonomy(item):
    fallback_taxonomy = infer_taxonomy({"vulnerability": "Broken_Access_Control"})
    cwe_id = item.get("cwe_id") or fallback_taxonomy["cwe_id"]
    owasp_category = item.get("owasp_category") or fallback_taxonomy["owasp_category"]
    return cwe_id, owasp_category


def _mattermost_login(base_url, login_id, password):
    """
    Logs in as the given Mattermost account and returns (user_id, token).
    Mirrors seed.py's own `session.post(f"{BASE_URL}/users/login", ...)` call
    (same endpoint, same request shape) but as a plain function - this probe
    makes exactly one request, so there's no session to reuse.
    """
    response = requests.post(
        f"{base_url}/api/v4/users/login",
        json={"login_id": login_id, "password": password},
        timeout=10,
    )
    response.raise_for_status()
    user_id = response.json().get("id")
    token = response.headers.get("Token")
    return user_id, token


def run_idor_probe(item, target_profile=None, run_id=None):
    """Dispatches to the matching target's live runner by target_profile.name
    - B7 (dynamic_injector.py) calls this one function for every target."""
    target_profile = target_profile or MATTERMOST
    if target_profile.name == NAVIQ.name:
        return _run_naviq_idor_probe(item, target_profile, run_id)
    return _run_mattermost_idor_probe(item, target_profile, run_id)


def _run_mattermost_idor_probe(item, target_profile=None, run_id=None):
    """
    Live half of a Mattermost IDOR probe: logs in as the seeded "account B"
    and issues a single read-only GET against the endpoint the matching spec
    (see _spec_for_item()) already built from the seed, then judges exposure
    on response content - never on status code alone. Calls the Anthropic
    API zero times; this is a deterministic HTTP check.

    A missing seed, a login failure, or a GET failure are all evidence of
    *not having tested the finding*, not evidence the finding is clean - each
    one returns inconclusive=True / deterministic_result=None, never
    "discarded".
    """
    target_profile = target_profile or MATTERMOST
    spec = _spec_for_item(item, _MATTERMOST_POST_SPEC)
    seed = load_idor_seed(target_profile)
    cwe_id, owasp_category = _idor_fallback_taxonomy(item)

    def _result(
        payload_id,
        status_code,
        anomaly_detected,
        inconclusive,
        deterministic_result,
        evidence,
        error,
        reply_verified=False,
    ):
        return _idor_result(
            item,
            cwe_id,
            owasp_category,
            payload_id,
            status_code,
            anomaly_detected,
            inconclusive,
            deterministic_result,
            evidence,
            error,
            reply_verified,
        )

    # Covers both "no seed file at all" and "seed file exists but isn't
    # usable for this spec" (wrong shape, missing/blank keys) with one check
    # - a seed this malformed is exactly as untested as a missing one, and
    # B7's loop has no per-item try/except, so letting a KeyError/TypeError
    # escape from here would silently abort every other payload's results too.
    if not spec.is_seed_usable(seed):
        return _result(
            payload_id=None,
            status_code=None,
            anomaly_detected=False,
            inconclusive=True,
            deterministic_result=None,
            evidence="Setup hasn't run for this target, or idor_seed.json isn't shaped as expected",
            error="idor_seed.json missing or malformed",
        )

    payload_id = spec.payload_id(seed)

    target_url = _same_origin_target_url(target_profile.base_url, item.get("page_url"))
    if target_url is None:
        return _result(
            payload_id=payload_id,
            status_code=None,
            anomaly_detected=False,
            inconclusive=True,
            deterministic_result=None,
            evidence="page_url failed a same-origin safety check - the live check was not run",
            error="page_url failed same-origin safety check",
        )

    try:
        _, token_b = _mattermost_login(
            target_profile.base_url, os.getenv("MM_IDOR_B_EMAIL"), os.getenv("MM_IDOR_B_PASSWORD")
        )
        if not token_b:
            # A 200 login response with no Token header is still a login
            # failure, not a successful login with a None/empty token - the
            # alternative (using it anyway) would send a doomed
            # "Authorization: Bearer None" GET and risk misreading its
            # rejection as a meaningful result.
            raise requests.RequestException("login response for account B had no Token header")
        response = requests.get(target_url, headers={"Authorization": f"Bearer {token_b}"}, timeout=10)
    except requests.RequestException as e:
        return _result(
            payload_id=payload_id,
            status_code=None,
            anomaly_detected=False,
            inconclusive=True,
            deterministic_result=None,
            evidence="Could not complete the live check - login or request to the target failed",
            error=str(e),
        )

    status = response.status_code
    if status == 200:
        # The only status this probe treats as a real, judgeable reply on
        # its own: content is what decides confirmed vs. discarded here,
        # never the status code alone (E3).
        exposed = spec.marker(seed) in response.text
        return _result(
            payload_id=payload_id,
            status_code=status,
            anomaly_detected=exposed,
            inconclusive=False,
            deterministic_result="confirmed" if exposed else "discarded",
            evidence=(
                f"Account B's GET returned account A's seeded {spec.content_desc} content"
                if exposed
                else f"Account B's GET did not return account A's seeded {spec.content_desc} content"
            ),
            error=None,
            reply_verified=True,
        )
    if status == 403:
        # A real, meaningful rejection: the access control held. This is the
        # one non-200 status this probe can still judge with confidence.
        return _result(
            payload_id=payload_id,
            status_code=status,
            anomaly_detected=False,
            inconclusive=False,
            deterministic_result="discarded",
            evidence="Account B's GET was rejected with a 403 - access control held",
            error=None,
            reply_verified=True,
        )

    # Anything else (401 bad/expired token, 404 stale ids, 429 rate limit,
    # 5xx, or any other status) says nothing about whether the access
    # control actually works - it isn't "the server correctly rejected the
    # request" (that's specifically 403) and it isn't exposure (that's
    # specifically 200 with the marker), so it must not be reported as a
    # confident "discarded".
    return _result(
        payload_id=payload_id,
        status_code=status,
        anomaly_detected=False,
        inconclusive=True,
        deterministic_result=None,
        evidence=f"Account B's GET returned HTTP {status}, which is not evidence either way for this finding",
        error=f"unexpected status code {status}",
    )


def _naviq_login(base_url, login_path, username, password):
    """
    Logs in as the given NaViQ account and returns an authenticated
    requests.Session, or None if login didn't actually succeed. Unlike
    Mattermost's JSON token API, NaViQ (Django + allauth) only has an HTML
    login form: a GET for the CSRF cookie, then a POST of that token plus
    credentials, with the session's auth tracked via cookies rather than a
    bearer token.

    "Succeeded" is judged by the sessionid cookie actually being set after
    the POST, not by the POST's status code - a failed login (wrong
    password) still gets a 200 that just re-renders the same form.
    """
    session = requests.Session()
    login_url = f"{base_url}{login_path}"
    get_response = session.get(login_url, timeout=10)
    get_response.raise_for_status()
    csrf_token = session.cookies.get("csrftoken")
    if not csrf_token:
        return None
    post_response = session.post(
        login_url,
        data={"login": username, "password": password, "csrfmiddlewaretoken": csrf_token},
        headers={"Referer": login_url},
        timeout=10,
    )
    post_response.raise_for_status()
    if not session.cookies.get("sessionid"):
        return None
    return session


def _run_naviq_idor_probe(item, target_profile=None, run_id=None):
    """
    NaViQ's live half of the IDOR probe: logs in as the seeded "account B"
    (an ordinary, unprivileged NaViQ account) and issues a single read-only
    GET against account A's evaluation via the question-and-options URL
    (the one build_idor_probe_group already built from the seed), then
    judges exposure on response content - never on status code alone. Calls
    the Anthropic API zero times; this is a deterministic HTTP check.

    NaViQ's deny signal is a 404 (get_evaluation_or_404() raises Http404
    when the evaluation doesn't belong to the requesting user), not
    Mattermost's 403 - everything else about the three-way judgment
    (content match / explicit deny / inconclusive) is the same shape.
    """
    target_profile = target_profile or NAVIQ
    spec = _NAVIQ_SPEC
    seed = load_idor_seed(target_profile)
    cwe_id, owasp_category = _idor_fallback_taxonomy(item)

    def _result(
        payload_id,
        status_code,
        anomaly_detected,
        inconclusive,
        deterministic_result,
        evidence,
        error,
        reply_verified=False,
    ):
        return _idor_result(
            item,
            cwe_id,
            owasp_category,
            payload_id,
            status_code,
            anomaly_detected,
            inconclusive,
            deterministic_result,
            evidence,
            error,
            reply_verified,
        )

    if not spec.is_seed_usable(seed):
        return _result(
            payload_id=None,
            status_code=None,
            anomaly_detected=False,
            inconclusive=True,
            deterministic_result=None,
            evidence="Setup hasn't run for this target, or idor_seed.json isn't shaped as expected",
            error="idor_seed.json missing or malformed",
        )

    payload_id = spec.payload_id(seed)

    target_url = _same_origin_target_url(target_profile.base_url, item.get("page_url"))
    if target_url is None:
        return _result(
            payload_id=payload_id,
            status_code=None,
            anomaly_detected=False,
            inconclusive=True,
            deterministic_result=None,
            evidence="page_url failed a same-origin safety check - the live check was not run",
            error="page_url failed same-origin safety check",
        )

    try:
        session = _naviq_login(
            target_profile.base_url,
            target_profile.login_path,
            os.getenv("NAVIQ_IDOR_B_USERNAME"),
            os.getenv("NAVIQ_IDOR_B_PASSWORD"),
        )
        if session is None:
            raise requests.RequestException("login as account B did not return an authenticated session")
        # allow_redirects=False: a login-required redirect (account B's
        # session somehow isn't authenticated after all) must not be
        # silently followed into some unrelated page's 200 - that would risk
        # misreading a broken login as "discarded" (no marker text) instead
        # of the inconclusive it actually is.
        response = session.get(target_url, timeout=10, allow_redirects=False)
    except requests.RequestException as e:
        return _result(
            payload_id=payload_id,
            status_code=None,
            anomaly_detected=False,
            inconclusive=True,
            deterministic_result=None,
            evidence="Could not complete the live check - login or request to the target failed",
            error=str(e),
        )

    status = response.status_code
    if status == 200:
        # The only status this probe treats as a real, judgeable reply on
        # its own: content is what decides confirmed vs. discarded here,
        # never the status code alone (E3).
        exposed = spec.marker(seed) in response.text
        return _result(
            payload_id=payload_id,
            status_code=status,
            anomaly_detected=exposed,
            inconclusive=False,
            deterministic_result="confirmed" if exposed else "discarded",
            evidence=(
                f"Account B's GET returned account A's seeded {spec.content_desc} content"
                if exposed
                else f"Account B's GET did not return account A's seeded {spec.content_desc} content"
            ),
            error=None,
            reply_verified=True,
        )
    if status == 404:
        # A real, meaningful rejection: get_evaluation_or_404() scoped the
        # lookup to its owner and found nothing for account B. This is the
        # one non-200 status this probe can still judge with confidence.
        return _result(
            payload_id=payload_id,
            status_code=status,
            anomaly_detected=False,
            inconclusive=False,
            deterministic_result="discarded",
            evidence="Account B's GET was rejected with a 404 - the evaluation lookup is scoped to its owner",
            error=None,
            reply_verified=True,
        )

    # Anything else (a login-required redirect, 401/403 for an unrelated
    # reason, 429 rate limit, 5xx, or any other status) says nothing about
    # whether the access control actually works - it isn't "the server
    # correctly rejected the request" (that's specifically 404 here) and it
    # isn't exposure (that's specifically 200 with the marker), so it must
    # not be reported as a confident "discarded".
    return _result(
        payload_id=payload_id,
        status_code=status,
        anomaly_detected=False,
        inconclusive=True,
        deterministic_result=None,
        evidence=f"Account B's GET returned HTTP {status}, which is not evidence either way for this finding",
        error=f"unexpected status code {status}",
    )
