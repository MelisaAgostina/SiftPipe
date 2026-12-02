import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import blocks.idor_probe as idor


class TestFindIdorProbeFinding(unittest.TestCase):
    def test_matches_by_file_suffix_and_line(self):
        findings = [
            {"file": "server/channels/api4/post.go", "line": 364, "vulnerability": "IDOR", "cwe_id": "CWE-639"},
            {"file": "server/channels/api4/upload.go", "line": 10, "vulnerability": "IDOR", "cwe_id": "CWE-639"},
        ]
        self.assertEqual(idor.find_idor_probe_finding(findings)["file"], "server/channels/api4/post.go")

    def test_wrong_line_in_the_right_file_does_not_match(self):
        findings = [{"file": "server/channels/api4/post.go", "line": 999, "cwe_id": "CWE-639"}]
        self.assertIsNone(idor.find_idor_probe_finding(findings))

    def test_empty_or_missing_findings_returns_none(self):
        self.assertIsNone(idor.find_idor_probe_finding([]))
        self.assertIsNone(idor.find_idor_probe_finding(None))

    def test_app_post_go_does_not_match(self):
        # app/post.go ends with "post.go" but not "api4/post.go" - the real
        # route handler lives only in api4/post.go; app/post.go is a
        # different file in the same tree that could coincidentally carry
        # an unrelated finding at the same line number.
        findings = [{"file": "server/channels/app/post.go", "line": 364, "cwe_id": "CWE-639"}]
        self.assertIsNone(idor.find_idor_probe_finding(findings))

    def test_scheduled_post_go_in_api4_does_not_match(self):
        # Same directory, different file - "api4/post.go" must not
        # accidentally match "api4/scheduled_post.go" via a loose substring
        # check.
        findings = [{"file": "server/channels/api4/scheduled_post.go", "line": 364, "cwe_id": "CWE-639"}]
        self.assertIsNone(idor.find_idor_probe_finding(findings))

    def test_line_as_string_still_matches(self):
        # An LLM's JSON output (or a hand-edited B3 file) can carry "line"
        # as the string "364" rather than an int - the comparison must
        # accept both.
        findings = [{"file": "server/channels/api4/post.go", "line": "364", "cwe_id": "CWE-639"}]
        self.assertEqual(idor.find_idor_probe_finding(findings)["line"], "364")

    def test_only_the_cwe_639_finding_matches_among_duplicates_at_the_same_location(self):
        # Two different findings at the exact same file:line is not a
        # contradiction B3 can't produce (e.g. two LLM passes) - whichever
        # happens to come first in the list must not silently win if it's
        # classified under a different CWE.
        other = {"file": "server/channels/api4/post.go", "line": 364, "cwe_id": "CWE-200"}
        right = {"file": "server/channels/api4/post.go", "line": 364, "cwe_id": "CWE-639"}
        self.assertIs(idor.find_idor_probe_finding([other, right]), right)
        self.assertIs(idor.find_idor_probe_finding([right, other]), right)


