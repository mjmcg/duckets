import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import event, text
from sqlalchemy.exc import OperationalError
from sqlcipher3 import dbapi2 as sqlcipher

from duckets.auth.directory import DatabaseBusy, LastAdmin
from duckets.households.errors import HouseholdUnavailable
from duckets.households.store import HouseholdListError
from duckets.services import people_access as people_access_service
from duckets.services.people_access import (
    InvalidInvite,
    delete_account,
    read_admin_invite,
    set_admin,
)
from tests.api.conftest import _signed_client
from tests.conftest import connect_accounts


def test_only_admin_creates_household(api_client, client_as):
    member = client_as("editor")
    assert member.post("/api/households", json={"name": "Refused household"}).status_code == 403

    created = api_client.post("/api/households", json={"name": "Admin household"})
    assert created.status_code == 201
    household_id = created.json()["id"]
    assert api_client.get(f"/api/households/{household_id}/accounts").status_code == 200
    assert member.get(f"/api/households/{household_id}/accounts").status_code == 404


class _HeldLock:
    """An Admin-changes lock already held; `arrived` counts the requests that came to wait."""

    def __init__(self):
        self._lock = threading.Lock()
        self._lock.acquire()
        self.arrived = threading.Semaphore(0)

    def acquire(self, *args, **kwargs):
        self.arrived.release()
        return self._lock.acquire(*args, **kwargs)

    def release(self):
        self._lock.release()


def _break_household(app, household_id):
    path = app.state.settings.households_dir / f"{household_id}.sqlite3"
    path.write_bytes(b"not a database")


def _session_id(app, user_id):
    _token, record = app.state.sessions.start(
        user_id, kind="browser", device="Approver", how="password", address="127.0.0.1"
    )
    return record.id


def _dump(engine):
    """Everything a database holds, to show that nothing in it changed."""
    with engine.connect() as connection:
        schema = connection.exec_driver_sql("SELECT type, name, sql FROM sqlite_master").all()
        tables = [name for kind, name, _sql in schema if kind == "table"]
        rows = [connection.exec_driver_sql(f'SELECT * FROM "{name}"').all() for name in tables]
        return schema, rows


def _add_role(app, user_id, household_id, role):
    app.state.directory.add_household(user_id, household_id)
    with app.state.households.open(household_id).factory() as session:
        session.execute(
            text(
                """
                INSERT INTO membership (user_id, role, viewer_until, created_at)
                VALUES (:user_id, :role, NULL, '2026-12-23')
                """
            ),
            {"user_id": user_id, "role": role},
        )
        session.commit()


def _role(app, user_id, household_id):
    with app.state.households.open(household_id).factory() as session:
        return session.execute(
            text("SELECT role FROM membership WHERE user_id = :user_id"),
            {"user_id": user_id},
        ).scalar_one_or_none()


def test_an_admin_made_before_the_first_household_can_demote_its_creator(
    api_app,
    api_client,
    admin_user_id,
):
    early_id = api_app.state.directory.create_user("early-admin@example.test", "Early Admin")
    promoted = api_client.patch(f"/api/admin/users/{early_id}", json={"admin": True})
    assert promoted.status_code == 200
    assert api_client.post("/api/households", json={"name": "First"}).status_code == 201
    early = _signed_client(api_app, early_id)
    try:
        demoted = early.patch(f"/api/admin/users/{admin_user_id}", json={"admin": False})
    finally:
        early.close()

    assert demoted.status_code == 200
    assert api_app.state.directory.get(admin_user_id).is_admin is False


@pytest.mark.parametrize("state", ["busy", "unreadable"])
def test_admin_changes_open_no_household(
    api_app,
    api_client,
    anon_client,
    household_id,
    monkeypatch,
    state,
):
    target_id = api_app.state.directory.create_user("promoted@example.test", "Promoted")
    invited = api_client.post(
        "/api/admin/invites",
        json={"email": "invited-admin@example.test", "admin": True},
    )
    token = invited.json()["link"].removeprefix("/invite/")
    if state == "busy":
        held = api_app.state.households.open(household_id).writing()
    else:
        _break_household(api_app, household_id)
        held = nullcontext()
    original_open = api_app.state.households.open
    opened = []

    def record_open(current_id):
        opened.append(current_id)
        return original_open(current_id)

    monkeypatch.setattr(api_app.state.households, "open", record_open)

    path = f"/api/admin/users/{target_id}"
    answers = []
    with held:
        for request in (
            lambda: api_client.patch(path, json={"admin": True}),
            lambda: api_client.post(f"{path}/reset"),
            lambda: api_client.patch(path, json={"admin": False}),
            lambda: anon_client.post(
                f"/api/auth/invite/{token}",
                json={"display_name": "Invited", "password": "Admin-invite-secret-8472!"},
            ),
        ):
            started = time.monotonic()
            answers.append(request().status_code)
            assert time.monotonic() - started < 5

    assert answers == [200, 201, 200, 201]
    assert opened == []
    assert api_app.state.directory.find("invited-admin@example.test").is_admin is True


