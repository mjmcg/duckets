from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from datetime import UTC, date, datetime, timedelta
from typing import Annotated

import pytest
from fastapi import Depends
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from sqlalchemy import inspect, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from duckets.api import deps
from tests.api.conftest import _signed_client
from tests.api.test_admin_api import _dump, _HeldLock, _role


def _client_for(app, user_id: str) -> TestClient:
    token, _record = app.state.sessions.start(
        user_id,
        kind="browser",
        device="Access test browser",
        how="password",
        address="127.0.0.1",
    )
    client = TestClient(
        app,
        base_url="https://localhost",
        client=("127.0.0.1", 50000),
        headers={"X-Duckets-Request": "1"},
    )
    client.cookies.set("duckets_session", token)
    return client


def _admin(app) -> str:
    return app.state.directory.create_user("admin@example.test", "Admin")


def _add_member(app, user_id: str, household_id: str, role: str) -> None:
    app.state.directory.add_household(user_id, household_id)
    household = app.state.households.open(household_id)
    with household.factory() as session:
        session.execute(
            text(
                """
                INSERT INTO membership (user_id, role, viewer_until, created_at)
                VALUES (:user_id, :role, NULL, '2026-12-20T00:00:00+00:00')
                """
            ),
            {"user_id": user_id, "role": role},
        )
        session.commit()


def _declared_levels(route) -> list[str]:
    return [
        level.value
        for dependency in route.dependant.dependencies
        if (level := getattr(dependency.call, "duckets_need", None)) is not None
    ]


def _effective_api_routes(app):
    routes = []
    for route in app.routes:
        contexts = getattr(route, "effective_route_contexts", None)
        if contexts is not None:
            routes.extend(context for context in contexts() if context.path.startswith("/api/"))
        elif isinstance(route, APIRoute) and route.path.startswith("/api/"):
            routes.append(route)
    return routes


def test_every_route_declares_access(api_app):
    public_writes = {
        ("POST", "/api/auth/setup"),
        ("POST", "/api/auth/setup/passkey-options"),
        ("POST", "/api/auth/sign-in"),
        ("POST", "/api/auth/sign-in/code"),
        ("POST", "/api/auth/passkey/sign-in/options"),
        ("POST", "/api/auth/passkey/sign-in"),
        ("POST", "/api/auth/invite/{token}"),
        ("POST", "/api/auth/reset/{token}"),
        ("POST", "/api/auth/reset/{token}/passkey-options"),
    }

    routes = _effective_api_routes(api_app)
    assert len(routes) >= 80
    for route in routes:
        levels = _declared_levels(route)
        assert len(levels) == 1, f"{route.path} declares {levels}"
        assert not route.methods & {"HEAD", "OPTIONS"}, route.path
        level = levels[0]
        for method in {"POST", "PUT", "PATCH", "DELETE"} & route.methods:
            assert level != "read", f"{method} {route.path} is only READ"
            assert level != "public" or (method, route.path) in public_writes


def test_every_household_write_is_checked_again(api_app):
    # These two take the writer themselves: one checks again there, the other never waits.
    takes_its_own_writer = {
        ("POST", "/api/households/{household_id}/prices/refresh"),
        ("POST", "/api/households/{household_id}/imports/quicken"),
    }
    writes = [
        (method, route)
        for route in _effective_api_routes(api_app)
        if route.path.startswith("/api/households/{household_id}")
        for method in sorted({"POST", "PUT", "PATCH", "DELETE"} & route.methods)
    ]

    assert len(writes) >= 37
    assert {
        (method, route.path)
        for method, route in writes
        if deps.get_session not in [item.call for item in route.dependant.dependencies]
    } == takes_its_own_writer


@contextmanager
def _waiting(app, household_id, monkeypatch, send):
    """Hold a write in the queue for the household's writer until the block ends."""
    lock = _HeldLock()
    monkeypatch.setattr(app.state.households.open(household_id), "write_lock", lock)
    with ThreadPoolExecutor(max_workers=1) as pool:
        try:
            answer = pool.submit(send)
            assert lock.arrived.acquire(timeout=5)
            yield answer
        finally:
            lock.release()


