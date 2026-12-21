import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import event, text

from duckets.auth.directory import LastAdmin, UnknownUser
from duckets.households.errors import HouseholdBusy, HouseholdUnavailable
from duckets.households.store import HouseholdListError
from duckets.services import people_access as people_access_service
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


def test_any_admin_can_revoke_an_admin_invite(
    api_app,
    api_client,
    anon_client,
    admin_user_id,
):
    invited = api_client.post(
        "/api/admin/invites",
        json={"email": "revoked-admin@example.test", "admin": True},
    )
    assert invited.status_code == 201
    invite_id = invited.json()["id"]
    token = invited.json()["link"].removeprefix("/invite/")
    other_id = api_app.state.directory.create_user("revoking-admin@example.test", "Revoking Admin")
    set_admin(
        api_app.state.households,
        api_app.state.directory,
        approver=admin_user_id,
        user_id=other_id,
        value=True,
    )
    other = _signed_client(api_app, other_id)
    try:
        revoked = other.delete(f"/api/admin/invites/{invite_id}")
        repeated = other.delete(f"/api/admin/invites/{invite_id}")
    finally:
        other.close()

    assert revoked.status_code == 204
    assert repeated.status_code == 404
    assert anon_client.get(f"/api/auth/invite/{token}").status_code == 404


def test_expired_admin_invite_cannot_be_revoked(api_app, api_client):
    invited = api_client.post(
        "/api/admin/invites",
        json={"email": "expired-admin@example.test", "admin": True},
    )
    invite_id = invited.json()["id"]
    with api_app.state.directory.transaction() as connection:
        connection.exec_driver_sql(
            "UPDATE admin_invite SET expires_at = '2000-01-01T00:00:00+00:00' WHERE id = ?",
            (invite_id,),
        )

    revoked = api_client.delete(f"/api/admin/invites/{invite_id}")

    assert revoked.status_code == 404


def test_admin_invite_revoke_rechecks_expiry_after_writer_wait(
    api_app,
    api_client,
    monkeypatch,
):
    invited = api_client.post(
        "/api/admin/invites",
        json={"email": "writer-wait-revoke@example.test", "admin": True},
    )
    invite_id = invited.json()["id"]
    expiry = datetime(2026, 12, 20, 12, 0, 1, tzinfo=UTC)
    before_expiry = expiry - timedelta(microseconds=1)
    with api_app.state.directory.transaction() as connection:
        connection.exec_driver_sql(
            "UPDATE admin_invite SET expires_at = ? WHERE id = ?",
            (
                expiry.isoformat(timespec="microseconds"),
                invite_id,
            ),
        )
    original_transaction = api_app.state.directory.transaction

    class ControlledClock:
        current = before_expiry

        @classmethod
        def now(cls, timezone=None):
            return cls.current.astimezone(timezone)

    @contextmanager
    def cross_expiry_after_writer():
        with original_transaction() as connection:
            ControlledClock.current = expiry
            yield connection

    monkeypatch.setattr(people_access_service, "datetime", ControlledClock)
    monkeypatch.setattr(
        api_app.state.directory,
        "transaction",
        cross_expiry_after_writer,
    )

    revoked = api_client.delete(f"/api/admin/invites/{invite_id}")

    assert revoked.status_code == 404


def test_admin_invite_revoke_refuses_non_admin(
    api_app,
    api_client,
    anon_client,
    client_as,
):
    invited = api_client.post(
        "/api/admin/invites",
        json={"email": "member-revoke@example.test", "admin": True},
    )
    invite_id = invited.json()["id"]
    token = invited.json()["link"].removeprefix("/invite/")
    member = client_as("member")

    revoked = member.delete(f"/api/admin/invites/{invite_id}")

    assert revoked.status_code == 403
    assert anon_client.get(f"/api/auth/invite/{token}").status_code == 200


def test_admin_invite_revoke_requires_recent_confirmation(
    api_app,
    api_client,
    anon_client,
    admin_user_id,
):
    invited = api_client.post(
        "/api/admin/invites",
        json={"email": "unconfirmed-revoke@example.test", "admin": True},
    )
    invite_id = invited.json()["id"]
    token = invited.json()["link"].removeprefix("/invite/")
    record = api_app.state.sessions.list(admin_user_id)[0]
    with api_app.state.directory.transaction() as connection:
        connection.exec_driver_sql(
            "UPDATE session SET confirmed_at = NULL WHERE id = ?",
            (record.id,),
        )

    revoked = api_client.delete(f"/api/admin/invites/{invite_id}")

    assert revoked.status_code == 403
    assert revoked.json()["error"]["code"] == "confirm_required"
    assert anon_client.get(f"/api/auth/invite/{token}").status_code == 200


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


