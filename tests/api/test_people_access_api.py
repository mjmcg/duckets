from datetime import UTC, datetime, timedelta

from sqlalchemy import text

from duckets.services.people_access import set_admin
from tests.api.conftest import _signed_client


def test_member_cannot_do_owner_things(client_as, hh):
    response = client_as("member").post(
        f"{hh}/access/invites",
        json={"email": "new@example.test", "role": "member"},
    )
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "not_allowed"


def test_owner_cannot_change_an_owner(api_app, client_as, hh):
    acting_owner = client_as("owner")
    client_as("owner")
    target = api_app.state.directory.find("owner-2@example.test")
    assert target is not None

    response = acting_owner.patch(
        f"{hh}/access/users/{target.id}",
        json={"role": "member"},
    )
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "not_allowed"


def test_get_users_lists_people_and_trusted_admin(api_client, hh, admin_user_id):
    response = api_client.get(f"{hh}/access/users")
    assert response.status_code == 200
    assert response.json()["users"] == [
        {
            "id": admin_user_id,
            "display_name": "Admin",
            "role": "admin",
            "viewer_until": None,
        }
    ]


def test_invite_once_expires_and_matches_email(api_app, anon_client, client_as, hh):
    owner = client_as("owner")
    invited = owner.post(
        f"{hh}/access/invites",
        json={"email": "invited@example.test", "role": "member"},
    )
    assert invited.status_code == 201
    token = invited.json()["link"].removeprefix("/invite/")

    read = anon_client.get(f"/api/auth/invite/{token}")
    assert read.status_code == 200
    assert read.json() == {
        "household_name": "Example household",
        "email": "invited@example.test",
        "role": "member",
    }

    accepted = anon_client.post(
        f"/api/auth/invite/{token}",
        json={
            "display_name": "Invited Person",
            "password": "Invite-uncommon-secret-57391!",
        },
    )
    assert accepted.status_code == 201
    assert (
        anon_client.post(
            f"/api/auth/invite/{token}",
            json={
                "display_name": "Invited Again",
                "password": "Invite-uncommon-secret-8472!",
            },
        ).status_code
        == 404
    )

    mismatched = (
        owner.post(
            f"{hh}/access/invites",
            json={"email": "bound@example.test", "role": "member"},
        )
        .json()["link"]
        .removeprefix("/invite/")
    )
    wrong_session = client_as("member")
    assert (
        wrong_session.post(
            f"/api/auth/invite/{mismatched}",
            json={
                "display_name": "Wrong Session",
                "password": "Invite-uncommon-secret-57391!",
            },
        ).json()["error"]["code"]
        == "sign_in_first"
    )

    expired = (
        owner.post(
            f"{hh}/access/invites",
            json={"email": "expired@example.test", "role": "view_only"},
        )
        .json()["link"]
        .removeprefix("/invite/")
    )
    household_id, code = expired.split(".", 1)
    household = api_app.state.households.open(household_id)
    with household.factory() as session:
        session.execute(
            text(
                """
                UPDATE invite
                SET expires_at = :expired_at
                WHERE code_hash = :code_hash
                """
            ),
            {
                "expired_at": (datetime.now(UTC) - timedelta(seconds=1)).isoformat(),
                "code_hash": __import__("hashlib").sha256(code.encode()).hexdigest(),
            },
        )
        session.commit()
    assert anon_client.get(f"/api/auth/invite/{expired}").status_code == 404


def test_household_invite_refuses_an_untrusted_directory_admin(
    api_app,
    client_as,
    hh,
):
    admin_id = api_app.state.directory.create_user(
        "untrusted-admin@example.test",
        "Untrusted Admin",
    )
    api_app.state.directory.set_admin(admin_id, True)

    response = client_as("owner").post(
        f"{hh}/access/invites",
        json={"email": "untrusted-admin@example.test", "role": "member"},
    )

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "already_in_household"


def test_household_invite_rechecks_an_admin_promoted_after_creation(
    api_app,
    client_as,
    hh,
):
    owner = client_as("owner")
    invited = owner.post(
        f"{hh}/access/invites",
        json={"email": "promoted@example.test", "role": "member"},
    )
    token = invited.json()["link"].removeprefix("/invite/")
    user_id = api_app.state.directory.create_user(
        "promoted@example.test",
        "Promoted Admin",
    )
    api_app.state.directory.set_admin(user_id, True)
    client = _signed_client(api_app, user_id)
    try:
        response = client.post(f"/api/auth/invite/{token}", json={})
        assert response.status_code == 409
        assert response.json()["error"]["code"] == "already_in_household"
    finally:
        client.close()


