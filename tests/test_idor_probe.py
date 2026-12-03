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

    def test_returns_no_groups_without_a_matching_static_finding(self):
        self._write_seed()
        self.assertEqual(idor.build_idor_probe_group([], None), [])

    def test_returns_no_groups_without_seed_data(self):
        findings = [dict(self._FINDING)]
        self.assertEqual(idor.build_idor_probe_group(findings, None), [])

    def test_group_carries_the_static_finding_id_and_marks_its_mechanism(self):
        self._write_seed()
        findings = [dict(self._FINDING)]
        groups = idor.build_idor_probe_group(findings, None)
        from blocks.finding_ids import static_finding_id

        # Webhook seed keys aren't written by _write_seed() here, so only the
        # post.go spec builds - the webhook spec's own coverage lives in
        # TestBuildMattermostWebhookIdorProbeGroup below.
        self.assertEqual(len(groups), 1)
        group = groups[0]
        self.assertEqual(group["mechanism"], "idor_probe")
        self.assertEqual(group["idor_spec"], "mattermost_post_unread")
        self.assertEqual(group["static_finding_id"], static_finding_id(findings[0]))
        self.assertEqual(group["field_id"], None)
        self.assertIn("userA123", group["page_url"])
        self.assertIn("chanA456", group["page_url"])
        self.assertEqual(len(group["payloads"]), 1)

    def test_malformed_seed_json_returns_no_groups_without_raising(self):
        self._write_seed(content='{"user_id": "userA123", "channel_id": ')  # truncated JSON
        findings = [dict(self._FINDING)]
        self.assertEqual(idor.build_idor_probe_group(findings, None), [])

    def test_seed_missing_user_id_returns_no_groups_without_raising(self):
        self._write_seed(content='{"channel_id": "chanA456", "post_text": "siftpipe-idor-marker-xyz"}')
        findings = [dict(self._FINDING)]
        self.assertEqual(idor.build_idor_probe_group(findings, None), [])

    def test_group_payload_text_is_not_a_destructive_string(self):
        # Sanity check that this new candidate doesn't trip Group 2's filter.
        self._write_seed()
        findings = [dict(self._FINDING)]
        group = idor.build_idor_probe_group(findings, None)[0]
        self.assertNotIn("filtered", group)


class TestBuildMattermostWebhookIdorProbeGroup(unittest.TestCase):
    """
    The second Mattermost spec (api4/webhook.go's getIncomingHook), proving
    build_idor_probe_group()'s generalization to more than one real finding
    per target - not just a second copy of the post.go test above.
    """

    def setUp(self):
        self._cwd = os.getcwd()
        self._tmp = tempfile.TemporaryDirectory()
        os.chdir(self._tmp.name)

    def tearDown(self):
        os.chdir(self._cwd)
        self._tmp.cleanup()

    _POST_FINDING = {
        "file": "server/channels/api4/post.go",
        "line": 364,
        "vulnerability": "IDOR",
        "cwe_id": "CWE-639",
    }
    _WEBHOOK_FINDING = {
        "file": "server/channels/api4/webhook.go",
        "line": 269,
        "vulnerability": "Broken Access Control (IDOR)",
        "cwe_id": "CWE-639",
    }

    def _write_seed(self, content):
        path = idor_seed_path_for("mattermost")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(content)

    def test_finding_matcher_requires_file_line_and_cwe(self):
        self.assertIsNotNone(idor._find_spec_finding([dict(self._WEBHOOK_FINDING)], idor._MATTERMOST_WEBHOOK_SPEC))
        wrong_line = dict(self._WEBHOOK_FINDING, line=270)
        self.assertIsNone(idor._find_spec_finding([wrong_line], idor._MATTERMOST_WEBHOOK_SPEC))
        wrong_cwe = dict(self._WEBHOOK_FINDING, cwe_id="CWE-22")
        self.assertIsNone(idor._find_spec_finding([wrong_cwe], idor._MATTERMOST_WEBHOOK_SPEC))

    def test_returns_no_groups_without_hook_id_or_webhook_marker(self):
        # Only the post-probe keys are present - this spec's own keys
        # (hook_id, webhook_marker) are missing, e.g. because seed.py's
        # webhook step failed or hasn't run on this box yet.
        self._write_seed('{"user_id": "u", "channel_id": "c", "post_text": "t"}')
        groups = idor.build_idor_probe_group([dict(self._WEBHOOK_FINDING)], None)
        self.assertEqual(groups, [])

    def test_builds_a_candidate_when_its_finding_and_seed_are_both_present(self):
        self._write_seed(
            '{"user_id": "u", "channel_id": "c", "post_text": "t", '
            '"hook_id": "hook789", "webhook_marker": "siftpipe-idor-probe-webhook-marker"}'
        )
        from blocks.finding_ids import static_finding_id

        findings = [dict(self._WEBHOOK_FINDING)]
        groups = idor.build_idor_probe_group(findings, None)

        self.assertEqual(len(groups), 1)
        group = groups[0]
        self.assertEqual(group["mechanism"], "idor_probe")
        self.assertEqual(group["idor_spec"], "mattermost_incoming_webhook")
        self.assertEqual(group["static_finding_id"], static_finding_id(findings[0]))
        self.assertIn("hook789", group["page_url"])
        self.assertEqual(len(group["payloads"]), 1)

    def test_both_mattermost_findings_present_yield_two_independent_candidates(self):
        """The actual proof of generalization: two different real CWE-639
        findings in the same static_findings list, each with its own seed
        data, each becoming its own candidate - not one overwriting the
        other, and not only the first one found."""
        self._write_seed(
            '{"user_id": "userA", "channel_id": "chanA", "post_text": "t", '
            '"hook_id": "hook789", "webhook_marker": "siftpipe-idor-probe-webhook-marker"}'
        )
        findings = [dict(self._POST_FINDING), dict(self._WEBHOOK_FINDING)]

        groups = idor.build_idor_probe_group(findings, None)

        self.assertEqual(len(groups), 2)
        specs = {g["idor_spec"] for g in groups}
        self.assertEqual(specs, {"mattermost_post_unread", "mattermost_incoming_webhook"})
        static_finding_ids = {g["static_finding_id"] for g in groups}
        self.assertEqual(len(static_finding_ids), 2)  # each candidate traces back to its own finding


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