class TestBuildIdorProbeGroup(unittest.TestCase):
    def setUp(self):
        self._cwd = os.getcwd()
        self._tmp = tempfile.TemporaryDirectory()
        os.chdir(self._tmp.name)

    def tearDown(self):
        os.chdir(self._cwd)
        self._tmp.cleanup()

    def _seed_path(self):
        from blocks.targets import idor_seed_path

        return idor_seed_path("mattermost")

    def _write_seed(self, content=None):
        path = self._seed_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(
                content or '{"user_id": "userA123", "channel_id": "chanA456", "post_text": "siftpipe-idor-marker-xyz"}'
            )

    _FINDING = {
        "file": "server/channels/api4/post.go",
        "line": 364,
        "vulnerability": "IDOR",
        "cwe_id": "CWE-639",
    }

    def test_returns_none_without_a_matching_static_finding(self):
        self._write_seed()
        self.assertIsNone(idor.build_idor_probe_group([], None))

    def test_returns_none_without_seed_data(self):
        findings = [dict(self._FINDING)]
        self.assertIsNone(idor.build_idor_probe_group(findings, None))

    def test_group_carries_the_static_finding_id_and_marks_its_mechanism(self):
        self._write_seed()
        findings = [dict(self._FINDING)]
        group = idor.build_idor_probe_group(findings, None)
        from blocks.finding_ids import static_finding_id

        self.assertEqual(group["mechanism"], "idor_probe")
        self.assertEqual(group["static_finding_id"], static_finding_id(findings[0]))
        self.assertEqual(group["field_id"], None)
        self.assertIn("userA123", group["page_url"])
        self.assertIn("chanA456", group["page_url"])
        self.assertEqual(len(group["payloads"]), 1)

    def test_malformed_seed_json_returns_none_without_raising(self):
        self._write_seed(content='{"user_id": "userA123", "channel_id": ')  # truncated JSON
        findings = [dict(self._FINDING)]
        self.assertIsNone(idor.build_idor_probe_group(findings, None))

    def test_seed_missing_user_id_returns_none_without_raising(self):
        self._write_seed(content='{"channel_id": "chanA456", "post_text": "siftpipe-idor-marker-xyz"}')
        findings = [dict(self._FINDING)]
        self.assertIsNone(idor.build_idor_probe_group(findings, None))

    def test_group_payload_text_is_not_a_destructive_string(self):
        # Sanity check that this new candidate doesn't trip Group 2's filter.
        self._write_seed()
        findings = [dict(self._FINDING)]
        group = idor.build_idor_probe_group(findings, None)
        self.assertNotIn("filtered", group)


class TestIdorSeedSurvivesFreshReset(unittest.TestCase):
    """
    Pins the item-1 fix: the seed file must live outside results/ so
    environment.py's fresh_reset() sequence (run_seed_script() immediately
    followed by clear_results_folder()) can never wipe it out from under
    B5 before the IDOR-probe candidate is ever generated. Exercises the
    real clear_results_folder() from blocks.environment, not a mock of it.
    """

    def setUp(self):
        self._cwd = os.getcwd()
        self._tmp = tempfile.TemporaryDirectory()
        os.chdir(self._tmp.name)

    def tearDown(self):
        os.chdir(self._cwd)
        self._tmp.cleanup()

    def test_seed_file_survives_a_real_clear_results_folder_call(self):
        from blocks.environment import clear_results_folder
        from blocks.targets import idor_seed_path

        seed_path = idor_seed_path("mattermost")
        os.makedirs(os.path.dirname(seed_path), exist_ok=True)
        with open(seed_path, "w", encoding="utf-8") as f:
            f.write('{"user_id": "userA123", "channel_id": "chanA456", "post_text": "siftpipe-idor-marker-xyz"}')

        # Mirrors fresh_reset()'s real sequence: something else (an earlier
        # block's output) sits in results/ when clear_results_folder() runs.
        os.makedirs("results", exist_ok=True)
        with open("results/mattermost_B3_static.json", "w", encoding="utf-8") as f:
            f.write("{}")

        clear_results_folder(log_fn=lambda *a, **k: None)

        self.assertTrue(os.path.exists(seed_path), "the IDOR seed file must survive a Fresh Reset")
        self.assertFalse(os.path.exists("results/mattermost_B3_static.json"))


