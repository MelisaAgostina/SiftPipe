"""
blocks/environment.py
Handles Docker lifecycle and environment reset for reproducible pipeline runs.
"""

import json
import os
import re
import shutil
import subprocess
import sys
import time

import requests
from dotenv import load_dotenv

load_dotenv()

# --- Configuration ---
MATTERMOST_DIR = "mattermost"  # folder containing docker-compose.yml
MM_URL = os.getenv("MM_URL", "http://localhost:8065")
MM_PING_URL = f"{MM_URL}/api/v4/system/ping"
READY_TIMEOUT = 120  # seconds to wait for Mattermost to boot (first-boot DB migrations can be slow)
POLL_INTERVAL = 2  # seconds between readiness checks
WEBAPP_READY_TIMEOUT = 150  # seconds to wait for the React webapp itself to render (see wait_for_mattermost_webapp)
# Per-attempt budgets inside that wait. Measured 2026-11-04 on the deployed t3.medium
# (CPU-credit balance ~0, so throttled to its 20% baseline): the login form took 4.0s to
# appear even on an idle box, against the old 5s limit, and two consecutive resets timed
# out at the old 90s total. A slow box is the normal case there, not an error.
WEBAPP_GOTO_TIMEOUT_MS = 30000
WEBAPP_SELECTOR_TIMEOUT_MS = 25000

# mattermost/.env bind-mounts Postgres/Mattermost data to host paths under
# mattermost/volumes/ (see POSTGRES_DATA_PATH / MATTERMOST_DATA_PATH etc.).
# There is no top-level `volumes:` section in docker-compose.yml, so these
# are bind mounts, not named volumes — `docker compose down -v` does NOT
# remove them. They have to be wiped explicitly for a real fresh start.

# --- Containerized stack (docker-compose.yml) ---
# Inside the siftpipe-api container there's no Docker CLI and no NaViQ venv,
# so target resets are delegated to the sidecar service, the only holder of
# the Docker socket (docs/containerize-siftpipe-design.md §7/§8). The
# compose file sets SIDECAR_URL for that container only; when it's unset
# (local dev, CLI runs) every function below behaves exactly as before.
SIDECAR_REQUEST_TIMEOUT = 180  # seconds for the sidecar to finish a reset call (compose down/wipe/up)
# The naviq container reinstalls its dependencies, migrates, seeds and
# recreates the test account on every start (docker/naviq/entrypoint.sh),
# nothing like the sub-second local dev server the 20s above assumes.
NAVIQ_CONTAINER_READY_TIMEOUT = 300


def _sidecar_url():
    """Base URL of the reset sidecar, or None when running outside the containerized stack."""
    return (os.getenv("SIDECAR_URL") or "").rstrip("/") or None


def _sidecar_post(path):
    """
    POSTs a fixed reset endpoint on the sidecar; raises RuntimeError with the
    reason on any failure. Sends the shared-secret header the sidecar now
    requires on every route except /health (added after an automated
    security review flagged every sidecar route as unauthenticated - see
    sidecar/app.py::require_shared_secret) - fails closed on this side too
    if the secret isn't configured, rather than sending an empty header
    that would just read as an ordinary auth failure in the logs.
    """
    secret = os.getenv("SIDECAR_SHARED_SECRET")
    if not secret:
        raise RuntimeError("[env] SIDECAR_SHARED_SECRET is not set - cannot authenticate to the reset sidecar.")
    url = f"{_sidecar_url()}{path}"
    try:
        resp = requests.post(url, timeout=SIDECAR_REQUEST_TIMEOUT, headers={"X-Sidecar-Secret": secret})
    except requests.exceptions.RequestException as e:
        raise RuntimeError(f"[env] Could not reach the reset sidecar at {url}: {e}") from e
    if resp.status_code != 200:
        raise RuntimeError(f"[env] Sidecar {path} failed (HTTP {resp.status_code}): {resp.text[:200]}")


def check_docker_available():
    """Fails fast with a clear message if Docker Desktop isn't running."""
    try:
        subprocess.run(["docker", "info"], check=True, capture_output=True, timeout=10)
    except FileNotFoundError:
        raise RuntimeError(
            "[env] Docker CLI not found. Install Docker Desktop and make sure 'docker' is on PATH."
        ) from None
    except subprocess.CalledProcessError:
        raise RuntimeError(
            "[env] Docker daemon not reachable. Start Docker Desktop, wait for it to be ready, and try again."
        ) from None
    except subprocess.TimeoutExpired:
        raise RuntimeError("[env] Docker did not respond in time. Check that Docker Desktop is running.") from None


def docker_down(log_fn=print):
    """Stops and removes the Mattermost container."""
    log_fn("[env] Stopping and removing container...")
    try:
        subprocess.run(["docker", "compose", "down", "-v"], cwd=MATTERMOST_DIR, check=True)
    except subprocess.CalledProcessError as e:
        raise RuntimeError(f"[env] 'docker compose down' failed: {e}") from e
    log_fn("[env] Container removed.")


def wipe_volumes(log_fn=print):
    """Deletes the host bind-mount directories backing Postgres/Mattermost data.

    `docker compose down -v` only removes named volumes declared in the
    compose file's top-level `volumes:` section. This stack uses bind mounts
    instead, so without this step 'fresh' mode silently reuses the previous
    run's database (same admin, same seeded users) instead of resetting it.

    Postgres writes these files with Linux ownership/permissions. Under
    Docker Desktop on Windows that ends up untouchable by a plain os.rmdir
    (PermissionError: Access is denied), so the wipe runs inside a
    throwaway Linux container instead, which has the rights to remove them.
    """
    volumes_root = os.path.join(MATTERMOST_DIR, "volumes")
    if not os.path.exists(volumes_root):
        log_fn("[env] No existing volumes to wipe.")
        return

    log_fn(f"[env] Wiping bind-mounted volumes under '{volumes_root}'...")
    abs_root = os.path.abspath(volumes_root)
    subprocess.run(
        [
            "docker",
            "run",
            "--rm",
            "-v",
            f"{abs_root}:/target",
            "alpine",
            "sh",
            "-c",
            "rm -rf /target/db /target/app",
        ],
        check=True,
    )
    log_fn("[env] Bind-mounted volumes wiped.")