def _stored(app, household_id):
    return (
        _dump(app.state.directory._engine),
        _dump(app.state.households.open(household_id).engine),
    )


def _assert_nothing_is_held(app, household_id):
    with app.state.households.open(household_id).writing(timeout=0):
        pass
    slots = app.state.write_admissions[household_id]
    taken = [slots.acquire(blocking=False) for _ in range(deps.MAX_WAITING_WRITES)]
    for _ in range(taken.count(True)):
        slots.release()
    assert all(taken)


def _set_role(app, household_id, user_id, role):
    with app.state.households.open(household_id).factory() as session:
        session.execute(
            text("UPDATE membership SET role = :role WHERE user_id = :user_id"),
            {"user_id": user_id, "role": role},
        )
        session.commit()


def _remove_person(app, household_id, user_id):
    with app.state.households.open(household_id).factory() as session:
        session.execute(
            text("DELETE FROM membership WHERE user_id = :user_id"), {"user_id": user_id}
        )
        session.commit()
    app.state.directory.remove_household(user_id, household_id)


def _demote(app, _household_id, user_id):
    app.state.directory.set_admin(user_id, False)


def _sign_out_everywhere(app, _household_id, user_id):
    sessions = app.state.sessions
    sessions.end_all(user_id, by=sessions.list(user_id)[0].id)


def _owner_write(client, hh):
    return client.put(f"{hh}/settings/household", json={"time_zone": "Europe/London"})


def _member_write(client, hh):
    return client.post(f"{hh}/employers", json={"name": "Example employer", "symbol": None})


@pytest.mark.parametrize(
    ("admin", "role", "write", "change", "status", "code"),
    [
        pytest.param(
            False,
            "owner",
            _owner_write,
            lambda *who: _set_role(*who, "member"),
            403,
            "not_allowed",
            id="owner-made-a-member",
        ),
        pytest.param(
            False,
            "member",
            _member_write,
            lambda *who: _set_role(*who, "view_only"),
            403,
            "not_allowed",
            id="member-made-view-only",
        ),
        pytest.param(
            False, "member", _member_write, _remove_person, 404, "unknown_household", id="removed"
        ),
        pytest.param(
            True, None, _member_write, _demote, 404, "unknown_household", id="admin-demoted"
        ),
        pytest.param(
            False,
            "member",
            _member_write,
            lambda app, _household_id, user_id: app.state.directory.delete_user(user_id),
            401,
            "signed_out",
            id="account-deleted",
        ),
        pytest.param(
            False,
            "member",
            _member_write,
            _sign_out_everywhere,
            401,
            "signed_out",
            id="signed-out-everywhere",
        ),
        pytest.param(
            True, "member", _owner_write, _demote, 403, "not_allowed", id="admin-and-member-demoted"
        ),
    ],
)
def test_a_write_is_checked_again_after_its_wait(
    api_app, household_id, hh, monkeypatch, admin, role, write, change, status, code
):
    user_id = api_app.state.directory.create_user("waiting@example.test", "Waiting")
    api_app.state.directory.set_admin(user_id, admin)
    if role is not None:
        _add_member(api_app, user_id, household_id, role)
    with closing(_signed_client(api_app, user_id)) as client:
        with _waiting(api_app, household_id, monkeypatch, lambda: write(client, hh)) as answer:
            change(api_app, household_id, user_id)
            before = _stored(api_app, household_id)
        refused = answer.result(timeout=5)

    assert refused.status_code == status
    assert refused.json()["error"]["code"] == code
    assert _stored(api_app, household_id) == before
    _assert_nothing_is_held(api_app, household_id)


def test_an_unchanged_person_waits_and_writes_once(
    api_app, client_as, household_id, hh, monkeypatch
):
    member = client_as("member")
    with _waiting(api_app, household_id, monkeypatch, lambda: _member_write(member, hh)) as answer:
        assert member.get(f"{hh}/employers").json() == {"employers": []}
    assert answer.result(timeout=5).status_code == 201

    employers = member.get(f"{hh}/employers").json()["employers"]
    assert [employer["name"] for employer in employers] == ["Example employer"]
    _assert_nothing_is_held(api_app, household_id)


