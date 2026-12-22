import asyncio
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from duckets.api import auth as auth_api
from duckets.api import deps
from duckets.api.access import household_read_authority
from duckets.auth.directory import DatabaseBusy, UnknownUser
from duckets.households.errors import HouseholdBusy, UnknownHousehold
from duckets.models.access import Principal
from duckets.services.people_access import remove_household_user, set_admin
from tests.api.conftest import _signed_client


def test_member_cannot_do_owner_things(client_as, hh):
    response = client_as("member").post(
        f"{hh}/access/invites",
        json={"email": "new@example.test", "role": "member"},
    )
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "not_allowed"


def test_owner_cannot_change_an_owner(api_app, client_as, hh, admin_user_id):
    acting_owner = client_as("owner")
    client_as("owner")
    target = api_app.state.directory.find("owner-2@example.test")
    assert target is not None

    response = acting_owner.patch(
        f"{hh}/access/users/{target.id}",
        json={"role": "member"},
    )
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "unknown_user"

    admin_response = acting_owner.patch(
        f"{hh}/access/users/{admin_user_id}",
        json={"role": "member"},
    )
    assert admin_response.status_code == 404
    assert admin_response.json()["error"]["code"] == "unknown_user"


def test_owner_cannot_manage_a_trusted_admin_with_a_member_row(
    api_app,
    api_client,
    client_as,
    hh,
    household_id,
    admin_user_id,
):
    owner = client_as("owner")
    api_app.state.directory.add_household(admin_user_id, household_id)
    household = api_app.state.households.open(household_id)
    with household.factory() as session:
        session.execute(
            text(
                """
                INSERT INTO membership (user_id, role, viewer_until, created_at)
                VALUES (:user_id, 'member', NULL, '2026-12-20T00:00:00+00:00')
                """
            ),
            {"user_id": admin_user_id},
        )
        session.commit()
    admin_session_id = api_app.state.sessions.list(admin_user_id)[0].id

    responses = (
        owner.patch(
            f"{hh}/access/users/{admin_user_id}",
            json={"role": "view_only"},
        ),
        owner.delete(f"{hh}/access/users/{admin_user_id}"),
        owner.get(f"{hh}/access/users/{admin_user_id}/sessions"),
        owner.delete(f"{hh}/access/sessions/{admin_session_id}"),
        owner.delete(f"{hh}/access/users/{admin_user_id}/sessions"),
    )

    assert [response.status_code for response in responses] == [404, 404, 404, 404, 404]
    assert (
        api_app.state.sessions.lookup(
            api_client.cookies["duckets_session"],
            datetime.now(UTC),
        )
        is not None
    )
    with household.factory() as session:
        assert (
            session.execute(
                text("SELECT role FROM membership WHERE user_id = :user_id"),
                {"user_id": admin_user_id},
            ).scalar_one()
            == "member"
        )
        assert (
            session.execute(
                text("SELECT 1 FROM install_admin WHERE user_id = :user_id"),
                {"user_id": admin_user_id},
            ).first()
            is not None
        )


def test_owner_cannot_remove_another_owner(client_as, hh, api_app):
    acting_owner = client_as("owner")
    target = client_as("owner")

    response = acting_owner.delete(f"{hh}/access/users/{target.user_id}")

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "unknown_user"
    household = api_app.state.households.open(hh.rsplit("/", 1)[1])
    with household.factory() as session:
        assert (
            session.execute(
                text("SELECT role FROM membership WHERE user_id = :user_id"),
                {"user_id": target.user_id},
            ).scalar_one()
            == "owner"
        )


