import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import seed
from blocks.targets import idor_seed_path


def _resp(status_code=200, body=None, token=None):
    """A real requests.Response, built the same way tests/test_idor_probe.py
    already builds canned HTTP responses, instead of a bare MagicMock - so
    seed.py's real .raise_for_status()/.json()/.headers calls exercise real
    behavior rather than mock plumbing."""
    resp = requests.Response()
    resp.status_code = status_code
    resp._content = json.dumps(body if body is not None else {}).encode("utf-8")
    if token is not None:
        resp.headers["Token"] = token
    return resp


class TestSeedMattermostIdorSetup(unittest.TestCase):
    def setUp(self):
        self._cwd = os.getcwd()
        self._tmp = tempfile.TemporaryDirectory()
        os.chdir(self._tmp.name)
        self._env_patch = patch.dict(
            os.environ,
            {
                "MM_ADMIN_EMAIL": "admin@test.com",
                "MM_ADMIN_PASS": "adminpass",
                "MM_USERNAME": "a@test.com",
                "MM_SEED_USERNAME": "usera",
                "MM_PASSWORD": "pwA",
                "MM_TEAM": "team1",
                "MM_CHANNEL": "chan1",
                "MM_IDOR_B_EMAIL": "b@test.com",
                "MM_IDOR_B_USERNAME": "userb",
                "MM_IDOR_B_PASSWORD": "pwB",
                "MM_IDOR_CHANNEL": "chan-idor-private",
            },
        )
        self._env_patch.start()

        # Canned responses, in the exact order seed_mattermost() issues
        # session.post() calls: admin login, create user A, create team, add
        # A to team, create public channel, add A to public channel, post
        # the fictitious message, create user B, create A's private
        # channel, add only A to it, post the marker message, create the
        # incoming webhook owned by A.
        self.responses = [
            _resp(200, {}, token="admin-token-xyz"),  # 1. admin login
            _resp(201, {"id": "userA-id-111"}),  # 2. create user A
            _resp(201, {"id": "team-id-222"}),  # 3. create team
            _resp(201, {}),  # 4. add A to team
            _resp(201, {"id": "chan-public-id-333"}),  # 5. create public channel
            _resp(201, {}),  # 6. add A to public channel
            _resp(201, {"id": "post-id-444"}),  # 7. post fictitious message
            _resp(201, {"id": "userB-id-555"}),  # 8. create user B
            _resp(201, {"id": "chan-private-id-666"}),  # 9. create private channel
            _resp(201, {}),  # 10. add A to private channel
            _resp(201, {"id": "post-id-777"}),  # 11. post marker message
            _resp(201, {"id": "hook-id-888"}),  # 12. create incoming webhook owned by A
        ]

    def tearDown(self):
        self._env_patch.stop()
        os.chdir(self._cwd)
        self._tmp.cleanup()

    def test_writes_idor_seed_file_with_user_a_id_and_private_channel(self):
        with patch("requests.Session.post") as mock_post:
            mock_post.side_effect = self.responses
            seed.seed_mattermost()

        with open(idor_seed_path("mattermost"), encoding="utf-8") as f:
            data = json.load(f)

        # The three original keys plus the two the webhook probe added.
        self.assertEqual(set(data.keys()), {"user_id", "channel_id", "post_text", "hook_id", "webhook_marker"})

        # Values must come from the mocked responses (account A's id and the
        # NEW private channel's id), never hardcoded strings, and never
        # account B's id or the original public channel's id.
        self.assertEqual(data["user_id"], "userA-id-111")
        self.assertEqual(data["channel_id"], "chan-private-id-666")
        self.assertNotEqual(data["channel_id"], "chan-public-id-333")
        self.assertNotEqual(data["user_id"], "userB-id-555")
        self.assertEqual(data["post_text"], seed.IDOR_PROBE_MARKER)
        self.assertEqual(data["hook_id"], "hook-id-888")
        self.assertEqual(data["webhook_marker"], seed.IDOR_PROBE_WEBHOOK_MARKER)

    def test_private_channel_creation_payload_has_type_p(self):
        with patch("requests.Session.post") as mock_post:
            mock_post.side_effect = self.responses
            seed.seed_mattermost()

        channel_create_calls = [call for call in mock_post.call_args_list if str(call.args[0]).endswith("/channels")]
        # The private IDOR channel is the second /channels POST (the public
        # channel from the pre-existing flow is the first); its payload must
        # be type "P" so account B is never silently given access via a
        # future accidental revert to "O" (public).
        self.assertEqual(len(channel_create_calls), 2)
        self.assertEqual(channel_create_calls[1].kwargs.get("json", {}).get("type"), "P")

    def test_account_b_is_never_added_as_a_member_of_any_channel(self):
        with patch("requests.Session.post") as mock_post:
            mock_post.side_effect = self.responses
            seed.seed_mattermost()

        member_calls = [call for call in mock_post.call_args_list if str(call.args[0]).endswith("/members")]
        # Three membership-add calls happen in total (A->team and
        # A->public channel are pre-existing; A->the new private channel is
        # the one this task adds) and account B's id is never the user_id
        # payload of any of them.
        for call in member_calls:
            payload = call.kwargs.get("json") or {}
            self.assertNotEqual(payload.get("user_id"), "userB-id-555")

        # The private channel's membership call specifically must add A.
        private_channel_member_calls = [call for call in member_calls if "chan-private-id-666" in str(call.args[0])]
        self.assertEqual(len(private_channel_member_calls), 1)
        self.assertEqual(
            private_channel_member_calls[0].kwargs.get("json", {}).get("user_id"),
            "userA-id-111",
        )

    def test_account_b_is_created_via_its_own_env_vars(self):
        with patch("requests.Session.post") as mock_post:
            mock_post.side_effect = self.responses
            seed.seed_mattermost()

        user_calls = [call for call in mock_post.call_args_list if str(call.args[0]).endswith("/users")]
        self.assertEqual(len(user_calls), 2)
        emails = {call.kwargs.get("json", {}).get("email") for call in user_calls}
        self.assertEqual(emails, {"a@test.com", "b@test.com"})

    def test_total_post_call_count_matches_the_documented_sequence(self):
        with patch("requests.Session.post") as mock_post:
            mock_post.side_effect = self.responses
            seed.seed_mattermost()

        self.assertEqual(mock_post.call_count, len(self.responses))

    def test_webhook_is_created_in_the_public_channel_owned_by_account_a(self):
        with patch("requests.Session.post") as mock_post:
            mock_post.side_effect = self.responses
            seed.seed_mattermost()

        hook_calls = [call for call in mock_post.call_args_list if str(call.args[0]).endswith("/hooks/incoming")]
        self.assertEqual(len(hook_calls), 1)
        payload = hook_calls[0].kwargs.get("json", {})
        # The public channel (chan-public-id-333), not the private IDOR
        # channel - this finding's own permission check doesn't depend on
        # channel membership, so there's no need to couple it to the other
        # probe's private channel.
        self.assertEqual(payload.get("channel_id"), "chan-public-id-333")
        self.assertEqual(payload.get("user_id"), "userA-id-111")
        self.assertEqual(payload.get("display_name"), seed.IDOR_PROBE_WEBHOOK_MARKER)

    def test_webhook_creation_failure_is_skipped_gracefully(self):
        # A box with incoming webhooks disabled (or any other reason this
        # one call fails) must not abort the rest of seeding or raise - the
        # post.go probe's seed data is unaffected, just without the
        # webhook-probe keys.
        responses = self.responses[:-1] + [_resp(501, {"message": "Incoming webhooks have been disabled"})]
        with patch("requests.Session.post") as mock_post:
            mock_post.side_effect = responses
            seed.seed_mattermost()  # must not raise

        with open(idor_seed_path("mattermost"), encoding="utf-8") as f:
            data = json.load(f)
        self.assertEqual(set(data.keys()), {"user_id", "channel_id", "post_text"})
        self.assertNotIn("hook_id", data)
        self.assertNotIn("webhook_marker", data)


