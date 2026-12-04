import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import blocks.environment as env
from blocks.environment import NAVIQ_SEED_COMMANDS, NAVIQ_VENV_PYTHON, naviq_reset_plan


class TestNaviqResetPlanIsIdempotent(unittest.TestCase):
    """
    MULTI_TARGET_PLAN.md Phase 4 Task 4.1: naviq_reset_plan() is a pure
    function (no filesystem/subprocess access), so calling it twice must
    yield the identical plan both times — the property "safe to run twice
    in a row" the task asks for, made testable without a live venv or a
    real SQLite file (same spirit as the pure-logic tests elsewhere, e.g.
    _is_llm_result_usable in tests/test_analyze_results.py).
    """

    def test_two_calls_produce_identical_plans(self):
        self.assertEqual(naviq_reset_plan(), naviq_reset_plan())

    def test_plan_deletes_db_before_migrating(self):
        plan = naviq_reset_plan()
        names = [name for name, _ in plan]
        self.assertLess(names.index("delete_db"), names.index("migrate"))

    def test_plan_migrates_before_seeding(self):
        plan = naviq_reset_plan()
        names = [name for name, _ in plan]
        first_seed_index = names.index(NAVIQ_SEED_COMMANDS[0])
        self.assertLess(names.index("migrate"), first_seed_index)

    def test_plan_seeds_in_claude_md_documented_order(self):
        plan = naviq_reset_plan()
        seed_steps = [name for name, argv in plan if name in NAVIQ_SEED_COMMANDS]
        self.assertEqual(seed_steps, NAVIQ_SEED_COMMANDS)

    def test_plan_creates_test_account_before_the_idor_seed(self):
        # create_idor_seed needs account A (created by create_test_account)
        # to already exist - the Evaluation it seeds is owned by that
        # account.
        plan = naviq_reset_plan()
        names = [name for name, _ in plan]
        self.assertLess(names.index("create_test_account"), names.index("create_idor_seed"))

    def test_plan_creates_the_idor_seed_last(self):
        plan = naviq_reset_plan()
        self.assertEqual(plan[-1][0], "create_idor_seed")

    def test_seed_steps_invoke_manage_py_with_the_right_venv(self):
        plan = naviq_reset_plan()
        for command in NAVIQ_SEED_COMMANDS:
            argv = next(argv for name, argv in plan if name == command)
            self.assertEqual(argv, [NAVIQ_VENV_PYTHON, "manage.py", command])


class TestEnsureNaviqServerRunning(unittest.TestCase):
    """
    Automates what was previously a permanent manual prerequisite
    (MULTI_TARGET_PLAN.md Phase 4 Task 4.3, reversed 2026-08-10 once a
    jury/no-CLI requirement made "start it manually" a hard blocker instead
    of a developer convenience trade-off). requests.get and subprocess.Popen
    are both mocked - a real server start is covered by the plan's own live
    verification, not this unit test.
    """

    def setUp(self):
        self._cwd = os.getcwd()
        self._tmp = tempfile.TemporaryDirectory()
        os.chdir(self._tmp.name)
        env._naviq_server_process = None

    def tearDown(self):
        env._naviq_server_process = None
        os.chdir(self._cwd)
        self._tmp.cleanup()

    def test_no_op_when_already_reachable(self):
        with (
            patch.object(env.requests, "get", return_value=MagicMock(status_code=200)),
            patch.object(env.subprocess, "Popen") as mock_popen,
        ):
            env.ensure_naviq_server_running(log_fn=lambda *a: None)

        mock_popen.assert_not_called()

    def test_starts_subprocess_with_the_right_command_when_not_reachable(self):
        # First call (the initial reachability check) fails; every call
        # after the subprocess is spawned succeeds - simulates the server
        # coming up shortly after being started.
        responses = iter([env.requests.exceptions.ConnectionError(), MagicMock(status_code=200)])

        def fake_get(*args, **kwargs):
            result = next(responses)
            if isinstance(result, Exception):
                raise result
            return result

        mock_process = MagicMock()
        mock_process.poll.return_value = None  # still running, not exited

        with (
            patch.object(env.requests, "get", side_effect=fake_get),
            patch.object(env.subprocess, "Popen", return_value=mock_process) as mock_popen,
        ):
            env.ensure_naviq_server_running(log_fn=lambda *a: None)

        mock_popen.assert_called_once()
        argv = mock_popen.call_args.args[0]
        self.assertEqual(argv, [env.NAVIQ_VENV_PYTHON, "manage.py", "runserver", "127.0.0.1:8001"])
        self.assertEqual(mock_popen.call_args.kwargs["cwd"], env.NAVIQ_DIR)

    def test_raises_if_the_process_exits_immediately(self):
        mock_process = MagicMock()
        mock_process.poll.return_value = 1  # already exited - a real startup failure

        with (
            patch.object(env.requests, "get", side_effect=env.requests.exceptions.ConnectionError()),
            patch.object(env.subprocess, "Popen", return_value=mock_process),
        ):
            with self.assertRaises(RuntimeError):
                env.ensure_naviq_server_running(log_fn=lambda *a: None)

    def test_raises_timeout_if_never_reachable(self):
        mock_process = MagicMock()
        mock_process.poll.return_value = None  # never exits, never comes up either

        with (
            patch.object(env.requests, "get", side_effect=env.requests.exceptions.ConnectionError()),
            patch.object(env.subprocess, "Popen", return_value=mock_process),
            patch.object(env.time, "sleep"),
        ):
            with self.assertRaises(TimeoutError):
                env.ensure_naviq_server_running(log_fn=lambda *a: None, timeout=0.05)