def test_nonadmin_promotion_restores_removed_trust_after_commit_failure(
    api_app,
    api_client,
    admin_user_id,
    household_id,
    monkeypatch,
):
    outside_ids = [
        api_app.state.households.create(
            name,
            creator=admin_user_id,
            admins=[admin_user_id],
        )
        for name in ("First promotion compensation", "Second promotion compensation")
    ]
    backup_id = api_app.state.directory.create_user(
        "compensation-backup@example.test",
        "Compensation Backup",
    )
    set_admin(
        api_app.state.households,
        api_app.state.directory,
        approver=admin_user_id,
        user_id=backup_id,
        value=True,
    )
    target_id = api_app.state.directory.create_user(
        "compensation-target@example.test",
        "Compensation Target",
    )
    added_ats = {
        outside_ids[0]: "2026-12-18T00:00:00+00:00",
        outside_ids[1]: "2026-12-19T00:00:00+00:00",
    }
    outside = [api_app.state.households.open(outside_id) for outside_id in outside_ids]
    for current_id, household in zip(outside_ids, outside, strict=True):
        with household.factory() as session:
            session.execute(
                text(
                    """
                    INSERT INTO install_admin (user_id, added_at)
                    VALUES (:user_id, :added_at)
                    """
                ),
                {"user_id": target_id, "added_at": added_ats[current_id]},
            )
            session.execute(
                text("DELETE FROM install_admin WHERE user_id = :user_id"),
                {"user_id": admin_user_id},
            )
            session.commit()
    first_factory = outside[0].factory
    second_factory = outside[1].factory
    first_committed = False
    failed = False

    @contextmanager
    def observe_first_commit():
        with first_factory() as session:
            original_commit = session.commit

            def commit():
                nonlocal first_committed
                original_commit()
                first_committed = True

            monkeypatch.setattr(session, "commit", commit)
            yield session

    @contextmanager
    def fail_second_commit_once():
        with second_factory() as session:
            original_commit = session.commit

            def commit():
                nonlocal failed
                if not failed:
                    assert first_committed
                    failed = True
                    raise HouseholdBusy("synthetic compensation failure")
                original_commit()

            monkeypatch.setattr(session, "commit", commit)
            yield session

    monkeypatch.setattr(outside[0], "factory", observe_first_commit)
    monkeypatch.setattr(outside[1], "factory", fail_second_commit_once)

    refused = api_client.patch(
        f"/api/admin/users/{target_id}",
        json={"admin": True},
    )

    assert refused.status_code == 503
    assert api_app.state.directory.get(target_id).is_admin is False
    assert first_committed is True
    for current_id, household in zip(outside_ids, outside, strict=True):
        with household.factory() as session:
            assert (
                session.execute(
                    text("SELECT added_at FROM install_admin WHERE user_id = :user_id"),
                    {"user_id": target_id},
                ).scalar_one()
                == added_ats[current_id]
            )
    trusted = api_app.state.households.open(household_id)
    with trusted.factory() as session:
        assert (
            session.execute(
                text("SELECT 1 FROM install_admin WHERE user_id = :user_id"),
                {"user_id": target_id},
            ).first()
            is None
        )


