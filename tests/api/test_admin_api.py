import sqlite3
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


@pytest.mark.parametrize(
    "revocation",
    ["admin", "first-household-trust", "last-household-trust"],
)
def test_delete_refuses_revoked_authority_after_wait(
    api_app,
    api_client,
    client_as,
    admin_user_id,
    household_id,
    monkeypatch,
    revocation,
):
    second_id = api_app.state.households.create(
        "Revocation after deletion wait",
        creator=admin_user_id,
        admins=[admin_user_id],
    )
    backup_id = api_app.state.directory.create_user(
        "delete-revocation-backup@example.test",
        "Delete Revocation Backup",
    )
    set_admin(
        api_app.state.households,
        api_app.state.directory,
        approver=admin_user_id,
        user_id=backup_id,
        value=True,
    )
    target = client_as("member")
    api_app.state.directory.add_household(target.user_id, second_id)
    second_household = api_app.state.households.open(second_id)
    with second_household.factory() as session:
        session.execute(
            text(
                """
                INSERT INTO membership (user_id, role, viewer_until, created_at)
                VALUES (:user_id, 'member', NULL, '2026-12-21')
                """
            ),
            {"user_id": target.user_id},
        )
        session.commit()

    scope_ids = api_app.state.households.ids()
    assert set(scope_ids) == {household_id, second_id}
    target_deletes = []
    listeners = []
    households = {current_id: api_app.state.households.open(current_id) for current_id in scope_ids}

    for current_id in scope_ids:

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
                and target.user_id in values
                and (
                    normalized.startswith("delete from membership")
                    or normalized.startswith("delete from install_admin")
                )
            ):
                target_deletes.append(_id)

        event.listen(households[current_id].engine, "before_cursor_execute", record_target_delete)
        listeners.append((households[current_id].engine, record_target_delete))

    directory_target_deletes = []
    directory_engine = api_app.state.directory._engine
    assert directory_engine is not None

    def record_directory_target_delete(
        _connection,
        _cursor,
        statement,
        parameters,
        _context,
        _executemany,
    ):
        normalized = " ".join(statement.casefold().split())
        values = tuple(parameters.values()) if isinstance(parameters, dict) else parameters
        if (
            values is not None
            and target.user_id in values
            and normalized.startswith("delete from user")
        ):
            directory_target_deletes.append(normalized)

    event.listen(directory_engine, "before_cursor_execute", record_directory_target_delete)
    listeners.append((directory_engine, record_directory_target_delete))

    def account_state():
        household_state = []
        for current_id in scope_ids:
            with households[current_id].factory() as session:
                household_state.append(
                    (
                        current_id,
                        tuple(
                            session.execute(
                                text(
                                    """
                                    SELECT user_id, role, viewer_until
                                    FROM membership
                                    ORDER BY user_id
                                    """
                                )
                            )
                        ),
                        tuple(
                            session.execute(
                                text(
                                    """
                                    SELECT user_id, added_at
                                    FROM install_admin
                                    ORDER BY user_id
                                    """
                                )
                            )
                        ),
                    )
                )
        return (
            api_app.state.directory.get(target.user_id),
            tuple(api_app.state.directory.household_ids(target.user_id)),
            tuple(household_state),
        )

    first_household = households[scope_ids[0]]
    original_writing = first_household.writing
    waited = threading.Event()
    revoked_state = None

    @contextmanager
    def revoke_at_writer_entry(*args, **kwargs):
        nonlocal revoked_state
        if not waited.is_set():
            if revocation == "admin":
                api_app.state.directory.set_admin(admin_user_id, False)
            else:
                trust_id = scope_ids[0] if revocation == "first-household-trust" else scope_ids[-1]
                with households[trust_id].factory() as session:
                    session.execute(
                        text("DELETE FROM install_admin WHERE user_id = :user_id"),
                        {"user_id": admin_user_id},
                    )
                    session.commit()
            waited.set()
            revoked_state = account_state()
        with original_writing(*args, **kwargs):
            yield

    monkeypatch.setattr(first_household, "writing", revoke_at_writer_entry)

    try:
        assert target.get("/api/auth/me").status_code == 200

        refused = api_client.delete(f"/api/admin/users/{target.user_id}")

        assert refused.status_code == 403
        assert refused.json()["error"]["code"] == "not_allowed"
        assert waited.is_set()
        assert revoked_state is not None
        assert target_deletes == []
        assert directory_target_deletes == []
        assert account_state() == revoked_state
        assert target.get("/api/auth/me").status_code == 200
    finally:
        for household_engine, listener in listeners:
            event.remove(household_engine, "before_cursor_execute", listener)


@pytest.mark.parametrize("change", ["growth", "shrinkage", "swap", "promotion"])
def test_delete_refuses_changed_scope_after_wait(
    api_app,
    api_client,
    client_as,
    admin_user_id,
    household_id,
    monkeypatch,
    change,
):
    second_id = api_app.state.households.create(
        "Scope change during deletion wait",
        creator=admin_user_id,
        admins=[admin_user_id],
    )
    backup_id = api_app.state.directory.create_user(
        "scope-change-backup@example.test",
        "Scope Change Backup",
    )
    set_admin(
        api_app.state.households,
        api_app.state.directory,
        approver=admin_user_id,
        user_id=backup_id,
        value=True,
    )
    target = client_as("member")
    second_household = api_app.state.households.open(second_id)
    if change == "shrinkage":
        api_app.state.directory.add_household(target.user_id, second_id)
        with second_household.factory() as session:
            session.execute(
                text(
                    """
                    INSERT INTO membership (user_id, role, viewer_until, created_at)
                    VALUES (:user_id, 'member', NULL, '2026-12-21')
                    """
                ),
                {"user_id": target.user_id},
            )
            session.commit()

    original_scope_ids = api_app.state.directory.household_ids(target.user_id)
    assert set(original_scope_ids) == (
        {household_id, second_id} if change == "shrinkage" else {household_id}
    )
    writer_scope_ids = [
        current_id
        for current_id in api_app.state.households.ids()
        if current_id in set(original_scope_ids)
    ]
    households = {
        current_id: api_app.state.households.open(current_id) for current_id in writer_scope_ids
    }
    target_deletes = []
    listeners = []
    for current_id in writer_scope_ids:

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
                and target.user_id in values
                and (
                    normalized.startswith("delete from membership")
                    or normalized.startswith("delete from install_admin")
                )
            ):
                target_deletes.append(_id)

        event.listen(households[current_id].engine, "before_cursor_execute", record_target_delete)
        listeners.append((households[current_id].engine, record_target_delete))

    first_household = households[writer_scope_ids[0]]
    original_writing = first_household.writing
    changed = threading.Event()
    changed_state = None

    @contextmanager
    def change_scope_at_writer_entry(*args, **kwargs):
        nonlocal changed_state
        if not changed.is_set():
            if change in {"growth", "swap"}:
                api_app.state.directory.add_household(target.user_id, second_id)
                with second_household.factory() as session:
                    session.execute(
                        text(
                            """
                            INSERT INTO membership (user_id, role, viewer_until, created_at)
                            VALUES (:user_id, 'member', NULL, '2026-12-21')
                            """
                        ),
                        {"user_id": target.user_id},
                    )
                    session.commit()
                if change == "swap":
                    api_app.state.directory.remove_household(target.user_id, household_id)
            elif change == "shrinkage":
                api_app.state.directory.remove_household(target.user_id, second_id)
            else:
                api_app.state.directory.set_admin(target.user_id, True)
            changed.set()
            changed_state = (
                api_app.state.directory.get(target.user_id),
                tuple(api_app.state.directory.household_ids(target.user_id)),
            )
        with original_writing(*args, **kwargs):
            yield

    monkeypatch.setattr(first_household, "writing", change_scope_at_writer_entry)

    try:
        assert target.get("/api/auth/me").status_code == 200

        refused = api_client.delete(f"/api/admin/users/{target.user_id}")

        assert refused.status_code == 403
        assert refused.json()["error"]["code"] == "not_allowed"
        assert changed.is_set()
        assert changed_state is not None
        assert (
            api_app.state.directory.get(target.user_id),
            tuple(api_app.state.directory.household_ids(target.user_id)),
        ) == changed_state
        assert target_deletes == []
        assert target.get("/api/auth/me").status_code == 200
    finally:
        for household_engine, listener in listeners:
            event.remove(household_engine, "before_cursor_execute", listener)