def test_an_admin_invite_that_fails_leaves_nothing(api_app, api_client, anon_client):
    invited = api_client.post(
        "/api/admin/invites",
        json={"email": "admin-retry@example.test", "admin": True},
    )
    token = invited.json()["link"].removeprefix("/invite/")
    body = {"display_name": "Admin Retry", "password": "Admin-retry-secret-8472!"}
    before = api_app.state.directory.list_users()
    engine = api_app.state.directory._engine
    failed = []

    def fail_last_write(_connection, _cursor, statement, _parameters, _context, _executemany):
        if " ".join(statement.casefold().split()).startswith("update user set is_admin"):
            failed.append(True)
            raise DatabaseBusy()

    event.listen(engine, "after_cursor_execute", fail_last_write)
    try:
        refused = anon_client.post(f"/api/auth/invite/{token}", json=body)
    finally:
        event.remove(engine, "after_cursor_execute", fail_last_write)

    assert failed == [True]
    assert refused.status_code == 503
    assert api_app.state.directory.list_users() == before
    assert anon_client.get(f"/api/auth/invite/{token}").status_code == 200
    assert anon_client.post(f"/api/auth/invite/{token}", json=body).status_code == 201


def test_an_admin_invite_dies_when_its_maker_is_demoted_while_it_waits(
    api_app,
    api_client,
    anon_client,
    monkeypatch,
):
    maker_id = api_app.state.directory.create_user("maker@example.test", "Maker")
    api_app.state.directory.set_admin(maker_id, True)
    maker = _signed_client(api_app, maker_id)
    invited = maker.post(
        "/api/admin/invites",
        json={"email": "late-invite@example.test", "admin": True},
    )
    maker.close()
    token = invited.json()["link"].removeprefix("/invite/")
    lock = _HeldLock()
    monkeypatch.setattr(api_app.state.households, "_admin_changes_lock", lock)
    with ThreadPoolExecutor(max_workers=1) as pool:
        try:
            accepting = pool.submit(
                anon_client.post,
                f"/api/auth/invite/{token}",
                json={"display_name": "Late", "password": "Late-invite-secret-8472!"},
            )
            assert lock.arrived.acquire(timeout=5)
            api_app.state.directory.set_admin(maker_id, False)
        finally:
            lock.release()
        refused = accepting.result(timeout=5)

    assert refused.status_code == 403
    assert refused.json()["error"]["code"] == "not_allowed"
    assert api_app.state.directory.find("late-invite@example.test") is None
    with pytest.raises(InvalidInvite):
        read_admin_invite(api_app.state.directory, token)


def test_two_people_using_one_admin_invite_leave_one_account(
    api_app,
    api_client,
    anon_client,
    monkeypatch,
):
    invited = api_client.post(
        "/api/admin/invites",
        json={"email": "shared-invite@example.test", "admin": True},
    )
    token = invited.json()["link"].removeprefix("/invite/")
    lock = _HeldLock()
    monkeypatch.setattr(api_app.state.households, "_admin_changes_lock", lock)
    with ThreadPoolExecutor(max_workers=2) as pool:
        try:
            accepting = [
                pool.submit(
                    anon_client.post,
                    f"/api/auth/invite/{token}",
                    json={"display_name": name, "password": "Shared-invite-secret-8472!"},
                )
                for name in ("First", "Second")
            ]
            assert all(lock.arrived.acquire(timeout=5) for _ in accepting)
        finally:
            lock.release()
        answers = sorted(
            (future.result(timeout=5) for future in accepting),
            key=lambda answer: answer.status_code,
        )

    assert [answer.status_code for answer in answers] == [201, 409]
    assert answers[1].json()["error"]["code"] == "sign_in_first"
    assert api_app.state.directory.find("shared-invite@example.test").id == answers[0].json()["id"]


def test_deleting_the_last_admin_changes_no_household(api_app, admin_user_id, household_id):
    _add_role(api_app, admin_user_id, household_id, "editor")

    with pytest.raises(LastAdmin):
        delete_account(
            api_app.state.households,
            api_app.state.directory,
            approver=admin_user_id,
            approver_session=_session_id(api_app, admin_user_id),
            user_id=admin_user_id,
            confirmed=True,
        )

    assert api_app.state.directory.get(admin_user_id).is_admin is True
    assert api_app.state.directory.household_ids(admin_user_id) == [household_id]
    assert _role(api_app, admin_user_id, household_id) == "editor"


