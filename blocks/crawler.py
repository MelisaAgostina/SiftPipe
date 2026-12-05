"""
blocks/crawler.py — generic same-origin crawl helpers (MULTI_TARGET_PLAN.md
Phase 2).

Pure URL-decision logic only (same-origin check, denylist check, href
resolution/dedup/budget) — testable without a live browser, same split B4
already uses for build_attack_surface_records/_determine_status in
blocks/dynamic_analysis.py. The actual page-by-page navigation loop lives in
discover_attack_surface() (blocks/dynamic_analysis.py), which needs a real
Playwright page and isn't unit-tested for that reason.
"""

import re
from urllib.parse import urljoin, urlsplit

# Skipped for every target, regardless of profile — nothing here should ever
# be worth crawling into, and logout/delete links are actively dangerous to
# follow automatically (ends the session / destroys data).
GENERIC_DENYLIST = ["/logout", "/delete", "?logout"]

DEFAULT_MAX_PAGES = 20

_SKIP_HREF_PREFIXES = ("#", "mailto:", "javascript:", "tel:")

# Per-page admission ceiling for links matching TargetProfile.crawl_priority_
# paths (select_links_to_visit below), independent of the shared page
# budget. 15 comfortably covers NaViQ's navitools/ (1 landing + history + 8
# tool pages + doctor = 11 real pages) with headroom, while still bounding
# a hypothetical target with many priority-matching links from blowing the
# crawl's total page count out unboundedly.
_PRIORITY_ADMISSION_CAP = 15


def normalize_url(url, hash_routes=False):
    """
    Strips the fragment (#...) so #a and #b on the same path dedupe as one page.

    hash_routes=True (TargetProfile.hash_routes - Juice Shop only, Phase 2)
    keeps a fragment that is a client-side route ("#/contact"): in a
    hash-routed SPA every page has the same path ("/") and only the fragment
    says which page it is, so stripping it would collapse the whole app into
    one URL. A plain in-page anchor ("#top") is still stripped either way.
    """
    parts = urlsplit(url)
    if hash_routes and parts.fragment.startswith("/"):
        return parts.geturl()
    return parts._replace(fragment="").geturl()


def _skip_href(href, hash_routes=False):
    """True for hrefs that are never crawlable (empty, mailto:, javascript:, a
    bare in-page anchor). With hash_routes, a "#/..." client-side route is
    the one "#" shape that is a real page, so it's let through."""
    if not href:
        return True
    if hash_routes and href.startswith("#/"):
        return False
    return href.startswith(_SKIP_HREF_PREFIXES)


# Angular-compiled navigation targets in a served JS bundle (Phase 2, Juice
# Shop only): a static routerLink attribute in a template's consts array
# (`routerLink`,`/order-history`), and a programmatic
# router.navigate(['/payment', ...]) call. Quotes may be `, " or '.
_ROUTER_LINK_RE = re.compile(r"""[`"']routerLink[`"']\s*,\s*[`"']/?([A-Za-z0-9\-/]+)[`"']""")
_NAVIGATE_RE = re.compile(r"""navigate\(\[\s*[`"']/?([A-Za-z0-9\-/]+)[`"']""")
_ROUTE_PATH_RE = re.compile(r"""\bpath\s*:\s*[`"']([^`"']*)[`"']""")


def extract_angular_seed_routes(bundle_js):
    """
    Seed routes for B4, read mechanically from an Angular app's own served
    bundle (user decision, Phase 2 "option B", 2026-12-04): every route the
    app's *own code* navigates to - a routerLink in a template or a
    router.navigate() call - that is also a registered, non-parameterized
    route. Not hand-picked, and not the whole routing table: a route nothing
    in the app ever navigates to (Juice Shop's deliberately hidden pages,
    whose discovery is itself a challenge) is excluded, so the crawler isn't
    handed knowledge the UI never exposes.

    A target counts as registered if it equals a routing-table path, or is
    parent/child of two registered paths (child routes are declared relative
    to their parent: "privacy-security" + "change-password"). Navigation
    targets that are only the static prefix of a parameterized route
    (navigate(['/payment', entity]) for "payment/:entity") never match, since
    the registered path has ":entity" in it - a page that needs a real id
    can't be seeded without one.

    Returns route strings without a leading slash, in first-appearance order
    in the bundle, so the crawl order is deterministic for a given version.
    """
    registered = {p for p in _ROUTE_PATH_RE.findall(bundle_js) if p and ":" not in p and p != "**"}

    def is_registered(route):
        if route in registered:
            return True
        parent, _, child = route.rpartition("/")
        return bool(parent) and parent in registered and child in registered

    found = sorted(
        ((m.start(), m.group(1).strip("/")) for rx in (_ROUTER_LINK_RE, _NAVIGATE_RE) for m in rx.finditer(bundle_js)),
    )
    seeds = []
    for _, route in found:
        if route and route not in seeds and is_registered(route):
            seeds.append(route)
    return seeds