def test_owner_invite_requires_its_creator_to_remain_an_admin(
    api_app,
    api_client,
    anon_client,
    household_id,
    admin_user_id,
):
    invited = api_client.post(
        f"/api/households/{household_id}/access/invites",
        json={"email": "owner-invite@example.test", "role": "owner"},
    )
    token = invited.json()["link"].removeprefix("/invite/")
    replacement_id = api_app.state.directory.create_user(
        "replacement@example.test",
        "Replacement Admin",
    )
    set_admin(
        api_app.state.households,
        api_app.state.directory,
        approver=admin_user_id,
        user_id=replacement_id,
        value=True,
    )
    household = api_app.state.households.open(household_id)
    with household.factory() as session:
        session.execute(
            text(
                """
                INSERT INTO membership (user_id, role, viewer_until, created_at)
                VALUES (:user_id, 'owner', NULL, '2026-12-20')
                """
            ),
            {"user_id": admin_user_id},
        )
        session.commit()
    set_admin(
        api_app.state.households,
        api_app.state.directory,
        approver=replacement_id,
        user_id=admin_user_id,
        value=False,
    )

    response = anon_client.post(
        f"/api/auth/invite/{token}",
        json={
            "display_name": "Invited Owner",
            "password": "Owner-invite-secret-8472!",
        },
    )

    assert response.status_code == 403
    assert response.json()["error"]["code"] == "not_allowed"
    assert api_app.state.directory.find("owner-invite@example.test") is None


def test_revocations_take_effect_next_request(
    api_app,
    client_as,
    hh,
):
    owner = client_as("owner")
    member = client_as("member")
    user_id = member.user_id

    removed = owner.delete(f"{hh}/access/users/{user_id}")
    assert removed.status_code == 204
    assert member.get(f"{hh}/accounts").status_code == 404
    assert user_id not in (api_app.state.directory.household_ids(user_id))


def test_owner_can_end_a_household_users_install_session(
    api_app,
    client_as,
    hh,
):
    owner = client_as("owner")
    member = client_as("member")
    user_id = member.user_id

    listed = owner.get(f"{hh}/access/users/{user_id}/sessions")
    assert listed.status_code == 200
    session_id = listed.json()["sessions"][0]["id"]
    ended = owner.delete(f"{hh}/access/sessions/{session_id}")
    assert ended.status_code == 204
    assert member.get("/api/auth/me").status_code == 401


def test_role_change_to_view_only_takes_effect_next_request(client_as, hh):
    owner = client_as("owner")
    member = client_as("member")
    changed = owner.patch(
        f"{hh}/access/users/{member.user_id}",
        json={"role": "view_only"},
    )
    assert changed.status_code == 200
    assert member.get(f"{hh}/accounts").status_code == 200
    assert (
        member.put(
            f"{hh}/settings/household",
            json={"time_zone": "Europe/London"},
        ).status_code
        == 403
    )


def test_invite_refuses_a_creator_removed_from_the_directory(
    api_app,
    anon_client,
    client_as,
    hh,
):
    owner = client_as("owner")
    invited = owner.post(
        f"{hh}/access/invites",
        json={"email": "orphaned-creator@example.test", "role": "member"},
    )
    token = invited.json()["link"].removeprefix("/invite/")
    api_app.state.directory.delete_user(owner.user_id)

    accepted = anon_client.post(
        f"/api/auth/invite/{token}",
        json={
            "display_name": "Invited Person",
            "password": "Invite-orphan-secret-57391!",
        },
    )
    assert accepted.status_code == 403
    assert accepted.json()["error"]["code"] == "not_allowed"


def test_view_only_invite_refuses_a_past_end_date_at_acceptance(
    api_app,
    anon_client,
    client_as,
    hh,
):
    owner = client_as("owner")
    invited = owner.post(
        f"{hh}/access/invites",
        json={
            "email": "past-viewer@example.test",
            "role": "view_only",
            "viewer_until": "2030-01-01",
        },
    )
    token = invited.json()["link"].removeprefix("/invite/")
    household_id, code = token.split(".", 1)
    household = api_app.state.households.open(household_id)
    with household.factory() as session:
        session.execute(
            text(
                """
                UPDATE invite
                SET viewer_until = '2000-01-01'
                WHERE code_hash = :code_hash
                """
            ),
            {"code_hash": __import__("hashlib").sha256(code.encode()).hexdigest()},
        )
        session.commit()

    accepted = anon_client.post(
        f"/api/auth/invite/{token}",
        json={
            "display_name": "Past Viewer",
            "password": "Invite-past-secret-57391!",
        },
    )
    assert accepted.status_code == 422
    assert accepted.json()["error"]["code"] == "invalid"


def test_owner_cannot_change_or_remove_self(client_as, hh):
    owner = client_as("owner")
    assert (
        owner.patch(
            f"{hh}/access/users/{owner.user_id}",
            json={"role": "member"},
        ).status_code
        == 403
    )
    assert owner.delete(f"{hh}/access/users/{owner.user_id}").status_code == 403