def test_delete_rechecks_registered_scope_after_trust_sweep(
    api_app,
    api_client,
    client_as,
    admin_user_id,
    monkeypatch,
):
    api_app.state.households.create(
        "Initial scope for late registration",
        creator=admin_user_id,
        admins=[admin_user_id],
    )
    target = client_as("member")
    set_admin(
        api_app.state.households,
        api_app.state.directory,
        approver=admin_user_id,
        user_id=target.user_id,
        value=True,
    )
    scope_ids = api_app.state.households.ids()
    households = {current_id: api_app.state.households.open(current_id) for current_id in scope_ids}
    first_household = households[scope_ids[0]]
    original_writing = first_household.writing
    original_trusted = people_access_service._admin_trusted_in_households
    writers_held = threading.Event()
    late_ids = []
    target_deletes = []
    listeners = []

    @contextmanager
    def observe_writers(*args, **kwargs):
        with original_writing(*args, **kwargs):
            writers_held.set()
            yield

    def register_after_trust_sweep(*args, **kwargs):
        trusted = original_trusted(*args, **kwargs)
        if writers_held.is_set() and not late_ids:
            late_ids.append(
                api_app.state.households.create(
                    "Late registered deletion household",
                    creator=admin_user_id,
                    admins=[admin_user_id],
                )
            )
        return trusted

    for current_id in scope_ids:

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
                and target.user_id in values
                and normalized.startswith("delete from ")
            ):
                target_deletes.append(_id)

        event.listen(households[current_id].engine, "before_cursor_execute", record_target_delete)
        listeners.append((households[current_id].engine, record_target_delete))

    monkeypatch.setattr(first_household, "writing", observe_writers)
    monkeypatch.setattr(
        people_access_service,
        "_admin_trusted_in_households",
        register_after_trust_sweep,
    )

    try:
        refused = api_client.delete(f"/api/admin/users/{target.user_id}")

        assert refused.status_code == 403
        assert refused.json()["error"]["code"] == "not_allowed"
        assert len(late_ids) == 1
        assert late_ids[0] not in scope_ids
        assert target_deletes == []
        assert api_app.state.directory.get(target.user_id) is not None
        assert target.get("/api/auth/me").status_code == 200
    finally:
        for household_engine, listener in listeners:
            event.remove(household_engine, "before_cursor_execute", listener)


def test_delete_rechecks_registered_scope_after_last_admin_read(
    api_app,
    api_client,
    client_as,
    admin_user_id,
    monkeypatch,
):
    api_app.state.households.create(
        "Initial scope for final deletion check",
        creator=admin_user_id,
        admins=[admin_user_id],
    )
    target = client_as("member")
    set_admin(
        api_app.state.households,
        api_app.state.directory,
        approver=admin_user_id,
        user_id=target.user_id,
        value=True,
    )
    scope_ids = api_app.state.households.ids()
    households = {current_id: api_app.state.households.open(current_id) for current_id in scope_ids}
    first_household = households[scope_ids[0]]
    original_removes_last_live_admin = people_access_service._removes_last_live_admin
    late_ids = []
    target_deletes = []
    listeners = []

    for current_id in scope_ids:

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
                and target.user_id in values
                and (
                    normalized.startswith("delete from membership")
                    or normalized.startswith("delete from install_admin")
                )
            ):
                target_deletes.append(_id)

        event.listen(households[current_id].engine, "before_cursor_execute", record_target_delete)
        listeners.append((households[current_id].engine, record_target_delete))

    def account_state():
        household_state = []
        for current_id in scope_ids:
            with households[current_id].factory() as session:
                household_state.append(
                    (
                        current_id,
                        tuple(
                            session.execute(
                                text(
                                    """
                                    SELECT user_id, role, viewer_until
                                    FROM membership
                                    WHERE user_id = :user_id
                                    """
                                ),
                                {"user_id": target.user_id},
                            )
                        ),
                        tuple(
                            session.execute(
                                text(
                                    """
                                    SELECT user_id, added_at
                                    FROM install_admin
                                    WHERE user_id = :user_id
                                    """
                                ),
                                {"user_id": target.user_id},
                            )
                        ),
                    )
                )
        return (
            api_app.state.directory.get(target.user_id),
            tuple(api_app.state.directory.household_ids(target.user_id)),
            tuple(household_state),
        )

    first_household_reads = 0

    def register_after_last_admin_read(session, directory, user_id):
        nonlocal first_household_reads
        removes_last_admin = original_removes_last_live_admin(session, directory, user_id)
        if user_id == target.user_id and session.get_bind() is first_household.engine:
            first_household_reads += 1
            if first_household_reads == 3 and not late_ids:
                late_ids.append(
                    api_app.state.households.create(
                        "Late registration after LastAdmin read",
                        creator=admin_user_id,
                        admins=[admin_user_id],
                    )
                )
        return removes_last_admin

    monkeypatch.setattr(
        people_access_service,
        "_removes_last_live_admin",
        register_after_last_admin_read,
    )

    try:
        unchanged = account_state()

        refused = api_client.delete(f"/api/admin/users/{target.user_id}")

        assert refused.status_code == 403
        assert refused.json()["error"]["code"] == "not_allowed"
        assert len(late_ids) == 1
        assert late_ids[0] not in scope_ids
        assert first_household_reads == 3
        assert target_deletes == []
        assert account_state() == unchanged
        assert target.get("/api/auth/me").status_code == 200
    finally:
        for household_engine, listener in listeners:
            event.remove(household_engine, "before_cursor_execute", listener)