def test_nonadmin_promotion_drops_trust_outside_approvers_scope(
    api_app,
    api_client,
    admin_user_id,
    household_id,
):
    second_id = api_app.state.households.create(
        "Promotion outside scope",
        creator=admin_user_id,
        admins=[admin_user_id],
    )
    backup_id = api_app.state.directory.create_user("scope-backup@example.test", "Backup")
    set_admin(
        api_app.state.households,
        api_app.state.directory,
        approver=admin_user_id,
        user_id=backup_id,
        value=True,
    )
    target_id = api_app.state.directory.create_user("scope-target@example.test", "Scope Target")
    second_household = api_app.state.households.open(second_id)
    with second_household.factory() as session:
        session.execute(
            text(
                """
                INSERT INTO install_admin (user_id, added_at)
                VALUES (:user_id, '2026-12-20T00:00:00+00:00')
                """
            ),
            {"user_id": target_id},
        )
        session.execute(
            text("DELETE FROM install_admin WHERE user_id = :user_id"),
            {"user_id": admin_user_id},
        )
        session.commit()

    promoted = api_client.patch(
        f"/api/admin/users/{target_id}",
        json={"admin": True},
    )

    assert promoted.status_code == 200
    for current_id, expected in ((household_id, True), (second_id, False)):
        household = api_app.state.households.open(current_id)
        with household.factory() as session:
            trusted = (
                session.execute(
                    text("SELECT 1 FROM install_admin WHERE user_id = :user_id"),
                    {"user_id": target_id},
                ).first()
                is not None
            )
        assert trusted is expected
    target = _signed_client(api_app, target_id)
    try:
        assert target.get(f"/api/households/{household_id}/accounts").status_code == 200
        assert target.get(f"/api/households/{second_id}/accounts").status_code == 404
    finally:
        target.close()


def test_existing_admin_promotion_only_widens_trust(
    api_app,
    api_client,
    admin_user_id,
    household_id,
):
    second_id = api_app.state.households.create(
        "Existing Admin trust",
        creator=admin_user_id,
        admins=[admin_user_id],
    )
    backup_id = api_app.state.directory.create_user("widen-backup@example.test", "Backup")
    target_id = api_app.state.directory.create_user("widen-target@example.test", "Target")
    for user_id in (backup_id, target_id):
        set_admin(
            api_app.state.households,
            api_app.state.directory,
            approver=admin_user_id,
            user_id=user_id,
            value=True,
        )
    for current_id, removed_id in ((household_id, target_id), (second_id, admin_user_id)):
        household = api_app.state.households.open(current_id)
        with household.factory() as session:
            session.execute(
                text("DELETE FROM install_admin WHERE user_id = :user_id"),
                {"user_id": removed_id},
            )
            session.commit()

    promoted = api_client.patch(
        f"/api/admin/users/{target_id}",
        json={"admin": True},
    )

    assert promoted.status_code == 200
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


def test_admin_demotion_requires_trust_in_every_target_household(
    api_app,
    api_client,
    admin_user_id,
    household_id,
    monkeypatch,
):
    second_id = api_app.state.households.create(
        "Demotion scope household",
        creator=admin_user_id,
        admins=[admin_user_id],
    )
    backup_id = api_app.state.directory.create_user("demotion-backup@example.test", "Backup")
    set_admin(
        api_app.state.households,
        api_app.state.directory,
        approver=admin_user_id,
        user_id=backup_id,
        value=True,
    )
    target_id = api_app.state.directory.create_user("demotion-target@example.test", "Target")
    set_admin(
        api_app.state.households,
        api_app.state.directory,
        approver=admin_user_id,
        user_id=target_id,
        value=True,
    )
    second_household = api_app.state.households.open(second_id)
    with second_household.factory() as session:
        session.execute(
            text("DELETE FROM install_admin WHERE user_id = :user_id"),
            {"user_id": admin_user_id},
        )
        session.commit()

    writers = []
    for current_id in (household_id, second_id):
        household = api_app.state.households.open(current_id)
        original_writing = household.writing

        @contextmanager
        def observe_writing(*args, _id=current_id, _writing=original_writing, **kwargs):
            writers.append(_id)
            with _writing(*args, **kwargs):
                yield

        monkeypatch.setattr(household, "writing", observe_writing)

    demoted = api_client.patch(
        f"/api/admin/users/{target_id}",
        json={"admin": False},
    )

    assert demoted.status_code == 403
    assert demoted.json()["error"]["code"] == "not_allowed"
    assert api_app.state.directory.get(target_id).is_admin is True
    assert writers == []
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


