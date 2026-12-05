"""
blocks/targets.py — Target-profile abstraction (MULTI_TARGET_PLAN.md Phase 1).

A TargetProfile describes everything the pipeline needs to point itself at a
different site without touching B1/B4/B7's own logic: where it lives, how to
log in, which env vars hold credentials, and how to tell a successful login
apart from a failed one. Mattermost's profile reuses the exact selector lists
already used by blocks/mattermost_auth.py (single source of truth, zero
behavior change) instead of duplicating them.

This module only defines the shape and the two concrete profiles. Wiring B4's
discovery and B7's login/injection flow to actually *use* a profile instead
of their current Mattermost-only constants is Phase 2/3 — selecting a target
here (Task 1.2) just loads the right data, it doesn't change block behavior
yet.
"""

import os
from dataclasses import dataclass

from dotenv import load_dotenv

from blocks.mattermost_auth import LOGIN_ID_SELECTORS as _MM_LOGIN_ID_SELECTORS
from blocks.mattermost_auth import PASSWORD_SELECTORS as _MM_PASSWORD_SELECTORS

# Called here, not just relied on from a caller (main.py/api.py both already
# call it before importing this module) — credential resolution
# (TargetProfile.username/.password below) needs .env loaded regardless of
# who imports this module first. Found live during Phase 3 verification: a
# throwaway script importing blocks.targets directly, without main.py's
# import chain, silently got each password property's "" fallback default
# instead of the real .env value. python-dotenv's load_dotenv() is
# idempotent and mutates os.environ globally, so calling it again from
# main.py/api.py afterwards is a harmless no-op.
load_dotenv()