def test_two_admins_demoting_each_other_leave_one(
    api_app,
    api_client,
    admin_user_id,
    household_id,
    monkeypatch,
):
    other_id = api_app.state.directory.create_user("other-admin@example.test", "Other Admin")
    promoted = api_client.patch(f"/api/admin/users/{other_id}", json={"admin": True})
    assert promoted.status_code == 200
    other = _signed_client(api_app, other_id)
    lock = _HeldLock()
    monkeypatch.setattr(api_app.state.households, "_admin_changes_lock", lock)
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            try:
                demoting = [
                    pool.submit(
                        client.patch,
                        f"/api/admin/users/{target_id}",
                        json={"admin": False},
                    )
                    for client, target_id in ((api_client, other_id), (other, admin_user_id))
                ]
                assert all(lock.arrived.acquire(timeout=5) for _ in demoting)
            finally:
                lock.release()
            answers = [future.result(timeout=5).status_code for future in demoting]
    finally:
        other.close()

    assert sorted(answers) == [200, 403]
    assert [user.is_admin for user in api_app.state.directory.list_users()].count(True) == 1


def test_the_last_admin_cannot_be_demoted(api_app, admin_user_id):
    with pytest.raises(LastAdmin):
        set_admin(
            api_app.state.households,
            api_app.state.directory,
            approver=admin_user_id,
            approver_session=_session_id(api_app, admin_user_id),
            user_id=admin_user_id,
            value=False,
        )

    assert api_app.state.directory.get(admin_user_id).is_admin is True


def _admin_links(client, target_id):
    """Have this Admin make a reset link and an Admin invite; return each path and what uses it."""
    reset = client.post(f"/api/admin/users/{target_id}/reset")
    invited = client.post(
        "/api/admin/invites",
        json={"email": "invited@example.test", "admin": True},
    )
    assert (reset.status_code, invited.status_code) == (201, 201)
    password = "Link-uncommon-secret-8472!"
    return {
        "reset": (f"/api/auth{reset.json()['link']}", {"password": password}),
        "invite": (
            f"/api/auth{invited.json()['link']}",
            {"display_name": "Invited", "password": password},
        ),
    }


@pytest.mark.parametrize("kind", ["reset", "invite"])
def test_a_demoted_admins_links_stay_dead_when_promoted_again(
    api_app, api_client, anon_client, kind
):
    directory = api_app.state.directory
    maker_id = directory.create_user("maker@example.test", "Maker")
    target_id = directory.create_user("target@example.test", "Target")
    directory.set_admin(maker_id, True)
    maker = _signed_client(api_app, maker_id)
    path, body = _admin_links(maker, target_id)[kind]
    maker.close()
    assert anon_client.get(path).status_code == 200

    for admin in (False, True):
        changed = api_client.patch(f"/api/admin/users/{maker_id}", json={"admin": admin})
        assert changed.status_code == 200

    assert anon_client.get(path).status_code == 404
    assert anon_client.post(path, json=body).status_code == 404
    assert directory.find("invited@example.test") is None


@pytest.mark.parametrize("kind", ["reset", "invite"])
def test_a_demotion_leaves_another_admins_links(api_app, api_client, anon_client, kind):
    directory = api_app.state.directory
    demoted_id = directory.create_user("demoted@example.test", "Demoted")
    target_id = directory.create_user("target@example.test", "Target")
    directory.set_admin(demoted_id, True)
    path, body = _admin_links(api_client, target_id)[kind]

    demoted = api_client.patch(f"/api/admin/users/{demoted_id}", json={"admin": False})

    assert demoted.status_code == 200
    used = anon_client.post(path, json=body)
    assert used.status_code == (200 if kind == "reset" else 201)


def test_a_refused_demotion_cancels_no_link(api_app, api_client, anon_client, admin_user_id):
    directory = api_app.state.directory
    target_id = directory.create_user("target@example.test", "Target")
    links = _admin_links(api_client, target_id)

    with pytest.raises(LastAdmin):
        directory.set_admin(admin_user_id, False)

    assert [anon_client.get(path).status_code for path, _body in links.values()] == [200, 200]


def test_a_broken_household_does_not_stop_deleting_an_admin_who_is_not_in_it(
    api_app,
    api_client,
    household_id,
):
    target_id = api_app.state.directory.create_user("leaving@example.test", "Leaving Admin")
    promoted = api_client.patch(f"/api/admin/users/{target_id}", json={"admin": True})
    assert promoted.status_code == 200
    _add_role(api_app, target_id, household_id, "editor")
    broken_id = api_app.state.households.create("Broken household")
    _break_household(api_app, broken_id)

    deleted = api_client.delete(f"/api/admin/users/{target_id}")

    assert deleted.status_code == 204
    assert api_app.state.directory.get(target_id) is None
    assert _role(api_app, target_id, household_id) is None


def test_admin_cannot_delete_self(api_client, admin_user_id):
    response = api_client.delete(f"/api/admin/users/{admin_user_id}")
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "cannot_delete_self"


@pytest.mark.parametrize("admins", [1, 2])
def test_admin_cannot_demote_self(api_app, api_client, admin_user_id, admins):
    if admins == 2:
        second_id = api_app.state.directory.create_user("second-admin@example.test", "Second")
        api_app.state.directory.set_admin(second_id, True)

    response = api_client.patch(
        f"/api/admin/users/{admin_user_id}",
        json={"admin": False},
    )

    assert response.status_code == 409
    assert response.json()["error"] == {
        "code": "cannot_demote_self",
        "message": "Only another Admin can stop you being one.",
    }
    assert api_app.state.directory.get(admin_user_id).is_admin is True