def test_scoped_admin_can_demote_themselves(
    api_app,
    admin_user_id,
    household_id,
):
    second_id = api_app.state.households.create(
        "Self-demotion scope",
        creator=admin_user_id,
        admins=[admin_user_id],
    )
    target_id = api_app.state.directory.create_user(
        "self-demote@example.test",
        "Self Demote",
    )
    set_admin(
        api_app.state.households,
        api_app.state.directory,
        approver=admin_user_id,
        user_id=target_id,
        value=True,
    )
    second_household = api_app.state.households.open(second_id)
    with second_household.factory() as session:
        session.execute(
            text("DELETE FROM install_admin WHERE user_id = :user_id"),
            {"user_id": target_id},
        )
        session.commit()
    target = _signed_client(api_app, target_id)
    try:
        demoted = target.patch(
            f"/api/admin/users/{target_id}",
            json={"admin": False},
        )
    finally:
        target.close()

    assert demoted.status_code == 200
    assert api_app.state.directory.get(target_id).is_admin is False
    household = api_app.state.households.open(household_id)
    with household.factory() as session:
        assert (
            session.execute(
                text("SELECT 1 FROM install_admin WHERE user_id = :user_id"),
                {"user_id": target_id},
            ).first()
            is None
        )


def test_scoped_admin_cannot_self_demote_if_last_install_admin(
    api_app,
    admin_user_id,
    household_id,
):
    second_id = api_app.state.households.create(
        "Install-last self-demotion",
        creator=admin_user_id,
        admins=[admin_user_id],
    )
    target_id = api_app.state.directory.create_user(
        "install-last@example.test",
        "Install Last",
    )
    set_admin(
        api_app.state.households,
        api_app.state.directory,
        approver=admin_user_id,
        user_id=target_id,
        value=True,
    )
    for current_id in (household_id, second_id):
        current = api_app.state.households.open(current_id)
        with current.factory() as session:
            session.execute(
                text("DELETE FROM install_admin WHERE user_id = :user_id"),
                {"user_id": target_id},
            )
            session.commit()
    api_app.state.directory.set_admin(admin_user_id, False)
    target = _signed_client(api_app, target_id)
    try:
        demoted = target.patch(
            f"/api/admin/users/{target_id}",
            json={"admin": False},
        )
    finally:
        target.close()

    assert demoted.status_code == 409
    assert demoted.json()["error"]["code"] == "last_admin"
    assert api_app.state.directory.get(target_id).is_admin is True
    household = api_app.state.households.open(household_id)
    with household.factory() as session:
        assert (
            session.execute(
                text("SELECT 1 FROM install_admin WHERE user_id = :user_id"),
                {"user_id": target_id},
            ).first()
            is None
        )


def test_scoped_admin_cannot_self_demote_if_last_live_household_admin(
    api_app,
    admin_user_id,
    household_id,
):
    second_id = api_app.state.households.create(
        "Household-last self-demotion",
        creator=admin_user_id,
        admins=[admin_user_id],
    )
    target_id = api_app.state.directory.create_user(
        "household-last@example.test",
        "Household Last",
    )
    set_admin(
        api_app.state.households,
        api_app.state.directory,
        approver=admin_user_id,
        user_id=target_id,
        value=True,
    )
    second_household = api_app.state.households.open(second_id)
    with second_household.factory() as session:
        session.execute(
            text("DELETE FROM install_admin WHERE user_id = :user_id"),
            {"user_id": target_id},
        )
        session.commit()
    household = api_app.state.households.open(household_id)
    with household.factory() as session:
        session.execute(
            text("DELETE FROM install_admin WHERE user_id = :user_id"),
            {"user_id": admin_user_id},
        )
        session.commit()
    target = _signed_client(api_app, target_id)
    try:
        demoted = target.patch(
            f"/api/admin/users/{target_id}",
            json={"admin": False},
        )
    finally:
        target.close()

    assert demoted.status_code == 409
    assert demoted.json()["error"]["code"] == "last_admin"
    assert api_app.state.directory.get(target_id).is_admin is True
    with household.factory() as session:
        assert (
            session.execute(
                text("SELECT 1 FROM install_admin WHERE user_id = :user_id"),
                {"user_id": target_id},
            ).first()
            is not None
        )