@dataclass(frozen=True)
class TargetProfile:
    """
    One instance per real target. Selector lists are ordered
    most-specific/current first, same convention find_working_selector()
    already uses for Mattermost.
    """

    name: str
    display_name: str  # human-readable, for the frontend's target picker (Phase 5)
    stack_label: str  # short "what's running" subtitle shown next to display_name
    base_url_env: str
    base_url_default: str
    login_path: str
    login_id_selectors: list
    password_selectors: list
    submit_selectors: list  # tried in order; last resort is "Enter" on the password field
    username_env: str
    username_default: str
    password_env: str
    password_default: str
    authenticated_selectors: list  # any one present on the page = login succeeded
    supports_fresh_reset: bool  # can B1 wipe+reseed this target's data store?
    extra_denylist: list  # path substrings B4's crawler (blocks/crawler.py) skips, on top of the generic set
    source_dir: str  # local checkout B3 (blocks/static_scanner.py) scans
    source_extensions: tuple  # file extensions to include - target's real tech stack, not a generic guess
    source_exclude_dirs: frozenset  # directory names never walked at all (deps, migrations, vcs)
    source_relevant_dirs: (
        frozenset  # None = no directory-name filter; otherwise only files under one of these dir names are included
    )
    # Filename suffixes skipped regardless of directory - source_exclude_dirs
    # can't catch these because they're colocated with real application code,
    # not sitting in their own directory: Go's *_test.go convention and
    # Django's per-app tests.py both put test files right next to production
    # code. Left unfiltered, they burn a meaningful fraction of B3's tiny
    # MAX_FILES budget (blocks/static_scanner.py) on test scaffolding instead
    # of real code - confirmed live 2026-09-05: 5 of Mattermost's first 10
    # scanned files were test/test-helper files, and both of B3's only two
    # real findings against Mattermost that session came from exactly those
    # files (a fixture's use of math/rand, a test helper's permission check -
    # neither a real vulnerability). Defaults to empty so it's opt-in per
    # target, not a behavior change for any profile that doesn't set it.
    source_exclude_file_suffixes: frozenset = frozenset()
    # Path substrings that jump straight to the front of B4's crawl queue
    # the moment they're discovered, instead of waiting in normal
    # breadth-first order — for pages worth reaching before the shared
    # per-run page budget (blocks/crawler.py's DEFAULT_MAX_PAGES) runs out.
    # Applied *after* extra_denylist's filtering, never instead of it, so a
    # denylisted path can never become reachable by being "prioritized".
    # Defaults to empty: no behavior change for a target that doesn't set it.
    crawl_priority_paths: tuple = ()
    # CSS selectors for pre-login overlay dialogs (cookie consent, a welcome
    # banner, ...) that B4/B7 should click-dismiss, in this order, before
    # ever touching the login form - verified live against Juice Shop
    # v20.5.0 (2026-12-03): both a cookie-consent banner
    # ("a.cc-dismiss") and a "Welcome to OWASP Juice Shop!" modal
    # ("button[aria-label='Close Welcome Banner']") cover the login form on
    # first load, before Mattermost/NaViQ have anything analogous. Best-
    # effort at the call site: a selector that doesn't match (dialog already
    # dismissed, or a target that doesn't have one) is skipped, never an
    # error. Defaults to empty - no behavior change for Mattermost/NaViQ.
    pre_login_dismiss_selectors: tuple = ()
    # When True, every Playwright BrowserContext driven against this target
    # (B4 and B7 alike) aborts any request that isn't same-origin with
    # base_url - added after an automated security review (2026-12-03):
    # the browser that attacks a target runs inside siftpipe-api itself,
    # which also holds the pipeline's own secrets and reach to the sidecar
    # (control-net). For a deliberately, extensively vulnerable target like
    # Juice Shop, restricting its browser to "can only ever talk to the
    # thing it's attacking" is a much stronger property than trying to
    # enumerate which internal hosts to block by name. Defaults to False -
    # no behavior change for Mattermost/NaViQ, whose pages may legitimately
    # load cross-origin assets (fonts, CDN scripts) this would break.
    restrict_browser_to_own_origin: bool = False
    # Phase 2 (2026-12-04), all three default to off - no behavior change
    # for Mattermost/NaViQ:
    # - hash_routes: the app routes client-side via the URL fragment
    #   ("/#/contact"), so B4 treats "#/..." links as distinct pages instead
    #   of stripping them as in-page anchors (blocks/crawler.py's
    #   normalize_url()/_skip_href()).
    # - seed_routes_from_angular_bundle: before following links, B4 queues
    #   every route the app's own served bundle navigates to
    #   (crawler.extract_angular_seed_routes) - Angular Material menus only
    #   render on click and many buttons navigate without an href, so link-
    #   following alone reached 8 of Juice Shop's 44 routes (measured live).
    # - crawl_max_pages: per-target override of crawler.DEFAULT_MAX_PAGES
    #   (None = use the default), so raising one target's budget never
    #   changes another target's crawl.
    hash_routes: bool = False
    seed_routes_from_angular_bundle: bool = False
    crawl_max_pages: int | None = None

    @property
    def base_url(self) -> str:
        return os.getenv(self.base_url_env, self.base_url_default)

    @property
    def login_url(self) -> str:
        return f"{self.base_url}{self.login_path}"

    @property
    def username(self) -> str:
        return os.getenv(self.username_env, self.username_default)

    @property
    def password(self) -> str:
        return os.getenv(self.password_env, self.password_default)