def test_delete_rechecks_empty_scope_after_authority_sweep(
    api_app,
    api_client,
    household_id,
    monkeypatch,
):
    target_id = api_app.state.directory.create_user(
        "late-empty-scope@example.test",
        "Late Empty Scope",
    )
    target = _signed_client(api_app, target_id)
    original_authorized = people_access_service._admin_trusted_for_delete
    linked_after_sweep = threading.Event()

    def link_after_authority_sweep(
        registry,
        connection,
        issuer,
        user_id,
        writer_households,
    ):
        authorized = original_authorized(
            registry,
            connection,
            issuer,
            user_id,
            writer_households,
        )
        if authorized and user_id == target_id and not linked_after_sweep.is_set():
            connection.exec_driver_sql(
                """
                INSERT INTO user_household (user_id, household_id)
                VALUES (?, ?)
                """,
                (target_id, household_id),
            )
            linked_after_sweep.set()
        return authorized

    monkeypatch.setattr(
        people_access_service,
        "_admin_trusted_for_delete",
        link_after_authority_sweep,
    )

    try:
        refused = api_client.delete(f"/api/admin/users/{target_id}")

        assert refused.status_code == 403
        assert refused.json()["error"]["code"] == "not_allowed"
        assert linked_after_sweep.is_set()
        assert api_app.state.directory.household_ids(target_id) == []
        assert api_app.state.directory.get(target_id) is not None
        assert target.get("/api/auth/me").status_code == 200
    finally:
        target.close()


def test_delete_refuses_vanished_target_with_household_scope(
    api_app,
    api_client,
    client_as,
    household_id,
    monkeypatch,
):
    target = client_as("member")
    household = api_app.state.households.open(household_id)
    original_writing = household.writing
    original_delete_user = api_app.state.directory.delete_user
    removed = threading.Event()
    target_deletes = []

    @contextmanager
    def remove_at_writer_entry(*args, **kwargs):
        if not removed.is_set():
            original_delete_user(target.user_id)
            removed.set()
        with original_writing(*args, **kwargs):
            yield

    def record_target_delete(
        _connection,
        _cursor,
        statement,
        parameters,
        _context,
        _executemany,
    ):
        normalized = " ".join(statement.casefold().split())
        values = tuple(parameters.values()) if isinstance(parameters, dict) else parameters
        if (
            values is not None
            and target.user_id in values
            and normalized.startswith("delete from ")
        ):
            target_deletes.append(normalized)

    monkeypatch.setattr(household, "writing", remove_at_writer_entry)
    event.listen(household.engine, "before_cursor_execute", record_target_delete)
    try:
        refused = api_client.delete(f"/api/admin/users/{target.user_id}")

        assert refused.status_code == 404
        assert refused.json()["error"]["code"] == "unknown_user"
        assert removed.is_set()
        assert target_deletes == []
        assert target.get("/api/auth/me").status_code == 401
    finally:
        event.remove(household.engine, "before_cursor_execute", record_target_delete)


def test_delete_ignores_stale_link_added_after_wait(
    api_app,
    api_client,
    client_as,
    admin_user_id,
    household_id,
    monkeypatch,
):
    stale_id = api_app.state.households.create(
        "Removed deletion-scope household",
        creator=admin_user_id,
        admins=[admin_user_id],
    )
    api_app.state.households.remove(stale_id)
    target = client_as("member")
    household = api_app.state.households.open(household_id)
    original_writing = household.writing
    stale_link_added = threading.Event()

    @contextmanager
    def add_stale_link_at_writer_entry(*args, **kwargs):
        if not stale_link_added.is_set():
            assert api_app.state.directory.add_household(target.user_id, stale_id)
            stale_link_added.set()
        with original_writing(*args, **kwargs):
            yield

    monkeypatch.setattr(household, "writing", add_stale_link_at_writer_entry)

    deleted = api_client.delete(f"/api/admin/users/{target.user_id}")

    assert deleted.status_code == 204
    assert stale_link_added.is_set()
    assert api_app.state.directory.get(target.user_id) is None
    assert api_app.state.directory.household_ids(target.user_id) == []
    assert target.get("/api/auth/me").status_code == 401
    with household.factory() as session:
        assert (
            session.execute(
                text("SELECT 1 FROM membership WHERE user_id = :user_id"),
                {"user_id": target.user_id},
            ).first()
            is None
        )


def test_admin_reset_preserves_household_open_read_order(
    api_app,
    api_client,
    admin_user_id,
    household_id,
    monkeypatch,
):
    second_id = api_app.state.households.create(
        "Trust read ordering household",
        creator=admin_user_id,
        admins=[admin_user_id],
    )
    target_id = api_app.state.directory.create_user(
        "ordered-trust-reset@example.test",
        "Ordered Trust Reset",
    )
    scope_ids = api_app.state.households.ids()
    assert set(scope_ids) == {household_id, second_id}
    households = {}
    for current_id in scope_ids:
        api_app.state.directory.add_household(target_id, current_id)
        current = api_app.state.households.open(current_id)
        households[current_id] = current
        with current.factory() as session:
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

    observed = []
    original_open = api_app.state.households.open

    def observe_open(household_id):
        observed.append(("open", household_id))
        return original_open(household_id)

    monkeypatch.setattr(api_app.state.households, "open", observe_open)
    for current_id in scope_ids:
        original_factory = households[current_id].factory

        @contextmanager
        def observe_factory(*args, _id=current_id, _factory=original_factory, **kwargs):
            observed.append(("read", _id))
            with _factory(*args, **kwargs) as session:
                yield session

        monkeypatch.setattr(households[current_id], "factory", observe_factory)

    reset = api_client.post(f"/api/admin/users/{target_id}/reset")

    assert reset.status_code == 201
    assert [kind for kind, _household_id in observed] == [
        "open",
        "read",
        "open",
        "read",
    ]
    assert observed[0][1] == observed[1][1]
    assert observed[2][1] == observed[3][1]
    assert {household_id for _kind, household_id in observed} == set(scope_ids)


def test_delete_accepts_changed_registry_order_after_wait(
    api_app,
    api_client,
    client_as,
    admin_user_id,
    monkeypatch,
):
    second_id = api_app.state.households.create(
        "Reordered deletion scope",
        creator=admin_user_id,
        admins=[admin_user_id],
    )
    target = client_as("member")
    api_app.state.directory.add_household(target.user_id, second_id)
    second_household = api_app.state.households.open(second_id)
    with second_household.factory() as session:
        session.execute(
            text(
                """
                INSERT INTO membership (user_id, role, viewer_until, created_at)
                VALUES (:user_id, 'member', NULL, '2026-12-21')
                """
            ),
            {"user_id": target.user_id},
        )
        session.commit()
    set_admin(
        api_app.state.households,
        api_app.state.directory,
        approver=admin_user_id,
        user_id=target.user_id,
        value=True,
    )

    original_ids = api_app.state.households.ids
    registry_order = original_ids()
    expected_order = registry_order.copy()
    current_order = registry_order.copy()
    monkeypatch.setattr(api_app.state.households, "ids", lambda: current_order.copy())
    households = {
        current_id: api_app.state.households.open(current_id) for current_id in expected_order
    }
    entered_writers = []
    deleted = []
    listeners = []
    reordered = threading.Event()

    for current_id in expected_order:
        household = households[current_id]
        original_writing = household.writing

        @contextmanager
        def observe_writing(
            *args,
            _id=current_id,
            _writing=original_writing,
            **kwargs,
        ):
            if not reordered.is_set():
                current_order.reverse()
                reordered.set()
            with _writing(*args, **kwargs):
                entered_writers.append(_id)
                yield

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
                and target.user_id in values
                and normalized.startswith("delete from membership")
            ):
                deleted.append(_id)

        event.listen(household.engine, "before_cursor_execute", record_target_delete)
        listeners.append((household.engine, record_target_delete))

    try:
        response = api_client.delete(f"/api/admin/users/{target.user_id}")

        assert response.status_code == 204
        assert reordered.is_set()
        assert entered_writers == expected_order
        assert deleted == expected_order
        assert target.get("/api/auth/me").status_code == 401
    finally:
        for household_engine, listener in listeners:
            event.remove(household_engine, "before_cursor_execute", listener)