class TestStopNaviqServer(unittest.TestCase):
    def tearDown(self):
        env._naviq_server_process = None

    def test_does_nothing_when_nothing_was_started(self):
        env._naviq_server_process = None
        env.stop_naviq_server(log_fn=lambda *a: None)  # must not raise

    def test_terminates_a_running_process_this_module_started(self):
        mock_process = MagicMock()
        mock_process.poll.return_value = None  # still running
        env._naviq_server_process = mock_process

        env.stop_naviq_server(log_fn=lambda *a: None)

        mock_process.terminate.assert_called_once()
        self.assertIsNone(env._naviq_server_process)

    def test_does_not_touch_a_process_that_already_exited_on_its_own(self):
        mock_process = MagicMock()
        mock_process.poll.return_value = 0  # already exited
        env._naviq_server_process = mock_process

        env.stop_naviq_server(log_fn=lambda *a: None)

        mock_process.terminate.assert_not_called()


SIDECAR_ENV = {"SIDECAR_URL": "http://sidecar:8080", "SIDECAR_SHARED_SECRET": "test-shared-secret"}


def _without_sidecar_env():
    """Patches os.environ so SIDECAR_URL is unset, whatever the developer's shell/.env has."""
    cleaned = {k: v for k, v in os.environ.items() if k != "SIDECAR_URL"}
    return patch.dict(os.environ, cleaned, clear=True)


class TestSidecarUrl(unittest.TestCase):
    def test_none_when_unset(self):
        with _without_sidecar_env():
            self.assertIsNone(env._sidecar_url())

    def test_none_when_empty(self):
        with patch.dict(os.environ, {"SIDECAR_URL": ""}):
            self.assertIsNone(env._sidecar_url())

    def test_trailing_slash_stripped(self):
        with patch.dict(os.environ, {"SIDECAR_URL": "http://sidecar:8080/"}):
            self.assertEqual(env._sidecar_url(), "http://sidecar:8080")