def test_a_route_sees_the_role_after_the_wait(api_app, client_as, household_id, hh, monkeypatch):
    other_owner = client_as("owner").user_id
    user_id = api_app.state.directory.create_user("admin-and-owner@example.test", "Admin and Owner")
    api_app.state.directory.set_admin(user_id, True)
    _add_member(api_app, user_id, household_id, "owner")
    with closing(_signed_client(api_app, user_id)) as client:
        with _waiting(
            api_app,
            household_id,
            monkeypatch,
            lambda: client.delete(f"{hh}/access/users/{other_owner}"),
        ) as answer:
            _demote(api_app, household_id, user_id)
        refused = answer.result(timeout=5)

    assert refused.status_code == 404
    assert refused.json()["error"]["code"] == "unknown_user"
    assert _role(api_app, other_owner, household_id) == "owner"


@pytest.mark.parametrize("read", ["get", "household_ids"])
def test_a_failed_second_check_is_503_and_writes_nothing(
    api_app, client_as, household_id, hh, monkeypatch, read
):
    member = client_as("member")

    def fail(_user_id):
        raise SQLAlchemyError("synthetic directory failure")

    with _waiting(api_app, household_id, monkeypatch, lambda: _member_write(member, hh)) as answer:
        before = _stored(api_app, household_id)
        monkeypatch.setattr(api_app.state.directory, read, fail)
    refused = answer.result(timeout=5)

    assert refused.status_code == 503
    assert refused.json()["error"]["code"] == "busy_try_again"
    assert _stored(api_app, household_id) == before
    _assert_nothing_is_held(api_app, household_id)


def test_a_second_check_that_finds_no_account_never_writes_to_the_directory(
    api_app, client_as, household_id, hh, monkeypatch
):
    member = client_as("member")
    directory = api_app.state.directory
    transaction = directory.transaction
    opened = []

    def recorded():
        opened.append("transaction")
        return transaction()

    with _waiting(api_app, household_id, monkeypatch, lambda: _member_write(member, hh)) as answer:
        before = _stored(api_app, household_id)
        monkeypatch.setattr(directory, "get", lambda _user_id: None)
        monkeypatch.setattr(directory, "transaction", recorded)
    refused = answer.result(timeout=5)

    assert refused.status_code == 401
    assert refused.json()["error"]["code"] == "signed_out"
    assert opened == []
    assert _stored(api_app, household_id) == before
    _assert_nothing_is_held(api_app, household_id)


def test_a_write_with_no_declared_need_is_refused(api_app, api_client, hh):
    calls = []

    def write(session: Annotated[Session, Depends(deps.get_session)]):
        calls.append("handled")

    api_app.add_api_route("/api/households/{household_id}/test/undeclared", write, methods=["POST"])
    refused = api_client.post(f"{hh}/test/undeclared")

    assert refused.status_code == 403
    assert refused.json()["error"]["code"] == "not_allowed"
    assert calls == []


def test_the_second_check_does_not_count_as_use(api_app, client_as, household_id, hh, monkeypatch):
    member = client_as("member")
    old = (datetime.now(UTC) - timedelta(minutes=2)).isoformat(timespec="microseconds")
    with _waiting(api_app, household_id, monkeypatch, lambda: _member_write(member, hh)) as answer:
        with api_app.state.directory.transaction() as connection:
            connection.exec_driver_sql(
                "UPDATE session SET last_used_at = ? WHERE user_id = ?", (old, member.user_id)
            )
    assert answer.result(timeout=5).status_code == 201

    with api_app.state.directory.read() as connection:
        last_used = connection.exec_driver_sql(
            "SELECT last_used_at FROM session WHERE user_id = ?", (member.user_id,)
        ).scalar_one()
    assert last_used == old