class TestRunIdorProbe(unittest.TestCase):
    def setUp(self):
        from blocks.targets import idor_seed_path

        self._cwd = os.getcwd()
        self._tmp = tempfile.TemporaryDirectory()
        os.chdir(self._tmp.name)
        self.seed_path = idor_seed_path("mattermost")
        os.makedirs(os.path.dirname(self.seed_path), exist_ok=True)
        with open(self.seed_path, "w", encoding="utf-8") as f:
            f.write('{"user_id": "userA123", "channel_id": "chanA456", "post_text": "siftpipe-idor-marker-xyz"}')
        self.item = {
            "page_url": "/api/v4/users/userA123/channels/chanA456/posts/unread",
            "static_finding_id": "sf-abc123",
            "cwe_id": "CWE-639",
            "owasp_category": "A01",
            "payloads": ["GET ... as account B"],
        }

    def tearDown(self):
        os.chdir(self._cwd)
        self._tmp.cleanup()

    def _fake_login_ok(self, *a, **k):
        resp = requests.Response()
        resp.status_code = 200
        resp._content = b'{"id": "userB789"}'
        resp.headers["Token"] = "fake-token-b"
        return resp

    def test_content_match_is_confirmed(self):
        def fake_get(url, headers=None, **k):
            resp = requests.Response()
            resp.status_code = 200
            resp._content = b'{"order": ["p1"], "posts": {"p1": {"message": "siftpipe-idor-marker-xyz"}}}'
            return resp

        with patch("requests.post", self._fake_login_ok), patch("requests.get", fake_get):
            result = idor.run_idor_probe(self.item)

        self.assertTrue(result["anomaly_detected"])
        self.assertEqual(result["deterministic_result"], "confirmed")
        self.assertFalse(result["inconclusive"])
        self.assertEqual(result["static_finding_id"], "sf-abc123")

    def test_no_content_match_is_discarded(self):
        def fake_get(url, headers=None, **k):
            resp = requests.Response()
            resp.status_code = 403
            resp._content = b'{"message": "not authorized"}'
            return resp

        with patch("requests.post", self._fake_login_ok), patch("requests.get", fake_get):
            result = idor.run_idor_probe(self.item)

        self.assertFalse(result["anomaly_detected"])
        self.assertEqual(result["deterministic_result"], "discarded")
        self.assertFalse(result["inconclusive"])

    def test_200_without_the_marker_text_is_discarded_not_confirmed(self):
        # Pins E3: judgment is on content, never on status code alone. A
        # clean 200 with unrelated content must not be mistaken for exposure.
        def fake_get(url, headers=None, **k):
            resp = requests.Response()
            resp.status_code = 200
            resp._content = b'{"order": [], "posts": {}}'
            return resp

        with patch("requests.post", self._fake_login_ok), patch("requests.get", fake_get):
            result = idor.run_idor_probe(self.item)

        self.assertFalse(result["anomaly_detected"])
        self.assertEqual(result["deterministic_result"], "discarded")

    def test_login_failure_is_inconclusive_not_discarded(self):
        def fake_post_fails(*a, **k):
            raise requests.ConnectionError("refused")

        with patch("requests.post", fake_post_fails):
            result = idor.run_idor_probe(self.item)

        self.assertTrue(result["inconclusive"])
        self.assertIsNone(result["deterministic_result"])

    def test_get_failure_is_inconclusive_not_discarded(self):
        def fake_get_fails(*a, **k):
            raise requests.Timeout("timed out")

        with patch("requests.post", self._fake_login_ok), patch("requests.get", fake_get_fails):
            result = idor.run_idor_probe(self.item)

        self.assertTrue(result["inconclusive"])
        self.assertIsNone(result["deterministic_result"])

    def test_login_timeout_is_inconclusive_not_discarded(self):
        def fake_post_times_out(*a, **k):
            raise requests.Timeout("timed out")

        with patch("requests.post", fake_post_times_out):
            result = idor.run_idor_probe(self.item)

        self.assertTrue(result["inconclusive"])
        self.assertIsNone(result["deterministic_result"])

    def test_both_network_calls_pass_a_timeout(self):
        # Guards against a future edit dropping timeout= and reintroducing an
        # unbounded hang: both the login POST and the GET must carry one.
        seen = {}

        def recording_post(*a, **k):
            seen["post"] = k.get("timeout")
            return self._fake_login_ok()

        def recording_get(url, headers=None, **k):
            seen["get"] = k.get("timeout")
            resp = requests.Response()
            resp.status_code = 200
            resp._content = b"{}"
            return resp

        with patch("requests.post", recording_post), patch("requests.get", recording_get):
            idor.run_idor_probe(self.item)

        self.assertIsNotNone(seen["post"])
        self.assertIsNotNone(seen["get"])

    def test_missing_seed_is_inconclusive_not_discarded(self):
        os.remove(self.seed_path)
        result = idor.run_idor_probe(self.item)
        self.assertTrue(result["inconclusive"])
        self.assertIsNone(result["deterministic_result"])

    def test_missing_post_text_is_inconclusive_not_a_crash(self):
        # Seed has user_id/channel_id but no post_text (partial seed data) -
        # must degrade gracefully like the other "unusable seed" cases, not
        # raise TypeError from `seed["post_text"] in response.text`.
        with open(self.seed_path, "w", encoding="utf-8") as f:
            f.write('{"user_id": "userA123", "channel_id": "chanA456", "post_text": null}')

        result = idor.run_idor_probe(self.item)

        self.assertTrue(result["inconclusive"])
        self.assertIsNone(result["deterministic_result"])

    def test_seed_file_containing_a_list_is_inconclusive_not_a_crash(self):
        # Valid JSON, wrong shape entirely (a list instead of a dict) - must
        # be treated the same as "no seed data", never raise deep inside
        # run_idor_probe() (which would abort the rest of B7's items, since
        # its loop has no per-item try/except).
        with open(self.seed_path, "w", encoding="utf-8") as f:
            f.write('["not", "a", "dict"]')

        result = idor.run_idor_probe(self.item)

        self.assertTrue(result["inconclusive"])
        self.assertIsNone(result["deterministic_result"])

    def test_401_response_is_inconclusive_not_discarded(self):
        # A bad/expired token says nothing about whether the access control
        # itself works - it must not be mistaken for a real 403 rejection.
        def fake_get(url, headers=None, **k):
            resp = requests.Response()
            resp.status_code = 401
            resp._content = b'{"message": "unauthorized"}'
            return resp

        with patch("requests.post", self._fake_login_ok), patch("requests.get", fake_get):
            result = idor.run_idor_probe(self.item)

        self.assertTrue(result["inconclusive"])
        self.assertIsNone(result["deterministic_result"])

    def test_404_response_is_inconclusive_not_discarded(self):
        # Stale/wrong ids, not evidence the finding is clean.
        def fake_get(url, headers=None, **k):
            resp = requests.Response()
            resp.status_code = 404
            resp._content = b'{"message": "not found"}'
            return resp

        with patch("requests.post", self._fake_login_ok), patch("requests.get", fake_get):
            result = idor.run_idor_probe(self.item)

        self.assertTrue(result["inconclusive"])
        self.assertIsNone(result["deterministic_result"])

    def test_500_response_is_inconclusive_not_discarded(self):
        # A server error, not a real access-control rejection.
        def fake_get(url, headers=None, **k):
            resp = requests.Response()
            resp.status_code = 500
            resp._content = b'{"message": "internal error"}'
            return resp

        with patch("requests.post", self._fake_login_ok), patch("requests.get", fake_get):
            result = idor.run_idor_probe(self.item)

        self.assertTrue(result["inconclusive"])
        self.assertIsNone(result["deterministic_result"])

    def test_login_without_token_header_is_inconclusive_not_a_crash(self):
        # A 200 login response with no Token header must be treated as a
        # login failure, not a successful login with a None token that then
        # gets used in a doomed "Authorization: Bearer None" GET.
        def fake_post_no_token(*a, **k):
            resp = requests.Response()
            resp.status_code = 200
            resp._content = b'{"id": "userB789"}'
            return resp  # no "Token" header set at all

        with patch("requests.post", fake_post_no_token), patch("requests.get") as mock_get:
            result = idor.run_idor_probe(self.item)

        self.assertTrue(result["inconclusive"])
        self.assertIsNone(result["deterministic_result"])
        mock_get.assert_not_called()

    def test_never_calls_anything_but_get_on_the_target(self):
        calls = []

        def recording_get(url, headers=None, **k):
            calls.append(url)
            resp = requests.Response()
            resp.status_code = 200
            resp._content = b"{}"
            return resp

        with (
            patch("requests.post", self._fake_login_ok),
            patch("requests.get", recording_get),
            patch("requests.put") as mock_put,
            patch("requests.delete") as mock_delete,
            patch("requests.patch") as mock_patch,
        ):
            idor.run_idor_probe(self.item)

        mock_put.assert_not_called()
        mock_delete.assert_not_called()
        mock_patch.assert_not_called()
        self.assertEqual(len(calls), 1)

    def test_absolute_url_page_url_is_rejected_before_any_network_call(self):
        # A page_url that is a full absolute URL (host-confusion / SSRF
        # attempt) must never reach urljoin+requests - not even the login.
        self.item["page_url"] = "http://evil.example.com/steal"

        with patch("requests.post") as mock_post, patch("requests.get") as mock_get:
            result = idor.run_idor_probe(self.item)

        self.assertTrue(result["inconclusive"])
        self.assertIsNone(result["deterministic_result"])
        mock_post.assert_not_called()
        mock_get.assert_not_called()

    def test_page_url_with_at_sign_is_rejected_before_any_network_call(self):
        self.item["page_url"] = "/api/v4/users/x@evil.com/posts"

        with patch("requests.post") as mock_post, patch("requests.get") as mock_get:
            result = idor.run_idor_probe(self.item)

        self.assertTrue(result["inconclusive"])
        self.assertIsNone(result["deterministic_result"])
        mock_post.assert_not_called()
        mock_get.assert_not_called()

    def test_page_url_with_crlf_is_rejected_before_any_network_call(self):
        # Header/request injection guard.
        self.item["page_url"] = "/api/v4/users/userA123/posts\r\nX-Injected: 1"

        with patch("requests.post") as mock_post, patch("requests.get") as mock_get:
            result = idor.run_idor_probe(self.item)

        self.assertTrue(result["inconclusive"])
        self.assertIsNone(result["deterministic_result"])
        mock_post.assert_not_called()
        mock_get.assert_not_called()

    def test_legitimate_page_url_shape_still_reaches_the_live_check(self):
        # Confirms the same-origin check doesn't false-positive on the shape
        # build_idor_probe_group actually produces.
        def fake_get(url, headers=None, **k):
            resp = requests.Response()
            resp.status_code = 200
            resp._content = b"{}"
            return resp

        with patch("requests.post", wraps=self._fake_login_ok) as mock_post, patch("requests.get", fake_get):
            result = idor.run_idor_probe(self.item)

        mock_post.assert_called()
        self.assertFalse(result["inconclusive"])

    def test_protocol_relative_page_url_is_rejected_before_any_network_call(self):
        # Unlike the absolute-URL/@-sign/CRLF cases above, "//evil.com/path"
        # passes the character-based checks (it doesn't start with "http",
        # has no "@", and page_url[1:] is "/evil.com/path" which contains no
        # "//"). It must still be caught by the second layer: urljoin
        # resolves it to "http://evil.com/path", whose netloc doesn't match
        # the base URL's, so the netloc-comparison branch rejects it. This is
        # the only test that actually exercises that second layer.
        self.item["page_url"] = "//evil.com/path"

        with patch("requests.post") as mock_post, patch("requests.get") as mock_get:
            result = idor.run_idor_probe(self.item)

        self.assertTrue(result["inconclusive"])
        self.assertIsNone(result["deterministic_result"])
        mock_post.assert_not_called()
        mock_get.assert_not_called()


class TestSameOriginTargetUrl(unittest.TestCase):
    # Direct unit test of the second validation layer itself (urljoin +
    # netloc comparison), independent of run_idor_probe's own setup/seed
    # plumbing - makes the guard's logic auditable on its own.

    BASE = "http://localhost:8065"

    def test_same_origin_relative_path_returns_the_joined_url(self):
        self.assertEqual(
            idor._same_origin_target_url(self.BASE, "/api/v4/users/u/channels/c/posts/unread"),
            "http://localhost:8065/api/v4/users/u/channels/c/posts/unread",
        )

    def test_protocol_relative_page_url_returns_none(self):
        self.assertIsNone(idor._same_origin_target_url(self.BASE, "//evil.com/path"))

    def test_absolute_cross_origin_page_url_returns_none(self):
        self.assertIsNone(idor._same_origin_target_url(self.BASE, "http://evil.example.com/steal"))

    def test_non_string_page_url_returns_none(self):
        self.assertIsNone(idor._same_origin_target_url(self.BASE, None))


if __name__ == "__main__":
    unittest.main()
