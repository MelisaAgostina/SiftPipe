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


def _not_found(*_a, **_k):
    """Default GET mock: nothing exists yet (a first run) - every get-or-
    create lookup (user by username, team by name, channel by name, webhook
    list) misses, so seed_mattermost() falls through to creating everything,
    exactly as it did before get-or-create existed. Tests of the
    idempotency fix itself override this with a GET mock that finds
    something."""
    return _resp(404)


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
        # incoming webhook owned by A. Each creation call is now preceded by
        # a GET lookup (see _not_found above / _run below) - this list only
        # covers the POST side, unchanged from before get-or-create existed.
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

    def _run(self, post_responses, get_side_effect=_not_found):
        """Runs seed_mattermost() with the given POST response sequence and
        a GET mock (default: nothing exists yet - see _not_found). Returns
        the POST mock so callers can inspect call_args_list as before."""
        with patch("requests.Session.get", side_effect=get_side_effect):
            with patch("requests.Session.post") as mock_post:
                mock_post.side_effect = post_responses
                seed.seed_mattermost()
        return mock_post

    def test_writes_idor_seed_file_with_user_a_id_and_private_channel(self):
        self._run(self.responses)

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
        mock_post = self._run(self.responses)

        channel_create_calls = [call for call in mock_post.call_args_list if str(call.args[0]).endswith("/channels")]
        # The private IDOR channel is the second /channels POST (the public
        # channel from the pre-existing flow is the first); its payload must
        # be type "P" so account B is never silently given access via a
        # future accidental revert to "O" (public).
        self.assertEqual(len(channel_create_calls), 2)
        self.assertEqual(channel_create_calls[1].kwargs.get("json", {}).get("type"), "P")

    def test_account_b_is_never_added_as_a_member_of_any_channel(self):
        mock_post = self._run(self.responses)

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
        mock_post = self._run(self.responses)

        user_calls = [call for call in mock_post.call_args_list if str(call.args[0]).endswith("/users")]
        self.assertEqual(len(user_calls), 2)
        emails = {call.kwargs.get("json", {}).get("email") for call in user_calls}
        self.assertEqual(emails, {"a@test.com", "b@test.com"})

    def test_total_post_call_count_matches_the_documented_sequence(self):
        mock_post = self._run(self.responses)
        self.assertEqual(mock_post.call_count, len(self.responses))

    def test_webhook_is_created_in_the_public_channel_owned_by_account_a(self):
        mock_post = self._run(self.responses)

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
        self._run(responses)  # must not raise

        with open(idor_seed_path("mattermost"), encoding="utf-8") as f:
            data = json.load(f)
        self.assertEqual(set(data.keys()), {"user_id", "channel_id", "post_text"})
        self.assertNotIn("hook_id", data)
        self.assertNotIn("webhook_marker", data)