class TestSidecarPost(unittest.TestCase):
    def test_posts_to_the_fixed_endpoint_with_a_timeout_and_the_shared_secret(self):
        with (
            patch.dict(os.environ, SIDECAR_ENV),
            patch.object(env.requests, "post", return_value=MagicMock(status_code=200)) as mock_post,
        ):
            env._sidecar_post("/naviq/reset")

        mock_post.assert_called_once_with(
            "http://sidecar:8080/naviq/reset",
            timeout=env.SIDECAR_REQUEST_TIMEOUT,
            headers={"X-Sidecar-Secret": "test-shared-secret"},
        )

    def test_missing_shared_secret_raises_a_clear_error_before_posting(self):
        # Fails closed on the caller's side too, not just the sidecar's -
        # a request sent with an empty header is indistinguishable from a
        # real auth failure in the logs, so this should never be attempted.
        env_without_secret = {"SIDECAR_URL": "http://sidecar:8080"}
        with (
            patch.dict(os.environ, env_without_secret, clear=True),
            patch.object(env.requests, "post") as mock_post,
        ):
            with self.assertRaisesRegex(RuntimeError, "SIDECAR_SHARED_SECRET"):
                env._sidecar_post("/naviq/reset")
        mock_post.assert_not_called()

    def test_non_200_raises_with_the_status(self):
        response = MagicMock(status_code=500, text="Internal Server Error")
        with patch.dict(os.environ, SIDECAR_ENV), patch.object(env.requests, "post", return_value=response):
            with self.assertRaisesRegex(RuntimeError, "HTTP 500"):
                env._sidecar_post("/mattermost/reset")

    def test_unreachable_sidecar_raises_a_clear_error(self):
        with (
            patch.dict(os.environ, SIDECAR_ENV),
            patch.object(env.requests, "post", side_effect=env.requests.exceptions.ConnectionError("refused")),
        ):
            with self.assertRaisesRegex(RuntimeError, "Could not reach the reset sidecar"):
                env._sidecar_post("/mattermost/reset")


class TestFreshResetTargetsTheRightBackend(unittest.TestCase):
    """fresh_reset() must use the sidecar inside the containerized stack (no Docker CLI there)
    and keep the original local Docker path everywhere else."""

    MM_STEPS = (
        "wait_for_mattermost",
        "wait_for_mattermost_webapp",
        "create_admin_account",
        "run_seed_script",
        "clear_results_folder",
    )

    def _patch_steps(self, stack):
        return {name: stack.enter_context(patch.object(env, name)) for name in self.MM_STEPS}

    def test_sidecar_mode_calls_the_sidecar_and_never_touches_docker(self):
        from contextlib import ExitStack

        with ExitStack() as stack:
            stack.enter_context(patch.dict(os.environ, SIDECAR_ENV))
            steps = self._patch_steps(stack)
            post = stack.enter_context(patch.object(env, "_sidecar_post"))
            docker_calls = {
                name: stack.enter_context(patch.object(env, name))
                for name in ("check_docker_available", "docker_down", "wipe_volumes", "docker_up")
            }
            run = stack.enter_context(patch.object(env.subprocess, "run"))

            env.fresh_reset(log_fn=lambda *a: None, interactive=False)

        post.assert_called_once_with("/mattermost/reset")
        for mock in docker_calls.values():
            mock.assert_not_called()
        run.assert_not_called()
        for name in self.MM_STEPS:
            steps[name].assert_called_once()

    def test_local_mode_uses_docker_and_never_the_sidecar(self):
        from contextlib import ExitStack

        with ExitStack() as stack:
            stack.enter_context(_without_sidecar_env())
            self._patch_steps(stack)
            post = stack.enter_context(patch.object(env, "_sidecar_post"))
            docker_calls = {
                name: stack.enter_context(patch.object(env, name))
                for name in ("check_docker_available", "docker_down", "wipe_volumes", "docker_up")
            }

            env.fresh_reset(log_fn=lambda *a: None, interactive=False)

        post.assert_not_called()
        for mock in docker_calls.values():
            mock.assert_called_once()