def docker_up(log_fn=print):
    """Starts a fresh Mattermost container in detached mode."""
    log_fn("[env] Starting new container...")
    try:
        subprocess.run(["docker", "compose", "up", "-d"], cwd=MATTERMOST_DIR, check=True)
    except subprocess.CalledProcessError as e:
        raise RuntimeError(f"[env] 'docker compose up' failed: {e}") from e
    log_fn("[env] Container started (detached).")


def wait_for_mattermost(url=MM_PING_URL, timeout=READY_TIMEOUT, interval=POLL_INTERVAL, log_fn=print):
    """Polls Mattermost's ping endpoint until it responds or times out."""
    log_fn("[env] Waiting for Mattermost to be ready...")
    start = time.time()
    while time.time() - start < timeout:
        try:
            resp = requests.get(url, timeout=3)
            if resp.status_code == 200:
                elapsed = round(time.time() - start, 1)
                log_fn(f"[env] Mattermost ready after {elapsed}s.")
                return
        except requests.exceptions.ConnectionError:
            pass  # expected while container is still booting
        time.sleep(interval)

    raise TimeoutError(
        f"[env] Mattermost did not respond within {timeout}s. "
        f"Check 'docker compose logs' in {MATTERMOST_DIR}/ for diagnostics."
    )


def wait_for_mattermost_webapp(timeout=WEBAPP_READY_TIMEOUT, interval=3, log_fn=print):
    """
    wait_for_mattermost() above only confirms the backend API answers a
    ping - it says nothing about whether the React webapp's own JS bundle
    has actually finished compiling/serving, which can lag well behind the
    backend right after a fresh container start (dev-mode asset serving,
    not a prebuilt production bundle). Real gap found 2026-09-05: B4 hit
    its 15s post-login wait_for_selector timeout ~2 minutes after
    container start, while B7 - running ~3 minutes further into the same
    session, once the webapp had caught up - logged in fine. Both use the
    exact same login flow (blocks/dynamic_analysis.py, blocks/
    dynamic_injector.py), so this wasn't a real login bug, just a race
    between "container reports healthy" and "webapp can actually render."

    Confirms readiness the same way B4/B7 themselves need it to work:
    loads the real login page in a real (throwaway, headless) browser and
    waits for the login form to render, instead of trusting a lightweight
    API ping that says nothing about the frontend.
    """
    from playwright.sync_api import sync_playwright

    from blocks.targets import MATTERMOST

    log_fn("[env] Waiting for Mattermost's webapp to render...")
    start = time.time()
    last_error = None
    attempts = 0
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            # ONE context for the whole wait, not one per attempt: a context keeps
            # Chromium's HTTP cache, so after the first (slow) attempt downloads
            # Mattermost's large JS bundle, later attempts reuse it instead of
            # re-fetching and re-parsing it from scratch on a CPU-starved box.
            # Same landing-page skip B4/B7 themselves use (blocks/dynamic_analysis.py,
            # blocks/dynamic_injector.py) - Mattermost redirects a fresh /login
            # visit to a splash page (/landing#/login) first; without this,
            # the login form never appears regardless of webapp readiness.
            context = browser.new_context()
            context.add_init_script("localStorage.setItem('__landingPageSeen__', 'true');")
            try:
                while time.time() - start < timeout:
                    attempts += 1
                    # Never let one attempt run past the overall deadline.
                    remaining_ms = max(int((timeout - (time.time() - start)) * 1000), 1000)
                    page = context.new_page()  # fresh page per attempt so a stuck one can't poison the next
                    try:
                        page.goto(
                            MATTERMOST.login_url,
                            wait_until="domcontentloaded",
                            timeout=min(WEBAPP_GOTO_TIMEOUT_MS, remaining_ms),
                        )
                        page.wait_for_selector(
                            ", ".join(MATTERMOST.login_id_selectors),
                            timeout=min(WEBAPP_SELECTOR_TIMEOUT_MS, remaining_ms),
                            state="attached",
                        )
                        elapsed = round(time.time() - start, 1)
                        log_fn(f"[env] Mattermost webapp ready after {elapsed}s.")
                        return
                    except Exception as e:
                        last_error = e
                    finally:
                        page.close()
                    time.sleep(interval)
            finally:
                context.close()
        finally:
            browser.close()

    raise TimeoutError(
        f"[env] Mattermost's login page never rendered within {timeout}s "
        f"({attempts} attempts; last error: {last_error}). "
        f"Check 'docker compose logs' in {MATTERMOST_DIR}/ for diagnostics."
    )


def _admin_login_ok():
    """Tries the MM_ADMIN_EMAIL/MM_ADMIN_PASS credentials from .env against a live login."""
    try:
        resp = requests.post(
            f"{MM_URL}/api/v4/users/login",
            json={"login_id": os.getenv("MM_ADMIN_EMAIL"), "password": os.getenv("MM_ADMIN_PASS")},
            timeout=5,
        )
        return resp.status_code == 200
    except requests.exceptions.RequestException:
        return False