class TestSeedMattermostWithoutIdorEnvVars(unittest.TestCase):
    """
    Pins the item-2 fix: the four MM_IDOR_* vars are optional. An .env that
    predates the IDOR probe (every existing deployment today) has none of
    them set, and ordinary seeding (account A/team/public channel/message,
    steps 1-7) must still complete exactly as it always has - not fail
    outright the way _require_env() on all four would have caused.
    """

    def setUp(self):
        self._cwd = os.getcwd()
        self._tmp = tempfile.TemporaryDirectory()
        os.chdir(self._tmp.name)
        self._env_patch = patch.dict(
            os.environ,
            {
                "MM_ADMIN_EMAIL": "admin@test.com",
                "MM_ADMIN_PASS": "adminpass",
                "MM_USERNAME": "a@test.com",
                "MM_SEED_USERNAME": "usera",
                "MM_PASSWORD": "pwA",
                "MM_TEAM": "team1",
                "MM_CHANNEL": "chan1",
            },
        )
        self._env_patch.start()
        # Defensively ensure none of the four IDOR vars leak in from a real
        # .env already loaded into this process (python-dotenv's
        # load_dotenv() runs at seed.py's import time) - patch.dict's stop()
        # restores whatever was there before regardless of this.
        for var in ("MM_IDOR_B_EMAIL", "MM_IDOR_B_USERNAME", "MM_IDOR_B_PASSWORD", "MM_IDOR_CHANNEL"):
            os.environ.pop(var, None)

        self.responses = [
            _resp(200, {}, token="admin-token-xyz"),  # 1. admin login
            _resp(201, {"id": "userA-id-111"}),  # 2. create user A
            _resp(201, {"id": "team-id-222"}),  # 3. create team
            _resp(201, {}),  # 4. add A to team
            _resp(201, {"id": "chan-public-id-333"}),  # 5. create public channel
            _resp(201, {}),  # 6. add A to public channel
            _resp(201, {"id": "post-id-444"}),  # 7. post fictitious message
        ]

    def tearDown(self):
        self._env_patch.stop()
        os.chdir(self._cwd)
        self._tmp.cleanup()

    def test_ordinary_seeding_succeeds_and_no_idor_seed_file_is_written(self):
        with patch("requests.Session.post") as mock_post:
            mock_post.side_effect = self.responses
            seed.seed_mattermost()  # must not raise

        # Only steps 1-7 happened - nothing tried to create account B or the
        # private channel.
        self.assertEqual(mock_post.call_count, 7)
        self.assertFalse(os.path.exists(idor_seed_path("mattermost")))


if __name__ == "__main__":
    unittest.main()