class TestNaviqFreshResetTargetsTheRightBackend(unittest.TestCase):
    def test_sidecar_mode_resets_via_sidecar_and_runs_no_local_manage_py(self):
        with (
            patch.dict(os.environ, SIDECAR_ENV),
            patch.object(env, "_sidecar_post") as post,
            patch.object(env, "_wait_for_naviq_container") as wait,
            patch.object(env, "clear_results_folder") as clear,
            patch.object(env, "naviq_delete_db") as delete_db,
            patch.object(env, "naviq_create_test_account") as create_account,
            patch.object(env, "naviq_create_idor_seed") as create_idor_seed,
            patch.object(env.subprocess, "run") as run,
            patch.object(env.subprocess, "Popen") as popen,
        ):
            env.naviq_fresh_reset(log_fn=lambda *a: None)

        post.assert_called_once_with("/naviq/reset")
        wait.assert_called_once()
        clear.assert_called_once()
        delete_db.assert_not_called()
        create_account.assert_not_called()
        # The containerized stack's entrypoint.sh owns migrate/seed/account
        # creation itself (naviq_create_test_account is skipped here for the
        # same reason) - it now has its own, separately maintained
        # equivalent of naviq_create_idor_seed() too (docker/naviq/
        # entrypoint.sh), so this Python function specifically still isn't
        # the thing that runs it in sidecar mode.
        create_idor_seed.assert_not_called()
        run.assert_not_called()
        popen.assert_not_called()

    def test_local_mode_still_runs_the_full_local_sequence(self):
        with (
            _without_sidecar_env(),
            patch.object(env, "_sidecar_post") as post,
            patch.object(env, "naviq_delete_db") as delete_db,
            patch.object(env, "naviq_create_test_account") as create_account,
            patch.object(env, "naviq_create_idor_seed") as create_idor_seed,
            patch.object(env, "ensure_naviq_server_running") as ensure,
            patch.object(env, "clear_results_folder"),
            patch.object(env.subprocess, "run") as run,
        ):
            env.naviq_fresh_reset(log_fn=lambda *a: None)

        post.assert_not_called()
        delete_db.assert_called_once()
        create_account.assert_called_once()
        create_idor_seed.assert_called_once()
        ensure.assert_called_once()
        # migrate + the seven seed commands
        self.assertEqual(run.call_count, 1 + len(NAVIQ_SEED_COMMANDS))


class TestNaviqCreateIdorSeed(unittest.TestCase):
    """
    blocks/environment.py::naviq_create_idor_seed() - NaViQ's equivalent of
    seed.py's role for Mattermost (group 3), but via manage.py shell -c the
    same way naviq_create_test_account() already does, since this is also
    just two extra rows in the same local db.sqlite3.
    """

    def setUp(self):
        self._cwd = os.getcwd()
        self._tmp = tempfile.TemporaryDirectory()
        os.chdir(self._tmp.name)
        self._env_patch = patch.dict(
            os.environ, {"NAVIQ_IDOR_B_USERNAME": "usuario_test_b", "NAVIQ_IDOR_B_PASSWORD": "change-me"}
        )
        self._env_patch.start()

    def tearDown(self):
        self._env_patch.stop()
        os.chdir(self._cwd)
        self._tmp.cleanup()

    def _seed_path(self):
        from blocks.targets import idor_seed_path

        return idor_seed_path("naviq")

    def test_skips_entirely_when_b_credentials_are_not_set(self):
        # Explicitly popped, not just reverted via self._env_patch.stop():
        # stop() only restores whatever os.environ held *before* setUp's
        # patch started - which, now that .env.example carries real
        # NAVIQ_IDOR_B_* placeholders (copied as-is into CI's own .env per
        # .env.example's own header comment), is "set", not "absent". A
        # nested patch.dict context manager snapshots and restores
        # os.environ around the pop, independent of what either .env or
        # setUp put there.
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("NAVIQ_IDOR_B_USERNAME", None)
            os.environ.pop("NAVIQ_IDOR_B_PASSWORD", None)
            with patch.object(env.subprocess, "run") as run:
                env.naviq_create_idor_seed(log_fn=lambda *a: None)

            run.assert_not_called()
            self.assertFalse(os.path.exists(self._seed_path()))

    def test_runs_manage_py_shell_and_writes_the_seed_file(self):
        fake_result = MagicMock(stdout="OK: evaluation_id=42\n", stderr="")
        with patch.object(env.subprocess, "run", return_value=fake_result) as run:
            env.naviq_create_idor_seed(log_fn=lambda *a: None)

        run.assert_called_once()
        argv = run.call_args.args[0]
        self.assertEqual(argv[:3], [env.NAVIQ_VENV_PYTHON, "manage.py", "shell"])
        self.assertEqual(run.call_args.kwargs.get("cwd"), env.NAVIQ_DIR)

        import json

        with open(self._seed_path(), encoding="utf-8") as f:
            seed = json.load(f)
        self.assertEqual(seed["evaluation_id"], 42)
        self.assertTrue(seed["marker_title"])

    def test_raises_if_the_evaluation_id_cannot_be_read_back(self):
        fake_result = MagicMock(stdout="something unexpected\n", stderr="")
        with patch.object(env.subprocess, "run", return_value=fake_result):
            with self.assertRaises(RuntimeError):
                env.naviq_create_idor_seed(log_fn=lambda *a: None)

        self.assertFalse(os.path.exists(self._seed_path()))