def wait_for_admin_setup(log_fn=print, interactive=True):
    """
    Fallback: pauses the pipeline so the System Admin account can be created
    by hand via the browser setup wizard. Only reached if create_admin_account()
    couldn't do it automatically.

    When called from a non-interactive context (e.g. the API's background
    thread), there's no console to prompt and no way for a caller to signal
    "done" — blocking on input() there would hang the thread forever with
    no feedback in the UI. In that case, raise instead so the failure
    surfaces as an error the UI can display.
    """
    admin_email = os.getenv("MM_ADMIN_EMAIL")
    admin_pass = os.getenv("MM_ADMIN_PASS")

    if not interactive:
        raise RuntimeError(
            f"[env] Automated admin creation failed and no console is available to prompt. "
            f"Open {MM_URL}, complete the first-run setup wizard with MM_ADMIN_EMAIL/MM_ADMIN_PASS "
            f"from .env, then retry."
        )

    print("\n=== ADMIN SETUP REQUIRED ===")
    print("Automated admin creation didn't go through — create it by hand instead:")
    print(f"1. Open {MM_URL} in your browser.")
    print("2. Complete the first-run setup wizard, creating the System Admin account with:")
    print(f"   email:    {admin_email}")
    print(f"   password: {admin_pass}")
    print("   (from MM_ADMIN_EMAIL / MM_ADMIN_PASS in .env)")

    while True:
        input("-> Press Enter once the admin account is created...")
        if _admin_login_ok():
            log_fn("[env] Admin login verified.")
            return
        log_fn("[env] Admin login failed. Double-check the account and try again.")


def create_admin_account(log_fn=print, interactive=True):
    """
    Creates the System Admin account via API instead of the browser wizard.

    On a brand-new Mattermost instance (zero existing users), the first
    account created via POST /api/v4/users is automatically granted System
    Admin — a bootstrap exception that exists precisely so a fresh instance
    can be provisioned without a human going through the setup wizard.
    Falls back to the manual prompt if the automated call doesn't work.
    """
    admin_email = os.getenv("MM_ADMIN_EMAIL")
    admin_pass = os.getenv("MM_ADMIN_PASS")
    admin_username = os.getenv("MM_ADMIN_USERNAME", "admin")

    log_fn("[env] Creating System Admin account via API...")
    try:
        resp = requests.post(
            f"{MM_URL}/api/v4/users",
            json={"email": admin_email, "username": admin_username, "password": admin_pass},
            timeout=10,
        )
    except requests.exceptions.RequestException as e:
        log_fn(f"[env] Could not reach Mattermost to create admin: {e}")
        wait_for_admin_setup(log_fn=log_fn, interactive=interactive)
        return

    if resp.status_code == 201 and _admin_login_ok():
        log_fn(f"[env] Admin account '{admin_username}' created and verified.")
        return

    log_fn(f"[env] Automated admin creation didn't work (status {resp.status_code}): {resp.text[:200]}")
    wait_for_admin_setup(log_fn=log_fn, interactive=interactive)


def run_seed_script(log_fn=print):
    """Runs seed.py to populate the fresh instance with fictitious test data."""
    log_fn("[env] Running seed.py...")
    subprocess.run([sys.executable, "seed.py"], check=True)
    log_fn("[env] Seed completed.")


def _empty_directory(path):
    """Removes everything inside `path` but not `path` itself."""
    for name in os.listdir(path):
        full = os.path.join(path, name)
        if os.path.isdir(full) and not os.path.islink(full):
            shutil.rmtree(full)
        else:
            os.remove(full)


def clear_results_folder(path="results", retries=10, retry_delay=1.5, log_fn=print):
    """Wipes old results so no stale JSON survives across runs.

    Retries briefly on Windows PermissionError — an editor/indexer holding a
    transient handle on the folder right after its contents are deleted is
    common (e.g. VS Code's file watcher) and normally clears within a few
    seconds. B7 (dynamic_injector.py) now always closes its browser in a
    `finally`, so a lingering headless=False Chromium process shouldn't be
    the cause anymore — but the retry stays as a safety net for AV/indexer
    locks on the screenshot files it wrote to results/dynamic/.

    Empties the folder instead of deleting it: in the containerized stack
    results/ is a bind mount, and a mount point itself can't be removed
    (EBUSY), only what's inside it.
    """
    if os.path.exists(path):
        log_fn(f"[env] Clearing folder '{path}'...")
        for attempt in range(1, retries + 1):
            try:
                _empty_directory(path)
                break
            except PermissionError as e:
                if attempt == retries:
                    log_fn(
                        f"[env] Could not clear '{path}' after {retries} attempts: {e}. "
                        "Close any process that might have a file open in that folder "
                        "(image viewer, Explorer preview pane, or a leftover chromium.exe "
                        "from a previous B7 run) and try again."
                    )
                    raise
                time.sleep(retry_delay)
    os.makedirs(path, exist_ok=True)
    log_fn(f"[env] Folder '{path}' ready and empty.")