@pytest.mark.parametrize("change", ["growth-from-empty", "shrink-to-empty", "vanished"])
def test_delete_refuses_changed_scope_at_empty_boundary(
    api_app,
    api_client,
    admin_user_id,
    household_id,
    monkeypatch,
    change,
):
    target_id = api_app.state.directory.create_user(
        f"{change}@example.test",
        "Empty Scope Target",
    )
    household = api_app.state.households.open(household_id)
    if change == "shrink-to-empty":
        api_app.state.directory.add_household(target_id, household_id)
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
    original_writers = people_access_service._household_writers
    original_delete_user = api_app.state.directory.delete_user
    final_delete_calls = []
    changed = threading.Event()

    def observe_delete_user(user_id, *, connection=None):
        final_delete_calls.append((user_id, connection))
        if connection is None:
            return original_delete_user(user_id)
        return original_delete_user(user_id, connection=connection)

    monkeypatch.setattr(api_app.state.directory, "delete_user", observe_delete_user)

    @contextmanager
    def change_at_writer_entry(households, admit):
        if not changed.is_set():
            if change == "growth-from-empty":
                api_app.state.directory.add_household(target_id, household_id)
                with household.factory() as session:
                    session.execute(
                        text(
                            """
                            INSERT INTO membership
                                (user_id, role, viewer_until, created_at)
                            VALUES (:user_id, 'member', NULL, '2026-12-21')
                            """
                        ),
                        {"user_id": target_id},
                    )
                    session.commit()
            elif change == "shrink-to-empty":
                api_app.state.directory.remove_household(target_id, household_id)
            else:
                original_delete_user(target_id)
            changed.set()
        with original_writers(households, admit) as stack:
            yield stack

    monkeypatch.setattr(people_access_service, "_household_writers", change_at_writer_entry)

    try:
        assert target.get("/api/auth/me").status_code == 200

        refused = api_client.delete(f"/api/admin/users/{target_id}")

        if change == "vanished":
            assert refused.status_code == 404
            assert refused.json()["error"]["code"] == "unknown_user"
            assert final_delete_calls == []
            assert target.get("/api/auth/me").status_code == 401
        else:
            assert refused.status_code == 403
            assert refused.json()["error"]["code"] == "not_allowed"
            assert api_app.state.directory.get(target_id) is not None
            assert target.get("/api/auth/me").status_code == 200
            expected_links = [household_id] if change == "growth-from-empty" else []
            assert api_app.state.directory.household_ids(target_id) == expected_links
        assert changed.is_set()
    finally:
        target.close()


def test_delete_refuses_demoted_authority_with_empty_scope(
    api_app,
    api_client,
    admin_user_id,
    monkeypatch,
):
    backup_id = api_app.state.directory.create_user(
        "empty-scope-backup@example.test",
        "Empty Scope Backup",
    )
    api_app.state.directory.set_admin(backup_id, True)
    target_id = api_app.state.directory.create_user(
        "empty-scope-demotion@example.test",
        "Empty Scope Demotion",
    )
    target = _signed_client(api_app, target_id)
    original_writers = people_access_service._household_writers
    demoted = threading.Event()

    @contextmanager
    def demote_at_writer_entry(households, admit):
        if not demoted.is_set():
            api_app.state.directory.set_admin(admin_user_id, False)
            demoted.set()
        with original_writers(households, admit) as stack:
            yield stack

    monkeypatch.setattr(people_access_service, "_household_writers", demote_at_writer_entry)

    try:
        refused = api_client.delete(f"/api/admin/users/{target_id}")

        assert refused.status_code == 403
        assert refused.json()["error"]["code"] == "not_allowed"
        assert demoted.is_set()
        assert api_app.state.directory.get(target_id) is not None
        assert target.get("/api/auth/me").status_code == 200
    finally:
        target.close()


def test_delete_empty_scope_uses_one_install_transaction(
    api_app,
    api_client,
    monkeypatch,
):
    target_id = api_app.state.directory.create_user(
        "empty-scope-success@example.test",
        "Empty Scope Success",
    )
    target = _signed_client(api_app, target_id)
    original_transaction = api_app.state.directory.transaction
    original_delete_user = api_app.state.directory.delete_user
    transactions = []
    delete_calls = []

    @contextmanager
    def observe_transaction():
        with original_transaction() as connection:
            transactions.append(connection)
            yield connection

    def observe_delete_user(user_id, *, connection=None):
        delete_calls.append((user_id, connection))
        if connection is None:
            return original_delete_user(user_id)
        return original_delete_user(user_id, connection=connection)

    monkeypatch.setattr(api_app.state.directory, "transaction", observe_transaction)
    monkeypatch.setattr(api_app.state.directory, "delete_user", observe_delete_user)

    try:
        deleted = api_client.delete(f"/api/admin/users/{target_id}")

        assert deleted.status_code == 204
        assert len(transactions) == 1
        assert delete_calls == [(target_id, transactions[0])]
        assert api_app.state.directory.get(target_id) is None
        assert target.get("/api/auth/me").status_code == 401
    finally:
        target.close()


def test_delete_busy_install_before_final_authorization_preserves_household(
    api_app,
    api_client,
    client_as,
    household_id,
    settings,
    monkeypatch,
):
    target = client_as("member")
    household = api_app.state.households.open(household_id)
    target_deletes = []
    writer_entered = threading.Event()
    final_transaction_attempted = threading.Event()
    original_writing = household.writing
    original_transaction = api_app.state.directory.transaction

    @contextmanager
    def observe_writer(*args, **kwargs):
        with original_writing(*args, **kwargs):
            with sqlite3.connect(settings.install_db_path, isolation_level=None) as blocker:
                blocker.execute("BEGIN IMMEDIATE")
                writer_entered.set()
                yield

    @contextmanager
    def observe_transaction():
        final_transaction_attempted.set()
        with original_transaction() as connection:
            yield connection

    def record_target_delete(
        _connection,
        _cursor,
        statement,
        parameters,
        _context,
        _executemany,
    ):
        normalized = " ".join(statement.casefold().split())
        values = tuple(parameters.values()) if isinstance(parameters, dict) else parameters
        if (
            values is not None
            and target.user_id in values
            and (
                normalized.startswith("delete from membership")
                or normalized.startswith("delete from install_admin")
            )
        ):
            target_deletes.append(normalized)

    monkeypatch.setattr(household, "writing", observe_writer)
    monkeypatch.setattr(api_app.state.directory, "transaction", observe_transaction)
    event.listen(household.engine, "before_cursor_execute", record_target_delete)
    try:
        refused = api_client.delete(f"/api/admin/users/{target.user_id}")

        assert writer_entered.is_set()
        assert final_transaction_attempted.is_set()
        assert refused.status_code == 503
        assert refused.json()["error"]["code"] == "busy_try_again"
        assert target_deletes == []
        assert api_app.state.directory.get(target.user_id) is not None
        assert api_app.state.directory.household_ids(target.user_id) == [household_id]
        with household.factory() as session:
            assert (
                session.execute(
                    text("SELECT role FROM membership WHERE user_id = :user_id"),
                    {"user_id": target.user_id},
                ).scalar_one()
                == "member"
            )
        assert target.get("/api/auth/me").status_code == 200
    finally:
        event.remove(household.engine, "before_cursor_execute", record_target_delete)