class TestEnsureNaviqServerRunningInContainer(unittest.TestCase):
    """In the containerized stack Docker owns the server process: never spawn one, only wait."""

    def test_no_op_when_already_reachable(self):
        with (
            patch.dict(os.environ, SIDECAR_ENV),
            patch.object(env.requests, "get", return_value=MagicMock(status_code=200)),
            patch.object(env.subprocess, "Popen") as popen,
        ):
            env.ensure_naviq_server_running(log_fn=lambda *a: None)

        popen.assert_not_called()

    def test_waits_until_the_container_answers_without_spawning_anything(self):
        responses = iter(
            [
                env.requests.exceptions.ConnectionError(),
                env.requests.exceptions.ConnectionError(),
                MagicMock(status_code=200),
            ]
        )

        def fake_get(*args, **kwargs):
            result = next(responses)
            if isinstance(result, Exception):
                raise result
            return result

        with (
            patch.dict(os.environ, SIDECAR_ENV),
            patch.object(env.requests, "get", side_effect=fake_get),
            patch.object(env.time, "sleep"),
            patch.object(env.subprocess, "Popen") as popen,
        ):
            env.ensure_naviq_server_running(log_fn=lambda *a: None)

        popen.assert_not_called()

    def test_raises_timeout_if_the_container_never_answers(self):
        with (
            patch.dict(os.environ, SIDECAR_ENV),
            patch.object(env.requests, "get", side_effect=env.requests.exceptions.ConnectionError()),
            patch.object(env.time, "sleep"),
            patch.object(env.subprocess, "Popen") as popen,
        ):
            with self.assertRaises(TimeoutError):
                env.ensure_naviq_server_running(log_fn=lambda *a: None, timeout=0.05)

        popen.assert_not_called()


class TestClearResultsFolder(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self._tmp.name, "results")

    def tearDown(self):
        self._tmp.cleanup()

    def test_removes_files_and_nested_directories(self):
        os.makedirs(os.path.join(self.path, "dynamic", "shots"))
        Path(self.path, "a.json").write_text("x")
        Path(self.path, "dynamic", "shots", "b.png").write_text("y")

        env.clear_results_folder(path=self.path, log_fn=lambda *a: None)

        self.assertTrue(os.path.isdir(self.path))
        self.assertEqual(os.listdir(self.path), [])

    def test_keeps_the_folder_itself_so_a_bind_mount_survives(self):
        os.makedirs(self.path)
        Path(self.path, "a.json").write_text("x")
        inode_before = os.stat(self.path).st_ino

        env.clear_results_folder(path=self.path, log_fn=lambda *a: None)

        self.assertEqual(os.stat(self.path).st_ino, inode_before)

    def test_creates_the_folder_when_missing(self):
        env.clear_results_folder(path=self.path, log_fn=lambda *a: None)

        self.assertTrue(os.path.isdir(self.path))