# --- NaViQ (MULTI_TARGET_PLAN.md Phase 4) ---
# Strictly simpler than Mattermost's Docker-based reset: no container, no
# bind-mount volumes to wipe — "fresh" just means a local SQLite file plus
# Django's own migrate/seed management commands, all proven working by hand
# during Phase 0.
NAVIQ_DIR = os.path.join("naviq-src", "naviq")
# venv's own internal layout depends on the OS it was created on, not the OS
# this code happens to run on right now (e.g. a checked-out venv committed
# from Windows dev but executed on the Ubuntu AWS box) - Windows lays out
# .venv310\Scripts\python.exe, Linux/Mac lay out .venv310/bin/python. Checked
# by whichever one actually exists on disk, not sys.platform, since that's
# what determines which path is real. Falls back to the Windows path when
# neither exists yet (e.g. a fresh checkout with no venv created), so the
# resulting FileNotFoundError still names a sensible expected path.
_NAVIQ_VENV_LINUX_PYTHON = os.path.join(NAVIQ_DIR, ".venv310", "bin", "python")
_NAVIQ_VENV_WINDOWS_PYTHON = os.path.join(NAVIQ_DIR, ".venv310", "Scripts", "python.exe")
NAVIQ_VENV_PYTHON = _NAVIQ_VENV_LINUX_PYTHON if os.path.exists(_NAVIQ_VENV_LINUX_PYTHON) else _NAVIQ_VENV_WINDOWS_PYTHON
NAVIQ_DB_PATH = os.path.join(NAVIQ_DIR, "db.sqlite3")
NAVIQ_URL = os.getenv("NAVIQ_URL", "http://127.0.0.1:8001")
# A local SQLite dev server starts in well under a second once the venv's
# already resolved - nothing like Mattermost's Docker+Postgres boot, which
# is why READY_TIMEOUT above is 120s and this can stay much smaller.
NAVIQ_SERVER_READY_TIMEOUT = 20
# Deliberately NOT under results/ - real bug found live 2026-08-10: the
# server process keeps its stdout handle on this file open for as long as
# it runs, and naviq_fresh_reset() calls clear_results_folder() as part of
# every reset (including the very one that just started the server, and
# every one after it while the server's still up from before) - a real
# WinError 32 "file in use" the moment those collide. naviq-src/ is already
# fully gitignored (unlike results/, no new .gitignore entry needed) and
# never touched by any results/ wipe, so there's no ordering dependency to
# get right - this just can't collide, regardless of call order or how many
# times reset runs.
NAVIQ_SERVER_LOG_PATH = os.path.join("naviq-src", "naviq_server.log")

# Documented order from naviq-src/naviq/CLAUDE.md's own "Seed commands"
# section — confirmed idempotent by hand during Phase 0 (re-run safely after
# a crash mid-seed).
NAVIQ_SEED_COMMANDS = [
    "seed_base_elements",
    "seed_standard_profile",
    "seed_viz_essentials_profile",
    "seed_publication_ready_profile",
    "seed_narrative_standard_profile",
    "seed_chart_types",
    "seed_example_charts",
]


def _naviq_manage_env():
    # PYTHONIOENCODING=utf-8 — Phase 0's own finding: Windows console cp1252
    # can't print the seed commands' own self.style.SUCCESS('✔') output,
    # crashing manage.py after the seeding itself already completed.
    return {**os.environ, "PYTHONIOENCODING": "utf-8"}


def naviq_reset_plan():
    """
    Pure, deterministic list of (step_name, argv-or-None) NaViQ's fresh
    reset runs, in order — no filesystem/subprocess access, so it's the
    same on every call regardless of prior state (Task 4.1's idempotency
    requirement, made testable without a live venv). `argv=None` marks a
    step that isn't a bare `manage.py <command>` call (delete_db,
    create_test_account) — naviq_fresh_reset() below handles those
    specifically.
    """
    steps = [("delete_db", None)]
    steps.append(("migrate", [NAVIQ_VENV_PYTHON, "manage.py", "migrate"]))
    for command in NAVIQ_SEED_COMMANDS:
        steps.append((command, [NAVIQ_VENV_PYTHON, "manage.py", command]))
    steps.append(("create_test_account", None))
    # Must come after create_test_account: it looks account A up by
    # username to own the Evaluation it seeds, so account A has to exist
    # first.
    steps.append(("create_idor_seed", None))
    return steps


def naviq_delete_db(log_fn=print):
    """Deletes db.sqlite3 if present — safe to call whether or not it exists."""
    if os.path.exists(NAVIQ_DB_PATH):
        log_fn(f"[env] Deleting '{NAVIQ_DB_PATH}'...")
        os.remove(NAVIQ_DB_PATH)
    else:
        log_fn(f"[env] No existing '{NAVIQ_DB_PATH}' to delete.")


def naviq_create_test_account(log_fn=print):
    """
    Creates (or resets) the NAVIQ_USERNAME/NAVIQ_PASSWORD account with a
    verified email. A plain User.objects.create_user() alone can't log in —
    NaViQ's own settings set ACCOUNT_EMAIL_VERIFICATION = 'mandatory', so
    allauth also needs a verified EmailAddress row. Same pattern NaViQ's own
    scripts/mark_email_verified.py uses, run via `manage.py shell -c` (the
    documented pattern for one-off DB scripts per NaViQ's own CLAUDE.md).

    is_staff=True so B4/B7 can reach navitools/ (both it and downloads/ gate
    on `not settings.X_LIVE and not request.user.is_staff` — identical
    shape, both flags default False in NaViQ's own settings). Since is_staff
    is also Django's real admin-panel flag, this account being staff now
    unlocks /downloads/ and /admin/ too — NAVIQ.extra_denylist in
    targets.py is the compensating control that keeps those out of scope,
    not the account's permission level.
    """
    username = os.getenv("NAVIQ_USERNAME", "siftpipe_test")
    password = os.getenv("NAVIQ_PASSWORD")
    if not password:
        raise RuntimeError("[env] NAVIQ_PASSWORD is not set in .env — cannot create the NaViQ test account.")
    email = f"{username}@example.local"

    script = (
        "from django.contrib.auth import get_user_model\n"
        "from allauth.account.models import EmailAddress\n"
        "User = get_user_model()\n"
        f"user, created = User.objects.get_or_create(username={username!r}, defaults={{'email': {email!r}}})\n"
        f"user.email = {email!r}\n"
        f"user.set_password({password!r})\n"
        "user.is_staff = True\n"
        "user.save()\n"
        "EmailAddress.objects.filter(user=user).delete()\n"
        f"EmailAddress.objects.create(user=user, email={email!r}, verified=True, primary=True)\n"
        "print(f'OK: user={user.username} created={created}')\n"
    )

    log_fn(f"[env] Creating/resetting NaViQ test account '{username}'...")
    subprocess.run(
        [NAVIQ_VENV_PYTHON, "manage.py", "shell", "-c", script],
        cwd=NAVIQ_DIR,
        check=True,
        env=_naviq_manage_env(),
    )
    log_fn(f"[env] NaViQ test account '{username}' ready.")