def test_owner_cannot_make_a_member_an_owner(client_as, hh):
    owner = client_as("owner")
    member = client_as("member")

    response = owner.patch(
        f"{hh}/access/users/{member.user_id}",
        json={"role": "owner"},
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


def test_household_link_add_reports_ownership(api_app, household_id):
    user_id = api_app.state.directory.create_user("link-report@example.test", "Link Report")

    assert api_app.state.directory.add_household(user_id, household_id) is True
    assert api_app.state.directory.add_household(user_id, household_id) is False


def test_admin_without_local_trust_uses_their_owner_membership_to_issue_invites(
    api_app,
    api_client,
    admin_user_id,
    household_id,
    hh,
):
    backup_id = api_app.state.directory.create_user("issuer-backup@example.test", "Backup")
    set_admin(
        api_app.state.households,
        api_app.state.directory,
        approver=admin_user_id,
        user_id=backup_id,
        value=True,
    )
    api_app.state.directory.add_household(admin_user_id, household_id)
    household = api_app.state.households.open(household_id)
    with household.factory() as session:
        session.execute(
            text(
                """
                INSERT INTO membership (user_id, role, viewer_until, created_at)
                VALUES (:user_id, 'owner', NULL, '2026-12-20T00:00:00+00:00')
                """
            ),
            {"user_id": admin_user_id},
        )
        session.execute(
            text("DELETE FROM install_admin WHERE user_id = :user_id"),
            {"user_id": admin_user_id},
        )
        session.commit()

    member = api_client.post(
        f"{hh}/access/invites",
        json={"email": "owner-effective@example.test", "role": "member"},
    )
    owner = api_client.post(
        f"{hh}/access/invites",
        json={"email": "owner-effective-admin@example.test", "role": "owner"},
    )

    assert member.status_code == 201
    assert owner.status_code == 403
    assert owner.json()["error"]["code"] == "not_allowed"


def test_household_invite_replaces_leftover_membership_without_link(
    api_app,
    client_as,
    hh,
    household_id,
):
    target_id = api_app.state.directory.create_user(
        "leftover-membership@example.test",
        "Leftover Membership",
    )
    household = api_app.state.households.open(household_id)
    with household.factory() as session:
        session.execute(
            text(
                """
                INSERT INTO membership (user_id, role, viewer_until, created_at)
                VALUES (:user_id, 'owner', NULL, '2026-12-20T00:00:00+00:00')
                """
            ),
            {"user_id": target_id},
        )
        session.commit()
    owner = client_as("owner")
    invited = owner.post(
        f"{hh}/access/invites",
        json={"email": "leftover-membership@example.test", "role": "member"},
    )
    assert invited.status_code == 201
    token = invited.json()["link"].removeprefix("/invite/")
    target = _signed_client(api_app, target_id)
    try:
        accepted = target.post(f"/api/auth/invite/{token}", json={})
    finally:
        target.close()

    assert accepted.status_code == 200
    assert api_app.state.directory.household_ids(target_id) == [household_id]
    with household.factory() as session:
        assert (
            session.execute(
                text("SELECT role FROM membership WHERE user_id = :user_id"),
                {"user_id": target_id},
            ).scalar_one()
            == "member"
        )


def test_admin_membership_without_directory_link_is_unknown(
    api_app,
    api_client,
    admin_user_id,
    household_id,
    hh,
):
    backup_id = api_app.state.directory.create_user("link-backup@example.test", "Link Backup")
    set_admin(
        api_app.state.households,
        api_app.state.directory,
        approver=admin_user_id,
        user_id=backup_id,
        value=True,
    )
    household = api_app.state.households.open(household_id)
    with household.factory() as session:
        session.execute(
            text(
                """
                INSERT INTO membership (user_id, role, viewer_until, created_at)
                VALUES (:user_id, 'owner', NULL, '2026-12-20T00:00:00+00:00')
                """
            ),
            {"user_id": admin_user_id},
        )
        session.execute(
            text("DELETE FROM install_admin WHERE user_id = :user_id"),
            {"user_id": admin_user_id},
        )
        session.commit()
    assert household_id not in api_app.state.directory.household_ids(admin_user_id)

    response = api_client.get(f"{hh}/accounts")

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "unknown_household"


def test_invite_redeems_under_the_creators_effective_owner_membership(
    api_app,
    api_client,
    anon_client,
    admin_user_id,
    household_id,
    hh,
):
    invited = api_client.post(
        f"{hh}/access/invites",
        json={"email": "effective-redeem@example.test", "role": "member"},
    )
    assert invited.status_code == 201
    token = invited.json()["link"].removeprefix("/invite/")
    backup_id = api_app.state.directory.create_user("redeem-backup@example.test", "Backup")
    set_admin(
        api_app.state.households,
        api_app.state.directory,
        approver=admin_user_id,
        user_id=backup_id,
        value=True,
    )
    api_app.state.directory.add_household(admin_user_id, household_id)
    household = api_app.state.households.open(household_id)
    with household.factory() as session:
        session.execute(
            text(
                """
                INSERT INTO membership (user_id, role, viewer_until, created_at)
                VALUES (:user_id, 'owner', NULL, '2026-12-20T00:00:00+00:00')
                """
            ),
            {"user_id": admin_user_id},
        )
        session.execute(
            text("DELETE FROM install_admin WHERE user_id = :user_id"),
            {"user_id": admin_user_id},
        )
        session.commit()

    accepted = anon_client.post(
        f"/api/auth/invite/{token}",
        json={
            "display_name": "Effective Redeemer",
            "password": "Effective-redeem-secret-8472!",
        },
    )

    assert accepted.status_code == 201
    assert api_app.state.directory.find("effective-redeem@example.test") is not None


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


def test_invite_id_revokes_the_created_grant(anon_client, client_as, hh):
    created = client_as("owner").post(
        f"{hh}/access/invites",
        json={"email": "revoked@example.test", "role": "member"},
    )
    assert created.status_code == 201
    token = created.json()["link"].removeprefix("/invite/")
    client = client_as("owner")
    response = client.delete(f"{hh}/access/invites/{created.json()['id']}")

    assert response.status_code == 204
    assert anon_client.get(f"/api/auth/invite/{token}").status_code == 404


@pytest.mark.parametrize("kind", ["household", "admin"])
def test_invite_signup_refuses_invalid_display_name(
    api_client,
    anon_client,
    household_id,
    kind,
):
    if kind == "admin":
        created = api_client.post(
            "/api/admin/invites",
            json={"email": "invalid-name@example.test", "admin": True},
        )
    else:
        created = api_client.post(
            f"/api/households/{household_id}/access/invites",
            json={"email": "invalid-name@example.test", "role": "member"},
        )
    token = created.json()["link"].removeprefix("/invite/")

    refused = anon_client.post(
        f"/api/auth/invite/{token}",
        json={
            "display_name": " invalid ",
            "password": "Invite-invalid-secret-8472!",
        },
    )
    assert refused.status_code == 422
    assert refused.json()["error"]["code"] == "invalid"
    assert anon_client.get(f"/api/auth/invite/{token}").status_code == 200


@pytest.mark.parametrize("kind", ["household", "admin"])
def test_invite_signup_uses_argon_admission(
    api_app,
    api_client,
    anon_client,
    household_id,
    monkeypatch,
    kind,
):
    if kind == "admin":
        created = api_client.post(
            "/api/admin/invites",
            json={"email": f"argon-{kind}@example.test", "admin": True},
        )
    else:
        created = api_client.post(
            f"/api/households/{household_id}/access/invites",
            json={"email": f"argon-{kind}@example.test", "role": "member"},
        )
    token = created.json()["link"].removeprefix("/invite/")

    async def exhausted(*_args, **_kwargs):
        raise TimeoutError

    monkeypatch.setattr("duckets.api.auth._run_argon", exhausted)
    response = anon_client.post(
        f"/api/auth/invite/{token}",
        json={
            "display_name": "Argon Invite",
            "password": "Invite-argon-secret-8472!",
        },
    )

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "busy_try_again"


@pytest.mark.parametrize("kind", ("household", "admin"))
def test_existing_invite_acceptance_ignores_password_without_hashing(
    api_app,
    api_client,
    client_as,
    hh,
    monkeypatch,
    kind,
):
    target_id = api_app.state.directory.create_user(
        f"existing-{kind}@example.test",
        "Existing Invitee",
    )
    if kind == "admin":
        created = api_client.post(
            "/api/admin/invites",
            json={"email": f"existing-{kind}@example.test", "admin": True},
        )
    else:
        created = client_as("owner").post(
            f"{hh}/access/invites",
            json={"email": f"existing-{kind}@example.test", "role": "member"},
        )
    token = created.json()["link"].removeprefix("/invite/")
    client = _signed_client(api_app, target_id)
    calls = []
    real_hash = auth_api.hash_password

    def record_hash(password):
        calls.append(password)
        return real_hash(password)

    monkeypatch.setattr(auth_api, "hash_password", record_hash)
    try:
        response = client.post(
            f"/api/auth/invite/{token}",
            json={"password": "x"},
        )
    finally:
        client.close()

    assert response.status_code == 200
    assert calls == []


@pytest.mark.parametrize(
    "token",
    ("admin.not-a-real-code", "0123456789abcdef.not-a-real-code"),
)
def test_invalid_invite_precedes_password_validation(
    anon_client,
    monkeypatch,
    token,
):
    calls = []
    real_hash = auth_api.hash_password

    def record_hash(password):
        calls.append(password)
        return real_hash(password)

    monkeypatch.setattr(auth_api, "hash_password", record_hash)

    response = anon_client.post(
        f"/api/auth/invite/{token}",
        json={"display_name": "Invalid Invite", "password": "x"},
    )

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "invite_invalid"
    assert calls == []


def test_spent_invite_precedes_password_validation(
    api_client,
    anon_client,
    hh,
    monkeypatch,
):
    created = api_client.post(
        f"{hh}/access/invites",
        json={"email": "spent-order@example.test", "role": "member"},
    )
    token = created.json()["link"].removeprefix("/invite/")
    first = anon_client.post(
        f"/api/auth/invite/{token}",
        json={
            "display_name": "Spent Order",
            "password": "Spent-order-secret-8472!",
        },
    )
    assert first.status_code == 201
    calls = []
    real_hash = auth_api.hash_password

    def record_hash(password):
        calls.append(password)
        return real_hash(password)

    monkeypatch.setattr(auth_api, "hash_password", record_hash)

    response = anon_client.post(
        f"/api/auth/invite/{token}",
        json={"display_name": "Spent Again", "password": "x"},
    )

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "invite_invalid"
    assert calls == []


@pytest.mark.parametrize("kind", ("household", "admin"))
def test_invite_race_maps_unknown_user_to_invalid_invite(
    api_app,
    api_client,
    client_as,
    hh,
    monkeypatch,
    kind,
):
    target_id = api_app.state.directory.create_user(
        f"missing-{kind}@example.test",
        "Missing Invite",
    )
    if kind == "admin":
        created = api_client.post(
            "/api/admin/invites",
            json={"email": f"missing-{kind}@example.test", "admin": True},
        )
        function_name = "accept_admin_invite"
    else:
        created = client_as("owner").post(
            f"{hh}/access/invites",
            json={"email": f"missing-{kind}@example.test", "role": "member"},
        )
        function_name = "accept_household_invite"
    token = created.json()["link"].removeprefix("/invite/")
    client = _signed_client(api_app, target_id)

    def deleted(*_args, **_kwargs):
        raise UnknownUser()

    monkeypatch.setattr(auth_api, function_name, deleted)
    try:
        response = client.post(f"/api/auth/invite/{token}", json={})
    finally:
        client.close()

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "invite_invalid"


def test_invite_acceptance_releases_the_argon_permit_before_waiting_for_a_writer(
    api_app,
    api_client,
    anon_client,
    hh,
    monkeypatch,
):
    created = api_client.post(
        f"{hh}/access/invites",
        json={"email": "permit-release@example.test", "role": "member"},
    )
    token = created.json()["link"].removeprefix("/invite/")
    api_app.state.sign_in_semaphore = asyncio.Semaphore(1)
    household = api_app.state.households.open(hh.rsplit("/", 1)[1])
    original_writing = household.writing
    attempted = threading.Event()

    @contextmanager
    def observe_wait(*args, **kwargs):
        attempted.set()
        with original_writing(*args, **kwargs):
            yield

    monkeypatch.setattr(household, "writing", observe_wait)
    pool = ThreadPoolExecutor(max_workers=1)
    try:
        with original_writing():
            future = pool.submit(
                anon_client.post,
                f"/api/auth/invite/{token}",
                json={
                    "display_name": "Permit Release",
                    "password": "Permit-release-secret-8472!",
                },
            )
            assert attempted.wait(2)
            assert not api_app.state.sign_in_semaphore.locked()

        assert future.result(timeout=3).status_code == 201
    finally:
        pool.shutdown()


def test_invite_acceptance_keeps_database_work_off_the_event_loop(
    api_app,
    api_client,
    anon_client,
    hh,
    monkeypatch,
):
    created = api_client.post(
        f"{hh}/access/invites",
        json={"email": "off-loop@example.test", "role": "member"},
    )
    token = created.json()["link"].removeprefix("/invite/")
    observed = []

    def off_loop(name, function):
        def call(*args, **kwargs):
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                observed.append(name)
                return function(*args, **kwargs)
            raise AssertionError(f"{name} ran on the event-loop thread")

        return call

    monkeypatch.setattr(
        auth_api,
        "signed_in",
        off_loop("signed_in", auth_api.signed_in),
    )
    monkeypatch.setattr(
        auth_api,
        "accept_household_invite",
        off_loop("accept_household_invite", auth_api.accept_household_invite),
    )
    monkeypatch.setattr(
        api_app.state.sessions,
        "start",
        off_loop("session.start", api_app.state.sessions.start),
    )

    accepted = anon_client.post(
        f"/api/auth/invite/{token}",
        json={
            "display_name": "Off Loop",
            "password": "Off-loop-secret-8472!",
        },
    )

    assert accepted.status_code == 201
    assert observed == ["signed_in", "accept_household_invite", "session.start"]


def test_double_household_invite_acceptance_keeps_its_one_link(
    api_app,
    client_as,
    hh,
    monkeypatch,
):
    owner = client_as("owner")
    target_id = api_app.state.directory.create_user("double-invite@example.test", "Double Invite")
    created = owner.post(
        f"{hh}/access/invites",
        json={"email": "double-invite@example.test", "role": "member"},
    )
    token = created.json()["link"].removeprefix("/invite/")
    first = _signed_client(api_app, target_id)
    second = _signed_client(api_app, target_id)
    household_id = hh.rsplit("/", 1)[1]
    household = api_app.state.households.open(household_id)
    original_writing = household.writing
    original_add = api_app.state.directory.add_household
    active_writers = 0
    add_inside_writer = []
    state_lock = threading.Lock()

    @contextmanager
    def observe_writing(*args, **kwargs):
        nonlocal active_writers
        with original_writing(*args, **kwargs):
            with state_lock:
                active_writers += 1
            try:
                yield
            finally:
                with state_lock:
                    active_writers -= 1

    def observe_add(*args, **kwargs):
        with state_lock:
            add_inside_writer.append(active_writers > 0)
        return original_add(*args, **kwargs)

    monkeypatch.setattr(household, "writing", observe_writing)
    monkeypatch.setattr(api_app.state.directory, "add_household", observe_add)
    barrier = threading.Barrier(2)

    def submit(client):
        barrier.wait()
        return client.post(f"/api/auth/invite/{token}", json={})

    pool = ThreadPoolExecutor(max_workers=2)
    try:
        futures = [pool.submit(submit, first), pool.submit(submit, second)]
        responses = [future.result(timeout=3) for future in futures]
    finally:
        pool.shutdown()
        first.close()
        second.close()

    assert sorted(response.status_code for response in responses) == [200, 409]
    assert add_inside_writer == [True]
    assert api_app.state.directory.household_ids(target_id) == [household_id]
    with household.factory() as session:
        assert (
            session.execute(
                text("SELECT 1 FROM membership WHERE user_id = :user_id"),
                {"user_id": target_id},
            ).first()
            is not None
        )


def test_failed_double_accept_cleans_its_link_before_releasing_the_writer(
    api_app,
    client_as,
    hh,
    monkeypatch,
):
    owner = client_as("owner")
    target_id = api_app.state.directory.create_user(
        "failed-double-invite@example.test",
        "Failed Double",
    )
    created = owner.post(
        f"{hh}/access/invites",
        json={"email": "failed-double-invite@example.test", "role": "member"},
    )
    token = created.json()["link"].removeprefix("/invite/")
    first = _signed_client(api_app, target_id)
    second = _signed_client(api_app, target_id)
    household_id = hh.rsplit("/", 1)[1]
    household = api_app.state.households.open(household_id)
    original_factory = household.factory
    original_writing = household.writing
    original_remove = api_app.state.directory.remove_household
    active_writers = 0
    cleanup_inside_writer = []
    failed_commit = False
    commit_attempted = threading.Event()
    release_commit = threading.Event()
    second_done = threading.Event()
    state_lock = threading.Lock()

    @contextmanager
    def observe_writing(*args, **kwargs):
        nonlocal active_writers
        with original_writing(*args, **kwargs):
            with state_lock:
                active_writers += 1
            try:
                yield
            finally:
                with state_lock:
                    active_writers -= 1

    @contextmanager
    def fail_first_commit():
        with original_factory() as session:
            original_commit = session.commit

            def commit():
                nonlocal failed_commit
                with state_lock:
                    fail = not failed_commit
                    failed_commit = True
                if fail:
                    commit_attempted.set()
                    assert release_commit.wait(2)
                    raise HouseholdBusy("synthetic first accept failure")
                original_commit()

            monkeypatch.setattr(session, "commit", commit)
            yield session

    def observe_remove(*args, **kwargs):
        with state_lock:
            inside_writer = active_writers > 0
            cleanup_inside_writer.append(inside_writer)
        if not inside_writer:
            second_done.wait(2)
        return original_remove(*args, **kwargs)

    monkeypatch.setattr(household, "writing", observe_writing)
    monkeypatch.setattr(household, "factory", fail_first_commit)
    monkeypatch.setattr(api_app.state.directory, "remove_household", observe_remove)

    def submit_second():
        try:
            return second.post(f"/api/auth/invite/{token}", json={})
        finally:
            second_done.set()

    pool = ThreadPoolExecutor(max_workers=2)
    try:
        first_future = pool.submit(first.post, f"/api/auth/invite/{token}", json={})
        assert commit_attempted.wait(2)
        second_future = pool.submit(submit_second)
        release_commit.set()
        responses = [first_future.result(timeout=3), second_future.result(timeout=3)]
    finally:
        release_commit.set()
        pool.shutdown()
        first.close()
        second.close()

    assert sorted(response.status_code for response in responses) == [200, 503]
    assert cleanup_inside_writer == [True]
    assert api_app.state.directory.household_ids(target_id) == [household_id]


def test_household_invite_acceptance_retries_after_directory_busy(
    api_app,
    anon_client,
    client_as,
    hh,
    monkeypatch,
):
    owner = client_as("owner")
    created = owner.post(
        f"{hh}/access/invites",
        json={"email": "retry-invite@example.test", "role": "member"},
    )
    token = created.json()["link"].removeprefix("/invite/")
    original_add = api_app.state.directory.add_household
    failed = False

    def fail_once(*args, **kwargs):
        nonlocal failed
        if not failed:
            failed = True
            raise DatabaseBusy()
        return original_add(*args, **kwargs)

    monkeypatch.setattr(api_app.state.directory, "add_household", fail_once)
    first = anon_client.post(
        f"/api/auth/invite/{token}",
        json={
            "display_name": "Retry Invite",
            "password": "Invite-retry-secret-8472!",
        },
    )
    assert first.status_code == 503
    assert api_app.state.directory.find("retry-invite@example.test") is None
    assert anon_client.get(f"/api/auth/invite/{token}").status_code == 200

    second = anon_client.post(
        f"/api/auth/invite/{token}",
        json={
            "display_name": "Retry Invite",
            "password": "Invite-retry-secret-8472!",
        },
    )
    assert second.status_code == 201


def test_invite_preview_masks_household_numbers(
    api_client,
    anon_client,
):
    household_id = api_client.post(
        "/api/households",
        json={"name": "Preview household 123456"},
    ).json()["id"]
    created = api_client.post(
        f"/api/households/{household_id}/access/invites",
        json={"email": "preview@example.test", "role": "member"},
    )
    token = created.json()["link"].removeprefix("/invite/")

    preview = anon_client.get(f"/api/auth/invite/{token}")

    assert preview.status_code == 200
    assert preview.json()["household_name"] == "Preview household …3456"


def test_owner_can_invite_an_admin_without_local_standing(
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

    assert response.status_code == 201


def test_trusted_admin_can_invite_an_admin_without_local_standing_as_owner(
    api_app,
    api_client,
    hh,
):
    admin_id = api_app.state.directory.create_user(
        "owner-invited-admin@example.test",
        "Owner Invited Admin",
    )
    api_app.state.directory.set_admin(admin_id, True)

    response = api_client.post(
        f"{hh}/access/invites",
        json={"email": "owner-invited-admin@example.test", "role": "owner"},
    )

    assert response.status_code == 201


def test_household_invite_accepts_an_admin_promoted_after_creation(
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
        assert response.status_code == 200
        assert api_app.state.directory.household_ids(user_id) == [hh.rsplit("/", 1)[1]]
        household = api_app.state.households.open(hh.rsplit("/", 1)[1])
        with household.factory() as session:
            assert (
                session.execute(
                    text("SELECT role FROM membership WHERE user_id = :user_id"),
                    {"user_id": user_id},
                ).scalar_one()
                == "member"
            )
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
    household_id = hh.rsplit("/", 1)[1]
    assert household_id not in api_app.state.directory.household_ids(user_id)
    assert api_app.state.directory.get(user_id) is not None


def test_new_membership_link_tracks_household_commit(
    api_app,
    api_client,
    admin_user_id,
    household_id,
    hh,
    monkeypatch,
):
    target_id = api_app.state.directory.create_user("commit-link@example.test", "Commit Link")
    set_admin(
        api_app.state.households,
        api_app.state.directory,
        approver=admin_user_id,
        user_id=target_id,
        value=True,
    )
    household = api_app.state.households.open(household_id)
    original_factory = household.factory
    link_at_commit = []
    failed = False

    @contextmanager
    def fail_commit_once():
        with original_factory() as session:
            original_commit = session.commit

            def commit():
                nonlocal failed
                link_at_commit.append(
                    household_id in api_app.state.directory.household_ids(target_id)
                )
                if not failed:
                    failed = True
                    raise HouseholdBusy("synthetic role commit failure")
                original_commit()

            monkeypatch.setattr(session, "commit", commit)
            yield session

    monkeypatch.setattr(household, "factory", fail_commit_once)

    refused = api_client.patch(
        f"{hh}/access/users/{target_id}",
        json={"role": "member"},
    )
    assert refused.status_code == 503
    assert household_id not in api_app.state.directory.household_ids(target_id)

    accepted = api_client.patch(
        f"{hh}/access/users/{target_id}",
        json={"role": "member"},
    )

    assert accepted.status_code == 200
    assert link_at_commit == [True, True]
    assert api_app.state.directory.household_ids(target_id) == [household_id]


def test_role_edit_repairs_unlinked_membership(
    api_app,
    api_client,
    household_id,
    hh,
    monkeypatch,
):
    target_id = api_app.state.directory.create_user("unlinked-edit@example.test", "Unlinked Edit")
    household = api_app.state.households.open(household_id)
    with household.factory() as session:
        session.execute(
            text(
                """
                INSERT INTO membership (user_id, role, viewer_until, created_at)
                VALUES (:user_id, 'member', NULL, '2026-12-20T00:00:00+00:00')
                """
            ),
            {"user_id": target_id},
        )
        session.commit()
    original_factory = household.factory
    link_at_commit = []
    access_at_commit = []
    failed = False

    @contextmanager
    def fail_commit_once():
        with original_factory() as session:
            original_commit = session.commit

            def commit():
                nonlocal failed
                link_at_commit.append(
                    household_id in api_app.state.directory.household_ids(target_id)
                )
                target = api_app.state.directory.get(target_id)
                assert target is not None
                try:
                    household_read_authority(
                        api_app.state.households,
                        api_app.state.directory,
                        household_id,
                        target,
                    )
                except UnknownHousehold:
                    access_at_commit.append(False)
                else:
                    access_at_commit.append(True)
                if not failed:
                    failed = True
                    raise HouseholdBusy("synthetic linked role edit failure")
                original_commit()

            monkeypatch.setattr(session, "commit", commit)
            yield session

    monkeypatch.setattr(household, "factory", fail_commit_once)

    refused = api_client.patch(
        f"{hh}/access/users/{target_id}",
        json={"role": "view_only"},
    )
    assert refused.status_code == 503
    assert household_id not in api_app.state.directory.household_ids(target_id)
    with household.factory() as session:
        assert (
            session.execute(
                text("SELECT role FROM membership WHERE user_id = :user_id"),
                {"user_id": target_id},
            ).scalar_one()
            == "member"
        )

    changed = api_client.patch(
        f"{hh}/access/users/{target_id}",
        json={"role": "view_only"},
    )

    assert changed.status_code == 200
    assert link_at_commit == [False, False]
    assert access_at_commit == [False, False]
    assert api_app.state.directory.household_ids(target_id) == [household_id]
    with household.factory() as session:
        assert (
            session.execute(
                text("SELECT role FROM membership WHERE user_id = :user_id"),
                {"user_id": target_id},
            ).scalar_one()
            == "view_only"
        )


def test_role_edit_target_lookup_failure_answers_503_without_change(
    api_app,
    client_as,
    household_id,
    hh,
    monkeypatch,
):
    owner = client_as("owner")
    target_id = api_app.state.directory.create_user(
        "lookup-failure@example.test",
        "Lookup Failure",
    )
    household = api_app.state.households.open(household_id)
    with household.factory() as session:
        session.execute(
            text(
                """
                    INSERT INTO membership (user_id, role, viewer_until, created_at)
                    VALUES (:user_id, 'member', NULL, '2026-12-20T00:00:00+00:00')
                    """
            ),
            {"user_id": target_id},
        )
        session.commit()
    original_get = api_app.state.directory.get

    def fail_target(user_id):
        if user_id == target_id:
            raise OSError("synthetic target directory read")
        return original_get(user_id)

    monkeypatch.setattr(api_app.state.directory, "get", fail_target)
    refused = owner.patch(
        f"{hh}/access/users/{target_id}",
        json={"role": "view_only"},
    )

    assert refused.status_code == 503
    assert refused.json()["error"]["code"] == "busy_try_again"
    with household.factory() as session:
        assert (
            session.execute(
                text("SELECT role FROM membership WHERE user_id = :user_id"),
                {"user_id": target_id},
            ).scalar_one()
            == "member"
        )


def test_role_edit_link_lookup_failure_rolls_back_and_answers_503(
    api_app,
    client_as,
    household_id,
    hh,
    monkeypatch,
):
    owner = client_as("owner")
    target_id = api_app.state.directory.create_user(
        "link-lookup-failure@example.test",
        "Link Lookup Failure",
    )
    household = api_app.state.households.open(household_id)
    with household.factory() as session:
        session.execute(
            text(
                """
                    INSERT INTO membership (user_id, role, viewer_until, created_at)
                    VALUES (:user_id, 'member', NULL, '2026-12-20T00:00:00+00:00')
                    """
            ),
            {"user_id": target_id},
        )
        session.commit()
    original_household_ids = api_app.state.directory.household_ids

    def fail_target_link(user_id):
        if user_id == target_id:
            raise OSError("synthetic household link directory read")
        return original_household_ids(user_id)

    monkeypatch.setattr(api_app.state.directory, "household_ids", fail_target_link)
    refused = owner.patch(
        f"{hh}/access/users/{target_id}",
        json={"role": "view_only"},
    )

    assert refused.status_code == 503
    assert refused.json()["error"]["code"] == "busy_try_again"
    assert original_household_ids(target_id) == []
    with household.factory() as session:
        assert (
            session.execute(
                text("SELECT role FROM membership WHERE user_id = :user_id"),
                {"user_id": target_id},
            ).scalar_one()
            == "member"
        )


def test_role_edit_link_failure_answers_503(
    api_app,
    api_client,
    household_id,
    hh,
    monkeypatch,
):
    target_id = api_app.state.directory.create_user(
        "link-failure@example.test",
        "Link Failure",
    )
    household = api_app.state.households.open(household_id)
    with household.factory() as session:
        session.execute(
            text(
                """
                INSERT INTO membership (user_id, role, viewer_until, created_at)
                VALUES (:user_id, 'member', NULL, '2026-12-20T00:00:00+00:00')
                """
            ),
            {"user_id": target_id},
        )
        session.commit()

    original_add = api_app.state.directory.add_household

    def fail_link(_user_id, _household_id):
        raise OSError("synthetic directory link failure")

    with monkeypatch.context() as failing:
        failing.setattr(api_app.state.directory, "add_household", fail_link)
        refused = api_client.patch(
            f"{hh}/access/users/{target_id}",
            json={"role": "view_only"},
        )

    assert refused.status_code == 503
    assert refused.json()["error"]["code"] == "busy_try_again"
    assert api_app.state.directory.household_ids(target_id) == []
    with household.factory() as session:
        assert (
            session.execute(
                text("SELECT role FROM membership WHERE user_id = :user_id"),
                {"user_id": target_id},
            ).scalar_one()
            == "view_only"
        )

    retried = api_client.patch(
        f"{hh}/access/users/{target_id}",
        json={"role": "view_only"},
    )
    assert retried.status_code == 200
    assert original_add(target_id, household_id) is False
    assert api_app.state.directory.household_ids(target_id) == [household_id]


def test_empty_role_edit_does_not_repair_unlinked_membership(
    api_app,
    api_client,
    household_id,
    hh,
    monkeypatch,
):
    target_id = api_app.state.directory.create_user("empty-edit@example.test", "Empty Edit")
    household = api_app.state.households.open(household_id)
    with household.factory() as session:
        session.execute(
            text(
                """
                INSERT INTO membership (user_id, role, viewer_until, created_at)
                VALUES (:user_id, 'member', NULL, '2026-12-20T00:00:00+00:00')
                """
            ),
            {"user_id": target_id},
        )
        session.commit()

    original_household_ids = api_app.state.directory.household_ids

    def refuse_link_lookup(user_id):
        if user_id == target_id:
            raise OSError("empty edit must not read household links")
        return original_household_ids(user_id)

    with monkeypatch.context() as failing:
        failing.setattr(api_app.state.directory, "household_ids", refuse_link_lookup)
        changed = api_client.patch(
            f"{hh}/access/users/{target_id}",
            json={},
        )

    assert changed.status_code == 200
    assert original_household_ids(target_id) == []
    target = api_app.state.directory.get(target_id)
    assert target is not None
    with pytest.raises(UnknownHousehold):
        household_read_authority(
            api_app.state.households,
            api_app.state.directory,
            household_id,
            target,
        )


def test_viewer_until_edit_restores_missing_link(
    api_app,
    api_client,
    household_id,
    hh,
):
    target_id = api_app.state.directory.create_user(
        "viewer-link@example.test",
        "Viewer Link",
    )
    household = api_app.state.households.open(household_id)
    with household.factory() as session:
        session.execute(
            text(
                """
                INSERT INTO membership (user_id, role, viewer_until, created_at)
                VALUES (:user_id, 'view_only', NULL, '2026-12-20T00:00:00+00:00')
                """
            ),
            {"user_id": target_id},
        )
        session.commit()

    changed = api_client.patch(
        f"{hh}/access/users/{target_id}",
        json={"viewer_until": "2030-01-01"},
    )

    assert changed.status_code == 200
    assert api_app.state.directory.household_ids(target_id) == [household_id]
    with household.factory() as session:
        assert (
            session.execute(
                text("SELECT viewer_until FROM membership WHERE user_id = :user_id"),
                {"user_id": target_id},
            ).scalar_one()
            == "2030-01-01"
        )


def test_failed_role_edit_preserves_existing_link(
    api_app,
    api_client,
    household_id,
    hh,
    monkeypatch,
):
    target_id = api_app.state.directory.create_user(
        "preserve-linked-edit@example.test",
        "Preserve Linked Edit",
    )
    household = api_app.state.households.open(household_id)
    with household.factory() as session:
        session.execute(
            text(
                """
                INSERT INTO membership (user_id, role, viewer_until, created_at)
                VALUES (:user_id, 'member', NULL, '2026-12-20T00:00:00+00:00')
                """
            ),
            {"user_id": target_id},
        )
        session.commit()
    api_app.state.directory.add_household(target_id, household_id)
    original_factory = household.factory

    @contextmanager
    def fail_commit():
        with original_factory() as session:

            def fail():
                raise HouseholdBusy("synthetic linked role edit failure")

            monkeypatch.setattr(session, "commit", fail)
            yield session

    monkeypatch.setattr(household, "factory", fail_commit)

    refused = api_client.patch(
        f"{hh}/access/users/{target_id}",
        json={"role": "view_only"},
    )

    assert refused.status_code == 503
    assert api_app.state.directory.household_ids(target_id) == [household_id]
    with household.factory() as session:
        assert (
            session.execute(
                text("SELECT role FROM membership WHERE user_id = :user_id"),
                {"user_id": target_id},
            ).scalar_one()
            == "member"
        )


def test_role_edit_reports_missing_account_as_unknown(
    api_app,
    api_client,
    household_id,
    hh,
):
    missing_id = "deadbeefdeadbeef"
    household = api_app.state.households.open(household_id)
    with household.factory() as session:
        session.execute(
            text(
                """
                INSERT INTO install_admin (user_id, added_at)
                VALUES (:user_id, '2026-12-20T00:00:00+00:00')
                """
            ),
            {"user_id": missing_id},
        )
        session.commit()

    changed = api_client.patch(
        f"{hh}/access/users/{missing_id}",
        json={"role": "member"},
    )

    assert changed.status_code == 404
    assert changed.json()["error"]["code"] == "unknown_user"
    with household.factory() as session:
        assert (
            session.execute(
                text("SELECT 1 FROM membership WHERE user_id = :user_id"),
                {"user_id": missing_id},
            ).first()
            is None
        )


@pytest.mark.parametrize(
    "body",
    [
        pytest.param({}, id="empty"),
        pytest.param({"role": "view_only"}, id="role"),
    ],
)
def test_role_edit_of_deleted_account_row_answers_404(
    api_app,
    api_client,
    household_id,
    hh,
    monkeypatch,
    body,
):
    target_id = api_app.state.directory.create_user(
        f"deleted-edit-{len(str(body))}@example.test",
        "Deleted Edit",
    )
    api_app.state.directory.delete_user(target_id)
    household = api_app.state.households.open(household_id)
    with household.factory() as session:
        session.execute(
            text(
                """
                INSERT INTO membership (user_id, role, viewer_until, created_at)
                VALUES (:user_id, 'member', NULL, '2026-12-20T00:00:00+00:00')
                """
            ),
            {"user_id": target_id},
        )
        session.commit()

    commits = []
    original_factory = household.factory

    @contextmanager
    def record_commits():
        with original_factory() as session:
            original_commit = session.commit

            def commit():
                commits.append(True)
                original_commit()

            monkeypatch.setattr(session, "commit", commit)
            yield session

    monkeypatch.setattr(household, "factory", record_commits)
    changed = api_client.patch(f"{hh}/access/users/{target_id}", json=body)

    assert changed.status_code == 404
    assert changed.json()["error"]["code"] == "unknown_user"
    assert commits == []
    with household.factory() as session:
        assert (
            session.execute(
                text("SELECT role FROM membership WHERE user_id = :user_id"),
                {"user_id": target_id},
            ).scalar_one()
            == "member"
        )


def test_membership_removal_drops_link_after_commit_and_tolerates_failure(
    api_app,
    client_as,
    household_id,
    hh,
    monkeypatch,
):
    owner = client_as("owner")
    target = client_as("member")
    household = api_app.state.households.open(household_id)
    removed_after_commit = []

    def fail_remove(user_id, current_household_id):
        with household.factory() as session:
            membership_exists = (
                session.execute(
                    text("SELECT 1 FROM membership WHERE user_id = :user_id"),
                    {"user_id": user_id},
                ).first()
                is not None
            )
        removed_after_commit.append(not membership_exists)
        raise DatabaseBusy("synthetic link cleanup failure")

    monkeypatch.setattr(api_app.state.directory, "remove_household", fail_remove)

    removed = owner.delete(f"{hh}/access/users/{target.user_id}")

    assert removed.status_code == 204
    assert removed_after_commit == [True]
    assert household_id in api_app.state.directory.household_ids(target.user_id)
    with household.factory() as session:
        assert (
            session.execute(
                text("SELECT 1 FROM membership WHERE user_id = :user_id"),
                {"user_id": target.user_id},
            ).first()
            is None
        )


def test_household_removal_does_not_count_nonadmin_trust_row_as_live(
    api_app,
    admin_user_id,
    household_id,
):
    target_id = api_app.state.directory.create_user("stale-remove@example.test", "Stale Remove")
    household = api_app.state.households.open(household_id)
    with household.factory() as session:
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
        remove_household_user(
            session,
            api_app.state.directory,
            Principal(
                user_id=admin_user_id,
                session_id="synthetic-admin-session",
                is_admin=True,
                role=None,
            ),
            target_id,
        )
        session.commit()

    with household.factory() as session:
        assert (
            session.execute(
                text("SELECT 1 FROM install_admin WHERE user_id = :user_id"),
                {"user_id": target_id},
            ).first()
            is None
        )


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


def test_owner_cannot_touch_owner_or_admin_sessions(
    api_client,
    client_as,
    hh,
    admin_user_id,
):
    acting_owner = client_as("owner")
    other_owner = client_as("owner")
    other_owner_id = other_owner.user_id
    own_session_id = acting_owner.get("/api/auth/sessions").json()["sessions"][0]["id"]
    other_session_id = other_owner.get("/api/auth/sessions").json()["sessions"][0]["id"]
    admin_session_id = api_client.get("/api/auth/sessions").json()["sessions"][0]["id"]

    for user_id in (acting_owner.user_id, other_owner_id, admin_user_id):
        response = acting_owner.get(f"{hh}/access/users/{user_id}/sessions")
        assert response.status_code == 404
        assert response.json()["error"]["code"] == "unknown_user"

    for session_id in (own_session_id, other_session_id, admin_session_id):
        response = acting_owner.delete(f"{hh}/access/sessions/{session_id}")
        assert response.status_code == 404
        assert response.json()["error"]["code"] == "unknown_session"

    assert acting_owner.get("/api/auth/me").status_code == 200
    assert other_owner.get("/api/auth/me").status_code == 200
    assert api_client.get("/api/auth/me").status_code == 200


def _still_signed_in(*clients):
    return [client.get("/api/auth/me").status_code for client in clients] == [200] * len(clients)


@pytest.mark.parametrize("role", ["member", "view_only"])
def test_owner_signs_a_member_out_everywhere_in_one_request(api_app, client_as, hh, role):
    owner = client_as("owner")
    other_member = client_as("member")
    laptop = client_as(role)
    with (
        closing(_signed_client(api_app, laptop.user_id)) as phone,
        closing(_signed_client(api_app, laptop.user_id)) as tablet,
    ):
        assert _still_signed_in(laptop, phone, tablet)

        response = owner.delete(f"{hh}/access/users/{laptop.user_id}/sessions")

        assert response.status_code == 204
        assert response.content == b""
        assert "set-cookie" not in response.headers
        for client in (laptop, phone, tablet):
            assert client.get("/api/auth/me").status_code == 401
    assert _still_signed_in(owner, other_member)


def test_signing_out_everywhere_refuses_owners_admins_and_self(
    api_app,
    api_client,
    client_as,
    hh,
    admin_user_id,
):
    acting_owner = client_as("owner")
    other_owner = client_as("owner")
    second_id = api_app.state.households.create(
        "Second sign-out household",
        creator=admin_user_id,
        admins=[admin_user_id],
    )
    stranger = client_as("member", second_id)

    for user_id in (
        acting_owner.user_id,
        other_owner.user_id,
        admin_user_id,
        "deadbeefdeadbeef",
        stranger.user_id,
    ):
        response = acting_owner.delete(f"{hh}/access/users/{user_id}/sessions")
        assert response.status_code == 404
        assert response.json() == {"error": {"code": "unknown_user", "message": "No such person."}}

    assert _still_signed_in(acting_owner, other_owner, api_client, stranger)


@pytest.mark.parametrize("role", ["member", "view_only"])
def test_members_and_viewers_cannot_sign_anyone_out_everywhere(client_as, hh, role):
    caller = client_as(role)
    target = client_as("member")

    for user_id in (target.user_id, caller.user_id):
        response = caller.delete(f"{hh}/access/users/{user_id}/sessions")
        assert response.status_code == 403
        assert response.json()["error"]["code"] == "not_allowed"

    assert _still_signed_in(caller, target)


def test_signing_out_everywhere_needs_sign_in_and_the_request_header(anon_client, client_as, hh):
    owner = client_as("owner")
    member = client_as("member")
    path = f"{hh}/access/users/{member.user_id}/sessions"

    signed_out = anon_client.delete(path)
    no_header = owner.delete(path, headers={"X-Duckets-Request": ""})

    assert signed_out.status_code == 401
    assert no_header.status_code == 403
    assert no_header.json()["error"]["code"] == "missing_request_header"
    assert _still_signed_in(member)


def test_an_admin_signing_themselves_out_everywhere_clears_the_cookie(
    api_app,
    api_client,
    client_as,
    hh,
    admin_user_id,
):
    other_browser = client_as("admin")
    member = client_as("member")

    response = api_client.delete(f"{hh}/access/users/{admin_user_id}/sessions")

    assert response.status_code == 204
    cookie = response.headers["set-cookie"].casefold()
    assert cookie.startswith('duckets_session="";')
    for attribute in ("httponly", "max-age=0", "path=/", "samesite=strict", "secure"):
        assert attribute in cookie.split("; ")
    assert other_browser.get("/api/auth/me").status_code == 401
    assert api_app.state.sessions.list(admin_user_id) == []
    assert _still_signed_in(member)


def test_signing_out_everywhere_twice_is_204(client_as, hh):
    owner = client_as("owner")
    member = client_as("member")
    path = f"{hh}/access/users/{member.user_id}/sessions"

    assert [owner.delete(path).status_code for _ in range(2)] == [204, 204]
    assert member.get("/api/auth/me").status_code == 401


def test_signing_out_everywhere_answers_503_when_it_cannot_finish(
    api_app,
    client_as,
    household_id,
    hh,
    settings,
    monkeypatch,
):
    owner = client_as("owner")
    laptop = client_as("member")
    household = api_app.state.households.open(household_id)
    directory = api_app.state.directory
    original_get = directory.get

    def refused_with():
        response = owner.delete(f"{hh}/access/users/{laptop.user_id}/sessions")
        assert response.status_code == 503
        return response.json()["error"]["code"]

    with closing(_signed_client(api_app, laptop.user_id)) as phone:
        with closing(sqlite3.connect(settings.install_db_path, isolation_level=None)) as blocker:
            blocker.execute("BEGIN IMMEDIATE")
            assert refused_with() == "busy_try_again"
        assert _still_signed_in(laptop, phone)

        for error in (OSError("synthetic"), SQLAlchemyError("synthetic")):

            def fail_target(user_id, error=error):
                if user_id == laptop.user_id:
                    raise error
                return original_get(user_id)

            def fail_end_all(_user_id, error=error):
                raise error

            with monkeypatch.context() as failing:
                failing.setattr(directory, "get", fail_target)
                assert refused_with() == "busy_try_again"
            assert _still_signed_in(laptop, phone)

            with monkeypatch.context() as failing:
                failing.setattr(api_app.state.sessions, "end_all", fail_end_all)
                assert refused_with() == "busy_try_again"
            assert _still_signed_in(laptop, phone)

        with monkeypatch.context() as failing:
            failing.setattr(deps, "WRITE_WAIT_SECONDS", 0.05)
            with household.writing():
                assert refused_with() == "household_busy"
        assert _still_signed_in(laptop, phone)

        # The database refuses one of the two sessions, so the other must survive too.
        kept_id = api_app.state.sessions.list(laptop.user_id)[-1].id
        with directory.transaction() as connection:
            connection.exec_driver_sql(
                f"""
                CREATE TRIGGER refuse_one_session BEFORE DELETE ON session
                WHEN OLD.id = '{kept_id}'
                BEGIN SELECT RAISE(ABORT, 'synthetic'); END
                """
            )
        assert refused_with() == "busy_try_again"
        assert _still_signed_in(laptop, phone)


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


def test_explicit_null_changes_view_only_to_member(
    api_app,
    client_as,
    hh,
):
    owner = client_as("owner")
    member = client_as("member")
    made_viewer = owner.patch(
        f"{hh}/access/users/{member.user_id}",
        json={"role": "view_only", "viewer_until": "2030-01-01"},
    )
    assert made_viewer.status_code == 200

    changed = owner.patch(
        f"{hh}/access/users/{member.user_id}",
        json={"role": "member", "viewer_until": None},
    )

    assert changed.status_code == 200
    household_id = hh.rsplit("/", 1)[1]
    with api_app.state.households.open(household_id).factory() as session:
        assert session.execute(
            text(
                """
                SELECT role, viewer_until
                FROM membership
                WHERE user_id = :user_id
                """
            ),
            {"user_id": member.user_id},
        ).one() == ("member", None)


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


def test_invite_refuses_a_creator_without_the_households_directory_link(
    api_app,
    anon_client,
    client_as,
    hh,
):
    owner = client_as("owner")
    invited = owner.post(
        f"{hh}/access/invites",
        json={"email": "unlinked-creator@example.test", "role": "member"},
    )
    token = invited.json()["link"].removeprefix("/invite/")
    household_id = hh.rsplit("/", 1)[1]
    api_app.state.directory.remove_household(owner.user_id, household_id)

    accepted = anon_client.post(
        f"/api/auth/invite/{token}",
        json={
            "display_name": "Unlinked Creator",
            "password": "Invite-unlinked-secret-57391!",
        },
    )

    assert accepted.status_code == 403
    assert accepted.json()["error"]["code"] == "not_allowed"
    assert api_app.state.directory.find("unlinked-creator@example.test") is None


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
        == 404
    )
    assert owner.delete(f"{hh}/access/users/{owner.user_id}").status_code == 404


def test_cannot_remove_a_households_last_trusted_admin(
    api_app,
    api_client,
    hh,
    admin_user_id,
):
    response = api_client.delete(f"{hh}/access/users/{admin_user_id}")

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "last_admin"
    household_id = hh.rsplit("/", 1)[1]
    household = api_app.state.households.open(household_id)
    with household.factory() as session:
        assert (
            session.execute(
                text("SELECT 1 FROM install_admin WHERE user_id = :user_id"),
                {"user_id": admin_user_id},
            ).first()
            is not None
        )
