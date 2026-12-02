"""
blocks/idor_probe.py

Candidate generation and live execution for the IDOR (insecure direct object
reference) probe. Two targets share this module, each with its own finding
matcher, candidate builder and live runner, dispatched on target_profile.name
by the two public entry points (build_idor_probe_group, run_idor_probe) that
B5/B7 already call generically:

- Mattermost: one specific static finding (api4/post.go line 364) plus a
  seed of two accounts' data (blocks/targets.py::idor_seed_path). Logs in as
  account B via Mattermost's JSON login API (bearer token), GETs account A's
  unread-posts endpoint.
- NaViQ: one specific static finding (evaluation/utils.py line 246 -
  get_api_result(), reached only via pregunta_siguiente(), which already
  checks ownership before reaching it) plus a seed of one Evaluation id and
  its marker title. Logs in as account B via NaViQ's Django/allauth HTML
  login form (session cookie + CSRF token, not a token API), GETs account
  A's evaluation via the question-and-options URL.

Both builders are pure (no network, no Playwright, no LLM). Both runners
judge exposure on response content, never on status code alone, and call
the Anthropic API zero times - this whole feature is a deterministic HTTP
check, not an LLM judgment.
"""

import json
import os
import urllib.parse

import requests

from blocks.finding_ids import static_finding_id
from blocks.payload_filter import filter_group
from blocks.targets import MATTERMOST, NAVIQ, idor_seed_path
from blocks.taxonomy import infer_taxonomy

MECHANISM = "idor_probe"

# "api4/post.go" (not bare "post.go") is deliberate: against the real
# Mattermost source tree, a bare "post.go" suffix also matches app/post.go,
# model/post.go, model/compliance_post.go, model/temporary_post.go,
# pluginapi/post.go, and every scheduled_post.go - any of which could
# coincidentally carry a finding at line 364. "api4/post.go" is the actual
# route handler file this probe targets and nothing else in the tree.
_TARGET_FILE_SUFFIX = "api4/post.go"
_TARGET_LINE = 364
_TARGET_CWE = "CWE-639"

# get_api_result() itself has no ownership check - its one real caller
# (pregunta_siguiente, evaluation/views.py:890) already enforces one via
# get_evaluation_or_404() before ever reaching it. "evaluation/utils.py" (not
# bare "utils.py") because NaViQ's tree has more than one utils.py
# (navitools/utils.py included) that could coincidentally carry a finding at
# line 246.
_NAVIQ_TARGET_FILE_SUFFIX = "evaluation/utils.py"
_NAVIQ_TARGET_LINE = 246
_NAVIQ_TARGET_CWE = "CWE-639"