_NAVIQ_IDOR_MARKER_TITLE = "siftpipe-idor-marker-naviq"


def naviq_create_idor_seed(log_fn=print):
    """
    Optional setup for blocks/idor_probe.py's NaViQ half - the same role
    seed.py plays for Mattermost's IDOR probe (group 3), but via
    manage.py shell -c the same way naviq_create_test_account() above
    already does, since this is also just two extra rows in the same local
    db.sqlite3: no new command file for a one-off test fixture.

    Skipped entirely - not an error - if NAVIQ_IDOR_B_USERNAME/
    NAVIQ_IDOR_B_PASSWORD aren't set, so a .env that predates this feature
    keeps ordinary NaViQ seeding working unchanged (the same "optional env
    vars" shape idor_probe.py's Mattermost half already uses - see
    .env.example and MM_IDOR_* there).

    Creates (or reuses) a second, unprivileged account ("account B") and one
    Evaluation owned by the existing NAVIQ_USERNAME account ("account A"),
    titled with a fixed marker string, then writes that evaluation's id and
    the marker title to evidence/naviq/idor_seed.json
    (blocks/targets.py::idor_seed_path) for idor_probe.py to read. Both the
    account and the Evaluation are get_or_create()'d, like
    naviq_create_test_account() - safe to call again on an already-seeded
    instance.
    """
    from blocks.targets import idor_seed_path

    b_username = os.getenv("NAVIQ_IDOR_B_USERNAME")
    b_password = os.getenv("NAVIQ_IDOR_B_PASSWORD")
    if not b_username or not b_password:
        log_fn("[env] NAVIQ_IDOR_B_USERNAME/NAVIQ_IDOR_B_PASSWORD not set - skipping NaViQ IDOR probe setup.")
        return

    a_username = os.getenv("NAVIQ_USERNAME", "siftpipe_test")
    b_email = f"{b_username}@example.local"
    marker_title = _NAVIQ_IDOR_MARKER_TITLE

    script = (
        "from django.contrib.auth import get_user_model\n"
        "from allauth.account.models import EmailAddress\n"
        "from evaluation.models import Evaluation, QualityProfile\n"
        "User = get_user_model()\n"
        f"user_b, _ = User.objects.get_or_create(username={b_username!r}, defaults={{'email': {b_email!r}}})\n"
        f"user_b.email = {b_email!r}\n"
        f"user_b.set_password({b_password!r})\n"
        "user_b.save()\n"
        "EmailAddress.objects.filter(user=user_b).delete()\n"
        f"EmailAddress.objects.create(user=user_b, email={b_email!r}, verified=True, primary=True)\n"
        f"user_a = User.objects.get(username={a_username!r})\n"
        "profile = QualityProfile.objects.first()\n"
        "if profile is None:\n"
        "    raise RuntimeError('No QualityProfile exists yet - run the seed_* management commands first')\n"
        f"evaluation, _ = Evaluation.objects.get_or_create(\n"
        f"    user=user_a, title={marker_title!r}, defaults={{'quality_profile': profile}}\n"
        f")\n"
        "print(f'OK: evaluation_id={evaluation.id}')\n"
    )

    log_fn(f"[env] Creating/resetting NaViQ IDOR probe account '{b_username}' and seed evaluation...")
    result = subprocess.run(
        [NAVIQ_VENV_PYTHON, "manage.py", "shell", "-c", script],
        cwd=NAVIQ_DIR,
        check=True,
        env=_naviq_manage_env(),
        capture_output=True,
        text=True,
    )
    match = re.search(r"evaluation_id=(\d+)", result.stdout)
    if not match:
        raise RuntimeError(
            f"[env] Could not read the seeded evaluation id back from NaViQ. stdout={result.stdout!r} "
            f"stderr={result.stderr!r}"
        )
    evaluation_id = int(match.group(1))

    seed_path = idor_seed_path("naviq")
    os.makedirs(os.path.dirname(seed_path), exist_ok=True)
    with open(seed_path, "w", encoding="utf-8") as f:
        json.dump({"evaluation_id": evaluation_id, "marker_title": marker_title}, f)
    log_fn(f"[env] NaViQ IDOR probe seed ready (evaluation_id={evaluation_id}).")


# Module-level handle to the spawned dev-server subprocess, if any this
# process started - lets ensure_naviq_server_running() stay idempotent
# (checked via a real HTTP ping, not just "did we start it") and lets
# stop_naviq_server() clean it up on a graceful API shutdown.
_naviq_server_process = None


def _naviq_server_reachable():
    try:
        return requests.get(NAVIQ_URL, timeout=3).status_code == 200
    except requests.exceptions.RequestException:
        return False


def _wait_for_naviq_container(log_fn, timeout):
    """Containerized stack: Docker (restart: unless-stopped) owns the server process, so this
    process never spawns one - it only waits for the naviq container to answer."""
    if _naviq_server_reachable():
        log_fn("[env] NaViQ container already reachable.")
        return
    log_fn("[env] Waiting for the NaViQ container to be reachable...")
    start = time.time()
    while time.time() - start < timeout:
        if _naviq_server_reachable():
            log_fn(f"[env] NaViQ container ready after {round(time.time() - start, 1)}s.")
            return
        time.sleep(2)
    raise TimeoutError(
        f"[env] NaViQ container did not respond at {NAVIQ_URL} within {timeout}s. "
        "Check 'docker compose logs naviq' on the server."
    )