def is_same_origin(url, base_url):
    a, b = urlsplit(url), urlsplit(base_url)
    return (a.scheme, a.netloc) == (b.scheme, b.netloc)


def is_denylisted(url, denylist):
    return any(pattern in url for pattern in denylist)


def looks_like_action_link(url):
    """
    True if the URL's path has a purely-numeric segment (e.g.
    /consultas/leido/5) — the shape of a REST-ish "act on this resource id"
    route, as opposed to a plain navigation link like /faq or /productos
    with no id at all. Deliberately simple and path-only, not query-string
    aware (?id=5 looks identical to an ordinary filter/search link, which
    would make this fire on nearly every page instead of the specific
    action-route shape this is meant to catch) — real gap found reading
    lutto_website's Routes.php: GET consultas/leido/(:num) and
    consultas/noleido/(:num) had no auth filter, while every sibling
    admin route did.
    """
    path = urlsplit(url).path
    return any(segment.isdigit() for segment in path.split("/") if segment)


def select_action_links(hrefs, current_url, base_url, denylist):
    """
    Same-origin, non-denylisted, action-shaped (looks_like_action_link)
    subset of hrefs found on current_url — candidates for B7's
    unauthenticated-GET broken-access-control probe
    (blocks/dynamic_injector.py). Deliberately independent of
    select_links_to_visit()'s crawl-queue/budget/visited bookkeeping: a
    link is still worth auth-probing even if it's already been visited or
    the crawl budget for following it further is exhausted — this isn't
    deciding what to crawl next, just what to test.
    """
    selected = []
    seen = set()
    for href in hrefs:
        if not href or href.startswith(_SKIP_HREF_PREFIXES):
            continue
        abs_url = normalize_url(urljoin(current_url, href))
        if abs_url in seen:
            continue
        seen.add(abs_url)
        if not is_same_origin(abs_url, base_url):
            continue
        if is_denylisted(abs_url, denylist):
            continue
        if not looks_like_action_link(abs_url):
            continue
        selected.append(abs_url)
    return selected


def select_links_to_visit(
    hrefs, current_url, base_url, visited, denylist, budget, priority_paths=(), hash_routes=False
):
    """
    Given raw hrefs found on `current_url`, returns the subset that should be
    queued next: resolved to absolute + normalized, same-origin as
    `base_url`, not denylisted, not already visited, capped at `budget` (the
    number of remaining crawl slots). Order is preserved (earlier links on
    the page win when the budget is tight) so results stay deterministic
    across runs against an unchanged target.

    `priority_paths` (URL substrings, e.g. TargetProfile.crawl_priority_paths)
    moves matching links ahead of everything else *before* the budget cap is
    applied, and are admitted through their own small dedicated allowance
    (_PRIORITY_ADMISSION_CAP) *independent* of `budget` — including when
    `budget` has already hit zero. Real two-part gap found live 2026-09-06
    against NaViQ: navitools/ links to 8 real tool pages that render after a
    page's worth of ordinary nav/footer links in the DOM, so simply moving
    them first inside `candidates[:budget]` wasn't enough on its own - by the
    time navitools/ itself got crawled, `budget` had already been fully
    spent on unrelated pages discovered earlier, so the old `if budget <= 0:
    return []` guard discarded them before priority separation ever ran,
    regardless of how much reordering happened downstream of that return.
    A page's priority-matching children now always get a chance, not just
    an earlier place in whatever's left of an already-exhausted budget.
    Capped (not unlimited) so a target with many priority-matching links
    can't blow the crawl's total page count out unboundedly. Within each
    group (priority/normal), the original DOM order is preserved. Defaults
    to empty — no behavior change for a target/call that doesn't pass it.

    `hash_routes` (TargetProfile.hash_routes) admits "#/..." client-side
    routes as distinct pages - see normalize_url(). Defaults to False: no
    behavior change for any other target.
    """
    candidates = []
    seen_this_page = set()
    for href in hrefs:
        if _skip_href(href, hash_routes):
            continue
        abs_url = normalize_url(urljoin(current_url, href), hash_routes)
        if abs_url in seen_this_page:
            continue
        seen_this_page.add(abs_url)
        if not is_same_origin(abs_url, base_url):
            continue
        if is_denylisted(abs_url, denylist):
            continue
        if abs_url in visited:
            continue
        candidates.append(abs_url)

    if not priority_paths:
        return candidates[:budget] if budget > 0 else []

    priority = [u for u in candidates if any(p in u for p in priority_paths)]
    normal = [u for u in candidates if u not in priority]
    admitted_priority = priority[:_PRIORITY_ADMISSION_CAP]
    remaining_budget = max(0, budget - len(admitted_priority))
    return admitted_priority + normal[:remaining_budget]