def find_idor_probe_finding(static_findings):
    for finding in static_findings or []:
        if not isinstance(finding, dict):
            continue
        file = str(finding.get("file") or "").replace("\\", "/")
        if not file.endswith(_TARGET_FILE_SUFFIX):
            continue
        # Compared as strings: an LLM's JSON output can come back with
        # "line" as a string ("364") rather than an int, and `== 364` would
        # silently reject a real match in that case.
        if str(finding.get("line")).strip() != str(_TARGET_LINE):
            continue
        # file+line alone isn't a unique key - if B3 reports two different
        # findings at the same file:line (e.g. two LLM passes, or a
        # resubmission), this makes sure only the one actually classified
        # as the right CWE is ever linked to the probe.
        if infer_taxonomy(finding).get("cwe_id") != _TARGET_CWE:
            continue
        return finding
    return None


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
    True only if `seed` is shaped exactly the way load_idor_seed()'s on-disk
    contract promises: a dict with non-empty string user_id/channel_id/
    post_text. A seed file that's valid JSON but wrongly shaped (a list
    instead of a dict, a missing key, a non-string value) must be treated
    the same as "no seed data" by every caller, not crash deep inside
    build_idor_probe_group()/run_idor_probe() with an AttributeError/
    KeyError/TypeError - which, for run_idor_probe() specifically, would
    abort the whole of B7's run (its loop has no per-item try/except), not
    just this one payload.
    """
    if not isinstance(seed, dict):
        return False
    return all(isinstance(seed.get(key), str) and seed.get(key) for key in ("user_id", "channel_id", "post_text"))


def build_idor_probe_group(static_findings, target_profile=None):
    """Dispatches to the matching target's builder by target_profile.name -
    B5 (generate_payloads.py) calls this one function for every target."""
    target_profile = target_profile or MATTERMOST
    if target_profile.name == NAVIQ.name:
        return _build_naviq_idor_probe_group(static_findings, target_profile)
    return _build_mattermost_idor_probe_group(static_findings, target_profile)


def _build_mattermost_idor_probe_group(static_findings, target_profile=None):
    finding = find_idor_probe_finding(static_findings)
    if finding is None:
        return None
    seed = load_idor_seed(target_profile)
    if not _usable_seed(seed):
        return None
    user_id = seed["user_id"]
    channel_id = seed["channel_id"]

    endpoint = f"/api/v4/users/{user_id}/channels/{channel_id}/posts/unread"
    taxonomy = infer_taxonomy(finding)
    group = {
        "target": endpoint,
        "target_desc": endpoint,
        "page_url": endpoint,
        "action": endpoint,
        "field_id": None,
        "field_name": None,
        "mechanism": MECHANISM,
        "static_finding_id": static_finding_id(finding),
        "cwe_id": taxonomy["cwe_id"],
        "owasp_category": taxonomy["owasp_category"],
        "payloads": [f"GET {endpoint} as the second seeded account, substituting the first account's user_id"],
        "rationale": "Checks whether a second account can read another user's unread-posts list.",
    }
    return filter_group(group)


def find_naviq_idor_probe_finding(static_findings):
    for finding in static_findings or []:
        if not isinstance(finding, dict):
            continue
        file = str(finding.get("file") or "").replace("\\", "/")
        if not file.endswith(_NAVIQ_TARGET_FILE_SUFFIX):
            continue
        if str(finding.get("line")).strip() != str(_NAVIQ_TARGET_LINE):
            continue
        if infer_taxonomy(finding).get("cwe_id") != _NAVIQ_TARGET_CWE:
            continue
        return finding
    return None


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


def _build_naviq_idor_probe_group(static_findings, target_profile=None):
    finding = find_naviq_idor_probe_finding(static_findings)
    if finding is None:
        return None
    target_profile = target_profile or NAVIQ
    seed = load_idor_seed(target_profile)
    if not _usable_naviq_seed(seed):
        return None
    evaluation_id = seed["evaluation_id"]

    endpoint = f"/naviq/evaluation/{evaluation_id}/question/0/"
    taxonomy = infer_taxonomy(finding)
    group = {
        "target": endpoint,
        "target_desc": endpoint,
        "page_url": endpoint,
        "action": endpoint,
        "field_id": None,
        "field_name": None,
        "mechanism": MECHANISM,
        "static_finding_id": static_finding_id(finding),
        "cwe_id": taxonomy["cwe_id"],
        "owasp_category": taxonomy["owasp_category"],
        "payloads": [f"GET {endpoint} as the second seeded account, substituting the first account's evaluation_id"],
        "rationale": "Checks whether a second account can read another user's evaluation by its id.",
    }
    return filter_group(group)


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


def run_idor_probe(item, target_profile=None, run_id=None):
    """Dispatches to the matching target's live runner by target_profile.name
    - B7 (dynamic_injector.py) calls this one function for every target."""
    target_profile = target_profile or MATTERMOST
    if target_profile.name == NAVIQ.name:
        return _run_naviq_idor_probe(item, target_profile, run_id)
    return _run_mattermost_idor_probe(item, target_profile, run_id)


def _run_mattermost_idor_probe(item, target_profile=None, run_id=None):
    """
    Live half of the IDOR probe: logs in as the seeded "account B" and issues
    a single read-only GET against account A's unread-posts endpoint (the
    one build_idor_probe_group already built from the seed), then judges
    exposure on response content - never on status code alone. Calls the
    Anthropic API zero times; this is a deterministic HTTP check.

    A missing seed, a login failure, or a GET failure are all evidence of
    *not having tested the finding*, not evidence the finding is clean - each
    one returns inconclusive=True / deterministic_result=None, never
    "discarded".
    """
    target_profile = target_profile or MATTERMOST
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
    # usable" (wrong shape, missing/blank keys) with one check - a seed this
    # malformed is exactly as untested as a missing one, and B7's loop has
    # no per-item try/except, so letting a KeyError/TypeError escape from
    # here would silently abort every other payload's results too.
    if not _usable_seed(seed):
        return _result(
            payload_id=None,
            status_code=None,
            anomaly_detected=False,
            inconclusive=True,
            deterministic_result=None,
            evidence="Setup hasn't run for this target, or idor_seed.json isn't shaped as expected",
            error="idor_seed.json missing or malformed",
        )

    payload_id = f"idor_{seed['user_id'][:8]}"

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
        exposed = seed["post_text"] in response.text
        return _result(
            payload_id=payload_id,
            status_code=status,
            anomaly_detected=exposed,
            inconclusive=False,
            deterministic_result="confirmed" if exposed else "discarded",
            evidence=(
                "Account B's GET returned account A's seeded post content"
                if exposed
                else "Account B's GET did not return account A's seeded post content"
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

    if not _usable_naviq_seed(seed):
        return _result(
            payload_id=None,
            status_code=None,
            anomaly_detected=False,
            inconclusive=True,
            deterministic_result=None,
            evidence="Setup hasn't run for this target, or idor_seed.json isn't shaped as expected",
            error="idor_seed.json missing or malformed",
        )

    payload_id = f"idor_naviq_{seed['evaluation_id']}"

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
        exposed = seed["marker_title"] in response.text
        return _result(
            payload_id=payload_id,
            status_code=status,
            anomaly_detected=exposed,
            inconclusive=False,
            deterministic_result="confirmed" if exposed else "discarded",
            evidence=(
                "Account B's GET returned account A's seeded evaluation content"
                if exposed
                else "Account B's GET did not return account A's seeded evaluation content"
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
