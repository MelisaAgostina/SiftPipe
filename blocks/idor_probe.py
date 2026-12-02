"""
blocks/idor_probe.py

Candidate generation and live execution for the IDOR (insecure direct object
reference) probe. Turns one specific static finding (Mattermost's
api4/post.go line 364) plus a seed of two accounts' data into a single
reviewable test candidate (build_idor_probe_group, pure: no network, no
Playwright, no LLM), and then actually runs that candidate against the live
target (run_idor_probe): log in as account B, GET account A's unread-posts
endpoint, and judge exposure on response content. Zero Anthropic API calls —
this whole feature is a deterministic HTTP check, not an LLM judgment.
"""

import json
import os
import urllib.parse

import requests

from blocks.finding_ids import static_finding_id
from blocks.payload_filter import filter_group
from blocks.targets import MATTERMOST, idor_seed_path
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


def run_idor_probe(item, target_profile=None, run_id=None):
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

    fallback_taxonomy = infer_taxonomy({"vulnerability": "Broken_Access_Control"})
    cwe_id = item.get("cwe_id") or fallback_taxonomy["cwe_id"]
    owasp_category = item.get("owasp_category") or fallback_taxonomy["owasp_category"]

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
            # content, not a guess) - set True only for the two branches below
            # that actually got a tested reply; every "couldn't even test it"
            # branch above/below leaves this at its False default.
            "reply_verified": reply_verified,
        }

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
