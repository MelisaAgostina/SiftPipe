import json
import os

import requests
from dotenv import load_dotenv

from blocks.targets import idor_seed_path

load_dotenv()

BASE_URL = f"{os.getenv('MM_URL', 'http://localhost:8065')}/api/v4"
ADMIN_EMAIL = os.getenv("MM_ADMIN_EMAIL", "test@mail.com")
ADMIN_PASS = os.getenv("MM_ADMIN_PASS")  # never hardcode this


def _require_env(name):
    """Identifiers and credentials come from .env (or SSM on the deployed box), never
    from this file: B4/B7 log in with these same variables, so seeding and logging in
    can't drift apart (found live 2026-09-23: a hardcoded seed email differed from the
    box's MM_USERNAME, and B4's login failed with a bare timeout)."""
    value = os.getenv(name)
    if not value:
        raise RuntimeError(f"[seed] {name} is not set - it defines the seeded account/team/channel.")
    return value


# Datos ficticios a inyectar: identifiers/credentials from the environment,
# purely fictitious sample content (names, display labels, post text) stays here.
def _seed_data():
    new_user = {
        "email": _require_env("MM_USERNAME"),
        "username": _require_env("MM_SEED_USERNAME"),
        "password": _require_env("MM_PASSWORD"),
        "first_name": "Usuario",
        "last_name": "Prueba",
    }
    new_team = {
        "name": _require_env("MM_TEAM"),
        "display_name": "Equipo Tesina",
        "type": "O",  # O = Open (public)
    }
    new_channel = {"name": _require_env("MM_CHANNEL"), "display_name": "Canal de Análisis", "type": "O"}
    return new_user, new_team, new_channel


def _idor_env():
    """
    (email, username, password, channel_name) for account B / the private
    IDOR-probe channel - or None if any of the four MM_IDOR_* vars is unset.

    Deliberately read via plain os.getenv(), not _require_env() like every
    var above: these four are optional. Requiring them unconditionally
    would break ordinary seeding on every .env that predates this feature -
    seed_mattermost() would fail entirely (account A/team/channel never
    created either) over a part of the setup that has nothing to do with
    them. This follows the same "no seed data means a no-op, not a crash"
    rule the reading side already follows (idor_probe.load_idor_seed() /
    run_idor_probe() treat a missing seed file as inconclusive, never an
    error) - this is that rule's writing-side half.
    """
    email = os.getenv("MM_IDOR_B_EMAIL")
    username = os.getenv("MM_IDOR_B_USERNAME")
    password = os.getenv("MM_IDOR_B_PASSWORD")
    channel = os.getenv("MM_IDOR_CHANNEL")
    if not (email and username and password and channel):
        return None
    return email, username, password, channel


def _get_or_create_user(session, headers, user_payload):
    """
    Reuses an existing account instead of crashing on it - the actual bug
    carried unfixed since session #1 ("seed.py non-idempotency"): POST
    /users rejects a duplicate email/username outright (a real
    unique-constraint violation), so running this script twice against data
    a previous run already created used to abort on account A's own
    creation, before anything else ever ran. Looked up by username
    (GET /users/username/{username}), Mattermost's own direct lookup for
    this - username, not email, because that's the uniqueness key this
    project's seed data is actually keyed on everywhere else (MM_SEED_USERNAME).
    """
    existing = session.get(f"{BASE_URL}/users/username/{user_payload['username']}", headers=headers)
    if existing.status_code == 200:
        return existing.json()["id"]
    created = session.post(f"{BASE_URL}/users", json=user_payload, headers=headers)
    created.raise_for_status()
    return created.json()["id"]


def _get_or_create_team(session, headers, team_payload):
    """Same idempotency fix as _get_or_create_user(), for POST /teams."""
    existing = session.get(f"{BASE_URL}/teams/name/{team_payload['name']}", headers=headers)
    if existing.status_code == 200:
        return existing.json()["id"]
    created = session.post(f"{BASE_URL}/teams", json=team_payload, headers=headers)
    created.raise_for_status()
    return created.json()["id"]