def test_delete_holds_install_writer_through_directory_cleanup(
    api_app,
    api_client,
    client_as,
    household_id,
    admin_user_id,
    settings,
    monkeypatch,
):
    target = client_as("member")
    household = api_app.state.households.open(household_id)
    original_transaction = api_app.state.directory.transaction
    final_transaction_active = threading.Event()
    final_transaction_released = threading.Event()
    contention_errors = []
    lock_at_first_delete = []
    released_at_second_delete = []
    active_at_directory_delete = []

    @contextmanager
    def observe_final_transaction():
        with original_transaction() as connection:
            final_transaction_active.set()
            yield connection
        final_transaction_released.set()

    def attempt_competing_write():
        with sqlite3.connect(settings.install_db_path, timeout=0, isolation_level=None) as blocker:
            blocker.execute("BEGIN IMMEDIATE")
            blocker.execute(
                "UPDATE user SET updated_at = updated_at WHERE id = ?",
                (admin_user_id,),
            )
            blocker.rollback()

    pool = ThreadPoolExecutor(max_workers=1)
    future = None

    def start_competing_write(
        _connection,
        _cursor,
        statement,
        parameters,
        _context,
        _executemany,
    ):
        nonlocal future
        normalized = " ".join(statement.casefold().split())
        values = tuple(parameters.values()) if isinstance(parameters, dict) else parameters
        if (
            future is None
            and values is not None
            and target.user_id in values
            and normalized.startswith("delete from membership")
        ):
            lock_at_first_delete.append(
                final_transaction_active.is_set() and not final_transaction_released.is_set()
            )
            future = pool.submit(attempt_competing_write)
            try:
                future.result(timeout=2)
            except sqlite3.OperationalError as error:
                contention_errors.append(str(error))
        elif (
            values is not None
            and target.user_id in values
            and normalized.startswith("delete from install_admin")
        ):
            released_at_second_delete.append(final_transaction_released.is_set())

    def observe_directory_delete(
        _connection,
        _cursor,
        statement,
        parameters,
        _context,
        _executemany,
    ):
        normalized = " ".join(statement.casefold().split())
        values = tuple(parameters.values()) if isinstance(parameters, dict) else parameters
        if (
            values is not None
            and target.user_id in values
            and normalized.startswith("delete from user")
        ):
            active_at_directory_delete.append(not final_transaction_released.is_set())

    monkeypatch.setattr(
        api_app.state.directory,
        "transaction",
        observe_final_transaction,
    )
    event.listen(household.engine, "before_cursor_execute", start_competing_write)
    directory_engine = api_app.state.directory._engine
    assert directory_engine is not None
    event.listen(directory_engine, "before_cursor_execute", observe_directory_delete)
    try:
        deleted = api_client.delete(f"/api/admin/users/{target.user_id}")

        assert deleted.status_code == 204
        assert lock_at_first_delete == [True]
        assert len(contention_errors) == 1
        assert "locked" in contention_errors[0].casefold()
        assert released_at_second_delete == [False]
        assert active_at_directory_delete == [True]
        assert final_transaction_released.is_set()
        assert api_app.state.directory.get(target.user_id) is None
    finally:
        event.remove(household.engine, "before_cursor_execute", start_competing_write)
        event.remove(directory_engine, "before_cursor_execute", observe_directory_delete)
        pool.shutdown()


@pytest.mark.parametrize("order", ["grant-first", "delete-first"])
def test_delete_orders_final_cleanup_with_household_invite_grant(
    api_app,
    api_client,
    client_as,
    admin_user_id,
    household_id,
    monkeypatch,
    order,
):
    second_id = api_app.state.households.create(
        "Concurrent deletion grant household",
        creator=admin_user_id,
        admins=[admin_user_id],
    )
    target = client_as("member")
    target_user = api_app.state.directory.get(target.user_id)
    assert target_user is not None
    invited = api_client.post(
        f"/api/households/{second_id}/access/invites",
        json={"email": target_user.email, "role": "member"},
    )
    assert invited.status_code == 201
    invite_id = invited.json()["id"]
    token = invited.json()["link"].removeprefix("/invite/")
    first_household = api_app.state.households.open(household_id)
    second_household = api_app.state.households.open(second_id)
    original_writers = people_access_service._household_writers
    original_add = api_app.state.directory.add_household
    original_delete = api_app.state.directory.delete_user
    add_attempted = threading.Event()
    link_added = threading.Event()
    grant_responses = []
    grant_future = None
    pool = ThreadPoolExecutor(max_workers=1)

    def observe_add(user_id, requested_household_id):
        if user_id == target.user_id and requested_household_id == second_id:
            add_attempted.set()
        added = original_add(user_id, requested_household_id)
        if added and user_id == target.user_id and requested_household_id == second_id:
            link_added.set()
        return added

    def observe_delete(user_id, *, connection=None):
        if order == "delete-first" and user_id == target.user_id and connection is None:
            assert link_added.wait(2)
        if connection is None:
            return original_delete(user_id)
        return original_delete(user_id, connection=connection)

    @contextmanager
    def grant_before_deletion_writers(households, admit):
        if order == "grant-first" and not grant_responses:
            grant_responses.append(target.post(f"/api/auth/invite/{token}", json={}))
        with original_writers(households, admit) as stack:
            yield stack

    def start_grant_before_first_delete(
        _connection,
        _cursor,
        statement,
        parameters,
        _context,
        _executemany,
    ):
        nonlocal grant_future
        normalized = " ".join(statement.casefold().split())
        values = tuple(parameters.values()) if isinstance(parameters, dict) else parameters
        if (
            order == "delete-first"
            and grant_future is None
            and values is not None
            and target.user_id in values
            and normalized.startswith("delete from membership")
        ):
            grant_future = pool.submit(target.post, f"/api/auth/invite/{token}", json={})
            assert add_attempted.wait(2)

    monkeypatch.setattr(api_app.state.directory, "add_household", observe_add)
    monkeypatch.setattr(api_app.state.directory, "delete_user", observe_delete)
    monkeypatch.setattr(
        people_access_service,
        "_household_writers",
        grant_before_deletion_writers,
    )
    event.listen(
        first_household.engine,
        "before_cursor_execute",
        start_grant_before_first_delete,
    )

    try:
        deleted = api_client.delete(f"/api/admin/users/{target.user_id}")

        if order == "grant-first":
            assert len(grant_responses) == 1
            grant = grant_responses[0]
            assert deleted.status_code == 403
            assert deleted.json()["error"]["code"] == "not_allowed"
            assert grant.status_code == 200
            assert api_app.state.directory.get(target.user_id) is not None
            assert api_app.state.directory.household_ids(target.user_id) == sorted(
                [household_id, second_id]
            )
            assert target.get("/api/auth/me").status_code == 200
            with second_household.factory() as session:
                assert (
                    session.execute(
                        text(
                            """
                            SELECT role FROM membership
                            WHERE user_id = :user_id
                            """
                        ),
                        {"user_id": target.user_id},
                    ).scalar_one()
                    == "member"
                )
                assert (
                    session.execute(
                        text("SELECT used_at FROM invite WHERE id = :invite_id"),
                        {"invite_id": invite_id},
                    ).scalar_one()
                    is not None
                )
        else:
            assert grant_future is not None
            grant = grant_future.result(timeout=3)
            assert deleted.status_code == 204
            assert grant.status_code == 404
            assert grant.json()["error"]["code"] == "invite_invalid"
            assert api_app.state.directory.get(target.user_id) is None
            assert api_app.state.directory.household_ids(target.user_id) == []
            assert target.get("/api/auth/me").status_code == 401
            with second_household.factory() as session:
                assert (
                    session.execute(
                        text("SELECT 1 FROM membership WHERE user_id = :user_id"),
                        {"user_id": target.user_id},
                    ).first()
                    is None
                )
                assert (
                    session.execute(
                        text("SELECT used_at FROM invite WHERE id = :invite_id"),
                        {"invite_id": invite_id},
                    ).scalar_one()
                    is None
                )
            assert add_attempted.is_set()
            assert not link_added.is_set()
    finally:
        event.remove(
            first_household.engine,
            "before_cursor_execute",
            start_grant_before_first_delete,
        )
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