def test_locked_household_precedes_demotion_scope_check(
    api_app,
    api_client,
    admin_user_id,
    monkeypatch,
):
    second_id = api_app.state.households.create(
        "Locked demotion scope",
        creator=admin_user_id,
        admins=[admin_user_id],
    )
    target_id = api_app.state.directory.create_user(
        "locked-demote@example.test",
        "Locked Demote",
    )
    set_admin(
        api_app.state.households,
        api_app.state.directory,
        approver=admin_user_id,
        user_id=target_id,
        value=True,
    )
    second_household = api_app.state.households.open(second_id)
    with second_household.factory() as session:
        session.execute(
            text("DELETE FROM install_admin WHERE user_id = :user_id"),
            {"user_id": admin_user_id},
        )
        session.commit()
    original_unlocked = api_app.state.households.is_unlocked
    monkeypatch.setattr(
        api_app.state.households,
        "is_unlocked",
        lambda household_id: household_id != second_id and original_unlocked(household_id),
    )

    demoted = api_client.patch(
        f"/api/admin/users/{target_id}",
        json={"admin": False},
    )

    assert demoted.status_code == 409
    assert demoted.json()["error"]["code"] == "households_locked"
    assert api_app.state.directory.get(target_id).is_admin is True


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


def test_admin_invite_admits_a_stable_household_scope_before_creation(
    api_app,
    api_client,
    admin_user_id,
    household_id,
    monkeypatch,
):
    invited = api_client.post(
        "/api/admin/invites",
        json={"email": "racing-household@example.test", "admin": True},
    )
    token = invited.json()["link"].removeprefix("/invite/")
    later_id = api_app.state.households.create(
        "Later admin trust household",
        creator=admin_user_id,
        admins=[admin_user_id],
    )
    original_ids = api_app.state.households.ids
    calls = 0

    def racing_ids():
        nonlocal calls
        calls += 1
        return [household_id] if calls == 1 else original_ids()

    monkeypatch.setattr(api_app.state.households, "ids", racing_ids)
    user_id, created = accept_admin_invite(
        api_app.state.households,
        api_app.state.directory,
        token,
        signed_user_id=None,
        display_name="Racing Household",
        password_hash="synthetic-password-hash",
    )

    assert created
    assert calls == 4
    for current_id in (household_id, later_id):
        household = api_app.state.households.open(current_id)
        with household.factory() as session:
            assert (
                session.execute(
                    text("SELECT 1 FROM install_admin WHERE user_id = :user_id"),
                    {"user_id": user_id},
                ).first()
                is not None
            )


def test_admin_invite_refuses_added_busy_household_before_creating_user(
    api_app,
    api_client,
    admin_user_id,
    household_id,
    monkeypatch,
):
    invited = api_client.post(
        "/api/admin/invites",
        json={"email": "busy-racing-household@example.test", "admin": True},
    )
    token = invited.json()["link"].removeprefix("/invite/")
    later_id = api_app.state.households.create(
        "Busy racing admin household",
        creator=admin_user_id,
        admins=[admin_user_id],
    )
    original_ids = api_app.state.households.ids
    original_create_user = api_app.state.directory.create_user
    ids_calls = 0
    create_calls = []

    def racing_ids():
        nonlocal ids_calls
        ids_calls += 1
        return [household_id] if ids_calls == 1 else original_ids()

    class Admission:
        def release(self):
            pass

    def admit(household):
        if household.id == later_id:
            raise HouseholdBusy()
        return Admission()

    def record_create(*args, **kwargs):
        create_calls.append((args, kwargs))
        return original_create_user(*args, **kwargs)

    monkeypatch.setattr(api_app.state.households, "ids", racing_ids)
    monkeypatch.setattr(api_app.state.directory, "create_user", record_create)

    with pytest.raises(HouseholdBusy):
        accept_admin_invite(
            api_app.state.households,
            api_app.state.directory,
            token,
            signed_user_id=None,
            display_name="Busy Racing Household",
            password_hash="synthetic-password-hash",
            admit=admit,
        )

    assert create_calls == []
    assert api_app.state.directory.find("busy-racing-household@example.test") is None