def test_access_migrations_create_role_and_token_tables(api_app, household_id):
    household = api_app.state.households.open(household_id)
    tables = set(inspect(household.engine).get_table_names())
    assert {"membership", "invite"} <= tables
    assert "install_admin" not in tables
    with api_app.state.directory.transaction() as connection:
        tables = {
            row[0]
            for row in connection.exec_driver_sql(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).all()
        }
    assert {"reset_token", "admin_invite"} <= tables


def test_member_of_a_cannot_read_b(api_app):
    _admin(api_app)
    first = api_app.state.households.create("First household")
    second = api_app.state.households.create("Second household")
    member_id = api_app.state.directory.create_user("member@example.test", "Member")
    _add_member(api_app, member_id, first, "member")
    client = _client_for(api_app, member_id)
    try:
        response = client.get(f"/api/households/{second}/accounts")
        assert response.status_code == 404
        assert response.json()["error"] == {
            "code": "unknown_household",
            "message": "No such household.",
        }
        unknown = client.get("/api/households/0000000000000000/accounts")
        assert (response.status_code, response.json(), response.headers) == (
            unknown.status_code,
            unknown.json(),
            unknown.headers,
        )
    finally:
        client.close()


def test_admin_opens_a_household_they_have_no_role_in(api_app):
    admin_id = _admin(api_app)
    household_id = api_app.state.households.create("Closed household")
    client = _client_for(api_app, admin_id)
    try:
        response = client.get(f"/api/households/{household_id}/accounts")
        assert response.status_code == 200
    finally:
        client.close()


def test_admin_sees_every_household(
    api_app,
    api_client,
    client_as,
    household_id,
):
    second = api_app.state.households.create("Second household")
    member_households = client_as("member").get("/api/households").json()["households"]
    assert [item["id"] for item in member_households] == [household_id]
    assert {item["id"] for item in api_client.get("/api/households").json()["households"]} == {
        household_id,
        second,
    }


def test_every_admin_opens_every_household(api_app):
    early_id = _admin(api_app)
    early = _signed_client(api_app, early_id)
    from_registry = api_app.state.households.create("Registry household")
    late_id = api_app.state.directory.create_user("late-admin@example.test", "Late Admin")
    assert early.patch(f"/api/admin/users/{late_id}", json={"admin": True}).status_code == 200
    late = _signed_client(api_app, late_id)
    try:
        created = late.post("/api/households", json={"name": "API household"})
        assert created.status_code == 201
        household_ids = {from_registry, created.json()["id"]}

        for client in (early, late):
            assert [
                client.get(f"/api/households/{household_id}/access/users").status_code
                for household_id in household_ids
            ] == [200, 200]
            listed = client.get("/api/households").json()["households"]
            assert {household["id"] for household in listed} == household_ids
    finally:
        early.close()
        late.close()


def test_a_demoted_admin_loses_every_household_at_once(api_app, api_client, household_id):
    created = api_client.post("/api/households", json={"name": "Member household"})
    assert created.status_code == 201
    member_of = created.json()["id"]
    target_id = api_app.state.directory.create_user("demoted@example.test", "Demoted")
    promoted = api_client.patch(f"/api/admin/users/{target_id}", json={"admin": True})
    assert promoted.status_code == 200
    _add_member(api_app, target_id, member_of, "member")
    target = _client_for(api_app, target_id)
    owner_route = f"/api/households/{member_of}/access/users/{target_id}/sessions"
    try:
        for current_id in (household_id, member_of):
            assert target.get(f"/api/households/{current_id}/accounts").status_code == 200
        assert target.get(owner_route).status_code == 200

        demoted = api_client.patch(f"/api/admin/users/{target_id}", json={"admin": False})
        assert demoted.status_code == 200

        lost = target.get(f"/api/households/{household_id}/accounts")
        assert lost.status_code == 404
        assert lost.json()["error"]["code"] == "unknown_household"
        assert target.get(f"/api/households/{member_of}/accounts").status_code == 200
        refused = target.get(owner_route)
        assert refused.status_code == 403
        assert refused.json()["error"]["code"] == "not_allowed"
    finally:
        target.close()