def test_create_household_waits_for_admin_deletion(
    api_app,
    admin_user_id,
    household_id,
    monkeypatch,
):
    from duckets.api import households as households_api

    target_id = api_app.state.directory.create_user(
        "creation-race-target@example.test",
        "Creation Race Target",
    )
    set_admin(
        api_app.state.households,
        api_app.state.directory,
        approver=admin_user_id,
        user_id=target_id,
        value=True,
    )
    household = api_app.state.households.open(household_id)
    first_write = threading.Event()
    release_deletion = threading.Event()
    lock_attempted = threading.Event()
    snapshot_called = threading.Event()
    creation_progress = threading.Event()

    def pause_after_first_write(
        _connection,
        _cursor,
        statement,
        _parameters,
        _context,
        _executemany,
    ):
        if " ".join(statement.casefold().split()).startswith("delete from membership"):
            first_write.set()
            assert release_deletion.wait(5)

    original_snapshot = households_api.admin_ids_for_new_household

    def observe_snapshot(*args, **kwargs):
        snapshot_called.set()
        creation_progress.set()
        return original_snapshot(*args, **kwargs)

    event.listen(household.engine, "after_cursor_execute", pause_after_first_write)
    deleter = _signed_client(api_app, admin_user_id)
    creator = _signed_client(api_app, admin_user_id)
    deletion_result = None
    creation_result = None
    observed_before_release = None
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            deletion = pool.submit(
                deleter.delete,
                f"/api/admin/users/{target_id}",
            )
            assert first_write.wait(5)

            underlying_lock = getattr(
                api_app.state.households,
                "_admin_changes_lock",
                threading.Lock(),
            )

            class ObservedLock:
                def acquire(self, *args, **kwargs):
                    if underlying_lock.locked():
                        lock_attempted.set()
                        creation_progress.set()
                    return underlying_lock.acquire(*args, **kwargs)

                def release(self):
                    underlying_lock.release()

            monkeypatch.setattr(
                api_app.state.households,
                "_admin_changes_lock",
                ObservedLock(),
                raising=False,
            )
            monkeypatch.setattr(
                households_api,
                "admin_ids_for_new_household",
                observe_snapshot,
            )
            creation = pool.submit(
                creator.post,
                "/api/households",
                json={"name": "Creation after deletion"},
            )
            assert creation_progress.wait(5)
            observed_before_release = (
                lock_attempted.is_set(),
                snapshot_called.is_set(),
                creation.done(),
            )
            release_deletion.set()
            deletion_result = deletion.result(timeout=5)
            creation_result = creation.result(timeout=5)
    finally:
        release_deletion.set()
        event.remove(household.engine, "after_cursor_execute", pause_after_first_write)
        deleter.close()
        creator.close()

    assert deletion_result is not None and deletion_result.status_code == 204
    assert creation_result is not None and creation_result.status_code == 201
    created_id = creation_result.json()["id"]
    created_household = api_app.state.households.open(created_id)
    with created_household.factory() as session:
        trusted_admins = {
            row[0] for row in session.execute(text("SELECT user_id FROM install_admin")).all()
        }
    assert trusted_admins == {admin_user_id}
    assert observed_before_release == (True, False, False)
    assert api_app.state.directory.get(target_id) is None
    for current_id in api_app.state.households.ids():
        current = api_app.state.households.open(current_id)
        with current.factory() as session:
            assert (
                session.execute(
                    text("SELECT 1 FROM install_admin WHERE user_id = :user_id"),
                    {"user_id": target_id},
                ).first()
                is None
            )


def test_admin_deletion_waits_for_household_creation(
    api_app,
    admin_user_id,
    household_id,
    monkeypatch,
):
    from duckets.api import households as households_api

    target_id = api_app.state.directory.create_user(
        "deletion-race-target@example.test",
        "Deletion Race Target",
    )
    set_admin(
        api_app.state.households,
        api_app.state.directory,
        approver=admin_user_id,
        user_id=target_id,
        value=True,
    )
    snapshot_read = threading.Event()
    release_creation = threading.Event()
    lock_attempted = threading.Event()
    deletion_started = threading.Event()
    deletion_progress = threading.Event()
    original_snapshot = households_api.admin_ids_for_new_household
    original_delete = people_access_service._delete_account_from_household

    def pause_after_snapshot(*args, **kwargs):
        result = original_snapshot(*args, **kwargs)
        snapshot_read.set()
        assert release_creation.wait(5)
        return result

    def observe_delete(*args, **kwargs):
        deletion_started.set()
        deletion_progress.set()
        return original_delete(*args, **kwargs)

    monkeypatch.setattr(
        households_api,
        "admin_ids_for_new_household",
        pause_after_snapshot,
    )
    creator = _signed_client(api_app, admin_user_id)
    deleter = _signed_client(api_app, admin_user_id)
    observed_before_release = None
    deletion_result = None
    creation_result = None
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            creation = pool.submit(
                creator.post,
                "/api/households",
                json={"name": "Creation before deletion"},
            )
            assert snapshot_read.wait(5)

            underlying_lock = getattr(
                api_app.state.households,
                "_admin_changes_lock",
                threading.Lock(),
            )

            class ObservedLock:
                def acquire(self, *args, **kwargs):
                    if underlying_lock.locked():
                        lock_attempted.set()
                        deletion_progress.set()
                    return underlying_lock.acquire(*args, **kwargs)

                def release(self):
                    underlying_lock.release()

            monkeypatch.setattr(
                api_app.state.households,
                "_admin_changes_lock",
                ObservedLock(),
                raising=False,
            )
            monkeypatch.setattr(
                people_access_service,
                "_delete_account_from_household",
                observe_delete,
            )
            deletion = pool.submit(
                deleter.delete,
                f"/api/admin/users/{target_id}",
            )
            assert deletion_progress.wait(5)
            observed_before_release = (
                lock_attempted.is_set(),
                deletion_started.is_set(),
            )
            release_creation.set()
            creation_result = creation.result(timeout=5)
            deletion_result = deletion.result(timeout=5)
    finally:
        release_creation.set()
        creator.close()
        deleter.close()

    assert creation_result is not None and creation_result.status_code == 201
    assert deletion_result is not None and deletion_result.status_code == 204
    assert observed_before_release == (True, False)
    assert api_app.state.directory.get(target_id) is None
    for current_id in api_app.state.households.ids():
        current = api_app.state.households.open(current_id)
        with current.factory() as session:
            assert (
                session.execute(
                    text("SELECT 1 FROM install_admin WHERE user_id = :user_id"),
                    {"user_id": target_id},
                ).first()
                is None
            )