def test_admin_invite_releases_admissions_when_registry_recheck_fails(
    api_app,
    api_client,
    admin_user_id,
    household_id,
    monkeypatch,
):
    email = "registry-recheck@example.test"
    invited = api_client.post("/api/admin/invites", json={"email": email, "admin": True})
    token = invited.json()["link"].removeprefix("/invite/")
    later_id = api_app.state.households.create(
        "Registry recheck household",
        creator=admin_user_id,
        admins=[admin_user_id],
    )
    household_ids = api_app.state.households.ids()
    assert set(household_ids) == {household_id, later_id}
    ids_calls = 0
    released = []

    def failing_ids():
        nonlocal ids_calls
        ids_calls += 1
        if ids_calls == 1:
            return household_ids
        raise HouseholdListError("synthetic registry recheck failure")

    class Admission:
        def __init__(self, household_id):
            self.household_id = household_id

        def release(self):
            released.append(self.household_id)

    monkeypatch.setattr(api_app.state.households, "ids", failing_ids)

    with pytest.raises(HouseholdListError, match="synthetic registry recheck failure"):
        accept_admin_invite(
            api_app.state.households,
            api_app.state.directory,
            token,
            signed_user_id=None,
            display_name="Registry Recheck",
            password_hash="synthetic-password-hash",
            admit=lambda household: Admission(household.id),
        )

    assert ids_calls == 2
    assert sorted(released) == sorted(household_ids)
    assert api_app.state.directory.find(email) is None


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


def test_removed_household_link_does_not_block_reset_or_deletion(
    api_app,
    api_client,
    admin_user_id,
    household_id,
):
    removed_id = api_app.state.households.create(
        "Removed target household",
        creator=admin_user_id,
        admins=[admin_user_id],
    )
    target_id = api_app.state.directory.create_user("removed-link@example.test", "Removed Link")
    for current_id in (household_id, removed_id):
        api_app.state.directory.add_household(target_id, current_id)
    api_app.state.households.remove(removed_id)

    reset = api_client.post(f"/api/admin/users/{target_id}/reset")
    deleted = api_client.delete(f"/api/admin/users/{target_id}")

    assert reset.status_code == 201
    assert deleted.status_code == 204
    assert api_app.state.directory.get(target_id) is None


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


def test_account_delete_skips_unreadable_households_outside_target_scope(
    api_app,
    api_client,
    client_as,
    admin_user_id,
    monkeypatch,
):
    target = client_as("member")
    outside_id = api_app.state.households.create(
        "Unreadable deletion cleanup",
        creator=admin_user_id,
        admins=[admin_user_id],
    )
    original_open = api_app.state.households.open
    opened = []

    def refuse_outside(household_id):
        opened.append(household_id)
        if household_id == outside_id:
            raise HouseholdUnavailable("synthetic out-of-scope failure")
        return original_open(household_id)

    monkeypatch.setattr(api_app.state.households, "open", refuse_outside)

    deleted = api_client.delete(f"/api/admin/users/{target.user_id}")

    assert deleted.status_code == 204
    assert api_app.state.directory.get(target.user_id) is None
    assert outside_id not in opened