def _get_or_create_channel(session, headers, team_id, channel_payload):
    """Same idempotency fix as _get_or_create_user(), for POST /channels.
    channel_payload is given team_id here (not mutated by the caller first)
    so a cache hit never needs it at all."""
    name = channel_payload["name"]
    existing = session.get(f"{BASE_URL}/teams/{team_id}/channels/name/{name}", headers=headers)
    if existing.status_code == 200:
        return existing.json()["id"]
    created = session.post(f"{BASE_URL}/channels", json={**channel_payload, "team_id": team_id}, headers=headers)
    created.raise_for_status()
    return created.json()["id"]


def _get_or_create_webhook(session, headers, team_id, channel_id, owner_user_id, display_name):
    """
    Same idempotency goal as the three helpers above, but incoming webhooks
    have no name-based uniqueness constraint at all - calling POST
    /hooks/incoming twice never crashes, it just creates a second, orphaned
    webhook with the same display_name every run. Listed and matched by
    (display_name, owner) instead, so a second run reuses the one this
    script already created rather than accumulating duplicates indefinitely.
    A hit requires matching *both* fields: a real deployment could have an
    unrelated webhook that happens to share this display_name, and matching
    on name alone could silently reuse someone else's hook.
    """
    existing = session.get(f"{BASE_URL}/hooks/incoming", params={"team_id": team_id}, headers=headers)
    if existing.status_code == 200:
        for hook in existing.json():
            if hook.get("display_name") == display_name and hook.get("user_id") == owner_user_id:
                return hook["id"]
    created = session.post(
        f"{BASE_URL}/hooks/incoming",
        json={"channel_id": channel_id, "display_name": display_name, "user_id": owner_user_id},
        headers=headers,
    )
    created.raise_for_status()
    return created.json()["id"]


MESSAGE = "¡Hola! Este es un mensaje semilla inyectado por el orquestador Python."

# Fixed, distinctive marker posted into account A's private channel so B7's
# live IDOR probe can tell "I'm reading A's private post" apart from any
# other content a real deployment might already have in Mattermost.
IDOR_PROBE_MARKER = "siftpipe-idor-probe-marker"

# Same idea, for the second, independent IDOR probe (webhook.go) added
# alongside this const: a distinctive incoming-webhook display name so the
# live probe can tell "I'm reading A's webhook" apart from anything else
# already configured on a real deployment.
IDOR_PROBE_WEBHOOK_MARKER = "siftpipe-idor-probe-webhook-marker"