def test_promotion_waits_for_household_creation(
    api_app,
    admin_user_id,
    household_id,
    monkeypatch,
):
    from duckets.api import households as households_api

    target_id = api_app.state.directory.create_user(
        "promotion-race-target@example.test",
        "Promotion Race Target",
    )
    snapshot_read = threading.Event()
    release_creation = threading.Event()
    lock_attempted = threading.Event()
    promotion_started = threading.Event()
    promotion_progress = threading.Event()
    original_snapshot = households_api.admin_ids_for_new_household
    original_grant = people_access_service._grant_admin_trust

    def pause_after_snapshot(*args, **kwargs):
        result = original_snapshot(*args, **kwargs)
        snapshot_read.set()
        assert release_creation.wait(5)
        return result

    def observe_promotion(*args, **kwargs):
        promotion_started.set()
        promotion_progress.set()
        return original_grant(*args, **kwargs)

    monkeypatch.setattr(
        households_api,
        "admin_ids_for_new_household",
        pause_after_snapshot,
    )
    creator = _signed_client(api_app, admin_user_id)
    promoter = _signed_client(api_app, admin_user_id)
    observed_before_release = None
    promotion_result = None
    creation_result = None
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            creation = pool.submit(
                creator.post,
                "/api/households",
                json={"name": "Creation before promotion"},
            )
            assert snapshot_read.wait(5)

            underlying_lock = getattr(
                api_app.state.households,
                "_admin_changes_lock",
                threading.Lock(),
            )

            class ObservedLock:
                def acquire(self, *args, **kwargs):
                    if underlying_lock.locked():
                        lock_attempted.set()
                        promotion_progress.set()
                    return underlying_lock.acquire(*args, **kwargs)

                def release(self):
                    underlying_lock.release()

            monkeypatch.setattr(
                api_app.state.households,
                "_admin_changes_lock",
                ObservedLock(),
                raising=False,
            )
            monkeypatch.setattr(
                people_access_service,
                "_grant_admin_trust",
                observe_promotion,
            )
            promotion = pool.submit(
                promoter.patch,
                f"/api/admin/users/{target_id}",
                json={"admin": True},
            )
            assert promotion_progress.wait(5)
            observed_before_release = (
                lock_attempted.is_set(),
                promotion_started.is_set(),
            )
            release_creation.set()
            creation_result = creation.result(timeout=5)
            promotion_result = promotion.result(timeout=5)
    finally:
        release_creation.set()
        creator.close()
        promoter.close()

    assert creation_result is not None and creation_result.status_code == 201
    assert promotion_result is not None and promotion_result.status_code == 200
    assert observed_before_release == (True, False)
    target = api_app.state.directory.get(target_id)
    assert target is not None and target.is_admin
    for current_id in api_app.state.households.ids():
        current = api_app.state.households.open(current_id)
        with current.factory() as session:
            assert (
                session.execute(
                    text("SELECT 1 FROM install_admin WHERE user_id = :user_id"),
                    {"user_id": target_id},
                ).first()
                is not None
            )


def test_admin_change_lock_timeout_is_busy(
    api_app,
    api_client,
    admin_user_id,
    household_id,
    monkeypatch,
):
    target_id = api_app.state.directory.create_user(
        "busy-lock-target@example.test",
        "Busy Lock Target",
    )
    set_admin(
        api_app.state.households,
        api_app.state.directory,
        approver=admin_user_id,
        user_id=target_id,
        value=True,
    )
    listed_before = set(api_app.state.households.ids())
    admin_lock = threading.Lock()
    assert admin_lock.acquire()
    monkeypatch.setattr(
        api_app.state.households,
        "_admin_changes_lock",
        admin_lock,
        raising=False,
    )
    monkeypatch.setattr(
        people_access_service,
        "ADMIN_CHANGE_WAIT_SECONDS",
        0.01,
        raising=False,
    )
    try:
        created = api_client.post(
            "/api/households",
            json={"name": "Blocked by Admin lock"},
        )
        deleted = api_client.delete(f"/api/admin/users/{target_id}")
    finally:
        admin_lock.release()

    assert created.status_code == 503
    assert created.json()["error"]["code"] == "household_busy"
    assert deleted.status_code == 503
    assert deleted.json()["error"]["code"] == "household_busy"
    assert set(api_app.state.households.ids()) == listed_before
    target = api_app.state.directory.get(target_id)
    assert target is not None and target.is_admin
    household = api_app.state.households.open(household_id)
    with household.factory() as session:
        assert (
            session.execute(
                text("SELECT 1 FROM install_admin WHERE user_id = :user_id"),
                {"user_id": target_id},
            ).first()
            is not None
        )