def ensure_naviq_server_running(log_fn=print, timeout=None):
    """
    Starts NaViQ's dev server (`manage.py runserver`) as a background
    subprocess if it isn't already reachable. Idempotent - safe to call on
    every fresh reset and before every pipeline run; a no-op if it's already
    up (whether this process started it earlier, or a developer started it
    by hand).

    This reverses MULTI_TARGET_PLAN.md Phase 4 Task 4.3's original decision
    to leave the dev server as a permanent manual prerequisite. That
    decision was correct for its own context (a developer with terminal
    access, weighing Docker's real orchestration primitives against a raw
    foreground process for marginal convenience) but wrong for a genuinely
    different requirement that showed up later: a jury operating the
    pipeline through the frontend only, with no command line at all, for
    whom "start it manually" isn't an inconvenience, it's a hard blocker.
    Deleting db.sqlite3 while this server holds it open is already known
    live-verified safe (Phase 4), so start-order relative to a fresh reset's
    other steps doesn't matter.
    """
    if _sidecar_url():
        _wait_for_naviq_container(log_fn, NAVIQ_CONTAINER_READY_TIMEOUT if timeout is None else timeout)
        return

    if timeout is None:
        timeout = NAVIQ_SERVER_READY_TIMEOUT

    if _naviq_server_reachable():
        log_fn("[env] NaViQ dev server already running.")
        return

    global _naviq_server_process
    log_fn("[env] NaViQ dev server not reachable — starting it...")
    os.makedirs(os.path.dirname(NAVIQ_SERVER_LOG_PATH), exist_ok=True)
    # Redirected to a file, not captured/piped - manage.py runserver is a
    # long-lived process whose stdout would otherwise eventually fill an
    # unread pipe buffer and stall it. Appended, not truncated, so a
    # restart's log doesn't erase a previous run's diagnostics.
    # subprocess.Popen duplicates the file descriptor for the child, so the
    # parent's own handle is safe (and correct practice) to close right
    # after spawning — otherwise it leaks for as long as this process runs.
    with open(NAVIQ_SERVER_LOG_PATH, "a", encoding="utf-8") as log_file:
        _naviq_server_process = subprocess.Popen(
            [NAVIQ_VENV_PYTHON, "manage.py", "runserver", "127.0.0.1:8001"],
            cwd=NAVIQ_DIR,
            env=_naviq_manage_env(),
            stdout=log_file,
            stderr=subprocess.STDOUT,
        )

    start = time.time()
    while time.time() - start < timeout:
        if _naviq_server_reachable():
            log_fn(f"[env] NaViQ dev server ready after {round(time.time() - start, 1)}s.")
            return
        if _naviq_server_process.poll() is not None:
            raise RuntimeError(
                f"[env] NaViQ dev server process exited immediately "
                f"(code {_naviq_server_process.returncode}). See {NAVIQ_SERVER_LOG_PATH}."
            )
        time.sleep(1)

    raise TimeoutError(f"[env] NaViQ dev server did not respond within {timeout}s. See {NAVIQ_SERVER_LOG_PATH}.")


def stop_naviq_server(log_fn=print):
    """
    Best-effort cleanup for a graceful API shutdown - only terminates a
    server this process actually spawned (never touches one a developer
    started by hand outside SiftPipe). Not reachable from the UI on
    purpose: once started, the server stays up for the rest of the
    session, same as Mattermost's container does after `docker compose up`.
    """
    global _naviq_server_process
    if _naviq_server_process is not None and _naviq_server_process.poll() is None:
        log_fn("[env] Stopping NaViQ dev server...")
        _naviq_server_process.terminate()
        try:
            _naviq_server_process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            _naviq_server_process.kill()
    _naviq_server_process = None


def naviq_fresh_reset(log_fn=print):
    """
    NaViQ's fresh-start sequence (MULTI_TARGET_PLAN.md Phase 4 Task 4.1) —
    reuses Mattermost's fresh_reset() shape (wipe -> rebuild -> seed ->
    clear results) without needing any Docker/volume-wipe logic at all:
    1. Delete db.sqlite3
    2. Run migrations
    3. Run the documented seed commands, in order
    4. Recreate the test account
    5. Create the IDOR probe's second account + seed Evaluation, if
       NAVIQ_IDOR_B_USERNAME/NAVIQ_IDOR_B_PASSWORD are set (optional - see
       naviq_create_idor_seed)
    6. Ensure the dev server itself is running (see ensure_naviq_server_running)
    7. Clear SiftPipe's own old results (shared with Mattermost's reset)

    In the containerized stack (sidecar branch below), step 5 doesn't run as
    this Python function - docker/naviq/entrypoint.sh has its own, separately
    maintained equivalent of it (same optional-env-vars shape), run as part
    of the same steps 2-4 the entrypoint already mirrors. See
    docker-compose.yml's "naviq" service for the extra volume this needs
    (idor_seed.json must land at the host's evidence/naviq/, the same path
    blocks/targets.py::idor_seed_path("naviq") expects, not inside NaViQ's
    own /app source tree).
    """
    log_fn("\n=== INITIATING NAVIQ FRESH RESET ===")
    if _sidecar_url():
        # The sidecar deletes db.sqlite3 and restarts the naviq container, whose own
        # entrypoint (docker/naviq/entrypoint.sh) then migrates, seeds, recreates the
        # test account, and sets up the IDOR probe's account B - steps 2-5 above -
        # before serving, via its own separately maintained shell/Python logic.
        log_fn("[env] Asking the sidecar to reset NaViQ (delete db, restart container)...")
        _sidecar_post("/naviq/reset")
        _wait_for_naviq_container(log_fn, NAVIQ_CONTAINER_READY_TIMEOUT)
        clear_results_folder(log_fn=log_fn)
        log_fn("=== NAVIQ FRESH RESET COMPLETED ===\n")
        return
    for step_name, argv in naviq_reset_plan():
        if step_name == "delete_db":
            naviq_delete_db(log_fn=log_fn)
        elif step_name == "create_test_account":
            naviq_create_test_account(log_fn=log_fn)
        elif step_name == "create_idor_seed":
            naviq_create_idor_seed(log_fn=log_fn)
        else:
            log_fn(f"[env] Running NaViQ '{step_name}'...")
            try:
                subprocess.run(argv, cwd=NAVIQ_DIR, check=True, env=_naviq_manage_env())
            except subprocess.CalledProcessError as e:
                raise RuntimeError(f"[env] NaViQ step '{step_name}' failed: {e}") from e
    ensure_naviq_server_running(log_fn=log_fn)
    clear_results_folder(log_fn=log_fn)
    log_fn("=== NAVIQ FRESH RESET COMPLETED ===\n")