def test_another_admin_can_demote_an_admin(api_app, api_client, admin_user_id, household_id):
    target_id = api_app.state.directory.create_user("demoted@example.test", "Demoted")
    set_admin(
        api_app.state.households,
        api_app.state.directory,
        approver=admin_user_id,
        approver_session=_session_id(api_app, admin_user_id),
        user_id=target_id,
        value=True,
    )

    response = api_client.patch(f"/api/admin/users/{target_id}", json={"admin": False})

    assert response.status_code == 200
    assert api_app.state.directory.get(target_id).is_admin is False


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
        "households": [api_app.state.households.households()[0].name],
    }


def test_admin_user_list_names_households(api_app, api_client, client_as, monkeypatch):
    names = ("Den 5", "zoo", "Den 123456789", "Yard", "attic")
    ids = {
        name: api_client.post("/api/households", json={"name": name}).json()["id"] for name in names
    }
    directory = api_app.state.directory
    several, one, none = (
        directory.create_user(f"{who}@example.test", who) for who in ("several", "one", "none")
    )
    for household_id in ids.values():
        directory.add_household(several, household_id)
    directory.add_household(one, ids["zoo"])
    for user_id in (several, one):
        directory.add_household(user_id, "0123456789abcdef")  # No longer on the server.

    reads = []
    real_households = api_app.state.households.households

    def count_reads():
        reads.append(1)
        return real_households()

    monkeypatch.setattr(api_app.state.households, "households", count_reads)
    response = api_client.get("/api/admin/users")

    assert response.status_code == 200
    households = {user["id"]: user["households"] for user in response.json()["users"]}
    # Sorted by the whole name, ignoring case, and only then masked.
    assert households[several] == ["attic", "Den …6789", "Den 5", "Yard", "zoo"]
    assert (households[one], households[none]) == (["zoo"], [])
    assert len(reads) == 1
    for private in ("123456789", *ids.values()):
        assert private not in response.text
    # Only an Admin sees which households there are.
    assert client_as("editor").get("/api/admin/users").status_code == 403


