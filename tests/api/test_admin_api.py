import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager

import pytest
from sqlalchemy import text

from duckets.auth.directory import LastAdmin, UnknownUser
from duckets.households.errors import HouseholdBusy
from duckets.services.people_access import (
    accept_admin_invite,
    delete_account,
    read_admin_invite,
    set_admin,
)
from tests.api.conftest import _signed_client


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


def test_admin_promotion_compensates_partial_household_trust(
    api_app,
    api_client,
    admin_user_id,
    household_id,
    monkeypatch,
):
    second_id = api_app.state.households.create(
        "Second trusted household",
        creator=admin_user_id,
        admins=[admin_user_id],
    )
    third_id = api_app.state.households.create(
        "Third trusted household",
        creator=admin_user_id,
        admins=[admin_user_id],
    )
    target_id = api_app.state.directory.create_user("promotion@example.test", "Promotion")
    first_household = api_app.state.households.open(household_id)
    with first_household.factory() as session:
        session.execute(
            text(
                """
                INSERT INTO install_admin (user_id, added_at)
                VALUES (:user_id, '2026-12-20')
                """
            ),
            {"user_id": target_id},
        )
        session.commit()
    third_household = api_app.state.households.open(third_id)
    original_factory = third_household.factory
    failed = False

    @contextmanager
    def fail_commit_once():
        with original_factory() as session:
            original_commit = session.commit

            def commit():
                nonlocal failed
                if not failed:
                    failed = True
                    raise HouseholdBusy("synthetic promotion failure")
                original_commit()

            monkeypatch.setattr(session, "commit", commit)
            yield session

    monkeypatch.setattr(third_household, "factory", fail_commit_once)
    refused = api_client.patch(
        f"/api/admin/users/{target_id}",
        json={"admin": True},
    )
    assert refused.status_code == 503
    assert api_app.state.directory.get(target_id).is_admin is False
    for current_id, expected in (
        (household_id, True),
        (second_id, False),
        (third_id, False),
    ):
        household = api_app.state.households.open(current_id)
        with household.factory() as session:
            assert (
                session.execute(
                    text("SELECT 1 FROM install_admin WHERE user_id = :user_id"),
                    {"user_id": target_id},
                ).first()
                is not None
            ) is expected

    accepted = api_client.patch(
        f"/api/admin/users/{target_id}",
        json={"admin": True},
    )
    assert accepted.status_code == 200


def test_admin_invite_compensates_partial_household_trust(
    api_app,
    api_client,
    anon_client,
    admin_user_id,
    household_id,
    monkeypatch,
):
    for name in ("Second invite household", "Third invite household"):
        api_app.state.households.create(
            name,
            creator=admin_user_id,
            admins=[admin_user_id],
        )
    invited = api_client.post(
        "/api/admin/invites",
        json={"email": "admin-retry@example.test", "admin": True},
    )
    token = invited.json()["link"].removeprefix("/invite/")
    third_household = api_app.state.households.open(api_app.state.households.ids()[-1])
    original_factory = third_household.factory
    original_create = api_app.state.directory.create_user
    created_ids = []
    failed = False

    def record_created(*args, **kwargs):
        user_id = original_create(*args, **kwargs)
        created_ids.append(user_id)
        return user_id

    @contextmanager
    def fail_commit_once():
        with original_factory() as session:
            original_commit = session.commit

            def commit():
                nonlocal failed
                if not failed:
                    failed = True
                    raise HouseholdBusy("synthetic Admin invite failure")
                original_commit()

            monkeypatch.setattr(session, "commit", commit)
            yield session

    monkeypatch.setattr(api_app.state.directory, "create_user", record_created)
    monkeypatch.setattr(third_household, "factory", fail_commit_once)
    first = anon_client.post(
        f"/api/auth/invite/{token}",
        json={
            "display_name": "Admin Retry",
            "password": "Admin-retry-secret-8472!",
        },
    )
    assert first.status_code == 503
    assert len(created_ids) == 1
    assert api_app.state.directory.get(created_ids[0]) is None
    assert anon_client.get(f"/api/auth/invite/{token}").status_code == 200
    for current_id in api_app.state.households.ids():
        household = api_app.state.households.open(current_id)
        with household.factory() as session:
            assert (
                session.execute(
                    text("SELECT 1 FROM install_admin WHERE user_id = :user_id"),
                    {"user_id": created_ids[0]},
                ).first()
                is None
            )

    second = anon_client.post(
        f"/api/auth/invite/{token}",
        json={
            "display_name": "Admin Retry",
            "password": "Admin-retry-secret-8472!",
        },
    )
    assert second.status_code == 201