MATTERMOST = TargetProfile(
    name="mattermost",
    display_name="Mattermost",
    stack_label="v11.7.0 · Docker · PostgreSQL",
    base_url_env="MM_URL",
    base_url_default="http://localhost:8065",
    login_path="/login",
    login_id_selectors=_MM_LOGIN_ID_SELECTORS,
    password_selectors=_MM_PASSWORD_SELECTORS,
    submit_selectors=["button#loginButton", "button[type='submit']"],
    username_env="MM_USERNAME",
    username_default="victima@test.com",
    password_env="MM_PASSWORD",
    password_default="Password123!",
    authenticated_selectors=[".channel-header", "#channelHeaderTitle"],
    supports_fresh_reset=True,
    extra_denylist=[],
    # Kept in sync with blocks/static_scanner.py's DEFAULT_EXCLUDE_DIRS /
    # DEFAULT_RELEVANT_DIRS - see that file's comment for how these were
    # recalibrated (2026-08-26) against a real scan of mattermost-src: the
    # old relevant_dirs (with bare "api"/"server") let non-application
    # tooling (e2e-tests/, top-level api/ doc-gen, tools/) eat scan budget
    # while barely reaching webapp/ at all (16 of 2057 matched files, every
    # one an accidental "store"-folder match, zero real component/action/
    # util files). This set is deliberately every name verified to actually
    # exist in mattermost-src's tree, not a generic starter list.
    source_dir="mattermost-src/mattermost",
    source_extensions=(".go", ".ts", ".tsx", ".js", ".jsx"),
    source_exclude_dirs=frozenset(
        {
            "node_modules",
            "vendor",
            "tests",
            ".git",
            "e2e-tests",
            "api",
            "tools",
            "testlib",
            "manualtesting",
            ".github",
            "dist",
            "build",
            "bin",
            "cmd",
            "scripts",
            "eslint-plugin",
            "i18n",
            "fonts",
            "images",
            "sounds",
            "sass",
        }
    ),
    source_relevant_dirs=frozenset(
        {
            # server/channels/* - the real Go backend logic
            "api4",
            "app",
            "store",
            "web",
            "wsapi",
            "audit",
            "db",
            "jobs",
            # server/public/*, server/platform/* - shared models/services
            # (role.go, the CVE-2025-3611 root cause investigated this session,
            # lives under server/public/model/)
            "model",
            "plugin",
            "pluginapi",
            "shared",
            "utils",
            "services",
            # webapp/channels/src/*, webapp/platform/* - the React frontend,
            # barely reachable at all before this fix
            "components",
            "actions",
            "client",
            "selectors",
            "reducers",
            "hooks",
            "plugins",
        }
    ),
    # Go and the webapp's Jest/RTL setup both colocate test files with
    # production code (foo.go + foo_test.go, foo.tsx + foo.test.tsx) rather
    # than putting them in their own directory - source_exclude_dirs above
    # can't catch these at all.
    source_exclude_file_suffixes=frozenset({"_test.go", ".test.tsx", ".test.ts", ".test.jsx", ".test.js"}),
)