class TestSeedMattermostIsIdempotent(unittest.TestCase):
    """
    Carried over from handout #1, never fixed until now: seed_mattermost()
    crashed on a second run against data it (or a previous run) already
    created - POST /users, /teams and /channels all reject a duplicate
    name/email outright (a real unique-constraint violation), unlike
    membership-add and post-create, which never needed this fix (confirmed
    directly against the real Mattermost source: addUserToChannel() and
    JoinUserToTeam() already return the existing membership instead of
    erroring when it's already there, and creating a post never conflicts
    on duplicate content).

    Each test below simulates "this resource already exists" for exactly
    one get-or-create lookup at a time (every other lookup still misses, so
    only the one thing under test is actually exercised), proving
    get-or-create reuses the existing id and skips that one POST, rather
    than asserting the whole second-run shape at once.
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
                "MM_IDOR_B_EMAIL": "b@test.com",
                "MM_IDOR_B_USERNAME": "userb",
                "MM_IDOR_B_PASSWORD": "pwB",
                "MM_IDOR_CHANNEL": "chan-idor-private",
            },
        )
        self._env_patch.start()

    def tearDown(self):
        self._env_patch.stop()
        os.chdir(self._cwd)
        self._tmp.cleanup()

    def test_existing_user_is_reused_not_recreated(self):
        def get_side_effect(url, *a, **k):
            if str(url).endswith("/users/username/usera"):
                return _resp(200, {"id": "userA-existing-id"})
            return _not_found()

        # Only the calls that still happen after user A's creation is
        # skipped: team, team-member, channel, channel-member, post, user B,
        # private channel, private-channel-member, marker post, webhook.
        post_responses = [
            _resp(200, {}, token="admin-token-xyz"),  # admin login
            _resp(201, {"id": "team-id-222"}),  # create team
            _resp(201, {}),  # add A to team
            _resp(201, {"id": "chan-public-id-333"}),  # create public channel
            _resp(201, {}),  # add A to public channel
            _resp(201, {"id": "post-id-444"}),  # post fictitious message
            _resp(201, {"id": "userB-id-555"}),  # create user B
            _resp(201, {"id": "chan-private-id-666"}),  # create private channel
            _resp(201, {}),  # add A to private channel
            _resp(201, {"id": "post-id-777"}),  # post marker message
            _resp(201, {"id": "hook-id-888"}),  # create webhook
        ]

        with patch("requests.Session.get", side_effect=get_side_effect):
            with patch("requests.Session.post") as mock_post:
                mock_post.side_effect = post_responses
                seed.seed_mattermost()  # must not raise

        user_create_calls = [call for call in mock_post.call_args_list if str(call.args[0]).endswith("/users")]
        # Only account B got created via POST - account A's existing id was reused.
        self.assertEqual(len(user_create_calls), 1)
        self.assertEqual(user_create_calls[0].kwargs.get("json", {}).get("email"), "b@test.com")

        with open(idor_seed_path("mattermost"), encoding="utf-8") as f:
            data = json.load(f)
        self.assertEqual(data["user_id"], "userA-existing-id")

    def test_existing_team_is_reused_not_recreated(self):
        def get_side_effect(url, *a, **k):
            if str(url).endswith("/teams/name/team1"):
                return _resp(200, {"id": "team-existing-id"})
            return _not_found()

        post_responses = [
            _resp(200, {}, token="admin-token-xyz"),
            _resp(201, {"id": "userA-id-111"}),
            _resp(201, {}),  # add A to team
            _resp(201, {"id": "chan-public-id-333"}),
            _resp(201, {}),
            _resp(201, {"id": "post-id-444"}),
            _resp(201, {"id": "userB-id-555"}),
            _resp(201, {"id": "chan-private-id-666"}),
            _resp(201, {}),
            _resp(201, {"id": "post-id-777"}),
            _resp(201, {"id": "hook-id-888"}),
        ]

        with patch("requests.Session.get", side_effect=get_side_effect):
            with patch("requests.Session.post") as mock_post:
                mock_post.side_effect = post_responses
                seed.seed_mattermost()  # must not raise

        team_create_calls = [call for call in mock_post.call_args_list if str(call.args[0]).endswith("/teams")]
        self.assertEqual(team_create_calls, [])
        # The team-membership call must still target the existing team's id.
        member_calls = [call for call in mock_post.call_args_list if "team-existing-id/members" in str(call.args[0])]
        self.assertEqual(len(member_calls), 1)

    def test_existing_public_channel_is_reused_not_recreated(self):
        def get_side_effect(url, *a, **k):
            if "/channels/name/chan1" in str(url):
                return _resp(200, {"id": "chan-public-existing-id"})
            return _not_found()

        post_responses = [
            _resp(200, {}, token="admin-token-xyz"),
            _resp(201, {"id": "userA-id-111"}),
            _resp(201, {"id": "team-id-222"}),
            _resp(201, {}),
            _resp(201, {}),  # add A to public channel
            _resp(201, {"id": "post-id-444"}),
            _resp(201, {"id": "userB-id-555"}),
            _resp(201, {"id": "chan-private-id-666"}),
            _resp(201, {}),
            _resp(201, {"id": "post-id-777"}),
            _resp(201, {"id": "hook-id-888"}),
        ]

        with patch("requests.Session.get", side_effect=get_side_effect):
            with patch("requests.Session.post") as mock_post:
                mock_post.side_effect = post_responses
                seed.seed_mattermost()  # must not raise

        channel_create_calls = [call for call in mock_post.call_args_list if str(call.args[0]).endswith("/channels")]
        # Only the private IDOR channel still gets created via POST.
        self.assertEqual(len(channel_create_calls), 1)
        self.assertEqual(channel_create_calls[0].kwargs.get("json", {}).get("type"), "P")

    def test_a_second_run_against_fully_existing_data_does_not_raise(self):
        """The actual bug this fixes: every resource already exists (a
        second run with no fresh reset in between) - previously this
        crashed on the very first POST /users call (a 400 "email already
        exists" style error, surfaced here via raise_for_status())."""

        def get_side_effect(url, *a, **k):
            url = str(url)
            if url.endswith("/users/username/usera"):
                return _resp(200, {"id": "userA-existing-id"})
            if url.endswith("/users/username/userb"):
                return _resp(200, {"id": "userB-existing-id"})
            if url.endswith("/teams/name/team1"):
                return _resp(200, {"id": "team-existing-id"})
            if "/channels/name/chan1" in url:
                return _resp(200, {"id": "chan-public-existing-id"})
            if "/channels/name/chan-idor-private" in url:
                return _resp(200, {"id": "chan-private-existing-id"})
            if url.endswith("/hooks/incoming?team_id=team-existing-id") or url.endswith("/hooks/incoming"):
                return _resp(
                    200,
                    [
                        {
                            "id": "hook-existing-id",
                            "display_name": seed.IDOR_PROBE_WEBHOOK_MARKER,
                            "user_id": "userA-existing-id",
                        }
                    ],
                )
            return _not_found()

        # Only membership-adds and the two posts still happen via POST -
        # every creation step was skipped by get-or-create.
        post_responses = [
            _resp(200, {}, token="admin-token-xyz"),  # admin login
            _resp(201, {}),  # add A to team
            _resp(201, {}),  # add A to public channel
            _resp(201, {"id": "post-id-444"}),  # post fictitious message
            _resp(201, {}),  # add A to private channel
            _resp(201, {"id": "post-id-777"}),  # post marker message
        ]

        with patch("requests.Session.get", side_effect=get_side_effect):
            with patch("requests.Session.post") as mock_post:
                mock_post.side_effect = post_responses
                seed.seed_mattermost()  # must not raise

        user_creates = [c for c in mock_post.call_args_list if str(c.args[0]).endswith("/users")]
        team_creates = [c for c in mock_post.call_args_list if str(c.args[0]).endswith("/teams")]
        channel_creates = [c for c in mock_post.call_args_list if str(c.args[0]).endswith("/channels")]
        webhook_creates = [c for c in mock_post.call_args_list if str(c.args[0]).endswith("/hooks/incoming")]
        self.assertEqual(user_creates, [])
        self.assertEqual(team_creates, [])
        self.assertEqual(channel_creates, [])
        self.assertEqual(webhook_creates, [])

        with open(idor_seed_path("mattermost"), encoding="utf-8") as f:
            data = json.load(f)
        self.assertEqual(data["user_id"], "userA-existing-id")
        self.assertEqual(data["channel_id"], "chan-private-existing-id")
        self.assertEqual(data["hook_id"], "hook-existing-id")

    def test_existing_webhook_with_a_different_owner_is_not_reused(self):
        """A webhook matching the marker display_name but owned by someone
        else (unlikely, but the lookup matches on display_name - a real
        deployment could have an unrelated hook with the same display_name)
        must not be mistaken for this probe's own hook."""

        def get_side_effect(url, *a, **k):
            url = str(url)
            if url.endswith("/hooks/incoming") or "team_id=" in url:
                return _resp(
                    200,
                    [
                        {
                            "id": "unrelated-hook-id",
                            "display_name": seed.IDOR_PROBE_WEBHOOK_MARKER,
                            "user_id": "someone-else",
                        }
                    ],
                )
            return _not_found()

        post_responses = [
            _resp(200, {}, token="admin-token-xyz"),
            _resp(201, {"id": "userA-id-111"}),
            _resp(201, {"id": "team-id-222"}),
            _resp(201, {}),
            _resp(201, {"id": "chan-public-id-333"}),
            _resp(201, {}),
            _resp(201, {"id": "post-id-444"}),
            _resp(201, {"id": "userB-id-555"}),
            _resp(201, {"id": "chan-private-id-666"}),
            _resp(201, {}),
            _resp(201, {"id": "post-id-777"}),
            _resp(201, {"id": "hook-id-new"}),
        ]

        with patch("requests.Session.get", side_effect=get_side_effect):
            with patch("requests.Session.post") as mock_post:
                mock_post.side_effect = post_responses
                seed.seed_mattermost()

        webhook_creates = [c for c in mock_post.call_args_list if str(c.args[0]).endswith("/hooks/incoming")]
        self.assertEqual(len(webhook_creates), 1)

        with open(idor_seed_path("mattermost"), encoding="utf-8") as f:
            data = json.load(f)
        self.assertEqual(data["hook_id"], "hook-id-new")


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
        with patch("requests.Session.get", side_effect=_not_found):
            with patch("requests.Session.post") as mock_post:
                mock_post.side_effect = self.responses
                seed.seed_mattermost()  # must not raise

        # Only steps 1-7 happened - nothing tried to create account B or the
        # private channel.
        self.assertEqual(mock_post.call_count, 7)
        self.assertFalse(os.path.exists(idor_seed_path("mattermost")))


if __name__ == "__main__":
    unittest.main()