def fresh_reset(log_fn=print, interactive=True):
    """
    Full fresh-start sequence:
    1. Verify Docker is reachable
    2. Tear down existing container and wipe bind-mounted volumes
    3. Bring up a new container
    4. Wait until Mattermost's backend responds
    5. Wait until Mattermost's webapp itself actually renders (see
       wait_for_mattermost_webapp - the backend answering first doesn't
       mean the frontend is ready yet)
    6. Create the System Admin account (falls back to a manual prompt, unless
       interactive=False — see wait_for_admin_setup)
    7. Seed fictitious victim user/team/channel/post
    8. Clear old results
    """
    log_fn("\n=== INITIATING FRESH RESET ===")
    if _sidecar_url():
        # Steps 1-3 (docker down, wipe volumes, docker up) happen inside the sidecar.
        log_fn("[env] Asking the sidecar to reset Mattermost (down, wipe volumes, up)...")
        _sidecar_post("/mattermost/reset")
    else:
        check_docker_available()
        docker_down(log_fn=log_fn)
        wipe_volumes(log_fn=log_fn)
        docker_up(log_fn=log_fn)
    wait_for_mattermost(log_fn=log_fn)
    wait_for_mattermost_webapp(log_fn=log_fn)
    create_admin_account(log_fn=log_fn, interactive=interactive)
    run_seed_script(log_fn=log_fn)
    clear_results_folder(log_fn=log_fn)
    log_fn("=== FRESH RESET COMPLETED ===\n")


# --- Juice Shop (third target, measurement-against-answer-key use case) ---
# Sidecar-only by design (production-safety decision, 2026-12-03): Juice
# Shop's isolation properties (juiceshop-net, internal:true - see
# docker-compose.yml) only exist inside the containerized stack, so unlike
# Mattermost/NaViQ there is no bare-local-dev fallback here at all.
JUICESHOP_URL = os.getenv("JUICESHOP_URL", "http://127.0.0.1:3000")
# Verified live 2026-12-03: a fresh official v20.5.0 container answers "/"
# within a few seconds - nothing like Mattermost's Docker+Postgres boot or
# NaViQ's reinstall-on-every-start entrypoint, so this stays small.
JUICESHOP_CONTAINER_READY_TIMEOUT = 90


def _juiceshop_server_reachable():
    try:
        return requests.get(JUICESHOP_URL, timeout=3).status_code == 200
    except requests.exceptions.RequestException:
        return False


def _wait_for_juiceshop_container(log_fn, timeout):
    if _juiceshop_server_reachable():
        log_fn("[env] Juice Shop container already reachable.")
        return
    log_fn("[env] Waiting for the Juice Shop container to be reachable...")
    start = time.time()
    while time.time() - start < timeout:
        if _juiceshop_server_reachable():
            log_fn(f"[env] Juice Shop container ready after {round(time.time() - start, 1)}s.")
            return
        time.sleep(2)
    raise TimeoutError(
        f"[env] Juice Shop container did not respond at {JUICESHOP_URL} within {timeout}s. "
        "Check 'docker compose logs juiceshop' on the server."
    )


# Real gap found live 2026-12-03: Juice Shop's POST /api/Users/ can return
# 201 Created before the new user is actually queryable for login - an
# immediate login attempt gets 401 "Invalid email or password" even with
# the exact right credentials (confirmed directly via raw HTTP, no browser
# involved). A fixed few-second delay made it succeed, but a plain sleep
# doesn't actually know whether it waited long enough - this timeout is
# generous specifically because it's a ceiling, not a guess: the common
# case (test_no_op_when_login_already_works_immediately) returns
# immediately on the very first check.
JUICESHOP_ACCOUNT_READY_TIMEOUT = 10
JUICESHOP_ACCOUNT_READY_POLL_INTERVAL = 0.5


def _juiceshop_login_works(base_url, email, password):
    try:
        resp = requests.post(f"{base_url}/rest/user/login", json={"email": email, "password": password}, timeout=5)
        return resp.status_code == 200
    except requests.exceptions.RequestException:
        return False


def _wait_for_juiceshop_account_ready(
    base_url,
    email,
    password,
    log_fn,
    timeout=JUICESHOP_ACCOUNT_READY_TIMEOUT,
    poll_interval=JUICESHOP_ACCOUNT_READY_POLL_INTERVAL,
):
    """
    Polls a real login attempt (not a blind sleep) until it succeeds or
    `timeout` is reached - see the module-level comment above for the gap
    this closes. Self-verifying rather than hoping a fixed delay is always
    enough: the common case (login already works) returns on the very
    first check, with no sleep at all.
    """
    if _juiceshop_login_works(base_url, email, password):
        return
    log_fn("[env] Waiting for the Juice Shop account to become usable for login...")
    start = time.time()
    while time.time() - start < timeout:
        time.sleep(poll_interval)
        if _juiceshop_login_works(base_url, email, password):
            log_fn(f"[env] Juice Shop account usable after {round(time.time() - start, 1)}s.")
            return
    raise RuntimeError(
        f"[env] Juice Shop account '{email}' still can't log in after {timeout}s - "
        "the account may not have been created correctly."
    )