# Selectors confirmed live against the real local instance during Phase 0
# Task 0.2 (MULTI_TARGET_PLAN.md) — #id_login/#id_password and the
# form-scoped submit button were all verified working end to end. The
# submit selector is deliberately scoped to `form[action='/login/']`: a
# page-wide `button[type='submit']` matches the i18n language-switcher
# button first (it appears earlier in the DOM on every NaViQ page), which
# is exactly the bug Task 0.2's exploration script hit before this was
# narrowed down.
NAVIQ = TargetProfile(
    name="naviq",
    display_name="NaViQ",
    stack_label="Django · SQLite dev server",
    base_url_env="NAVIQ_URL",
    base_url_default="http://127.0.0.1:8001",
    login_path="/login/",
    login_id_selectors=["input#id_login", "input[name='login']"],
    password_selectors=["input#id_password", "input[name='password']"],
    submit_selectors=["form[action='/login/'] button[type='submit']"],
    username_env="NAVIQ_USERNAME",
    username_default="siftpipe_test",
    password_env="NAVIQ_PASSWORD",
    password_default="",
    authenticated_selectors=["a[href='/logout/']"],
    # True per the Phase 4 decision already recorded in MULTI_TARGET_PLAN.md
    # (a "fresh reset" for the local NaViQ instance is just wiping db.sqlite3
    # + migrate + reseed) — the actual fresh_reset() equivalent is Task 4.1,
    # not built yet. --mode fresh against --target naviq fails loudly until
    # then instead of silently reusing Mattermost's Docker reset.
    supports_fresh_reset=True,
    # Updated 2026-09-04 for the new vendored version (see
    # naviq-src/naviq/CLAUDE.md; stack unchanged: Django 5.2.16, Python
    # 3.10). The owner declared the whole `downloads/` app (real
    # MercadoPago/PayPal payment infra) off-limits this round — wider than
    # the old version's scope, which only narrowed to "/buy/" because the
    # rest of /downloads/ was ordinary product-listing crawl surface. Now
    # blocked wholesale: "/downloads/" (superset of the old "/buy/") plus
    # "/webhooks/" (separate top-level prefix, downloads/webhook_urls.py).
    # "/admin/" is here for a different reason: NAVIQ_USERNAME was granted
    # is_staff=True (blocks/environment.py::naviq_create_test_account) so
    # B4/B7 can reach navitools/ (in scope, staff-gated) — but is_staff is
    # also Django's real admin-panel flag, and downloads/admin.py registers
    # a PurchaseAdmin action that calls a real Resend API (downloads/emails.py)
    # for delivery emails, reachable at /admin/downloads/purchase/, i.e.
    # outside the "/downloads/" prefix above. Denylisting "/admin/" is what
    # actually keeps the off-limits app's side effects out of scope now that
    # the crawl account has staff rights.
    extra_denylist=["/webhooks/", "/downloads/", "/admin/"],
    # Real gap found 2026-08-10: B3 never ran against NaViQ at all - not
    # just the wrong path, the wrong tech stack. Mattermost's scan config
    # (.go/.ts/.tsx/.js/.jsx under Go-style dir names) matches zero files in
    # a Django project; NaViQ's real application code is .py, spread across
    # per-app directories (users/, blog/, evaluation/, ...) that don't
    # follow Mattermost's api/handlers/store naming convention at all, so
    # source_relevant_dirs stays None - no directory-name filter, just
    # extension + exclude. source_exclude_dirs keeps this out of NaViQ's own
    # real Python venv living inside the source tree
    # (naviq-src/naviq/.venv310) and Django's generated migrations - neither
    # is hand-written application code. "downloads" is excluded outright
    # (2026-09-04) per the owner's off-limits call above — B3's static scan
    # shouldn't read that app's source either. "navitools" (new this
    # version, staff-gated but in scope) needs no entry here — it's already
    # covered since there's no allowlist, just this excludelist.
    source_dir="naviq-src/naviq",
    source_extensions=(".py",),
    source_exclude_dirs=frozenset(
        {"node_modules", "vendor", "tests", ".git", ".venv310", "__pycache__", "migrations", "downloads"}
    ),
    source_relevant_dirs=None,
    # Django puts each app's tests in a bare tests.py file right next to its
    # real views/models (blog/tests.py, users/tests.py, ...), not inside a
    # "tests/" directory - source_exclude_dirs above only catches the few
    # apps (evaluation/tests/, navitools/tests/) that happen to use the
    # directory form.
    source_exclude_file_suffixes=frozenset({"tests.py"}),
    # navitools/ is this version's newest, never-attacked feature (see
    # NEXT_SESSION.md) but its own landing page sits behind other public
    # marketing pages (blog/, portfolio/, services/, docs/) in link order,
    # so B4's plain breadth-first crawl was reaching it late — 13th of 15
    # pages in a live run 2026-09-06 - with too little of the shared
    # DEFAULT_MAX_PAGES budget left to also reach the 8 individual tool
    # pages linked from it. Jumping it to the front of the queue the moment
    # it's discovered leaves it, and its children, far more page budget.
    crawl_priority_paths=("/navitools/",),
)