def test_admin_changes_lock_taken_before_writers(
    api_app,
    api_client,
    admin_user_id,
    household_id,
    monkeypatch,
):
    from duckets.api import admin as admin_api

    api_app.state.households.create(
        "Lock order household",
        creator=admin_user_id,
        admins=[admin_user_id],
    )
    deletion_target = api_app.state.directory.create_user(
        "lock-order-delete@example.test",
        "Lock Order Delete",
    )
    set_admin(
        api_app.state.households,
        api_app.state.directory,
        approver=admin_user_id,
        user_id=deletion_target,
        value=True,
    )
    promotion_target = api_app.state.directory.create_user(
        "lock-order-promote@example.test",
        "Lock Order Promote",
    )
    trace = []
    underlying_lock = getattr(
        api_app.state.households,
        "_admin_changes_lock",
        threading.Lock(),
    )

    class ObservedLock:
        def acquire(self, *args, **kwargs):
            trace.append("admin-lock")
            return underlying_lock.acquire(*args, **kwargs)

        def release(self):
            underlying_lock.release()

    monkeypatch.setattr(
        api_app.state.households,
        "_admin_changes_lock",
        ObservedLock(),
        raising=False,
    )
    original_admit = admin_api.acquire_write_admission

    def observe_admission(*args, **kwargs):
        trace.append("admission")
        return original_admit(*args, **kwargs)

    monkeypatch.setattr(
        admin_api,
        "acquire_write_admission",
        observe_admission,
    )
    for current_id in api_app.state.households.ids():
        current = api_app.state.households.open(current_id)
        original_writing = current.writing

        @contextmanager
        def observe_writing(
            *args,
            _writing=original_writing,
            **kwargs,
        ):
            trace.append("writer")
            with _writing(*args, **kwargs):
                yield

        monkeypatch.setattr(current, "writing", observe_writing)

    original_transaction = api_app.state.directory.transaction

    @contextmanager
    def observe_transaction(*args, **kwargs):
        trace.append("install-transaction")
        with original_transaction(*args, **kwargs) as connection:
            yield connection

    monkeypatch.setattr(
        api_app.state.directory,
        "transaction",
        observe_transaction,
    )

    operations = [
        (
            "deletion",
            lambda: api_client.delete(
                f"/api/admin/users/{deletion_target}",
            ),
            204,
        ),
        (
            "promotion",
            lambda: api_client.patch(
                f"/api/admin/users/{promotion_target}",
                json={"admin": True},
            ),
            200,
        ),
        (
            "creation",
            lambda: api_client.post(
                "/api/households",
                json={"name": "Lock order creation"},
            ),
            201,
        ),
    ]
    traces = {}
    for name, operation, expected_status in operations:
        trace.clear()
        response = operation()
        assert response.status_code == expected_status
        traces[name] = list(trace)

    for name, current_trace in traces.items():
        assert current_trace[0] == "admin-lock", (name, current_trace)
        lock_index = current_trace.index("admin-lock")
        for index, item in enumerate(current_trace):
            if item in {"admission", "writer", "install-transaction"}:
                assert lock_index < index, (name, current_trace)
    assert set(traces["deletion"]) >= {
        "admission",
        "writer",
        "install-transaction",
    }
    assert set(traces["promotion"]) >= {
        "admission",
        "writer",
        "install-transaction",
    }
    assert traces["creation"] == ["admin-lock"]


def test_admin_changes_lock_refuses_read_only_registry(api_app, monkeypatch):
    from duckets.households.errors import ReadOnlyRegistry

    monkeypatch.setattr(api_app.state.households, "_read_only", True)
    with pytest.raises(ReadOnlyRegistry):
        with api_app.state.households.changing_admins(0):
            pass


@pytest.mark.parametrize("change", ["delete", "demote"])
def test_create_household_refuses_admin_revoked_while_waiting(
    api_app,
    api_client,
    admin_user_id,
    household_id,
    monkeypatch,
    change,
):
    from duckets.api import households as households_api

    target_id = api_app.state.directory.create_user(
        f"revoked-creator-{change}@example.test",
        "Revoked Creator",
    )
    set_admin(
        api_app.state.households,
        api_app.state.directory,
        approver=admin_user_id,
        user_id=target_id,
        value=True,
    )
    creator = _signed_client(api_app, target_id)
    household = api_app.state.households.open(household_id)
    original_writing = household.writing
    revocation_started = threading.Event()
    release_revocation = threading.Event()
    creation_attempted = threading.Event()
    snapshot_called = threading.Event()
    revocation_thread = None

    @contextmanager
    def pause_before_revocation(*args, **kwargs):
        nonlocal revocation_thread
        revocation_thread = threading.get_ident()
        revocation_started.set()
        assert release_revocation.wait(5)
        with original_writing(*args, **kwargs):
            yield

    underlying_lock = api_app.state.households._admin_changes_lock

    class ObservedLock:
        def acquire(self, *args, **kwargs):
            if (
                revocation_thread is not None
                and threading.get_ident() != revocation_thread
                and underlying_lock.locked()
            ):
                creation_attempted.set()
            return underlying_lock.acquire(*args, **kwargs)

        def release(self):
            underlying_lock.release()

    original_snapshot = households_api.admin_ids_for_new_household

    def observe_snapshot(*args, **kwargs):
        snapshot_called.set()
        return original_snapshot(*args, **kwargs)

    monkeypatch.setattr(
        api_app.state.households,
        "_admin_changes_lock",
        ObservedLock(),
    )
    monkeypatch.setattr(household, "writing", pause_before_revocation)
    monkeypatch.setattr(
        households_api,
        "admin_ids_for_new_household",
        observe_snapshot,
    )
    listed_before = set(api_app.state.households.ids())
    creation_result = None
    revocation_result = None
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            if change == "delete":
                revocation = pool.submit(
                    api_client.delete,
                    f"/api/admin/users/{target_id}",
                )
            else:
                revocation = pool.submit(
                    api_client.patch,
                    f"/api/admin/users/{target_id}",
                    json={"admin": False},
                )
            assert revocation_started.wait(5)
            creation = pool.submit(
                creator.post,
                "/api/households",
                json={"name": f"Revoked creator {change}"},
            )
            assert creation_attempted.wait(5)
            assert not creation.done()
            release_revocation.set()
            revocation_result = revocation.result(timeout=5)
            creation_result = creation.result(timeout=5)
    finally:
        release_revocation.set()
        creator.close()

    assert revocation_result is not None
    assert revocation_result.status_code == (204 if change == "delete" else 200)
    assert creation_result is not None and creation_result.status_code == 403
    assert creation_result.json()["error"]["code"] == "not_allowed"
    assert not snapshot_called.is_set()
    assert set(api_app.state.households.ids()) == listed_before


def test_demotion_rechecks_approver_trust_after_writer_wait(
    api_app,
    api_client,
    admin_user_id,
    household_id,
    monkeypatch,
):
    target_id = api_app.state.directory.create_user(
        "demotion-wait-target@example.test",
        "Demotion Wait Target",
    )
    backup_id = api_app.state.directory.create_user(
        "demotion-wait-backup@example.test",
        "Demotion Wait Backup",
    )
    for user_id in (target_id, backup_id):
        set_admin(
            api_app.state.households,
            api_app.state.directory,
            approver=admin_user_id,
            user_id=user_id,
            value=True,
        )

    household = api_app.state.households.open(household_id)
    original_writing = household.writing
    writer_attempted = threading.Event()

    @contextmanager
    def observe_writer_wait(*args, **kwargs):
        writer_attempted.set()
        with original_writing(*args, **kwargs):
            yield

    monkeypatch.setattr(household, "writing", observe_writer_wait)
    expected_trust = None
    with ThreadPoolExecutor(max_workers=1) as pool:
        with original_writing():
            demotion = pool.submit(
                api_client.patch,
                f"/api/admin/users/{target_id}",
                json={"admin": False},
            )
            assert writer_attempted.wait(5)
            with household.factory() as session:
                session.execute(
                    text("DELETE FROM install_admin WHERE user_id = :user_id"),
                    {"user_id": admin_user_id},
                )
                session.commit()
                expected_trust = {
                    row[0]
                    for row in session.execute(text("SELECT user_id FROM install_admin")).all()
                }
        response = demotion.result(timeout=5)

    assert response.status_code == 403
    assert response.json()["error"]["code"] == "not_allowed"
    target = api_app.state.directory.get(target_id)
    assert target is not None and target.is_admin
    with household.factory() as session:
        trusted_admins = {
            row[0] for row in session.execute(text("SELECT user_id FROM install_admin")).all()
        }
    assert expected_trust == {target_id, backup_id}
    assert trusted_admins == expected_trust