def test_sensitive_actions_need_recent_confirm(api_app, admin_user_id):
    client = _client_for(api_app, admin_user_id)
    response = client.post("/api/households", json={"name": "Needs confirmation"})
    assert response.status_code == 403
    assert response.json()["error"] == {
        "code": "confirm_required",
        "message": "Confirm it's you to continue.",
    }
    client.close()


def test_sensitive_action_confirm_expires_at_the_boundary(api_app, admin_user_id):
    client = _client_for(api_app, admin_user_id)
    record = api_app.state.sessions.list(admin_user_id)[0]
    api_app.state.sessions.confirm(record.id, datetime.now(UTC) - timedelta(minutes=29))
    assert (
        client.post("/api/households", json={"name": "Recently confirmed household"}).status_code
        == 201
    )

    api_app.state.sessions.confirm(record.id, datetime.now(UTC) - timedelta(minutes=31))
    response = client.post("/api/households", json={"name": "Stale confirmation household"})

    assert response.status_code == 403
    assert response.json()["error"]["code"] == "confirm_required"
    client.close()


def test_view_only_cannot_write(client_as, hh):
    response = client_as("view_only").put(
        f"{hh}/settings/household",
        json={"time_zone": "Europe/London"},
    )
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "not_allowed"


def test_member_cannot_change_household_settings(client_as, hh):
    response = client_as("member").put(
        f"{hh}/settings/household",
        json={"time_zone": "Europe/London"},
    )

    assert response.status_code == 403
    assert response.json()["error"]["code"] == "not_allowed"


def test_directory_entry_without_membership_ignored(
    api_app,
    household_id,
    caplog,
):
    user_id = api_app.state.directory.create_user(
        "directory-only@example.test",
        "Directory Only",
    )
    api_app.state.directory.add_household(user_id, household_id)
    client = _client_for(api_app, user_id)
    try:
        path = f"/api/households/{household_id}/accounts"
        assert client.get(path).status_code == 404
        assert client.get(path).status_code == 404
    finally:
        client.close()
    matches = [
        record
        for record in caplog.records
        if record.getMessage() == "Ignored a directory entry with no membership."
    ]
    assert len(matches) == 1


def test_expired_viewer_is_refused_but_admin_level_wins(
    api_app,
    api_client,
    client_as,
    household_id,
    hh,
):
    viewer = client_as("view_only")
    with api_app.state.households.open(household_id).factory() as session:
        session.execute(
            text(
                """
                UPDATE membership
                SET viewer_until = :viewer_until
                WHERE user_id = :user_id
                """
            ),
            {"viewer_until": date(2000, 1, 1).isoformat(), "user_id": viewer.user_id},
        )
        session.commit()
    assert viewer.get(f"{hh}/accounts").status_code == 404

    admin = api_app.state.directory.find("admin@example.test")
    assert admin is not None
    with api_app.state.households.open(household_id).factory() as session:
        session.execute(
            text(
                """
                INSERT INTO membership (user_id, role, viewer_until, created_at)
                VALUES (:user_id, 'view_only', :viewer_until, '2026-12-20')
                """
            ),
            {"user_id": admin.id, "viewer_until": date(2000, 1, 1).isoformat()},
        )
        session.commit()
    assert api_client.get(f"{hh}/accounts").status_code == 200


def test_head_and_options_never_run_a_handler(api_app):
    from duckets.api.access import needs
    from duckets.models.access import Need

    calls = 0

    def handler():
        nonlocal calls
        calls += 1
        return {"ok": True}

    api_app.add_api_route(
        "/api/head-probe",
        handler,
        methods=["GET"],
        dependencies=[needs(Need.PUBLIC)],
    )
    with TestClient(
        api_app,
        base_url="https://localhost",
        client=("127.0.0.1", 50000),
    ) as client:
        assert client.request("HEAD", "/api/head-probe").status_code == 405
        assert client.options("/api/head-probe").status_code == 405
    assert calls == 0