class TestWaitForMattermostWebapp(unittest.TestCase):
    """
    Regression for the deployed t3.medium failure (2026-11-04): with its CPU
    credits exhausted the box is throttled to its 20% baseline, the login form took
    ~4.0s to appear even when idle, and the old 5s per-attempt wait missed it on
    every attempt until the 90s total ran out ("login page never rendered").
    Playwright is fully faked (same approach as test_dynamic_injector.py) - these
    check the retry/timeout *behavior*, not a real browser.
    """

    def _fake_playwright(self, selector_failures=0):
        """Returns (patcher_target_mock, browser, context, page). The first
        `selector_failures` wait_for_selector calls raise; after that it succeeds."""
        page = MagicMock()
        calls = {"n": 0}

        def wait_for_selector(*args, **kwargs):
            calls["n"] += 1
            if calls["n"] <= selector_failures:
                raise TimeoutError("Page.wait_for_selector: Timeout exceeded.")

        page.wait_for_selector.side_effect = wait_for_selector
        context = MagicMock()
        context.new_page.return_value = page
        browser = MagicMock()
        browser.new_context.return_value = context
        pw = MagicMock()
        pw.chromium.launch.return_value = browser
        sync_pw = MagicMock()
        sync_pw.return_value.__enter__.return_value = pw
        return sync_pw, browser, context, page

    def _run(self, sync_pw, **kwargs):
        with patch("playwright.sync_api.sync_playwright", sync_pw), patch.object(env.time, "sleep"):
            return env.wait_for_mattermost_webapp(log_fn=lambda *_: None, **kwargs)

    def test_returns_as_soon_as_the_login_form_appears(self):
        sync_pw, browser, context, page = self._fake_playwright(selector_failures=0)
        self._run(sync_pw)
        page.wait_for_selector.assert_called_once()

    def test_reuses_one_context_across_retries_so_the_cache_stays_warm(self):
        sync_pw, browser, context, page = self._fake_playwright(selector_failures=2)
        self._run(sync_pw)
        self.assertEqual(page.wait_for_selector.call_count, 3)
        self.assertEqual(browser.new_context.call_count, 1)  # the old code made one per attempt
        self.assertEqual(context.new_page.call_count, 3)  # but a fresh page each time
        context.add_init_script.assert_called_once()  # landing-page skip set once on the context

    def test_per_attempt_selector_wait_is_longer_than_the_old_5_seconds(self):
        sync_pw, browser, context, page = self._fake_playwright()
        self._run(sync_pw)
        timeout_ms = page.wait_for_selector.call_args.kwargs["timeout"]
        self.assertEqual(timeout_ms, env.WEBAPP_SELECTOR_TIMEOUT_MS)
        self.assertGreater(timeout_ms, 5000)

    def test_attempt_budget_never_exceeds_the_remaining_deadline(self):
        sync_pw, browser, context, page = self._fake_playwright()
        self._run(sync_pw, timeout=10)
        self.assertLessEqual(page.wait_for_selector.call_args.kwargs["timeout"], 10000)
        self.assertLessEqual(page.goto.call_args.kwargs["timeout"], 10000)

    def test_gives_up_with_a_clear_error_after_the_deadline(self):
        sync_pw, browser, context, page = self._fake_playwright(selector_failures=10**6)
        with self.assertRaises(TimeoutError) as cm:
            self._run(sync_pw, timeout=0.05, interval=0.01)
        message = str(cm.exception)
        self.assertIn("never rendered", message)
        self.assertIn("attempts", message)

    def test_always_closes_page_context_and_browser(self):
        sync_pw, browser, context, page = self._fake_playwright(selector_failures=10**6)
        with self.assertRaises(TimeoutError):
            self._run(sync_pw, timeout=0.05, interval=0.01)
        page.close.assert_called()
        context.close.assert_called_once()
        browser.close.assert_called_once()