def test_admin_invite_rejects_an_account_update_that_matches_no_user(
    api_app,
    api_client,
    household_id,
    monkeypatch,
):
    target_id = api_app.state.directory.create_user(
        "admin-race@example.test",
        "Admin Race",
    )
    invited = api_client.post(
        "/api/admin/invites",
        json={"email": "admin-race@example.test", "admin": True},
    )
    token = invited.json()["link"].removeprefix("/invite/")
    original_find = api_app.state.directory.find
    original_delete = api_app.state.directory.delete_user
    deleted = False

    def find_then_delete(email):
        nonlocal deleted
        user = original_find(email)
        if user is not None and user.id == target_id and not deleted:
            original_delete(target_id)
            deleted = True
        return user

    monkeypatch.setattr(api_app.state.directory, "find", find_then_delete)

    with pytest.raises(UnknownUser):
        accept_admin_invite(
            api_app.state.households,
            api_app.state.directory,
            token,
            signed_user_id=target_id,
            display_name=None,
            password_hash=None,
        )

    assert api_app.state.directory.get(target_id) is None
    assert read_admin_invite(api_app.state.directory, token).email == "admin-race@example.test"
    household = api_app.state.households.open(household_id)
    with household.factory() as session:
        assert (
            session.execute(
                text("SELECT 1 FROM install_admin WHERE user_id = :user_id"),
                {"user_id": target_id},
            ).first()
            is None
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


def test_admin_account_delete_requires_trust_in_every_target_household(
    api_app,
    api_client,
    client_as,
    admin_user_id,
    household_id,
):
    target = client_as("member")
    second_id = api_app.state.households.create(
        "Second deletion authority household",
        creator=admin_user_id,
        admins=[admin_user_id],
    )
    backup_id = api_app.state.directory.create_user("delete-backup@example.test", "Backup")
    set_admin(
        api_app.state.households,
        api_app.state.directory,
        approver=admin_user_id,
        user_id=backup_id,
        value=True,
    )
    api_app.state.directory.add_household(target.user_id, second_id)
    second = api_app.state.households.open(second_id)
    with second.factory() as session:
        session.execute(
            text(
                """
                INSERT INTO membership (user_id, role, viewer_until, created_at)
                VALUES (:user_id, 'member', NULL, '2026-12-20T00:00:00+00:00')
                """
            ),
            {"user_id": target.user_id},
        )
        session.execute(
            text("DELETE FROM install_admin WHERE user_id = :user_id"),
            {"user_id": admin_user_id},
        )
        session.commit()

    response = api_client.delete(f"/api/admin/users/{target.user_id}")

    assert response.status_code == 403
    assert response.json()["error"]["code"] == "not_allowed"
    assert api_app.state.directory.get(target.user_id) is not None
    assert api_app.state.directory.household_ids(target.user_id) == sorted(
        [household_id, second_id]
    )
    for current_id in (household_id, second_id):
        household = api_app.state.households.open(current_id)
        with household.factory() as session:
            assert (
                session.execute(
                    text("SELECT 1 FROM membership WHERE user_id = :user_id"),
                    {"user_id": target.user_id},
                ).first()
                is not None
            )


def test_admin_account_delete_refuses_untrusted_admin_for_owner_target(
    api_app,
    client_as,
    hh,
    household_id,
):
    target = client_as("owner")
    issuer_id = api_app.state.directory.create_user(
        "untrusted-delete@example.test",
        "Untrusted Delete",
    )
    api_app.state.directory.set_admin(issuer_id, True)
    issuer = _signed_client(api_app, issuer_id)
    try:
        response = issuer.delete(f"/api/admin/users/{target.user_id}")
    finally:
        issuer.close()

    assert response.status_code == 403
    assert response.json()["error"]["code"] == "not_allowed"
    assert api_app.state.directory.get(target.user_id) is not None
    assert api_app.state.directory.household_ids(target.user_id) == [household_id]
    household = api_app.state.households.open(hh.rsplit("/", 1)[1])
    with household.factory() as session:
        assert (
            session.execute(
                text("SELECT role FROM membership WHERE user_id = :user_id"),
                {"user_id": target.user_id},
            ).scalar_one()
            == "owner"
        )


def test_admin_account_delete_does_not_hold_install_write_while_waiting_for_household(
    api_app,
    api_client,
    client_as,
    hh,
    monkeypatch,
):
    target = client_as("member")
    household = api_app.state.households.open(hh.rsplit("/", 1)[1])
    original_writing = household.writing
    attempted = threading.Event()

    @contextmanager
    def observe_wait(*args, **kwargs):
        attempted.set()
        with original_writing(*args, **kwargs):
            yield

    pool = ThreadPoolExecutor(max_workers=1)
    try:
        with household.writing():
            monkeypatch.setattr(household, "writing", observe_wait)
            future = pool.submit(api_client.delete, f"/api/admin/users/{target.user_id}")
            assert attempted.wait(2)
            concurrent_id = api_app.state.directory.create_user(
                "concurrent-directory@example.test",
                "Concurrent Directory",
            )

        assert future.result(timeout=3).status_code == 204
        assert api_app.state.directory.get(concurrent_id) is not None
        assert api_app.state.directory.get(target.user_id) is None
    finally:
        pool.shutdown()


def test_admin_account_delete_retries_a_storage_failure(
    api_app,
    api_client,
    client_as,
    admin_user_id,
    household_id,
    hh,
    monkeypatch,
):
    target = client_as("member")
    second_id = api_app.state.households.create(
        "Second deletion household",
        creator=admin_user_id,
        admins=[admin_user_id],
    )
    api_app.state.directory.add_household(target.user_id, second_id)
    second_household = api_app.state.households.open(second_id)
    with second_household.factory() as session:
        session.execute(
            text(
                """
                INSERT INTO membership (user_id, role, viewer_until, created_at)
                VALUES (:user_id, 'member', NULL, '2026-12-20')
                """
            ),
            {"user_id": target.user_id},
        )
        session.commit()
    original_factory = second_household.factory
    failed = False

    @contextmanager
    def fail_commit_once():
        with original_factory() as session:
            original_commit = session.commit

            def commit():
                nonlocal failed
                if not failed:
                    failed = True
                    raise OSError("synthetic household storage failure")
                original_commit()

            monkeypatch.setattr(session, "commit", commit)
            yield session

    monkeypatch.setattr(second_household, "factory", fail_commit_once)
    first = api_client.delete(f"/api/admin/users/{target.user_id}")
    assert first.status_code == 503
    assert first.json()["error"]["code"] == "household_unavailable"
    assert api_app.state.directory.get(target.user_id) is not None
    assert api_app.state.directory.household_ids(target.user_id) == sorted(
        [household_id, second_id]
    )

    second = api_client.delete(f"/api/admin/users/{target.user_id}")
    assert second.status_code == 204
    assert api_app.state.directory.get(target.user_id) is None


def test_demoting_the_households_last_trusted_admin_is_refused(
    api_app,
    api_client,
    admin_user_id,
    household_id,
    hh,
):
    target_id = api_app.state.directory.create_user("sole-trust@example.test", "Sole Trust")
    set_admin(
        api_app.state.households,
        api_app.state.directory,
        approver=admin_user_id,
        user_id=target_id,
        value=True,
    )
    removed = api_client.delete(f"{hh}/access/users/{admin_user_id}")
    assert removed.status_code == 204

    refused = api_client.patch(
        f"/api/admin/users/{target_id}",
        json={"admin": False},
    )
    assert refused.status_code == 409
    assert refused.json()["error"]["code"] == "last_admin"
    assert api_app.state.directory.get(target_id).is_admin is True


def test_admin_account_delete_keeps_a_households_last_trusted_admin(
    api_app,
    api_client,
    admin_user_id,
    hh,
):
    target_id = api_app.state.directory.create_user(
        "delete-trust@example.test",
        "Delete Trust",
    )
    set_admin(
        api_app.state.households,
        api_app.state.directory,
        approver=admin_user_id,
        user_id=target_id,
        value=True,
    )
    removed = api_client.delete(f"{hh}/access/users/{admin_user_id}")
    assert removed.status_code == 204

    response = api_client.delete(f"/api/admin/users/{target_id}")
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "not_allowed"
    assert api_app.state.directory.get(target_id) is not None
    with pytest.raises(LastAdmin):
        delete_account(
            api_app.state.households,
            api_app.state.directory,
            approver=target_id,
            user_id=target_id,
        )


def test_admin_account_delete_preflights_last_trust_in_every_household(
    api_app,
    api_client,
    admin_user_id,
    household_id,
    hh,
):
    target_id = api_app.state.directory.create_user(
        "preflight-trust@example.test",
        "Preflight Trust",
    )
    set_admin(
        api_app.state.households,
        api_app.state.directory,
        approver=admin_user_id,
        user_id=target_id,
        value=True,
    )
    second_id = api_app.state.households.create(
        "Sole trust household",
        creator=admin_user_id,
        admins=[admin_user_id],
    )
    set_admin(
        api_app.state.households,
        api_app.state.directory,
        approver=admin_user_id,
        user_id=target_id,
        value=True,
    )
    removed = api_client.delete(f"/api/households/{second_id}/access/users/{admin_user_id}")
    assert removed.status_code == 204

    response = api_client.delete(f"/api/admin/users/{target_id}")

    assert response.status_code == 403
    assert response.json()["error"]["code"] == "not_allowed"
    with pytest.raises(LastAdmin):
        delete_account(
            api_app.state.households,
            api_app.state.directory,
            approver=target_id,
            user_id=target_id,
        )
    for current_id in (household_id, second_id):
        household = api_app.state.households.open(current_id)
        with household.factory() as session:
            assert (
                session.execute(
                    text("SELECT 1 FROM install_admin WHERE user_id = :user_id"),
                    {"user_id": target_id},
                ).first()
                is not None
            )


def test_admin_cannot_reset_their_own_sign_in(api_client, admin_user_id):
    response = api_client.post(f"/api/admin/users/{admin_user_id}/reset")
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "use_recovery"
