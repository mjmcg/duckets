import pytest
from sqlalchemy import text

from duckets.auth.directory import DatabaseBusy
from duckets.services.people_access import set_admin


def test_only_admin_creates_household(api_app, api_client, client_as, admin_user_id):
    member = client_as("member")
    assert member.post("/api/households", json={"name": "Refused household"}).status_code == 403

    created = api_client.post("/api/households", json={"name": "Admin household"})
    assert created.status_code == 201
    household_id = created.json()["id"]
    household = api_app.state.households.open(household_id)
    with household.factory() as session:
        assert (
            session.execute(
                text("SELECT user_id FROM install_admin WHERE user_id = :user_id"),
                {"user_id": admin_user_id},
            ).scalar_one()
            == admin_user_id
        )


def test_new_household_does_not_copy_a_directory_nonadmin_row(
    api_app,
    api_client,
    household_id,
    admin_user_id,
):
    stale_id = api_app.state.directory.create_user("stale@example.test", "Stale Admin")
    household = api_app.state.households.open(household_id)
    with household.factory() as session:
        session.execute(
            text(
                """
                INSERT INTO install_admin (user_id, added_at)
                VALUES (:user_id, '2026-12-20')
                """
            ),
            {"user_id": stale_id},
        )
        session.commit()

    created = api_client.post("/api/households", json={"name": "Trusted Admins"})
    assert created.status_code == 201
    new_household = api_app.state.households.open(created.json()["id"])
    with new_household.factory() as session:
        admin_ids = {
            row[0] for row in session.execute(text("SELECT user_id FROM install_admin")).all()
        }
    assert admin_ids == {admin_user_id}


def test_admin_cannot_delete_self(api_client, admin_user_id):
    response = api_client.delete(f"/api/admin/users/{admin_user_id}")
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "cannot_delete_self"


def test_last_admin_kept(api_client, admin_user_id):
    response = api_client.patch(
        f"/api/admin/users/{admin_user_id}",
        json={"admin": False},
    )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "last_admin"


def test_admin_user_list_carries_email_and_households(api_app, api_client, household_id):
    user_id = api_app.state.directory.create_user("member@example.test", "Member")
    api_app.state.directory.add_household(user_id, household_id)

    response = api_client.get("/api/admin/users")
    assert response.status_code == 200
    by_id = {user["id"]: user for user in response.json()["users"]}
    assert by_id[user_id] == {
        "id": user_id,
        "email": "member@example.test",
        "display_name": "Member",
        "is_admin": False,
        "households": [household_id],
    }


def test_admin_invite_creates_admin_in_trusted_households(
    api_app,
    api_client,
    anon_client,
    household_id,
):
    invited = api_client.post(
        "/api/admin/invites",
        json={"email": "new-admin@example.test", "admin": True},
    )
    assert invited.status_code == 201
    token = invited.json()["link"].removeprefix("/invite/")
    assert token.startswith("admin.")

    assert anon_client.get(f"/api/auth/invite/{token}").json() == {
        "household_name": None,
        "email": "new-admin@example.test",
        "role": "admin",
    }
    accepted = anon_client.post(
        f"/api/auth/invite/{token}",
        json={
            "display_name": "New Admin",
            "password": "Admin-invite-secret-8472!",
        },
    )
    assert accepted.status_code == 201
    user = api_app.state.directory.find("new-admin@example.test")
    assert user is not None and user.is_admin
    household = api_app.state.households.open(household_id)
    with household.factory() as session:
        assert (
            session.execute(
                text("SELECT 1 FROM install_admin WHERE user_id = :user_id"),
                {"user_id": user.id},
            ).first()
            is not None
        )


def test_admin_account_delete_removes_every_link_and_session(
    api_app,
    api_client,
    client_as,
    household_id,
    hh,
):
    member = client_as("member")
    user_id = member.user_id
    assert member.get(f"{hh}/accounts").status_code == 200

    removed = api_client.delete(f"/api/admin/users/{user_id}")
    assert removed.status_code == 204
    assert api_app.state.directory.get(user_id) is None
    assert api_app.state.directory.household_ids(user_id) == []
    assert member.get("/api/auth/me").status_code == 401
    household = api_app.state.households.open(household_id)
    with household.factory() as session:
        assert (
            session.execute(
                text("SELECT 1 FROM membership WHERE user_id = :user_id"),
                {"user_id": user_id},
            ).first()
            is None
        )
        assert (
            session.execute(
                text("SELECT 1 FROM install_admin WHERE user_id = :user_id"),
                {"user_id": user_id},
            ).first()
            is None
        )


def test_admin_account_delete_holds_the_last_admin_check(
    api_app,
    api_client,
    admin_user_id,
    household_id,
    monkeypatch,
):
    target_id = api_app.state.directory.create_user(
        "delete-race@example.test",
        "Delete Race",
    )
    set_admin(
        api_app.state.households,
        api_app.state.directory,
        approver=admin_user_id,
        user_id=target_id,
        value=True,
    )
    original_open = api_app.state.households.open
    probed = False

    def probe_before_open(household_id):
        nonlocal probed
        if not probed:
            probed = True
            with pytest.raises(DatabaseBusy):
                api_app.state.directory.set_admin(admin_user_id, False)
        return original_open(household_id)

    monkeypatch.setattr(api_app.state.households, "open", probe_before_open)
    response = api_client.delete(f"/api/admin/users/{target_id}")

    assert response.status_code == 204
    assert probed is True
    assert api_app.state.directory.get(target_id) is None
    assert api_app.state.directory.get(admin_user_id).is_admin is True


def test_admin_cannot_reset_their_own_sign_in(api_client, admin_user_id):
    response = api_client.post(f"/api/admin/users/{admin_user_id}/reset")
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "use_recovery"