class TestJuiceshopCreateTestAccount(unittest.TestCase):
    """
    blocks/environment.py::juiceshop_create_test_account() - registers the
    pipeline's test account via the live POST /api/Users/ API (confirmed
    live 2026-12-03 against v20.5.0: {email, password, passwordRepeat,
    securityQuestion: {id}, securityAnswer}), after fetching the first
    entry of GET /api/SecurityQuestions/ for the id - mechanical ("first in
    the API's own order"), not a hand-picked question text, and version-
    robust against a future Juice Shop renumbering its questions.
    """

    def setUp(self):
        self._env_patch = patch.dict(
            os.environ,
            {
                "JUICESHOP_URL": "http://juiceshop-test:3000",
                "JUICESHOP_EMAIL": "siftpipe_test@example.local",
                "JUICESHOP_PASSWORD": "SiftPipeTest_2026!",
            },
        )
        self._env_patch.start()

    def tearDown(self):
        self._env_patch.stop()

    def _questions_resp(self, question_id=7):
        resp = MagicMock(status_code=200)
        resp.json.return_value = {"status": "success", "data": [{"id": question_id, "question": "..."}]}
        return resp

    def _dispatching_post(self, register_resp, login_resp=None):
        """
        A fake requests.post() that answers differently per endpoint - real
        gap this models: juiceshop_create_test_account() now also POSTs to
        /rest/user/login (the readiness check, see
        TestJuiceshopAccountReadyAfterCreate below), so a single shared
        return_value for every POST call (the old shape of these tests)
        would make the readiness check see the registration response
        instead of a real login result. login_resp defaults to a 200 -
        "login already works", the common case these registration-focused
        tests don't care about - so the readiness check resolves
        immediately without needing its own setup in each of them.
        """
        login_resp = login_resp or MagicMock(status_code=200)

        def fake_post(url, **kwargs):
            if url.endswith("/rest/user/login"):
                return login_resp
            return register_resp

        return fake_post

    def test_fetches_the_first_security_question_and_registers(self):
        register_resp = MagicMock(status_code=201)

        with (
            patch.object(env.requests, "get", return_value=self._questions_resp(question_id=7)) as get,
            patch.object(env.requests, "post", side_effect=self._dispatching_post(register_resp)) as post,
        ):
            env.juiceshop_create_test_account(log_fn=lambda *a: None)

        get.assert_called_once_with("http://juiceshop-test:3000/api/SecurityQuestions/", timeout=10)
        register_call = next(c for c in post.call_args_list if c.args[0].endswith("/api/Users/"))
        url, kwargs = register_call.args[0], register_call.kwargs
        self.assertEqual(url, "http://juiceshop-test:3000/api/Users/")
        body = kwargs["json"]
        self.assertEqual(body["email"], "siftpipe_test@example.local")
        self.assertEqual(body["password"], "SiftPipeTest_2026!")
        self.assertEqual(body["passwordRepeat"], "SiftPipeTest_2026!")
        self.assertEqual(body["securityQuestion"], {"id": 7})
        self.assertTrue(body["securityAnswer"])

    def test_treats_duplicate_email_as_already_seeded_not_an_error(self):
        duplicate_resp = MagicMock(
            status_code=400,
            text='{"message":"Validation error","errors":[{"field":"email","message":"email must be unique"}]}',
        )

        with (
            patch.object(env.requests, "get", return_value=self._questions_resp()),
            patch.object(env.requests, "post", side_effect=self._dispatching_post(duplicate_resp)),
        ):
            env.juiceshop_create_test_account(log_fn=lambda *a: None)  # must not raise

    def test_raises_on_any_other_registration_failure(self):
        error_resp = MagicMock(status_code=500, text="Internal Server Error")

        with (
            patch.object(env.requests, "get", return_value=self._questions_resp()),
            patch.object(env.requests, "post", side_effect=self._dispatching_post(error_resp)),
        ):
            with self.assertRaises(RuntimeError):
                env.juiceshop_create_test_account(log_fn=lambda *a: None)

    def test_raises_if_no_security_questions_are_returned(self):
        empty_resp = MagicMock(status_code=200)
        empty_resp.json.return_value = {"status": "success", "data": []}

        with patch.object(env.requests, "get", return_value=empty_resp):
            with self.assertRaises(RuntimeError):
                env.juiceshop_create_test_account(log_fn=lambda *a: None)