# Third target (measurement-against-answer-key use case, not a
# generalization claim the way NaViQ was - see benchmarks/juiceshop/).
# Deliberately hidden from TARGETS (built below) unless JUICESHOP_ENABLED is
# exactly "true", so a deploy of main that forgets to set it never shows a
# target whose container isn't even running - see _build_targets().
#
# login_path is "/#/login", not "/login": Juice Shop is an Angular SPA using
# hash-based routing (confirmed live 2026-12-03 against v20.5.0 -
# http://127.0.0.1:3000/#/login is the real login URL). The existing
# "target.login_path not in page.url" authenticated-check (blocks/
# dynamic_analysis.py's _still_authenticated(), blocks/dynamic_injector.py's
# _login()) is a plain substring test, so this works unchanged: after a real
# login the URL becomes .../#/search (verified live), which doesn't contain
# "/#/login".
#
# Selectors (input#email, input#password, button#loginButton) read directly
# off the live DOM (2026-12-03), not guessed from memory. authenticated_
# selectors is left empty: both B4 and B7 already replaced their per-target
# DOM check with the URL-based one above (see NAVIQ's own comment on this -
# the field is unused dead code there too), and leaving it empty here is
# more honest than inventing a selector this session didn't actually verify
# as a reliable "definitely logged in" signal.
JUICESHOP = TargetProfile(
    name="juiceshop",
    display_name="Juice Shop",
    stack_label="OWASP Juice Shop v20.5.0 · Docker (network-isolated)",
    base_url_env="JUICESHOP_URL",
    base_url_default="http://127.0.0.1:3000",
    login_path="/#/login",
    login_id_selectors=["input#email"],
    password_selectors=["input#password"],
    submit_selectors=["button#loginButton"],
    username_env="JUICESHOP_EMAIL",
    username_default="siftpipe_test@example.local",
    password_env="JUICESHOP_PASSWORD",
    password_default="",
    authenticated_selectors=[],
    # Reset = recreate the container (blocks/environment.py::
    # juiceshop_fresh_reset) - sidecar-only by design, never a bare local-
    # dev mode, since Juice Shop's safety properties (juiceshop-net,
    # internal:true) only exist inside the containerized stack.
    supports_fresh_reset=True,
    # Juice Shop's own "./redirect?to=<external URL>" link: the browser
    # egress block (restrict_browser_to_own_origin) always stops it, so
    # following it only ever produced a crawl error that marked every run
    # "partial" (seen live 2026-12-04) - no page or form is lost by skipping.
    extra_denylist=["/redirect"],
    # Sanitized-copy-only, per the production-safety correction (2026-12-03):
    # the output of scripts/juiceshop_sanitize_source.py, never the raw
    # juiceshop-src/ submodule checkout. Its docstring is the written-down
    # scan-scope rule (fixed 2026-12-04, before any B3 run). Built locally by
    # running that script, and inside siftpipe-api's image by its Dockerfile's
    # juiceshop-sanitize build stage.
    source_dir="benchmarks/juiceshop/sanitized-src",
    source_extensions=(".ts",),
    source_exclude_dirs=frozenset({"node_modules", ".git"}),
    source_relevant_dirs=None,
    source_exclude_file_suffixes=frozenset({".spec.ts"}),
    # Verified live 2026-12-03: a cookie-consent banner ("a.cc-dismiss") and
    # a "Welcome to OWASP Juice Shop!" modal (Close Welcome Banner button)
    # both cover the page on first load. Dismissed in this order - welcome
    # banner first, then cookie consent - matching what was confirmed
    # working live; see TargetProfile.pre_login_dismiss_selectors above.
    pre_login_dismiss_selectors=("button[aria-label='Close Welcome Banner']", "a.cc-dismiss"),
    # Security-review mitigation (2026-12-03): the browser attacking Juice
    # Shop can only ever reach Juice Shop itself, never the sidecar or any
    # other internal host - see TargetProfile.restrict_browser_to_own_origin.
    restrict_browser_to_own_origin=True,
    # Phase 2, user decisions 2026-12-04 - see TargetProfile's own comment.
    # Seeds = "option B" (routes the app's own code navigates to, ~33 for
    # v20.5.0; hidden routes like administration/web3-sandbox excluded).
    # 30 pages = cap chosen to cover nearly all of B in ~5 min of crawl.
    hash_routes=True,
    seed_routes_from_angular_bundle=True,
    crawl_max_pages=30,
)


