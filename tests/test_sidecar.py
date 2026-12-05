"""
HTTP-level tests for the sidecar's shared-secret auth gate - added after an
automated security review flagged that every sidecar route (each of which
runs a real `docker compose` command via the host's docker.sock) had zero
authentication: anything able to reach the sidecar's port on control-net
could trigger a reset. sidecar/app.py lives outside the main `blocks`
package (a separate, minimal service - see docker/sidecar/Dockerfile), so
its own directory is put on sys.path here rather than importing it as part
of the main project.
"""

import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "sidecar"))

from fastapi.testclient import TestClient

SECRET_ENV = {"SIDECAR_SHARED_SECRET": "test-shared-secret"}
HEADER = {"X-Sidecar-Secret": "test-shared-secret"}


class _SidecarTestCase(unittest.TestCase):
    """Fresh `app` module import per test, under the patched secret - the
    auth dependency reads SIDECAR_SHARED_SECRET per-request (not at import
    time), but a stale cached module from an earlier test could still carry
    other patched state, so the same sys.modules.pop() discipline
    tests/test_api_auth.py already uses applies here too."""

    def setUp(self):
        self._env_patch = patch.dict(os.environ, SECRET_ENV)
        self._env_patch.start()
        sys.modules.pop("app", None)
        import app as sidecar_app

        self.sidecar_app = sidecar_app

    def tearDown(self):
        self._env_patch.stop()
        sys.modules.pop("app", None)


class TestHealthNeedsNoSecret(_SidecarTestCase):
    """The container's own HEALTHCHECK (docker/sidecar/Dockerfile) calls
    this with no header at all - it must keep working unauthenticated."""

    def test_health_ok_without_any_header(self):
        with TestClient(self.sidecar_app.app) as client:
            res = client.get("/health")
        self.assertEqual(res.status_code, 200)


class TestResetRoutesRequireTheSharedSecret(_SidecarTestCase):
    def test_mattermost_reset_rejects_missing_header(self):
        with TestClient(self.sidecar_app.app) as client:
            res = client.post("/mattermost/reset")
        self.assertEqual(res.status_code, 401)

    def test_mattermost_reset_rejects_wrong_secret(self):
        with TestClient(self.sidecar_app.app) as client:
            res = client.post("/mattermost/reset", headers={"X-Sidecar-Secret": "wrong"})
        self.assertEqual(res.status_code, 401)

    def test_mattermost_reset_accepts_the_right_secret(self):
        with (
            patch.object(self.sidecar_app, "compose_down_services"),
            patch.object(self.sidecar_app, "compose_up_services"),
            patch.object(self.sidecar_app, "wipe_host_dir"),
            patch.dict(os.environ, {"SIDECAR_REPO_ROOT": "/repo"}),
        ):
            with TestClient(self.sidecar_app.app) as client:
                res = client.post("/mattermost/reset", headers=HEADER)
        self.assertEqual(res.status_code, 200)

    def test_naviq_reset_rejects_missing_header(self):
        with TestClient(self.sidecar_app.app) as client:
            res = client.post("/naviq/reset")
        self.assertEqual(res.status_code, 401)

    def test_juiceshop_reset_rejects_missing_header(self):
        with TestClient(self.sidecar_app.app) as client:
            res = client.post("/juiceshop/reset")
        self.assertEqual(res.status_code, 401)

    def test_juiceshop_reset_accepts_the_right_secret(self):
        with (
            patch.object(self.sidecar_app, "compose_recreate_service"),
            patch.dict(os.environ, {"SIDECAR_REPO_ROOT": "/repo", "JUICESHOP_COMPOSE_SERVICE": "juiceshop"}),
        ):
            with TestClient(self.sidecar_app.app) as client:
                res = client.post("/juiceshop/reset", headers=HEADER)
        self.assertEqual(res.status_code, 200)

    def test_reset_history_rejects_missing_header_before_even_checking_confirm(self):
        with TestClient(self.sidecar_app.app) as client:
            res = client.post("/siftpipe/reset-history", json={"confirm": "wrong-word-too"})
        # 401 (auth), not 400 (the route's own "confirm must be RESET" check)
        # - the auth dependency must run first.
        self.assertEqual(res.status_code, 401)


class TestSharedSecretMisconfiguration(_SidecarTestCase):
    def test_missing_secret_env_var_fails_closed_not_open(self):
        # raise_server_exceptions=False: _env()'s RuntimeError (no secret
        # configured at all) is a real, intentional fail-closed signal here,
        # not a bug to let TestClient re-raise - this turns it into the 500
        # response a real client would actually receive.
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("SIDECAR_SHARED_SECRET", None)
            with TestClient(self.sidecar_app.app, raise_server_exceptions=False) as client:
                res = client.post("/mattermost/reset", headers=HEADER)
        # Misconfiguration (no secret set at all) must never be
        # indistinguishable from "any header is accepted" - some non-2xx
        # response either way, never a 200.
        self.assertNotEqual(res.status_code, 200)


if __name__ == "__main__":
    unittest.main()