def juiceshop_create_test_account(log_fn=print):
    """
    Registers the JUICESHOP_EMAIL/JUICESHOP_PASSWORD account via Juice
    Shop's own real POST /api/Users/ endpoint - confirmed live 2026-12-03
    against v20.5.0 (not guessed from training data): the exact body shape
    {email, password, passwordRepeat, securityQuestion: {id},
    securityAnswer}, success is HTTP 201, and a duplicate email comes back
    HTTP 400 with {"errors": [{"field": "email", "message": "email must be
    unique"}]} - treated as "already seeded", not an error, the same
    "safe to call again" property naviq_create_test_account() has via its
    own get_or_create().

    The security question's id comes from GET /api/SecurityQuestions/'s
    first entry - mechanical ("whichever the API lists first"), not a
    hand-picked question text, and robust to a future Juice Shop version
    renumbering or reordering its questions.
    """
    base_url = os.getenv("JUICESHOP_URL", JUICESHOP_URL)
    email = os.getenv("JUICESHOP_EMAIL", "siftpipe_test@example.local")
    password = os.getenv("JUICESHOP_PASSWORD")
    if not password:
        raise RuntimeError("[env] JUICESHOP_PASSWORD is not set in .env - cannot create the Juice Shop test account.")

    log_fn("[env] Fetching Juice Shop's security questions...")
    questions_resp = requests.get(f"{base_url}/api/SecurityQuestions/", timeout=10)
    questions = (questions_resp.json() or {}).get("data") or []
    if not questions:
        raise RuntimeError(f"[env] Juice Shop returned no security questions (HTTP {questions_resp.status_code}).")
    question_id = questions[0]["id"]

    log_fn(f"[env] Registering/confirming Juice Shop test account '{email}'...")
    register_resp = requests.post(
        f"{base_url}/api/Users/",
        json={
            "email": email,
            "password": password,
            "passwordRepeat": password,
            "securityQuestion": {"id": question_id},
            "securityAnswer": "siftpipe",
        },
        timeout=10,
    )
    if register_resp.status_code == 201:
        log_fn(f"[env] Juice Shop test account '{email}' created.")
    elif register_resp.status_code == 400 and "email" in (register_resp.text or "").lower():
        log_fn(f"[env] Juice Shop test account '{email}' already exists - reusing it.")
    else:
        raise RuntimeError(
            f"[env] Could not create the Juice Shop test account (HTTP {register_resp.status_code}): "
            f"{register_resp.text[:200]}"
        )

    _wait_for_juiceshop_account_ready(base_url, email, password, log_fn)


def juiceshop_fresh_reset(log_fn=print):
    """
    Juice Shop's fresh-start sequence: recreate the container (via the
    sidecar's /juiceshop/reset, which does `docker compose up -d
    --force-recreate juiceshop` - a plain restart would keep the same
    container layer and its in-memory/sqlite state, since juiceshop has no
    bind-mounted data volume by design), wait for it to answer, register the
    test account fresh (its DB was just wiped by the recreate), then clear
    SiftPipe's own old results (shared with every other target's reset).

    Sidecar-only, deliberately: Juice Shop's safety properties only exist
    inside the containerized stack (docker-compose.yml's juiceshop-net),
    so unlike fresh_reset()/naviq_fresh_reset() there is no local-Docker-CLI
    branch to fall back to - raises clearly instead of trying to improvise
    an equally-safe equivalent outside that stack.
    """
    log_fn("\n=== INITIATING JUICE SHOP FRESH RESET ===")
    if not _sidecar_url():
        raise RuntimeError(
            "[env] Juice Shop only resets inside the containerized stack (./deploy.sh up, with "
            "JUICESHOP_ENABLED=true) - there is no bare-local-dev mode for it, by design: its network "
            "isolation (docker-compose.yml's juiceshop-net) only exists there."
        )
    log_fn("[env] Asking the sidecar to reset Juice Shop (recreate container)...")
    _sidecar_post("/juiceshop/reset")
    _wait_for_juiceshop_container(log_fn, JUICESHOP_CONTAINER_READY_TIMEOUT)
    juiceshop_create_test_account(log_fn=log_fn)
    clear_results_folder(log_fn=log_fn)
    log_fn("=== JUICE SHOP FRESH RESET COMPLETED ===\n")


def dispatch_fresh_reset(target, log_fn=print, interactive=True):
    """Picks fresh_reset() vs naviq_fresh_reset() by target.name - shared
    dispatch previously written out independently in main.py's CLI --mode
    fresh branch and api.py's run_environment_reset(). Raises ValueError for
    a target with no fresh-reset implementation; each caller converts that
    into whatever failure signal fits its own context (main.py's SystemExit
    for a clean CLI exit; api.py's /api/environment/reset already 501s on an
    unsupported target before a background thread ever reaches this, so its
    own except Exception handler catching this ValueError is defense in
    depth, not the primary guard)."""
    if target.name == "mattermost":
        fresh_reset(log_fn=log_fn, interactive=interactive)
    elif target.name == "naviq":
        # Also ensures the dev server itself is running now
        # (ensure_naviq_server_running, called inside naviq_fresh_reset) -
        # reversed from Phase 4 Task 4.3's original "manual prerequisite
        # only" decision once a real no-CLI requirement (a jury operating
        # the pipeline from the frontend only) made that a hard blocker
        # instead of a developer convenience trade-off.
        naviq_fresh_reset(log_fn=log_fn)
    elif target.name == "juiceshop":
        juiceshop_fresh_reset(log_fn=log_fn)
    else:
        raise ValueError(f"No fresh-reset implementation for target={target.name!r}.")