def _build_targets(juiceshop_enabled=None):
    """
    The TARGETS dict every caller uses - including api.py's own
    TARGETS.values() (the UI's "available targets" listing reads that
    directly, not get_target()), which is why Juice Shop's visibility has
    to be decided here, not inside get_target() alone.

    juiceshop_enabled=None reads JUICESHOP_ENABLED from the environment
    (the real behavior, used by the module-level TARGETS assignment below).
    Passing True/False directly is what tests use instead of reloading this
    module to flip the env var before import time runs.
    """
    if juiceshop_enabled is None:
        juiceshop_enabled = os.getenv("JUICESHOP_ENABLED", "false").strip().lower() == "true"
    profiles = [MATTERMOST, NAVIQ]
    if juiceshop_enabled:
        profiles.append(JUICESHOP)
    return {p.name: p for p in profiles}


TARGETS = _build_targets()
DEFAULT_TARGET = "mattermost"


def get_target(name: str = DEFAULT_TARGET) -> TargetProfile:
    try:
        return TARGETS[name]
    except KeyError:
        raise ValueError(f"Unknown target {name!r}. Available: {', '.join(sorted(TARGETS))}") from None


def result_path(target_name: str, filename: str) -> str:
    """
    Target-scoped path for a pipeline block's output file under results/,
    e.g. result_path("naviq", "B3_static.json") -> "results/naviq_B3_static.json".
    Generalizes the same convention run_static_analysis() already used ad
    hoc for its files_list.txt cache (see "B3 target-awareness" in
    MULTI_TARGET_PLAN.md) to every block's output — real bug found live
    2026-08-10: running NaViQ then Mattermost back to back silently
    overwrote results/B7_dynamic_attacks.json with Mattermost's data,
    corrupting the frontend's live "Hybrid pipeline" tabs for whichever
    target wasn't the most recent one to run.
    """
    return f"results/{target_name}_{filename}"


def evidence_dir(target_name: str, run_id) -> str:
    """
    Per-run, per-target directory for B7's screenshots/videos, e.g.
    evidence_dir("naviq", 23) -> "evidence/naviq/23". Deliberately kept
    outside results/: environment.py's clear_results_folder() wipes
    results/ wholesale on every Fresh Reset, which would destroy every past
    run's evidence files in one shot if they lived there — the same reason
    run_history.py's SQLite db already lives outside results/ (see
    docs/readme-old.md's "Decisiones técnicas"). Namespacing by run_id (not just
    target) is what actually stops one run's screenshots/videos from
    overwriting another's — the run_blocks JSON snapshot was already
    immune to this, only the binary evidence files weren't.
    """
    return f"evidence/{target_name}/{run_id}"


def idor_seed_path(target_name: str) -> str:
    """
    Path to the IDOR probe's seed data for one target, e.g.
    idor_seed_path("mattermost") -> "evidence/mattermost/idor_seed.json".

    Deliberately NOT under results/, for the same reason evidence_dir()
    above is: environment.py's fresh_reset() calls run_seed_script() (which
    writes this file via seed.py) immediately followed by
    clear_results_folder() (which wipes results/ wholesale on every Fresh
    Reset) — a seed file placed under results/ would be deleted the instant
    it was written, on every single fresh-mode run, with no error and no
    log line, and B5 would never generate the IDOR-probe candidate. Unlike
    evidence_dir()/discovery_evidence_dir(), this is NOT namespaced by
    run_id: the IDOR probe's seed data is set up once per target by
    seed.py and read by every later run of that target, not scoped to a
    single run the way screenshots/videos are.
    """
    return f"evidence/{target_name}/idor_seed.json"


def discovery_evidence_dir(target_name: str, run_id) -> str:
    """
    Per-run, per-target subdirectory of evidence_dir() for B4's discovery
    video and login/team-setup error screenshots, e.g.
    discovery_evidence_dir("naviq", 23) -> "evidence/naviq/23/discovery".
    Real bug found live: discover_attack_surface() (blocks/dynamic_analysis.py)
    wrote these to a fixed results/videos/{target}/... path with no run_id —
    unlike B7's evidence, every new run of the same target overwrote the
    previous run's capture, and results/ being wiped on every Fresh Reset
    (blocks/environment.py's clear_results_folder()) destroyed them outright.
    """
    return f"{evidence_dir(target_name, run_id)}/discovery"