def test_admin_user_list_fails_when_households_cannot_be_read(api_app, api_client, monkeypatch):
    def broken():
        raise HouseholdListError("Zanzibar")

    monkeypatch.setattr(api_app.state.households, "households", broken)
    response = api_client.get("/api/admin/users")

    assert response.status_code == 503
    assert response.json()["error"] == {
        "code": "household_unavailable",
        "message": "This household can't be opened.",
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
    new_admin = _signed_client(api_app, user.id)
    try:
        assert new_admin.get(f"/api/households/{household_id}/accounts").status_code == 200
    finally:
        new_admin.close()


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
        approver_session=_session_id(api_app, admin_user_id),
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
    member = client_as("editor")

    revoked = member.delete(f"/api/admin/invites/{invite_id}")

    assert revoked.status_code == 403
    assert anon_client.get(f"/api/auth/invite/{token}").status_code == 200


def test_admin_invite_revoke_needs_no_confirmation(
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

    assert revoked.status_code == 204
    assert anon_client.get(f"/api/auth/invite/{token}").status_code == 404


def test_admin_account_delete_removes_every_link_and_session(
    api_app,
    api_client,
    client_as,
    household_id,
    hh,
):
    member = client_as("editor")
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


def test_removed_household_link_does_not_block_reset_or_deletion(
    api_app,
    api_client,
    admin_user_id,
    household_id,
):
    removed_id = api_app.state.households.create("Removed target household")
    target_id = api_app.state.directory.create_user("removed-link@example.test", "Removed Link")
    for current_id in (household_id, removed_id):
        api_app.state.directory.add_household(target_id, current_id)
    with api_app.state.households.holding(removed_id):
        api_app.state.households.remove(removed_id)

    reset = api_client.post(f"/api/admin/users/{target_id}/reset")
    deleted = api_client.delete(f"/api/admin/users/{target_id}")

    assert reset.status_code == 201
    assert deleted.status_code == 204
    assert api_app.state.directory.get(target_id) is None


def test_admin_account_delete_does_not_hold_install_write_while_waiting_for_household(
    api_app,
    api_client,
    client_as,
    hh,
    monkeypatch,
):
    target = client_as("editor")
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


def test_delete_refuses_revoked_authority_after_wait(
    api_app,
    api_client,
    client_as,
    admin_user_id,
    household_id,
    monkeypatch,
):
    second_id = api_app.state.households.create("Revocation after deletion wait")
    backup_id = api_app.state.directory.create_user(
        "delete-revocation-backup@example.test",
        "Delete Revocation Backup",
    )
    set_admin(
        api_app.state.households,
        api_app.state.directory,
        approver=admin_user_id,
        approver_session=_session_id(api_app, admin_user_id),
        user_id=backup_id,
        value=True,
    )
    target = client_as("editor")
    api_app.state.directory.add_household(target.user_id, second_id)
    second_household = api_app.state.households.open(second_id)
    with second_household.factory() as session:
        session.execute(
            text(
                """
                INSERT INTO membership (user_id, role, viewer_until, created_at)
                VALUES (:user_id, 'editor', NULL, '2026-12-21')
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
                and normalized.startswith("delete from membership")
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
            api_app.state.directory.set_admin(admin_user_id, False)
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
    second_id = api_app.state.households.create("Scope change during deletion wait")
    backup_id = api_app.state.directory.create_user(
        "scope-change-backup@example.test",
        "Scope Change Backup",
    )
    set_admin(
        api_app.state.households,
        api_app.state.directory,
        approver=admin_user_id,
        approver_session=_session_id(api_app, admin_user_id),
        user_id=backup_id,
        value=True,
    )
    target = client_as("editor")
    second_household = api_app.state.households.open(second_id)
    if change == "shrinkage":
        api_app.state.directory.add_household(target.user_id, second_id)
        with second_household.factory() as session:
            session.execute(
                text(
                    """
                    INSERT INTO membership (user_id, role, viewer_until, created_at)
                    VALUES (:user_id, 'editor', NULL, '2026-12-21')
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
                and normalized.startswith("delete from membership")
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
                            VALUES (:user_id, 'editor', NULL, '2026-12-21')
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

        assert changed.is_set()
        assert changed_state is not None
        if change == "promotion":
            # An Admin's households are only the linked ones, so the set hasn't changed.
            assert refused.status_code == 204
            assert target_deletes == [household_id]
            assert api_app.state.directory.get(target.user_id) is None
            assert target.get("/api/auth/me").status_code == 401
            return
        assert refused.status_code == 403
        assert refused.json()["error"]["code"] == "not_allowed"
        assert (
            api_app.state.directory.get(target.user_id),
            tuple(api_app.state.directory.household_ids(target.user_id)),
        ) == changed_state
        assert target_deletes == []
        assert target.get("/api/auth/me").status_code == 200
    finally:
        for household_engine, listener in listeners:
            event.remove(household_engine, "before_cursor_execute", listener)


@pytest.mark.parametrize("linked", [True, False])
def test_delete_checks_its_households_last(
    api_app,
    api_client,
    household_id,
    monkeypatch,
    linked,
):
    target_id = api_app.state.directory.create_user("late-link@example.test", "Late Link")
    if linked:
        _add_role(api_app, target_id, household_id, "editor")
    late_id = api_app.state.households.create("Late deletion household")
    target = _signed_client(api_app, target_id)
    original_check = api_app.state.directory._require_another_admin
    linked_late = []

    def link_after_last_admin_check(connection, user_id):
        original_check(connection, user_id)
        connection.exec_driver_sql(
            "INSERT INTO user_household (user_id, household_id) VALUES (?, ?)",
            (target_id, late_id),
        )
        linked_late.append(user_id)

    monkeypatch.setattr(
        api_app.state.directory,
        "_require_another_admin",
        link_after_last_admin_check,
    )

    try:
        refused = api_client.delete(f"/api/admin/users/{target_id}")

        assert refused.status_code == 403
        assert refused.json()["error"]["code"] == "not_allowed"
        assert linked_late == [target_id]
        assert api_app.state.directory.get(target_id) is not None
        assert api_app.state.directory.household_ids(target_id) == (
            [household_id] if linked else []
        )
        assert _role(api_app, target_id, household_id) == ("editor" if linked else None)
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
    target = client_as("editor")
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
    stale_id = api_app.state.households.create("Removed deletion-scope household")
    with api_app.state.households.holding(stale_id):
        api_app.state.households.remove(stale_id)
    target = client_as("editor")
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


def test_delete_accepts_changed_registry_order_after_wait(
    api_app,
    api_client,
    client_as,
    admin_user_id,
    monkeypatch,
):
    second_id = api_app.state.households.create("Reordered deletion scope")
    target = client_as("editor")
    api_app.state.directory.add_household(target.user_id, second_id)
    second_household = api_app.state.households.open(second_id)
    with second_household.factory() as session:
        session.execute(
            text(
                """
                INSERT INTO membership (user_id, role, viewer_until, created_at)
                VALUES (:user_id, 'editor', NULL, '2026-12-21')
                """
            ),
            {"user_id": target.user_id},
        )
        session.commit()
    set_admin(
        api_app.state.households,
        api_app.state.directory,
        approver=admin_user_id,
        approver_session=_session_id(api_app, admin_user_id),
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
                    VALUES (:user_id, 'editor', NULL, '2026-12-21')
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
                            VALUES (:user_id, 'editor', NULL, '2026-12-21')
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
    target = client_as("editor")
    household = api_app.state.households.open(household_id)
    target_deletes = []
    writer_entered = threading.Event()
    final_transaction_attempted = threading.Event()
    original_writing = household.writing
    original_transaction = api_app.state.directory.transaction

    @contextmanager
    def observe_writer(*args, **kwargs):
        with original_writing(*args, **kwargs):
            with connect_accounts(settings, isolation_level=None) as blocker:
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
            and normalized.startswith("delete from membership")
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
                == "editor"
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
    target = client_as("editor")
    second_id = api_app.state.households.create("Second deletion under one install writer")
    _add_role(api_app, target.user_id, second_id, "editor")
    engines = [
        api_app.state.households.open(current_id).engine for current_id in (household_id, second_id)
    ]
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
        with connect_accounts(settings, timeout=0, isolation_level=None) as blocker:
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
            values is None
            or target.user_id not in values
            or not normalized.startswith("delete from membership")
        ):
            return
        if future is None:
            lock_at_first_delete.append(
                final_transaction_active.is_set() and not final_transaction_released.is_set()
            )
            future = pool.submit(attempt_competing_write)
            try:
                future.result(timeout=2)
            except sqlcipher.OperationalError as error:
                contention_errors.append(str(error))
        else:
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
    for household_engine in engines:
        event.listen(household_engine, "before_cursor_execute", start_competing_write)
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
        for household_engine in engines:
            event.remove(household_engine, "before_cursor_execute", start_competing_write)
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
    second_id = api_app.state.households.create("Concurrent deletion grant household")
    target = client_as("editor")
    target_user = api_app.state.directory.get(target.user_id)
    assert target_user is not None
    invited = api_client.post(
        f"/api/households/{second_id}/access/invites",
        json={"email": target_user.email, "role": "editor"},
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
                    == "editor"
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
    target = client_as("editor")
    outside_id = api_app.state.households.create("Unreadable deletion cleanup")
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


def test_delete_holds_all_writers_through_successful_deletes(
    api_app,
    admin_user_id,
    household_id,
    monkeypatch,
):
    second_id = api_app.state.households.create("Second successful deletion household")
    target_id = api_app.state.directory.create_user(
        "successful-delete-target@example.test",
        "Successful Delete Target",
    )
    set_admin(
        api_app.state.households,
        api_app.state.directory,
        approver=admin_user_id,
        approver_session=_session_id(api_app, admin_user_id),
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
                    VALUES (:user_id, 'editor', NULL, '2026-12-21')
                    """
                ),
                {"user_id": target_id},
            )
            session.commit()

    target = _signed_client(api_app, target_id)
    households = {current_id: api_app.state.households.open(current_id) for current_id in scope_ids}
    writer_owners = {}
    writers_at_check = []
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
            if (
                values is None
                or target_id not in values
                or not normalized.startswith("delete from membership")
            ):
                return
            assert writers_at_check == [set(scope_ids)]
            thread_id = threading.get_ident()
            assert all(writer_owners.get(scoped_id) == thread_id for scoped_id in scope_ids)
            target_deletes.append(_id)

        event.listen(household.engine, "before_cursor_execute", record_target_delete)
        listeners.append((household.engine, record_target_delete))

    original_check = api_app.state.directory._require_another_admin

    def observe_check(connection, user_id):
        writers_at_check.append(set(writer_owners))
        original_check(connection, user_id)

    monkeypatch.setattr(api_app.state.directory, "_require_another_admin", observe_check)

    try:
        assert target.get("/api/auth/me").status_code == 200

        delete_account(
            api_app.state.households,
            api_app.state.directory,
            approver=admin_user_id,
            approver_session=_session_id(api_app, admin_user_id),
            user_id=target_id,
            confirmed=True,
        )

        assert target_deletes == scope_ids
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
    finally:
        for household_engine, listener in listeners:
            event.remove(household_engine, "before_cursor_execute", listener)
        target.close()


def _locked():
    return OperationalError("synthetic", {}, sqlcipher.OperationalError("database is locked"))


@pytest.mark.parametrize(
    "error",
    [OSError("synthetic household storage failure"), _locked()],
    ids=["storage", "locked"],
)
def test_admin_account_delete_retries_a_storage_failure(
    api_app,
    api_client,
    client_as,
    admin_user_id,
    household_id,
    hh,
    monkeypatch,
    error,
):
    target = client_as("editor")
    second_id = api_app.state.households.create("Second deletion household")
    api_app.state.directory.add_household(target.user_id, second_id)
    second_household = api_app.state.households.open(second_id)
    with second_household.factory() as session:
        session.execute(
            text(
                """
                INSERT INTO membership (user_id, role, viewer_until, created_at)
                VALUES (:user_id, 'editor', NULL, '2026-12-20')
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
                    raise error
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


@pytest.mark.parametrize(
    ("fails", "code"),
    [("second-household", "household_unavailable"), ("account", "busy_try_again")],
)
def test_a_failed_account_deletion_changes_no_household(
    api_app,
    api_client,
    client_as,
    household_id,
    fails,
    code,
):
    target_id = client_as("editor").user_id
    second_id = api_app.state.households.create("Second failed deletion household")
    _add_role(api_app, target_id, second_id, "editor")
    last_id = api_app.state.households.ids()[-1]
    engine = (
        api_app.state.directory._engine
        if fails == "account"
        else api_app.state.households.open(last_id).engine
    )
    failed = []

    def fail_statement(_connection, _cursor, statement, _parameters, _context, _executemany):
        if fails == "account" and not statement.casefold().startswith("delete from user"):
            return
        failed.append(True)
        raise _locked()

    event.listen(engine, "before_cursor_execute", fail_statement)
    try:
        refused = api_client.delete(f"/api/admin/users/{target_id}")
    finally:
        event.remove(engine, "before_cursor_execute", fail_statement)

    assert failed == [True]
    assert refused.status_code == 503
    assert refused.json()["error"]["code"] == code
    assert api_app.state.directory.get(target_id) is not None
    assert api_app.state.directory.household_ids(target_id) == sorted([household_id, second_id])
    assert [_role(api_app, target_id, current_id) for current_id in (household_id, second_id)] == [
        "editor",
        "editor",
    ]


def test_admin_cannot_reset_their_own_sign_in(api_client, admin_user_id):
    response = api_client.post(f"/api/admin/users/{admin_user_id}/reset")
    assert response.status_code == 409
    assert response.json() == {
        "error": {
            "code": "use_recovery",
            "message": (
                "You can't reset your own sign-in here. Change your password, or ask another "
                "Admin to reset it. If there isn't one, run duckets reset-admin on the "
                "computer that runs Duckets."
            ),
        }
    }


def test_create_household_waits_for_admin_deletion(
    api_app,
    admin_user_id,
    household_id,
    monkeypatch,
):
    target_id = api_app.state.directory.create_user(
        "creation-race-target@example.test",
        "Creation Race Target",
    )
    set_admin(
        api_app.state.households,
        api_app.state.directory,
        approver=admin_user_id,
        approver_session=_session_id(api_app, admin_user_id),
        user_id=target_id,
        value=True,
    )
    _add_role(api_app, target_id, household_id, "editor")
    household = api_app.state.households.open(household_id)
    first_write = threading.Event()
    release_deletion = threading.Event()
    lock_attempted = threading.Event()
    create_called = threading.Event()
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

    original_create = api_app.state.households.create

    def observe_create(name, fill):
        create_called.set()
        creation_progress.set()
        return original_create(name, fill)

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
            monkeypatch.setattr(api_app.state.households, "create", observe_create)
            creation = pool.submit(
                creator.post,
                "/api/households",
                json={"name": "Creation after deletion"},
            )
            assert creation_progress.wait(5)
            observed_before_release = (
                lock_attempted.is_set(),
                create_called.is_set(),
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
    assert observed_before_release == (True, False, False)
    assert api_app.state.directory.get(target_id) is None
    assert _role(api_app, target_id, household_id) is None


def test_admin_deletion_waits_for_household_creation(
    api_app,
    admin_user_id,
    household_id,
    monkeypatch,
):
    target_id = api_app.state.directory.create_user(
        "deletion-race-target@example.test",
        "Deletion Race Target",
    )
    set_admin(
        api_app.state.households,
        api_app.state.directory,
        approver=admin_user_id,
        approver_session=_session_id(api_app, admin_user_id),
        user_id=target_id,
        value=True,
    )
    _add_role(api_app, target_id, household_id, "editor")
    create_reached = threading.Event()
    release_creation = threading.Event()
    lock_attempted = threading.Event()
    deletion_started = threading.Event()
    deletion_progress = threading.Event()
    original_create = api_app.state.households.create
    original_delete = people_access_service._delete_account_from_household

    def pause_before_create(name, fill):
        create_reached.set()
        assert release_creation.wait(5)
        return original_create(name, fill)

    def observe_delete(*args, **kwargs):
        deletion_started.set()
        deletion_progress.set()
        return original_delete(*args, **kwargs)

    monkeypatch.setattr(api_app.state.households, "create", pause_before_create)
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
            assert create_reached.wait(5)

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
    assert _role(api_app, target_id, household_id) is None


def test_promotion_waits_for_household_creation(
    api_app,
    admin_user_id,
    household_id,
    monkeypatch,
):
    target_id = api_app.state.directory.create_user(
        "promotion-race-target@example.test",
        "Promotion Race Target",
    )
    create_reached = threading.Event()
    release_creation = threading.Event()
    lock_attempted = threading.Event()
    promotion_started = threading.Event()
    promotion_progress = threading.Event()
    original_create = api_app.state.households.create
    original_set = api_app.state.directory._set_admin

    def pause_before_create(name, fill):
        create_reached.set()
        assert release_creation.wait(5)
        return original_create(name, fill)

    def observe_promotion(*args, **kwargs):
        promotion_started.set()
        promotion_progress.set()
        return original_set(*args, **kwargs)

    monkeypatch.setattr(api_app.state.households, "create", pause_before_create)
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
            assert create_reached.wait(5)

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
            monkeypatch.setattr(api_app.state.directory, "_set_admin", observe_promotion)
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
    assert promotion_started.is_set()
    target = api_app.state.directory.get(target_id)
    assert target is not None and target.is_admin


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
        approver_session=_session_id(api_app, admin_user_id),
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


def test_admin_changes_lock_taken_before_writers(
    api_app,
    api_client,
    admin_user_id,
    household_id,
    monkeypatch,
):
    from duckets.api import admin as admin_api

    api_app.state.households.create("Lock order household")
    deletion_target = api_app.state.directory.create_user(
        "lock-order-delete@example.test",
        "Lock Order Delete",
    )
    set_admin(
        api_app.state.households,
        api_app.state.directory,
        approver=admin_user_id,
        approver_session=_session_id(api_app, admin_user_id),
        user_id=deletion_target,
        value=True,
    )
    _add_role(api_app, deletion_target, household_id, "editor")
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
    assert traces["promotion"] == ["admin-lock", "install-transaction"]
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
    target_id = api_app.state.directory.create_user(
        f"revoked-creator-{change}@example.test",
        "Revoked Creator",
    )
    set_admin(
        api_app.state.households,
        api_app.state.directory,
        approver=admin_user_id,
        approver_session=_session_id(api_app, admin_user_id),
        user_id=target_id,
        value=True,
    )
    creator = _signed_client(api_app, target_id)
    original_transaction = api_app.state.directory.transaction
    revocation_started = threading.Event()
    release_revocation = threading.Event()
    creation_attempted = threading.Event()
    create_called = threading.Event()
    revocation_thread = None

    @contextmanager
    def pause_before_revocation():
        nonlocal revocation_thread
        revocation_thread = threading.get_ident()
        revocation_started.set()
        assert release_revocation.wait(5)
        with original_transaction() as connection:
            yield connection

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

    original_create = api_app.state.households.create

    def observe_create(name, fill):
        create_called.set()
        return original_create(name, fill)

    monkeypatch.setattr(
        api_app.state.households,
        "_admin_changes_lock",
        ObservedLock(),
    )
    monkeypatch.setattr(api_app.state.directory, "transaction", pause_before_revocation)
    monkeypatch.setattr(api_app.state.households, "create", observe_create)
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
    assert not create_called.is_set()
    assert set(api_app.state.households.ids()) == listed_before


def test_demotion_rechecks_approver_after_lock_wait(
    api_app,
    api_client,
    admin_user_id,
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
        api_app.state.directory.set_admin(user_id, True)

    lock = _HeldLock()
    monkeypatch.setattr(api_app.state.households, "_admin_changes_lock", lock)
    with ThreadPoolExecutor(max_workers=1) as pool:
        try:
            demotion = pool.submit(
                api_client.patch,
                f"/api/admin/users/{target_id}",
                json={"admin": False},
            )
            assert lock.arrived.acquire(timeout=5)
            api_app.state.directory.set_admin(admin_user_id, False)
        finally:
            lock.release()
        response = demotion.result(timeout=5)

    assert response.status_code == 403
    assert response.json()["error"]["code"] == "not_allowed"
    target = api_app.state.directory.get(target_id)
    assert target is not None and target.is_admin


@pytest.mark.parametrize(
    ("action", "waits_for"),
    [
        ("create", "admin-changes"),
        ("promote", "admin-changes"),
        ("demote", "admin-changes"),
        ("delete", "admin-changes"),
        ("delete", "household"),
    ],
)
def test_a_signed_out_admins_waiting_action_is_refused(
    api_app,
    api_client,
    admin_user_id,
    household_id,
    monkeypatch,
    action,
    waits_for,
):
    target_id = api_app.state.directory.create_user("waiting-target@example.test", "Target")
    api_app.state.directory.set_admin(target_id, action == "demote")
    _add_role(api_app, target_id, household_id, "editor")
    path = f"/api/admin/users/{target_id}"
    send = {
        "create": lambda: api_client.post("/api/households", json={"name": "Signed out"}),
        "promote": lambda: api_client.patch(path, json={"admin": True}),
        "demote": lambda: api_client.patch(path, json={"admin": False}),
        "delete": lambda: api_client.delete(path),
    }[action]
    household = api_app.state.households.open(household_id)

    def stored():
        return (
            _dump(api_app.state.directory._engine),
            _dump(household.engine),
            api_app.state.households.ids(),
        )

    lock = _HeldLock()
    if waits_for == "household":
        monkeypatch.setattr(household, "write_lock", lock)
    else:
        monkeypatch.setattr(api_app.state.households, "_admin_changes_lock", lock)
    with ThreadPoolExecutor(max_workers=1) as pool:
        try:
            waiting = pool.submit(send)
            assert lock.arrived.acquire(timeout=5)
            sessions = api_app.state.sessions
            sessions.end_all(admin_user_id, by=sessions.list(admin_user_id)[0].id)
            before = stored()
        finally:
            lock.release()
        refused = waiting.result(timeout=5)

    assert refused.status_code == 401
    assert refused.json()["error"]["code"] == "signed_out"
    assert stored() == before