class TestRunMattermostWebhookIdorProbe(unittest.TestCase):
    """
    The second Mattermost spec's live runner. Doesn't re-prove every
    spec-independent edge case TestRunIdorProbe above already covers (login
    failure, timeout, same-origin rejection, ...) - that behavior is shared
    code. This proves specifically that run_idor_probe() resolves the right
    spec from item["idor_spec"] and judges exposure against *that* spec's own
    endpoint/marker, not the default post.go one.
    """

    def setUp(self):
        self._cwd = os.getcwd()
        self._tmp = tempfile.TemporaryDirectory()
        os.chdir(self._tmp.name)
        self.seed_path = idor_seed_path_for("mattermost")
        os.makedirs(os.path.dirname(self.seed_path), exist_ok=True)
        with open(self.seed_path, "w", encoding="utf-8") as f:
            f.write(
                '{"user_id": "userA123", "channel_id": "chanA456", "post_text": "post-marker", '
                '"hook_id": "hook789", "webhook_marker": "siftpipe-idor-probe-webhook-marker"}'
            )
        self.item = {
            "idor_spec": "mattermost_incoming_webhook",
            "page_url": "/api/v4/hooks/incoming/hook789",
            "static_finding_id": "sf-webhook-abc",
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
        resp.headers["Token"] = "token-b"
        return resp

    def test_content_match_is_confirmed(self):
        def fake_get(url, headers=None, **k):
            resp = requests.Response()
            resp.status_code = 200
            resp._content = b'{"id": "hook789", "display_name": "siftpipe-idor-probe-webhook-marker"}'
            return resp

        with patch("requests.post", side_effect=self._fake_login_ok), patch("requests.get", fake_get):
            result = idor.run_idor_probe(self.item)

        self.assertEqual(result["deterministic_result"], "confirmed")
        self.assertTrue(result["anomaly_detected"])
        self.assertEqual(result["static_finding_id"], "sf-webhook-abc")
        self.assertTrue(result["payload_id"].startswith("idor_wh_"))

    def test_no_content_match_on_200_is_discarded(self):
        def fake_get(url, headers=None, **k):
            resp = requests.Response()
            resp.status_code = 200
            resp._content = b'{"id": "some-other-hook", "display_name": "unrelated"}'
            return resp

        with patch("requests.post", side_effect=self._fake_login_ok), patch("requests.get", fake_get):
            result = idor.run_idor_probe(self.item)

        self.assertEqual(result["deterministic_result"], "discarded")
        self.assertFalse(result["anomaly_detected"])

    def test_403_is_discarded(self):
        def fake_get(url, headers=None, **k):
            resp = requests.Response()
            resp.status_code = 403
            resp._content = b"{}"
            return resp

        with patch("requests.post", side_effect=self._fake_login_ok), patch("requests.get", fake_get):
            result = idor.run_idor_probe(self.item)

        self.assertEqual(result["deterministic_result"], "discarded")
        self.assertFalse(result["inconclusive"])

    def test_missing_webhook_seed_keys_is_inconclusive_not_a_crash(self):
        with open(self.seed_path, "w", encoding="utf-8") as f:
            f.write('{"user_id": "userA123", "channel_id": "chanA456", "post_text": "post-marker"}')

        with patch("requests.post") as mock_post, patch("requests.get") as mock_get:
            result = idor.run_idor_probe(self.item)

        self.assertTrue(result["inconclusive"])
        self.assertIsNone(result["deterministic_result"])
        mock_post.assert_not_called()
        mock_get.assert_not_called()

    def test_an_item_without_idor_spec_still_resolves_to_the_post_probe(self):
        # Backward compatibility: any item built before this generalization
        # (an already-saved validated_payloads.json, or any other caller
        # that never set idor_spec) must keep testing the original post.go
        # probe, never silently the new webhook one.
        item = dict(self.item)
        del item["idor_spec"]
        item["page_url"] = "/api/v4/users/userA123/channels/chanA456/posts/unread"

        def fake_get(url, headers=None, **k):
            resp = requests.Response()
            resp.status_code = 200
            resp._content = b'{"message": "post-marker"}'
            return resp

        with patch("requests.post", side_effect=self._fake_login_ok), patch("requests.get", fake_get):
            result = idor.run_idor_probe(item)

        self.assertEqual(result["deterministic_result"], "confirmed")
        self.assertTrue(result["payload_id"].startswith("idor_"))
        self.assertFalse(result["payload_id"].startswith("idor_wh_"))


class TestFindNaviqIdorProbeFinding(unittest.TestCase):
    def test_matches_by_file_suffix_and_line(self):
        findings = [
            {"file": "naviq-src/naviq/evaluation/utils.py", "line": 246, "vulnerability": "IDOR", "cwe_id": "CWE-639"},
            {"file": "naviq-src/naviq/evaluation/utils.py", "line": 13, "vulnerability": "IDOR", "cwe_id": "CWE-639"},
        ]
        self.assertEqual(idor.find_naviq_idor_probe_finding(findings)["line"], 246)

    def test_wrong_line_in_the_right_file_does_not_match(self):
        findings = [{"file": "naviq-src/naviq/evaluation/utils.py", "line": 13, "cwe_id": "CWE-639"}]
        self.assertIsNone(idor.find_naviq_idor_probe_finding(findings))

    def test_empty_or_missing_findings_returns_none(self):
        self.assertIsNone(idor.find_naviq_idor_probe_finding([]))
        self.assertIsNone(idor.find_naviq_idor_probe_finding(None))

    def test_wrong_cwe_at_the_right_location_does_not_match(self):
        findings = [{"file": "naviq-src/naviq/evaluation/utils.py", "line": 246, "cwe_id": "CWE-22"}]
        self.assertIsNone(idor.find_naviq_idor_probe_finding(findings))

    def test_line_as_string_still_matches(self):
        findings = [{"file": "naviq-src/naviq/evaluation/utils.py", "line": "246", "cwe_id": "CWE-639"}]
        self.assertEqual(idor.find_naviq_idor_probe_finding(findings)["line"], "246")

    def test_a_different_file_with_the_right_line_does_not_match(self):
        # Guards against a loose suffix match - evaluation/utils.py is the
        # intended file; a different utils.py elsewhere in the tree at the
        # same line number must not accidentally match.
        findings = [{"file": "naviq-src/naviq/navitools/utils.py", "line": 246, "cwe_id": "CWE-639"}]
        self.assertIsNone(idor.find_naviq_idor_probe_finding(findings))


class TestBuildNaviqIdorProbeGroup(unittest.TestCase):
    def setUp(self):
        self._cwd = os.getcwd()
        self._tmp = tempfile.TemporaryDirectory()
        os.chdir(self._tmp.name)

    def tearDown(self):
        os.chdir(self._cwd)
        self._tmp.cleanup()

    def _seed_path(self):
        from blocks.targets import idor_seed_path

        return idor_seed_path("naviq")

    def _write_seed(self, content=None):
        path = self._seed_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(content or '{"evaluation_id": 7, "marker_title": "siftpipe-idor-marker-naviq"}')

    _FINDING = {
        "file": "naviq-src/naviq/evaluation/utils.py",
        "line": 246,
        "vulnerability": "IDOR",
        "cwe_id": "CWE-639",
    }

    def _naviq_profile(self):
        from blocks.targets import NAVIQ

        return NAVIQ

    def test_returns_no_groups_without_a_matching_static_finding(self):
        self._write_seed()
        self.assertEqual(idor.build_idor_probe_group([], self._naviq_profile()), [])

    def test_returns_no_groups_without_seed_data(self):
        findings = [dict(self._FINDING)]
        self.assertEqual(idor.build_idor_probe_group(findings, self._naviq_profile()), [])

    def test_group_carries_the_static_finding_id_and_marks_its_mechanism(self):
        self._write_seed()
        findings = [dict(self._FINDING)]
        groups = idor.build_idor_probe_group(findings, self._naviq_profile())
        from blocks.finding_ids import static_finding_id

        self.assertEqual(len(groups), 1)
        group = groups[0]
        self.assertEqual(group["mechanism"], "idor_probe")
        self.assertEqual(group["idor_spec"], "naviq_evaluation")
        self.assertEqual(group["static_finding_id"], static_finding_id(findings[0]))
        self.assertEqual(group["field_id"], None)
        self.assertIn("/naviq/evaluation/7/question/", group["page_url"])
        self.assertEqual(len(group["payloads"]), 1)

    def test_malformed_seed_json_returns_no_groups_without_raising(self):
        self._write_seed(content='{"evaluation_id": 7, "marker_title": ')  # truncated JSON
        findings = [dict(self._FINDING)]
        self.assertEqual(idor.build_idor_probe_group(findings, self._naviq_profile()), [])

    def test_seed_missing_marker_title_returns_no_groups_without_raising(self):
        self._write_seed(content='{"evaluation_id": 7}')
        findings = [dict(self._FINDING)]
        self.assertEqual(idor.build_idor_probe_group(findings, self._naviq_profile()), [])

    def test_seed_with_non_numeric_evaluation_id_returns_no_groups(self):
        self._write_seed(content='{"evaluation_id": "not-a-number", "marker_title": "m"}')
        findings = [dict(self._FINDING)]
        self.assertEqual(idor.build_idor_probe_group(findings, self._naviq_profile()), [])

    def test_mattermost_seed_does_not_satisfy_the_naviq_builder(self):
        # A Mattermost-shaped seed file at the naviq path (wrong keys
        # entirely) must be treated as unusable, not partially accepted.
        self._write_seed(content='{"user_id": "u", "channel_id": "c", "post_text": "t"}')
        findings = [dict(self._FINDING)]
        self.assertEqual(idor.build_idor_probe_group(findings, self._naviq_profile()), [])

    def test_group_payload_text_is_not_a_destructive_string(self):
        self._write_seed()
        findings = [dict(self._FINDING)]
        group = idor.build_idor_probe_group(findings, self._naviq_profile())[0]
        self.assertNotIn("filtered", group)

    def test_default_target_profile_still_builds_mattermost_group(self):
        # Dispatch sanity check: omitting target_profile (or passing
        # Mattermost explicitly) must never accidentally route through the
        # NaViQ builder - the two seed shapes are incompatible.
        mm_seed_path = idor_seed_path_for("mattermost")
        os.makedirs(os.path.dirname(mm_seed_path), exist_ok=True)
        with open(mm_seed_path, "w", encoding="utf-8") as f:
            f.write('{"user_id": "userA123", "channel_id": "chanA456", "post_text": "siftpipe-idor-marker-xyz"}')
        findings = [{"file": "server/channels/api4/post.go", "line": 364, "vulnerability": "IDOR", "cwe_id": "CWE-639"}]
        groups = idor.build_idor_probe_group(findings, None)
        self.assertEqual(len(groups), 1)
        self.assertIn("userA123", groups[0]["page_url"])


def idor_seed_path_for(target_name):
    from blocks.targets import idor_seed_path

    return idor_seed_path(target_name)


class TestRunNaviqIdorProbe(unittest.TestCase):
    def setUp(self):
        from blocks.targets import NAVIQ, idor_seed_path

        self.naviq_profile = NAVIQ
        self._cwd = os.getcwd()
        self._tmp = tempfile.TemporaryDirectory()
        os.chdir(self._tmp.name)
        self.seed_path = idor_seed_path("naviq")
        os.makedirs(os.path.dirname(self.seed_path), exist_ok=True)
        with open(self.seed_path, "w", encoding="utf-8") as f:
            f.write('{"evaluation_id": 7, "marker_title": "siftpipe-idor-marker-naviq"}')
        self.item = {
            "page_url": "/naviq/evaluation/7/question/0/",
            "static_finding_id": "sf-naviq123",
            "cwe_id": "CWE-639",
            "owasp_category": "A01",
            "payloads": ["GET ... as account B"],
        }

    def tearDown(self):
        os.chdir(self._cwd)
        self._tmp.cleanup()

    def _fake_login_sequence(self, sessionid="sidB", csrftoken="csrfB"):
        """Returns (fake_get, fake_post) for a Django-style session login:
        GET the login page sets a csrftoken cookie, POST the form sets a
        sessionid cookie - both carried on the same requests.Session."""

        def fake_get(self_session, url, timeout=None, **k):
            resp = requests.Response()
            resp.status_code = 200
            resp._content = b"<form></form>"
            resp.cookies.set("csrftoken", csrftoken)
            self_session.cookies.update(resp.cookies)
            return resp

        def fake_post(self_session, url, data=None, headers=None, timeout=None, **k):
            resp = requests.Response()
            resp.status_code = 302
            resp._content = b""
            resp.cookies.set("sessionid", sessionid)
            self_session.cookies.update(resp.cookies)
            return resp

        return fake_get, fake_post

    def test_content_match_is_confirmed(self):
        fake_get, fake_post = self._fake_login_sequence()

        def fake_target_get(self_session, url, timeout=None, allow_redirects=None, **k):
            if "login" in url:
                return fake_get(self_session, url, timeout=timeout)
            resp = requests.Response()
            resp.status_code = 200
            resp._content = b"<html>siftpipe-idor-marker-naviq</html>"
            return resp

        with (
            patch("requests.Session.get", fake_target_get, create=True),
            patch("requests.Session.post", fake_post, create=True),
        ):
            result = idor.run_idor_probe(self.item, self.naviq_profile)

        self.assertTrue(result["anomaly_detected"])
        self.assertEqual(result["deterministic_result"], "confirmed")
        self.assertFalse(result["inconclusive"])
        self.assertEqual(result["static_finding_id"], "sf-naviq123")

    def test_no_content_match_on_200_is_discarded(self):
        fake_get, fake_post = self._fake_login_sequence()

        def fake_target_get(self_session, url, timeout=None, allow_redirects=None, **k):
            if "login" in url:
                return fake_get(self_session, url, timeout=timeout)
            resp = requests.Response()
            resp.status_code = 200
            resp._content = b"<html>nothing relevant here</html>"
            return resp

        with (
            patch("requests.Session.get", fake_target_get, create=True),
            patch("requests.Session.post", fake_post, create=True),
        ):
            result = idor.run_idor_probe(self.item, self.naviq_profile)

        self.assertFalse(result["anomaly_detected"])
        self.assertEqual(result["deterministic_result"], "discarded")
        self.assertFalse(result["inconclusive"])

    def test_404_is_discarded(self):
        fake_get, fake_post = self._fake_login_sequence()

        def fake_target_get(self_session, url, timeout=None, allow_redirects=None, **k):
            if "login" in url:
                return fake_get(self_session, url, timeout=timeout)
            resp = requests.Response()
            resp.status_code = 404
            resp._content = b"<html>Not Found</html>"
            return resp

        with (
            patch("requests.Session.get", fake_target_get, create=True),
            patch("requests.Session.post", fake_post, create=True),
        ):
            result = idor.run_idor_probe(self.item, self.naviq_profile)

        self.assertFalse(result["anomaly_detected"])
        self.assertEqual(result["deterministic_result"], "discarded")
        self.assertFalse(result["inconclusive"])

    def test_302_redirect_is_inconclusive_not_discarded(self):
        # A login-required redirect (account B's session didn't actually
        # authenticate) must never be misread as a real 404 "ownership
        # held" rejection - it says nothing about the finding either way.
        fake_get, fake_post = self._fake_login_sequence()

        def fake_target_get(self_session, url, timeout=None, allow_redirects=None, **k):
            if "login" in url:
                return fake_get(self_session, url, timeout=timeout)
            resp = requests.Response()
            resp.status_code = 302
            resp._content = b""
            resp.headers["Location"] = "/accounts/login/?next=/naviq/evaluation/7/question/0/"
            return resp

        with (
            patch("requests.Session.get", fake_target_get, create=True),
            patch("requests.Session.post", fake_post, create=True),
        ):
            result = idor.run_idor_probe(self.item, self.naviq_profile)

        self.assertTrue(result["inconclusive"])
        self.assertIsNone(result["deterministic_result"])

    def test_500_is_inconclusive_not_discarded(self):
        fake_get, fake_post = self._fake_login_sequence()

        def fake_target_get(self_session, url, timeout=None, allow_redirects=None, **k):
            if "login" in url:
                return fake_get(self_session, url, timeout=timeout)
            resp = requests.Response()
            resp.status_code = 500
            resp._content = b""
            return resp

        with (
            patch("requests.Session.get", fake_target_get, create=True),
            patch("requests.Session.post", fake_post, create=True),
        ):
            result = idor.run_idor_probe(self.item, self.naviq_profile)

        self.assertTrue(result["inconclusive"])
        self.assertIsNone(result["deterministic_result"])

    def test_login_without_csrf_cookie_is_inconclusive_not_a_crash(self):
        def fake_get_no_csrf(self_session, url, timeout=None, **k):
            resp = requests.Response()
            resp.status_code = 200
            resp._content = b"<form></form>"
            return resp

        with (
            patch("requests.Session.get", fake_get_no_csrf, create=True),
            patch("requests.Session.post") as mock_post,
        ):
            result = idor.run_idor_probe(self.item, self.naviq_profile)

        self.assertTrue(result["inconclusive"])
        self.assertIsNone(result["deterministic_result"])
        mock_post.assert_not_called()

    def test_login_without_sessionid_cookie_is_inconclusive_not_a_crash(self):
        def fake_get(self_session, url, timeout=None, **k):
            resp = requests.Response()
            resp.status_code = 200
            resp._content = b"<form></form>"
            resp.cookies.set("csrftoken", "csrfB")
            self_session.cookies.update(resp.cookies)
            return resp

        def fake_post_no_sessionid(self_session, url, data=None, headers=None, timeout=None, **k):
            resp = requests.Response()
            resp.status_code = 200  # failed login re-renders the form with 200
            resp._content = b"<form>bad credentials</form>"
            return resp

        with (
            patch("requests.Session.get", fake_get, create=True),
            patch("requests.Session.post", fake_post_no_sessionid, create=True),
        ):
            result = idor.run_idor_probe(self.item, self.naviq_profile)

        self.assertTrue(result["inconclusive"])
        self.assertIsNone(result["deterministic_result"])

    def test_connection_error_during_login_is_inconclusive_not_a_crash(self):
        def fake_get_fails(self_session, url, timeout=None, **k):
            raise requests.ConnectionError("refused")

        with patch("requests.Session.get", fake_get_fails, create=True):
            result = idor.run_idor_probe(self.item, self.naviq_profile)

        self.assertTrue(result["inconclusive"])
        self.assertIsNone(result["deterministic_result"])

    def test_missing_seed_is_inconclusive_not_discarded(self):
        os.remove(self.seed_path)
        result = idor.run_idor_probe(self.item, self.naviq_profile)
        self.assertTrue(result["inconclusive"])
        self.assertIsNone(result["deterministic_result"])

    def test_absolute_url_page_url_is_rejected_before_any_network_call(self):
        self.item["page_url"] = "http://evil.example.com/steal"

        with (
            patch("requests.Session.get", create=True) as mock_get,
            patch("requests.Session.post", create=True) as mock_post,
        ):
            result = idor.run_idor_probe(self.item, self.naviq_profile)

        self.assertTrue(result["inconclusive"])
        self.assertIsNone(result["deterministic_result"])
        mock_get.assert_not_called()
        mock_post.assert_not_called()

    def test_never_calls_anything_but_get_on_the_target(self):
        fake_get, fake_post = self._fake_login_sequence()
        calls = []

        def recording_target_get(self_session, url, timeout=None, allow_redirects=None, **k):
            if "login" in url:
                return fake_get(self_session, url, timeout=timeout)
            calls.append(url)
            resp = requests.Response()
            resp.status_code = 200
            resp._content = b"<html></html>"
            return resp

        with (
            patch("requests.Session.get", recording_target_get, create=True),
            patch("requests.Session.post", fake_post, create=True),
            patch("requests.Session.put", create=True) as mock_put,
            patch("requests.Session.delete", create=True) as mock_delete,
        ):
            idor.run_idor_probe(self.item, self.naviq_profile)

        mock_put.assert_not_called()
        mock_delete.assert_not_called()
        self.assertEqual(len(calls), 1)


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