class TestJuiceshopAccountReadyAfterCreate(unittest.TestCase):
    """
    juiceshop_create_test_account() now confirms the account can actually
    log in before returning - real gap found live 2026-12-03: Juice Shop's
    POST /api/Users/ can return 201 Created before the new user is
    actually queryable for login, so an immediate login attempt gets 401
    "Invalid email or password" even with the exact right credentials
    (confirmed directly via raw HTTP with no browser involved - a fixed
    few-second delay made it succeed). Polls a real login attempt instead
    of a blind sleep, so this is self-verifying rather than hoping a fixed
    delay is always enough on a slower box.
    """

    def setUp(self):
        self._env_patch = patch.dict(
            os.environ,
            {
                "JUICESHOP_URL": "http://juiceshop-test:3000",
                "JUICESHOP_EMAIL": "siftpipe_test@example.local",
                "JUICESHOP_PASSWORD": "SiftPipeTest_2026!",
            },
        )
        self._env_patch.start()

    def tearDown(self):
        self._env_patch.stop()

    def _questions_resp(self):
        resp = MagicMock(status_code=200)
        resp.json.return_value = {"status": "success", "data": [{"id": 7}]}
        return resp

    def test_polls_login_until_it_succeeds_after_a_fresh_registration(self):
        register_resp = MagicMock(status_code=201)
        login_results = iter([MagicMock(status_code=401), MagicMock(status_code=401), MagicMock(status_code=200)])

        def fake_post(url, **kwargs):
            if url.endswith("/api/Users/"):
                return register_resp
            return next(login_results)

        with (
            patch.object(env.requests, "get", return_value=self._questions_resp()),
            patch.object(env.requests, "post", side_effect=fake_post) as post,
            patch.object(env.time, "sleep"),
        ):
            env.juiceshop_create_test_account(log_fn=lambda *a: None)  # must not raise

        login_calls = [c for c in post.call_args_list if c.args[0].endswith("/rest/user/login")]
        self.assertEqual(len(login_calls), 3)  # the two 401s plus the 200 that ended the poll

    def test_raises_if_the_account_never_becomes_usable(self):
        register_resp = MagicMock(status_code=201)
        always_401 = MagicMock(status_code=401)

        def fake_post(url, **kwargs):
            if url.endswith("/api/Users/"):
                return register_resp
            return always_401

        with (
            patch.object(env.requests, "get", return_value=self._questions_resp()),
            patch.object(env.requests, "post", side_effect=fake_post),
            patch.object(env.time, "sleep"),
        ):
            with self.assertRaisesRegex(RuntimeError, "still can't log in"):
                env._wait_for_juiceshop_account_ready(
                    "http://juiceshop-test:3000",
                    "siftpipe_test@example.local",
                    "SiftPipeTest_2026!",
                    log_fn=lambda *a: None,
                    timeout=0.02,
                    poll_interval=0.005,
                )

    def test_no_op_when_login_already_works_immediately(self):
        with (
            patch.object(env.requests, "post", return_value=MagicMock(status_code=200)) as post,
            patch.object(env.time, "sleep") as sleep,
        ):
            env._wait_for_juiceshop_account_ready(
                "http://juiceshop-test:3000",
                "siftpipe_test@example.local",
                "SiftPipeTest_2026!",
                log_fn=lambda *a: None,
            )
        post.assert_called_once()
        sleep.assert_not_called()


class TestJuiceshopFreshReset(unittest.TestCase):
    """
    juiceshop_fresh_reset() is sidecar-only by design (production-safety
    decision, 2026-12-03): Juice Shop's isolation properties only exist
    inside the containerized stack, so unlike Mattermost/NaViQ there is no
    bare-local-dev fallback - it must raise a clear error instead of
    silently doing something unsafe when no sidecar is configured.
    """

    def test_raises_clearly_when_no_sidecar_is_configured(self):
        with _without_sidecar_env():
            with self.assertRaisesRegex(RuntimeError, "containerized stack"):
                env.juiceshop_fresh_reset(log_fn=lambda *a: None)

    def test_sidecar_mode_resets_waits_seeds_and_clears_results(self):
        with (
            patch.dict(os.environ, SIDECAR_ENV),
            patch.object(env, "_sidecar_post") as post,
            patch.object(env, "_wait_for_juiceshop_container") as wait,
            patch.object(env, "juiceshop_create_test_account") as seed,
            patch.object(env, "clear_results_folder") as clear,
        ):
            env.juiceshop_fresh_reset(log_fn=lambda *a: None)

        post.assert_called_once_with("/juiceshop/reset")
        wait.assert_called_once()
        seed.assert_called_once()
        clear.assert_called_once()


if __name__ == "__main__":
    unittest.main()