def seed_mattermost():
    NEW_USER, NEW_TEAM, NEW_CHANNEL = _seed_data()
    session = requests.Session()

    print("1. Autenticando como Admin...")
    login_res = session.post(f"{BASE_URL}/users/login", json={"login_id": ADMIN_EMAIL, "password": ADMIN_PASS})
    login_res.raise_for_status()
    token = login_res.headers.get("Token")
    headers = {"Authorization": f"Bearer {token}"}

    print("2. Creando usuario no-admin...")
    user_id = _get_or_create_user(session, headers, NEW_USER)

    print("3. Creando equipo de prueba...")
    team_id = _get_or_create_team(session, headers, NEW_TEAM)

    # Membership-add and post-create never needed the get-or-create fix:
    # confirmed directly against Mattermost's own source (app/teams/teams.go,
    # app/channel.go's addUserToChannel) that re-adding an existing member is
    # already a no-op there, not an error - and creating a post never
    # conflicts on duplicate content. Unlike user/team/channel creation,
    # these are safe to call again exactly as they always were.
    print("4. Vinculando usuario al equipo...")
    member_res = session.post(
        f"{BASE_URL}/teams/{team_id}/members", json={"team_id": team_id, "user_id": user_id}, headers=headers
    )
    member_res.raise_for_status()

    print("5. Creando canal...")
    channel_id = _get_or_create_channel(session, headers, team_id, NEW_CHANNEL)

    print("6. Vinculando usuario al canal...")
    channel_member_res = session.post(
        f"{BASE_URL}/channels/{channel_id}/members", json={"user_id": user_id}, headers=headers
    )
    channel_member_res.raise_for_status()

    print("7. Publicando post ficticio...")
    post_data = {"channel_id": channel_id, "message": MESSAGE}
    post_res = session.post(f"{BASE_URL}/posts", json=post_data, headers=headers)
    post_res.raise_for_status()

    idor_env = _idor_env()
    if idor_env is None:
        print(
            "[seed] Skipping the IDOR-probe setup (account B / private channel / marker post): "
            "MM_IDOR_B_EMAIL / MM_IDOR_B_USERNAME / MM_IDOR_B_PASSWORD / MM_IDOR_CHANNEL are not all "
            "set, so there's nothing for the probe to use - this is optional, not an error."
        )
        print("Seed script finished successfully. Environment ready for Playwright.")
        return

    email_b, username_b, password_b, idor_channel_name = idor_env
    new_user_b = {
        "email": email_b,
        "username": username_b,
        "password": password_b,
        "first_name": "Usuario",
        "last_name": "Prueba B",
    }
    new_idor_channel = {
        "name": idor_channel_name,
        "display_name": "Canal Privado IDOR",
        "type": "P",  # P = Private - account B is deliberately never added here
    }

    print("8. Creando segunda cuenta (usuario B) para la prueba IDOR...")
    _get_or_create_user(session, headers, new_user_b)

    print("9. Creando canal privado de A para la prueba IDOR...")
    idor_channel_id = _get_or_create_channel(session, headers, team_id, new_idor_channel)

    print("10. Vinculando únicamente al usuario A al canal privado...")
    idor_channel_member_res = session.post(
        f"{BASE_URL}/channels/{idor_channel_id}/members", json={"user_id": user_id}, headers=headers
    )
    idor_channel_member_res.raise_for_status()

    print("11. Publicando el mensaje marcador en el canal privado...")
    idor_post_data = {"channel_id": idor_channel_id, "message": IDOR_PROBE_MARKER}
    idor_post_res = session.post(f"{BASE_URL}/posts", json=idor_post_data, headers=headers)
    idor_post_res.raise_for_status()

    seed_data = {"user_id": user_id, "channel_id": idor_channel_id, "post_text": IDOR_PROBE_MARKER}

    # Second, independent IDOR-probe target (api4/webhook.go's
    # getIncomingHook): an incoming webhook owned by account A, in the
    # ordinary public channel (not the private one above - this finding's
    # own ownership check doesn't depend on channel membership). Created by
    # the admin session with user_id set to account A's id, so account A
    # "owns" it (api4/webhook.go's createIncomingHook lets the creating
    # session hand ownership to another user id, which a System Admin
    # session is always permitted to do) without account A needing any
    # webhook-management permission of its own.
    #
    # Deliberately optional and separately-failing: a box with
    # EnableIncomingWebhooks=false (or any other reason this specific call
    # fails) must not abort the rest of seeding - it just means this run's
    # idor_seed.json has no hook_id/webhook_marker, so B5's
    # "mattermost_incoming_webhook" IDOR-probe spec has nothing to build
    # from this run (treated the same as "setup hasn't run for this
    # candidate", not an error) - the post.go probe above is unaffected.
    print("12. Creando un incoming webhook propiedad de la cuenta A para la segunda prueba IDOR...")
    try:
        seed_data["hook_id"] = _get_or_create_webhook(
            session, headers, team_id, channel_id, user_id, IDOR_PROBE_WEBHOOK_MARKER
        )
        seed_data["webhook_marker"] = IDOR_PROBE_WEBHOOK_MARKER
    except requests.RequestException as e:
        print(f"[seed] Omitiendo la segunda prueba IDOR (incoming webhook) - no bloqueante: {e}")

    seed_path = idor_seed_path("mattermost")
    os.makedirs(os.path.dirname(seed_path), exist_ok=True)
    with open(seed_path, "w", encoding="utf-8") as f:
        json.dump(seed_data, f)

    print("Seed script finished successfully. Environment ready for Playwright.")


if __name__ == "__main__":
    seed_mattermost()