def test_delete_rechecks_all_households_before_first_delete(
    api_app,
    admin_user_id,
    household_id,
    monkeypatch,
):
    second_id = api_app.state.households.create(
        "Second preflight deletion household",
        creator=admin_user_id,
        admins=[admin_user_id],
    )
    target_id = api_app.state.directory.create_user(
        "preflight-delete-target@example.test",
        "Preflight Delete Target",
    )
    set_admin(
        api_app.state.households,
        api_app.state.directory,
        approver=admin_user_id,
        user_id=target_id,
        value=True,
    )
    scope_ids = api_app.state.households.ids()
    assert set(scope_ids) == {household_id, second_id}
    for current_id in scope_ids:
        api_app.state.directory.add_household(target_id, current_id)
        household = api_app.state.households.open(current_id)
        with household.factory() as session:
            session.execute(
                text(
                    """
                    INSERT INTO membership (user_id, role, viewer_until, created_at)
                    VALUES (:user_id, 'member', NULL, '2026-12-21')
                    """
                ),
                {"user_id": target_id},
            )
            session.commit()

    target = _signed_client(api_app, target_id)
    target_deletes = []
    writer_owners = {}
    raced = False
    listeners = []
    households = {current_id: api_app.state.households.open(current_id) for current_id in scope_ids}

    for current_id in scope_ids:
        household = households[current_id]
        original_writing = household.writing

        @contextmanager
        def observe_writing(
            *args,
            _id=current_id,
            _writing=original_writing,
            **kwargs,
        ):
            with _writing(*args, **kwargs):
                writer_owners[_id] = threading.get_ident()
                try:
                    yield
                finally:
                    writer_owners.pop(_id, None)

        monkeypatch.setattr(household, "writing", observe_writing)

        def record_target_delete(
            _connection,
            _cursor,
            statement,
            parameters,
            _context,
            _executemany,
            _id=current_id,
        ):
            normalized = " ".join(statement.casefold().split())
            values = tuple(parameters.values()) if isinstance(parameters, dict) else parameters
            if (
                values is not None
                and target_id in values
                and (
                    normalized.startswith("delete from membership")
                    or normalized.startswith("delete from install_admin")
                )
            ):
                target_deletes.append(_id)

        event.listen(household.engine, "before_cursor_execute", record_target_delete)
        listeners.append((household.engine, record_target_delete))

    original_removes_last_live_admin = people_access_service._removes_last_live_admin
    last_id = scope_ids[-1]
    last_engine = households[last_id].engine

    def lose_other_admin_on_last_locked_check(session, directory, user_id):
        nonlocal raced
        thread_id = threading.get_ident()
        locked_pass = (
            not raced
            and user_id == target_id
            and session.get_bind() is last_engine
            and all(writer_owners.get(current_id) == thread_id for current_id in scope_ids)
        )
        if locked_pass:
            raced = True
            session.execute(
                text("DELETE FROM install_admin WHERE user_id = :user_id"),
                {"user_id": admin_user_id},
            )
            session.commit()
        return original_removes_last_live_admin(session, directory, user_id)

    monkeypatch.setattr(
        people_access_service,
        "_removes_last_live_admin",
        lose_other_admin_on_last_locked_check,
    )

    try:
        assert target.get("/api/auth/me").status_code == 200
        with pytest.raises(LastAdmin):
            delete_account(
                api_app.state.households,
                api_app.state.directory,
                approver=admin_user_id,
                user_id=target_id,
            )

        assert raced
        assert target_deletes == []
        user = api_app.state.directory.get(target_id)
        assert user is not None and user.is_admin
        assert api_app.state.directory.household_ids(target_id) == sorted(scope_ids)
        assert target.get("/api/auth/me").status_code == 200
        for current_id in scope_ids:
            with households[current_id].factory() as session:
                assert (
                    session.execute(
                        text("SELECT role FROM membership WHERE user_id = :user_id"),
                        {"user_id": target_id},
                    ).scalar_one()
                    == "member"
                )
                assert (
                    session.execute(
                        text("SELECT 1 FROM install_admin WHERE user_id = :user_id"),
                        {"user_id": target_id},
                    ).first()
                    is not None
                )
    finally:
        for household_engine, listener in listeners:
            event.remove(household_engine, "before_cursor_execute", listener)
        target.close()


def test_delete_holds_all_writers_through_successful_deletes(
    api_app,
    admin_user_id,
    household_id,
    monkeypatch,
):
    second_id = api_app.state.households.create(
        "Second successful deletion household",
        creator=admin_user_id,
        admins=[admin_user_id],
    )
    target_id = api_app.state.directory.create_user(
        "successful-delete-target@example.test",
        "Successful Delete Target",
    )
    set_admin(
        api_app.state.households,
        api_app.state.directory,
        approver=admin_user_id,
        user_id=target_id,
        value=True,
    )
    scope_ids = api_app.state.households.ids()
    assert set(scope_ids) == {household_id, second_id}
    for current_id in scope_ids:
        api_app.state.directory.add_household(target_id, current_id)
        household = api_app.state.households.open(current_id)
        with household.factory() as session:
            session.execute(
                text(
                    """
                    INSERT INTO membership (user_id, role, viewer_until, created_at)
                    VALUES (:user_id, 'member', NULL, '2026-12-21')
                    """
                ),
                {"user_id": target_id},
            )
            session.commit()

    target = _signed_client(api_app, target_id)
    households = {current_id: api_app.state.households.open(current_id) for current_id in scope_ids}
    engine_ids = {id(household.engine): current_id for current_id, household in households.items()}
    writer_owners = {}
    preflighted = set()
    target_deletes = []
    listeners = []

    for current_id in scope_ids:
        household = households[current_id]
        original_writing = household.writing

        @contextmanager
        def observe_writing(
            *args,
            _id=current_id,
            _writing=original_writing,
            **kwargs,
        ):
            with _writing(*args, **kwargs):
                writer_owners[_id] = threading.get_ident()
                try:
                    yield
                finally:
                    writer_owners.pop(_id, None)

        monkeypatch.setattr(household, "writing", observe_writing)

        def record_target_delete(
            _connection,
            _cursor,
            statement,
            parameters,
            _context,
            _executemany,
            _id=current_id,
        ):
            normalized = " ".join(statement.casefold().split())
            values = tuple(parameters.values()) if isinstance(parameters, dict) else parameters
            if values is None or target_id not in values:
                return
            table = None
            if normalized.startswith("delete from membership"):
                table = "membership"
            elif normalized.startswith("delete from install_admin"):
                table = "install_admin"
            if table is None:
                return
            if not target_deletes:
                assert preflighted == set(scope_ids)
            thread_id = threading.get_ident()
            assert all(writer_owners.get(scoped_id) == thread_id for scoped_id in scope_ids)
            target_deletes.append((_id, table))

        event.listen(household.engine, "before_cursor_execute", record_target_delete)
        listeners.append((household.engine, record_target_delete))

    original_removes_last_live_admin = people_access_service._removes_last_live_admin

    def observe_writer_preflight(session, directory, user_id):
        thread_id = threading.get_ident()
        if user_id == target_id and all(
            writer_owners.get(scoped_id) == thread_id for scoped_id in scope_ids
        ):
            preflighted.add(engine_ids[id(session.get_bind())])
        return original_removes_last_live_admin(session, directory, user_id)

    monkeypatch.setattr(
        people_access_service,
        "_removes_last_live_admin",
        observe_writer_preflight,
    )

    try:
        assert target.get("/api/auth/me").status_code == 200

        delete_account(
            api_app.state.households,
            api_app.state.directory,
            approver=admin_user_id,
            user_id=target_id,
        )

        expected_deletes = [
            (current_id, table)
            for current_id in scope_ids
            for table in ("membership", "install_admin")
        ]
        assert preflighted == set(scope_ids)
        assert target_deletes == expected_deletes
        assert api_app.state.directory.get(target_id) is None
        assert target.get("/api/auth/me").status_code == 401
        for current_id in scope_ids:
            with households[current_id].factory() as session:
                assert (
                    session.execute(
                        text("SELECT 1 FROM membership WHERE user_id = :user_id"),
                        {"user_id": target_id},
                    ).first()
                    is None
                )
                assert (
                    session.execute(
                        text("SELECT 1 FROM install_admin WHERE user_id = :user_id"),
                        {"user_id": target_id},
                    ).first()
                    is None
                )
                assert (
                    session.execute(
                        text("SELECT 1 FROM install_admin WHERE user_id = :user_id"),
                        {"user_id": admin_user_id},
                    ).first()
                    is not None
                )
    finally:
        for household_engine, listener in listeners:
            event.remove(household_engine, "before_cursor_execute", listener)
        target.close()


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


def test_untrusted_admin_cannot_demote_the_households_last_trusted_admin(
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
    assert refused.status_code == 403
    assert refused.json()["error"]["code"] == "not_allowed"
    assert api_app.state.directory.get(target_id).is_admin is True


def test_self_demotion_counts_only_live_admin_rows(
    api_app,
    admin_user_id,
    household_id,
):
    target_id = api_app.state.directory.create_user("live-sole@example.test", "Live Sole")
    stale_id = api_app.state.directory.create_user("stale-admin-row@example.test", "Stale Row")
    set_admin(
        api_app.state.households,
        api_app.state.directory,
        approver=admin_user_id,
        user_id=target_id,
        value=True,
    )
    household = api_app.state.households.open(household_id)
    with household.factory() as session:
        session.execute(
            text(
                """
                INSERT INTO install_admin (user_id, added_at)
                VALUES (:user_id, '2026-12-20T00:00:00+00:00')
                """
            ),
            {"user_id": stale_id},
        )
        session.execute(
            text("DELETE FROM install_admin WHERE user_id = :user_id"),
            {"user_id": admin_user_id},
        )
        session.commit()
    target = _signed_client(api_app, target_id)
    try:
        demoted = target.patch(
            f"/api/admin/users/{target_id}",
            json={"admin": False},
        )
    finally:
        target.close()

    assert demoted.status_code == 409
    assert demoted.json()["error"]["code"] == "last_admin"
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
    assert response.json() == {
        "error": {
            "code": "use_recovery",
            "message": (
                "You can't reset your own sign-in here. Change your password, or ask another "
                "Duckets Admin to reset it."
            ),
        }
    }
