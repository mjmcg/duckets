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

from duckets.api import access as access_api
from duckets.api import admin as admin_api
from duckets.api import deps
from duckets.api import people_access as people_access_api
from duckets.api import security_log as security_log_api
from duckets.app import create_app
from tests.api.conftest import _signed_client, was
from tests.api.test_admin_api import _dump, _HeldLock, _role
from tests.api.test_security_log_api import (
    INSTALL_CASES,
    NEW_PASSWORD,
    PASSWORD,
    _add_passkey,
    _admin_invite,
    _browser,
    _household,
    _invited,
    _join,
    _person,
    _turn_on_code,
)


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


def _set_confirmed(app, confirmed_at=None) -> None:
    """Say when everyone last confirmed it's them; None makes every session one that never has."""
    stamp = confirmed_at and confirmed_at.isoformat(timespec="microseconds")
    with app.state.directory.transaction() as connection:
        connection.exec_driver_sql("UPDATE session SET confirmed_at = ?", (stamp,))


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


def test_every_backup_route_is_for_admins(api_app):
    """And only the three that a page keeps asking don't count as use."""
    needed = {
        (method, route.path.removeprefix("/api/backups")): (need.duckets_need.value, need.touch)
        for route in _effective_api_routes(api_app)
        if route.path.startswith("/api/backups")
        for need in [item.call for item in route.dependant.dependencies]
        for method in route.methods
    }

    assert needed == {
        **{("GET", path): ("admin", False) for path in ("", "/doing", "/warning")},
        **{("GET", path): ("admin", True) for path in ("/keep/preview", "/{name}/file")},
        **{route: ("admin", True) for route in (("POST", ""), ("DELETE", "/{name}"))},
        ("PUT", "/keep"): ("admin", True),
    }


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

    assert len(writes) >= 36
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


def _during_each(monkeypatch, owner, name, *changes):
    """Make each call to `owner.name` last while the next change happens. Return the calls."""
    real, left, calls = getattr(owner, name), list(changes), []

    def held(*args, **kwargs):
        calls.append(args)
        answer = real(*args, **kwargs)
        if left:
            left.pop(0)()
        return answer

    monkeypatch.setattr(owner, name, held)
    return calls


_NOBODY = "0" * 16

# Every household route only an Admin may use: its body, and what an Admin gets for a person in the
# household. None asks them to confirm it's them.
_ADMIN_ROUTES = {
    ("GET", "/access/users"): (None, 200),
    ("GET", "/access/invites"): (None, 200),
    ("POST", "/access/invites"): ({"email": "new@example.test", "role": "viewer"}, 201),
    ("DELETE", "/access/invites/{invite_id}"): (None, 404),
    ("PATCH", "/access/users/{user_id}"): ({"role": "editor", **was("viewer")}, 200),
    ("DELETE", "/access/users/{user_id}"): (None, 204),
    ("GET", "/access/users/{user_id}/sessions"): (None, 200),
    ("DELETE", "/access/users/{user_id}/sessions"): (None, 204),
    ("DELETE", "/access/sessions/{session_id}"): (None, 204),
    ("GET", "/security-log"): (None, 200),
    ("PUT", "/settings/household"): ({"time_zone": "Europe/London"}, 200),
    ("PATCH", ""): ({"name": "Renamed household"}, 200),
}
_ADMIN_WRITES = [route for route in _ADMIN_ROUTES if route[0] != "GET"]


def _route_id(route):
    return " ".join(route)


def _ask(app, client, route, household_id, person_id):
    method, path = route
    [session, *_rest] = app.state.sessions.list(person_id)
    path = path.format(user_id=person_id, invite_id=_NOBODY, session_id=session.id)
    body = _ADMIN_ROUTES[route][0]
    return client.request(method, f"/api/households/{household_id}{path}", json=body)


def _answer(response):
    return response.status_code, response.json()["error"]["code"]


def test_every_people_and_settings_route_is_admin_only(api_app):
    start = "/api/households/{household_id}"
    declared = {
        (method, route.path.removeprefix(start)): _declared_levels(route)
        for route in _effective_api_routes(api_app)
        for method in route.methods
        if route.path.startswith(f"{start}/access/")
        or (method, route.path)
        in {
            ("GET", f"{start}/security-log"),
            ("PUT", f"{start}/settings/household"),
            ("PATCH", start),
        }
    }
    assert declared == {route: ["admin"] for route in _ADMIN_ROUTES}


@pytest.mark.parametrize("confirmed", [True, False])
@pytest.mark.parametrize("route", _ADMIN_ROUTES, ids=_route_id)
def test_only_admins_reach_people_and_settings(
    api_app, client_as, household_id, admin_user_id, route, confirmed
):
    person = client_as("viewer")
    outsider_id = api_app.state.directory.create_user("outsider@example.test", "Outsider")
    _body, allowed = _ADMIN_ROUTES[route]
    households = (household_id, _NOBODY, "not-an-id")
    unconfirmed_outsider = _client_for(api_app, outsider_id)
    unconfirmed_admin = _client_for(api_app, admin_user_id)
    _set_confirmed(api_app)

    with (
        closing(unconfirmed_outsider),
        closing(unconfirmed_admin),
        closing(_signed_client(api_app, outsider_id)) as outsider,
    ):
        refused = (client_as("editor"), client_as("viewer"), outsider, unconfirmed_outsider)
        admin = client_as("admin")
        before = _stored(api_app, household_id)
        for client in refused:
            for id_ in households:
                answer = _ask(api_app, client, route, id_, person.user_id)
                assert _answer(answer) == (403, "not_allowed")
        for client in (admin, unconfirmed_admin):
            for id_ in households[1:]:
                answer = _ask(api_app, client, route, id_, person.user_id)
                assert _answer(answer) == (404, "unknown_household")
        assert _stored(api_app, household_id) == before

        assert _role(api_app, admin_user_id, household_id) is None
        asker = admin if confirmed else unconfirmed_admin
        answer = _ask(api_app, asker, route, household_id, person.user_id)
        assert answer.status_code == allowed


@pytest.mark.parametrize("role", [None, "editor"])
@pytest.mark.parametrize("route", _ADMIN_WRITES, ids=_route_id)
def test_an_admin_demoted_during_the_wait_is_refused(
    api_app, client_as, household_id, monkeypatch, route, role
):
    person = client_as("viewer")
    user_id = api_app.state.directory.create_user("waiting@example.test", "Waiting")
    api_app.state.directory.set_admin(user_id, True)
    if role is not None:
        _add_member(api_app, user_id, household_id, role)
    with closing(_signed_client(api_app, user_id)) as client:

        def send():
            return _ask(api_app, client, route, household_id, person.user_id)

        with _waiting(api_app, household_id, monkeypatch, send) as answer:
            _demote(api_app, household_id, user_id)
            before = _stored(api_app, household_id)
        refused = answer.result(timeout=5)

    assert _answer(refused) == (403, "not_allowed")
    assert _stored(api_app, household_id) == before
    _assert_nothing_is_held(api_app, household_id)


@pytest.mark.parametrize("maker_is", ["demoted", "demoted-editor", "deleted", "only-an-editor"])
def test_invite_needs_its_maker_to_be_an_admin(
    api_app, api_client, client_as, anon_client, household_id, hh, maker_is
):
    directory = api_app.state.directory
    maker_id = directory.create_user("maker@example.test", "Maker")
    directory.set_admin(maker_id, True)
    with closing(_signed_client(api_app, maker_id)) as maker:
        invited = maker.post(
            f"{hh}/access/invites", json={"email": "new@example.test", "role": "editor"}
        )
    assert invited.status_code == 201
    path = f"/api/auth{invited.json()['link']}"
    household = api_app.state.households.open(household_id)
    if maker_is == "deleted":
        directory.delete_user(maker_id)
    elif maker_is == "only-an-editor":
        with household.factory() as session:
            session.execute(
                text("UPDATE invite SET created_by = :maker"),
                {"maker": client_as("editor").user_id},
            )
            session.commit()
    else:
        if maker_is == "demoted-editor":
            _add_member(api_app, maker_id, household_id, "editor")
        directory.set_admin(maker_id, False)
    body = {"display_name": "New", "password": "Invited-uncommon-secret-8472!"}
    before = _stored(api_app, household_id)

    assert anon_client.get(path).status_code == 200
    refused = anon_client.post(path, json=body)

    assert _answer(refused) == (403, "not_allowed")
    assert directory.find("new@example.test") is None
    assert _stored(api_app, household_id) == before
    if maker_is.startswith("demoted"):  # It was refused, not used up.
        directory.set_admin(maker_id, True)
        assert anon_client.post(path, json=body).status_code == 201


def _editor_write(client, hh):
    return client.post(f"{hh}/employers", json={"name": "Example employer", "symbol": None})


@pytest.mark.parametrize(
    ("admin", "role", "change", "status", "code"),
    [
        pytest.param(
            False,
            "editor",
            lambda *who: _set_role(*who, "viewer"),
            403,
            "not_allowed",
            id="editor-made-a-viewer",
        ),
        pytest.param(False, "editor", _remove_person, 404, "unknown_household", id="removed"),
        pytest.param(True, None, _demote, 404, "unknown_household", id="admin-demoted"),
        pytest.param(
            False,
            "editor",
            lambda app, _household_id, user_id: app.state.directory.delete_user(user_id),
            401,
            "signed_out",
            id="account-deleted",
        ),
        pytest.param(
            False, "editor", _sign_out_everywhere, 401, "signed_out", id="signed-out-everywhere"
        ),
        pytest.param(True, "viewer", _demote, 403, "not_allowed", id="admin-and-viewer-demoted"),
    ],
)
def test_a_write_is_checked_again_after_its_wait(
    api_app, household_id, hh, monkeypatch, admin, role, change, status, code
):
    user_id = api_app.state.directory.create_user("waiting@example.test", "Waiting")
    api_app.state.directory.set_admin(user_id, admin)
    if role is not None:
        _add_member(api_app, user_id, household_id, role)
    with closing(_signed_client(api_app, user_id)) as client:
        with _waiting(
            api_app, household_id, monkeypatch, lambda: _editor_write(client, hh)
        ) as answer:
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
    editor = client_as("editor")
    with _waiting(api_app, household_id, monkeypatch, lambda: _editor_write(editor, hh)) as answer:
        assert editor.get(f"{hh}/employers").json() == {"employers": []}
    assert answer.result(timeout=5).status_code == 201

    employers = editor.get(f"{hh}/employers").json()["employers"]
    assert [employer["name"] for employer in employers] == ["Example employer"]
    _assert_nothing_is_held(api_app, household_id)


@pytest.mark.parametrize("read", ["get", "household_ids"])
def test_a_failed_second_check_is_503_and_writes_nothing(
    api_app, client_as, household_id, hh, monkeypatch, read
):
    editor = client_as("editor")

    def fail(_user_id):
        raise SQLAlchemyError("synthetic directory failure")

    with _waiting(api_app, household_id, monkeypatch, lambda: _editor_write(editor, hh)) as answer:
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
    editor = client_as("editor")
    directory = api_app.state.directory
    transaction = directory.transaction
    opened = []

    def recorded():
        opened.append("transaction")
        return transaction()

    with _waiting(api_app, household_id, monkeypatch, lambda: _editor_write(editor, hh)) as answer:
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
    editor = client_as("editor")
    old = (datetime.now(UTC) - timedelta(minutes=2)).isoformat(timespec="microseconds")
    with _waiting(api_app, household_id, monkeypatch, lambda: _editor_write(editor, hh)) as answer:
        with api_app.state.directory.transaction() as connection:
            connection.exec_driver_sql(
                "UPDATE session SET last_used_at = ? WHERE user_id = ?", (old, editor.user_id)
            )
    assert answer.result(timeout=5).status_code == 201

    with api_app.state.directory.read() as connection:
        last_used = connection.exec_driver_sql(
            "SELECT last_used_at FROM session WHERE user_id = ?", (editor.user_id,)
        ).scalar_one()
    assert last_used == old


@pytest.mark.parametrize(
    ("change", "status", "code"),
    [(_demote, 403, "not_allowed"), (_sign_out_everywhere, 401, "signed_out")],
    ids=["admin-taken-away", "signed-out"],
)
@pytest.mark.parametrize(
    ("path", "read", "times"),
    [
        # Each person's households are read last, and there are two people.
        ("/api/admin/users", lambda app: (app.state.directory, "household_ids"), 2),
        ("/api/admin/invites", lambda _app: (admin_api, "list_admin_invites"), 1),
        ("/api/admin/security-log", lambda _app: (security_log_api, "_page"), 1),
    ],
    ids=["users", "invites", "log"],
)
def test_an_admin_list_is_not_sent_to_someone_who_lost_access_during_the_read(
    api_app, api_client, household_id, monkeypatch, path, read, times, change, status, code
):
    reader_id = api_app.state.directory.create_user("reader@example.test", "Reader")
    api_app.state.directory.set_admin(reader_id, True)
    body = {"email": "waiting@example.test", "admin": True}  # In the invites, and in the log.
    assert api_client.post("/api/admin/invites", json=body).status_code == 201
    with closing(_signed_client(api_app, reader_id)) as reader:
        assert "@example.test" in reader.get(path).text
        reads = _during_each(
            monkeypatch,
            *read(api_app),
            *[lambda: None] * (times - 1),
            lambda: change(api_app, household_id, reader_id),
        )

        refused = reader.get(path)

    assert len(reads) == times
    assert (refused.status_code, "@" in refused.text) == (status, False)
    assert refused.json()["error"]["code"] == code
    assert set(refused.json()) == {"error"}


@pytest.mark.parametrize(
    ("path", "read", "times"),
    [
        ("/api/households", "get", 2),  # Who they are: before the list is built, and after.
        ("/api/households", "household_ids", 3),  # Before, for the one household, and after.
        ("/api/admin/users", "get", 2),
    ],
    ids=["households-who", "households-links", "admin-users-who"],
)
def test_a_list_is_not_sent_when_the_last_look_fails(
    api_app, client_as, household_id, monkeypatch, path, read, times
):
    admin = client_as("admin")

    def fail():
        raise SQLAlchemyError("synthetic directory failure")

    reads = _during_each(
        monkeypatch, api_app.state.directory, read, *[lambda: None] * (times - 1), fail
    )

    refused = admin.get(path)

    assert len(reads) == times
    assert _answer(refused) == (503, "busy_try_again")
    assert set(refused.json()) == {"error"}


_IN_HOUSEHOLD = "/api/households/{household_id}"

# A household's lists only an Admin may see, and the last thing each one reads.
_HOUSEHOLD_USERS = (
    f"{_IN_HOUSEHOLD}/access/users",
    lambda app: (app.state.directory, "list_users"),
)
_HOUSEHOLD_INVITES = (
    f"{_IN_HOUSEHOLD}/access/invites",
    lambda _app: (people_access_api, "list_invites"),
)
_HOUSEHOLD_SESSIONS = (
    f"{_IN_HOUSEHOLD}/access/users/{{user_id}}/sessions",
    lambda app: (app.state.sessions, "list"),
)
_HOUSEHOLD_LOG = (f"{_IN_HOUSEHOLD}/security-log", lambda _app: (security_log_api, "_page"))


@pytest.mark.parametrize(
    ("change", "role", "status", "code"),
    [
        (_sign_out_everywhere, None, 401, "signed_out"),
        (_demote, "editor", 403, "not_allowed"),
        (_demote, None, 403, "not_allowed"),
    ],
    ids=["signed-out", "admin-now-an-editor", "admin-with-no-way-in"],
)
@pytest.mark.parametrize(
    ("path", "read", "shown"),
    [
        (*_HOUSEHOLD_USERS, "viewer-1@example.test"),
        (*_HOUSEHOLD_INVITES, "waiting@example.test"),
        (*_HOUSEHOLD_SESSIONS, "API test browser"),
        (*_HOUSEHOLD_LOG, "API test browser"),
    ],
    ids=["users", "invites", "sessions", "log"],
)
def test_a_household_list_is_not_sent_to_someone_who_lost_access_during_the_read(
    api_app,
    api_client,
    client_as,
    household_id,
    hh,
    monkeypatch,
    path,
    read,
    shown,
    change,
    role,
    status,
    code,
):
    person = client_as("viewer")
    reader_id = api_app.state.directory.create_user("reader@example.test", "Reader")
    api_app.state.directory.set_admin(reader_id, True)
    if role is not None:
        _add_member(api_app, reader_id, household_id, role)
    body = {"email": "waiting@example.test", "role": "viewer"}  # The log names who sent it.
    assert api_client.post(f"{hh}/access/invites", json=body).status_code == 201
    url = path.format(household_id=household_id, user_id=person.user_id)
    with closing(_signed_client(api_app, reader_id)) as reader:
        reads = _during_each(
            monkeypatch,
            *read(api_app),
            lambda: None,
            lambda: change(api_app, household_id, reader_id),
        )
        assert shown in reader.get(url).text
        assert len(reads) == 1  # So the change comes at the last read, not an earlier one.

        refused = reader.get(url)

    assert (refused.status_code, shown in refused.text) == (status, False)
    assert refused.json()["error"]["code"] == code
    assert set(refused.json()) == {"error"}


@pytest.mark.parametrize(
    ("path", "read", "checks"),
    [
        ("/api/households", lambda app: (app.state.households, "open"), 2),
        ("/api/admin/users", lambda app: (app.state.directory, "list_users"), 2),
        ("/api/admin/invites", lambda _app: (admin_api, "list_admin_invites"), 2),
        ("/api/admin/security-log", lambda _app: (security_log_api, "_page"), 2),
        # These are checked once more, after the household is opened.
        (*_HOUSEHOLD_USERS, 3),
        (*_HOUSEHOLD_INVITES, 3),
        (*_HOUSEHOLD_SESSIONS, 3),
        (*_HOUSEHOLD_LOG, 3),
    ],
    ids=[
        "households",
        "users",
        "invites",
        "log",
        "household-users",
        "household-invites",
        "household-sessions",
        "household-log",
    ],
)
def test_a_list_checked_again_counts_as_one_use(
    api_app, client_as, household_id, monkeypatch, path, read, checks
):
    admin = client_as("admin")
    path = path.format(household_id=household_id, user_id=admin.user_id)
    old = (datetime.now(UTC) - timedelta(minutes=2)).isoformat(timespec="microseconds")

    def last_used():
        with api_app.state.directory.read() as connection:
            return connection.exec_driver_sql(
                "SELECT last_used_at FROM session WHERE user_id = ?", (admin.user_id,)
            ).scalar_one()

    def age_session():
        with api_app.state.directory.transaction() as connection:
            connection.exec_driver_sql(
                "UPDATE session SET last_used_at = ? WHERE user_id = ?", (old, admin.user_id)
            )

    def note_then_age():
        used_by_the_first_check.append(last_used())
        age_session()

    used_by_the_first_check = []
    age_session()
    _during_each(monkeypatch, *read(api_app), note_then_age)
    lookup, touches = api_app.state.sessions.lookup, []

    def recorded(token, now, *, touch=True):
        touches.append(touch)
        return lookup(token, now, touch=touch)

    monkeypatch.setattr(api_app.state.sessions, "lookup", recorded)

    assert admin.get(path).status_code == 200

    assert touches == [True, *[False] * (checks - 1)]
    [first] = used_by_the_first_check
    assert first > old
    assert last_used() == old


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
    _add_member(api_app, member_id, first, "editor")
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
    member_households = client_as("editor").get("/api/households").json()["households"]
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
    _add_member(api_app, target_id, member_of, "editor")
    target = _client_for(api_app, target_id)
    admin_route = f"/api/households/{member_of}/access/users/{target_id}/sessions"
    try:
        for current_id in (household_id, member_of):
            assert target.get(f"/api/households/{current_id}/accounts").status_code == 200
        assert target.get(admin_route).status_code == 200

        demoted = api_client.patch(f"/api/admin/users/{target_id}", json={"admin": False})
        assert demoted.status_code == 200

        lost = target.get(f"/api/households/{household_id}/accounts")
        assert lost.status_code == 404
        assert lost.json()["error"]["code"] == "unknown_household"
        assert target.get(f"/api/households/{member_of}/accounts").status_code == 200
        refused = target.get(admin_route)
        assert refused.status_code == 403
        assert refused.json()["error"]["code"] == "not_allowed"
    finally:
        target.close()


def test_sensitive_actions_need_recent_confirm(api_app, admin_user_id):
    client = _client_for(api_app, admin_user_id)
    _set_confirmed(api_app)
    other_id = api_app.state.directory.create_user("other@example.test", "Other")
    response = client.post(f"/api/admin/users/{other_id}/reset")
    assert response.status_code == 403
    assert response.json()["error"] == {
        "code": "confirm_required",
        "message": "Confirm it's you to continue.",
    }
    client.close()


def test_sensitive_action_confirm_expires_at_the_boundary(api_app, admin_user_id):
    client = _client_for(api_app, admin_user_id)
    record = api_app.state.sessions.list(admin_user_id)[0]
    other_id = api_app.state.directory.create_user("other@example.test", "Other")
    path = f"/api/admin/users/{other_id}/reset"
    api_app.state.sessions.confirm(record.id, datetime.now(UTC) - timedelta(minutes=29))
    assert client.post(path).status_code == 201

    api_app.state.sessions.confirm(record.id, datetime.now(UTC) - timedelta(minutes=31))
    response = client.post(path)

    assert response.status_code == 403
    assert response.json()["error"]["code"] == "confirm_required"
    client.close()


def test_confirming_again_works_after_the_clock_was_set_back(api_app):
    admin = _person(api_app, password=PASSWORD)
    other = _person(api_app, "other@example.test")
    path = f"/api/admin/users/{other.user_id}/reset"
    _set_confirmed(api_app, datetime.now(UTC) + timedelta(days=1))
    assert _answer(admin.post(path)) == (403, "confirm_required")

    assert admin.post("/api/auth/confirm", json={"password": PASSWORD}).status_code == 204
    assert admin.post(path).status_code == 201


@pytest.mark.parametrize(
    "way_in",
    [
        "setup",
        "password",
        "code",
        "passkey",
        "household_invite",
        "admin_invite_new_person",
        "reset_by_password",
        "reset_by_passkey",
    ],
)
def test_signing_in_counts_as_confirming_for_half_an_hour(api_app, way_in):
    answer, status, rows, _due = INSTALL_CASES[way_in](api_app)
    assert answer.status_code == status
    [record] = [
        record
        for user in api_app.state.directory.list_users()
        for record in api_app.state.sessions.list(user.id)
        if record.id == rows[-1]["session_id"]
    ]

    confirmed = api_app.state.sessions.confirmed
    assert confirmed(record, record.started_at + timedelta(minutes=29))
    assert not confirmed(record, record.started_at + timedelta(minutes=30))


@pytest.mark.parametrize("kind", ["household", "admin"])
def test_an_invite_accepted_while_signed_in_confirms_nothing(api_app, kind):
    _household_id, access, admin, _other_admin, _editor = _household(api_app)
    guest = _person(api_app, "guest@example.test")
    if kind == "household":
        invite = _invited(admin, access, guest.email)
    else:
        invite = _admin_invite(admin, guest.email)
    _set_confirmed(api_app)

    assert guest.post(f"/api/auth{invite['link']}", json={}).status_code == 200

    [record] = api_app.state.sessions.list(guest.user_id)
    assert (record.id, record.confirmed_at) == (guest.session_id, None)


# Every request that needs a recent confirmation, and its answer once there is one.
_ASKS = {
    "first-password": 200,
    "remove-password": 204,
    "passkey-options": 200,
    "add-passkey": 201,
    "remove-passkey": 204,
    "start-codes": 200,
    "finish-codes": 204,
    "codes-off": 204,
    "reset-link": 201,
    "make-admin": 200,
    "stop-admin": 200,
    "invite-admin": 201,
    "delete-admin": 204,
}


def _asking_requests(app):
    admin = _person(app, password=PASSWORD)
    passkey = _add_passkey(admin)[1]().json()["id"]
    no_password = _person(app, "no-password@example.test")
    coded = _person(app, "coded@example.test", password=PASSWORD)
    assert _turn_on_code(coded)[1]().status_code == 204
    person = f"/api/admin/users/{coded.user_id}"
    other_admin = f"/api/admin/users/{_person(app, 'second@example.test', admin=True).user_id}"
    invite = {"email": "new@example.test", "admin": True}
    return {
        "first-password": lambda: no_password.post("/api/auth/password", json={"new": PASSWORD}),
        "remove-password": lambda: admin.delete("/api/auth/password"),
        "passkey-options": lambda: admin.post("/api/auth/passkeys/options"),
        "add-passkey": _add_passkey(admin)[1],
        "remove-passkey": lambda: admin.delete(f"/api/auth/passkeys/{passkey}"),
        "start-codes": lambda: admin.post("/api/auth/totp/start"),
        "finish-codes": _turn_on_code(admin)[1],
        "codes-off": lambda: coded.delete("/api/auth/totp"),
        "reset-link": lambda: admin.post(f"{person}/reset"),
        "make-admin": lambda: admin.patch(person, json={"admin": True}),
        "stop-admin": lambda: admin.patch(other_admin, json={"admin": False}),
        "invite-admin": lambda: admin.post("/api/admin/invites", json=invite),
        "delete-admin": lambda: admin.delete(other_admin),
    }


@pytest.mark.parametrize("action", _ASKS)
def test_a_way_in_or_an_admin_change_needs_confirming(api_app, action):
    send = _asking_requests(api_app)[action]
    _set_confirmed(api_app)
    before = _dump(api_app.state.directory._engine)

    assert _answer(send()) == (403, "confirm_required")
    assert _dump(api_app.state.directory._engine) == before

    _set_confirmed(api_app, datetime.now(UTC))
    assert send().status_code == _ASKS[action]


def test_which_routes_always_need_confirming(api_app):
    """Setting a first password and deleting an Admin's account are checked further in."""
    declared = {
        (method, route.path)
        for route in _effective_api_routes(api_app)
        for method in route.methods
        for item in route.dependant.dependencies
        if isinstance(item.call, access_api._ConfirmRequirement)
    }
    assert declared == {
        ("DELETE", "/api/auth/password"),
        ("POST", "/api/auth/passkeys/options"),
        ("POST", "/api/auth/passkeys"),
        ("DELETE", "/api/auth/passkeys/{passkey_id}"),
        ("POST", "/api/auth/totp/start"),
        ("POST", "/api/auth/totp/finish"),
        ("DELETE", "/api/auth/totp"),
        ("POST", "/api/admin/invites"),
        ("PATCH", "/api/admin/users/{user_id}"),
        ("POST", "/api/admin/users/{user_id}/reset"),
    }


# Every request that asked for one before, and no longer does.
_ASKS_NOTHING = {
    "change-password": 200,
    "create-household": 201,
    "invite": 201,
    "role": 200,
    "last-day": 200,
    "only-the-last-day": 200,
    "remove-from-household": 204,
    "revoke-admin-invite": 204,
    "delete-account": 204,
}


@pytest.mark.parametrize("action", _ASKS_NOTHING)
def test_other_actions_go_through_unconfirmed_and_confirm_nothing(api_app, action):
    household_id, access, admin, _other_admin, editor = _household(api_app)
    api_app.state.directory.set_password(admin.user_id, PASSWORD)
    member = f"{access}/users/{editor.user_id}"
    viewer = _join(api_app, household_id, _person(api_app, "viewer@example.test"), "viewer")
    viewer_path = f"{access}/users/{viewer.user_id}"
    waiting = _admin_invite(admin, "waiting@example.test")["id"]
    change = {"current": PASSWORD, "new": NEW_PASSWORD}
    invite = {"email": "new@example.test", "role": "editor"}
    last_day = {"role": "viewer", "viewer_until": "2999-01-01", **was("editor")}
    only_last_day = {**last_day, **was("viewer")}
    send = {
        "change-password": lambda: admin.post("/api/auth/password", json=change),
        "create-household": lambda: admin.post("/api/households", json={"name": "New"}),
        "invite": lambda: admin.post(f"{access}/invites", json=invite),
        "role": lambda: admin.patch(member, json={"role": "viewer", **was("editor")}),
        "last-day": lambda: admin.patch(member, json=last_day),
        "only-the-last-day": lambda: admin.patch(viewer_path, json=only_last_day),
        "remove-from-household": lambda: admin.delete(member),
        "revoke-admin-invite": lambda: admin.delete(f"/api/admin/invites/{waiting}"),
        "delete-account": lambda: admin.delete(f"/api/admin/users/{editor.user_id}"),
    }[action]
    _set_confirmed(api_app)

    assert send().status_code == _ASKS_NOTHING[action]

    [record] = api_app.state.sessions.list(admin.user_id)
    assert record.confirmed_at is None


def test_changing_a_password_still_needs_the_right_current_one(api_app):
    person = _person(api_app, password=PASSWORD)
    _set_confirmed(api_app)

    def change(**body):
        return person.post("/api/auth/password", json={"new": NEW_PASSWORD, **body})

    assert _answer(change()) == (422, "current_password_required")
    wrong = [_answer(change(current="Not-the-password-4821!")) for _try in range(11)]
    assert wrong[0] == (401, "sign_in_failed")
    assert wrong[-1] == (429, "too_many_attempts")
    assert _answer(change(current=PASSWORD)) == (429, "too_many_attempts")
    assert api_app.state.directory.verify_password(person.user_id, PASSWORD)


def test_a_password_removed_as_a_change_arrives_is_not_set_unconfirmed(api_app, monkeypatch):
    person = _person(api_app, password=PASSWORD)
    _set_confirmed(api_app)
    directory = api_app.state.directory

    def remove_it():
        with directory.transaction() as connection:
            connection.exec_driver_sql("UPDATE user SET password_hash = NULL")

    # The access check reads the person first; the route goes by its own read.
    _during_each(monkeypatch, directory, "get", remove_it)
    body = {"current": PASSWORD, "new": NEW_PASSWORD}

    assert _answer(person.post("/api/auth/password", json=body)) == (403, "confirm_required")
    assert directory.get(person.user_id).has_password is False


_PERSON = "X-Duckets-Person"


@pytest.mark.parametrize("confirmed", [True, False])
@pytest.mark.parametrize("who", ["admin", "viewer"])
def test_a_page_loaded_for_someone_else_changes_nothing(
    api_app, client_as, household_id, hh, caplog, who, confirmed
):
    other = client_as("editor")
    client = client_as(who)
    _set_confirmed(api_app, datetime.now(UTC) if confirmed else None)
    client.headers[_PERSON] = other.user_id
    before = _stored(api_app, household_id)

    for method, path, body in (
        ("DELETE", "/api/auth/totp", None),
        ("POST", "/api/auth/password", {"new": NEW_PASSWORD}),
        ("POST", "/api/households", {"name": "New"}),
        ("POST", f"/api/admin/users/{other.user_id}/reset", None),
        ("DELETE", f"/api/admin/users/{other.user_id}", None),
        ("PATCH", f"{hh}/access/users/{other.user_id}", {"role": "viewer", **was("editor")}),
        ("POST", f"{hh}/employers", {"name": "Example employer", "symbol": None}),
        ("POST", f"{hh}/imports/quicken", None),
        ("POST", f"/api/households/{_NOBODY}/employers", {"name": "Example", "symbol": None}),
    ):
        answer = client.request(method, path, json=body)
        assert _answer(answer) == (409, "person_changed"), path
        assert "set-cookie" not in answer.headers
        assert other.user_id not in answer.text
    assert _stored(api_app, household_id) == before
    assert other.user_id not in caplog.text

    del client.headers[_PERSON]
    assert client.get("/api/auth/me").json()["id"] == client.user_id


def test_a_page_loaded_for_the_person_signed_in_works(client_as, hh):
    editor = client_as("editor")
    editor.headers[_PERSON] = editor.user_id
    assert _editor_write(editor, hh).status_code == 201


def test_only_someone_signed_in_is_compared_with_the_page(api_app):
    person = _person(api_app, password=PASSWORD)
    with closing(_browser(api_app)) as browser:
        browser.headers[_PERSON] = _NOBODY
        signed_out = browser.post("/api/households", json={"name": "New"})
        assert _answer(signed_out) == (401, "signed_out")
        body = {"email": person.email, "password": PASSWORD}
        assert browser.post("/api/auth/sign-in", json=body).status_code == 200


@pytest.mark.parametrize("admin", [True, False])
def test_an_unconfirmed_delete_stops_only_at_an_admins_account(api_app, admin):
    household_id, _access, asker, other_admin, editor = _household(api_app)
    _join(api_app, household_id, other_admin, "viewer")
    target = other_admin if admin else editor
    _set_confirmed(api_app)
    before = _stored(api_app, household_id)

    answer = asker.delete(f"/api/admin/users/{target.user_id}")

    if admin:
        assert _answer(answer) == (403, "confirm_required")
        assert _stored(api_app, household_id) == before
    else:
        assert answer.status_code == 204
        assert api_app.state.directory.get(target.user_id) is None
        assert _role(api_app, target.user_id, household_id) is None


@pytest.mark.parametrize("waits_for", ["admin-changes", "household"])
@pytest.mark.parametrize("confirmed", [True, False])
def test_someone_made_an_admin_while_their_delete_waits(api_app, monkeypatch, waits_for, confirmed):
    household_id, _access, asker, _other_admin, editor = _household(api_app)
    _set_confirmed(api_app, datetime.now(UTC) if confirmed else None)
    registry = api_app.state.households
    lock = _HeldLock()
    if waits_for == "household":
        monkeypatch.setattr(registry.open(household_id), "write_lock", lock)
    else:
        monkeypatch.setattr(registry, "_admin_changes_lock", lock)
    with ThreadPoolExecutor(max_workers=1) as pool:
        try:
            waiting = pool.submit(asker.delete, f"/api/admin/users/{editor.user_id}")
            assert lock.arrived.acquire(timeout=5)
            api_app.state.directory.set_admin(editor.user_id, True)
            before = _stored(api_app, household_id)
        finally:
            lock.release()
        answer = waiting.result(timeout=5)

    if confirmed:
        assert answer.status_code == 204
    else:
        assert _answer(answer) == (403, "confirm_required")
        assert _stored(api_app, household_id) == before


@pytest.mark.parametrize(
    ("path", "status"),
    [
        ("/api/households/{household_id}/access/users", 200),
        ("/api/households/{household_id}/access/invites", 200),
        ("/api/admin/invites", 200),
        ("/api/households/{household_id}/accounts", 200),
        (f"/api/households/{_NOBODY}/accounts", 404),
        ("/api/no-such-route", 404),
    ],
)
def test_nothing_the_api_sends_is_kept(api_client, household_id, path, status):
    answer = api_client.get(path.format(household_id=household_id))
    assert (answer.status_code, answer.headers.get_list("cache-control")) == (status, ["no-store"])


def test_pages_and_files_keep_their_own_headers(settings, tmp_path):
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "index.html").write_text("<p>app</p>", encoding="utf-8")
    (dist / "app.js").write_text("console.log('app');", encoding="utf-8")
    app = create_app(settings, web_dist=dist)
    with (
        closing(app.state.directory),
        closing(app.state.households),
        closing(TestClient(app, base_url="https://localhost", client=("127.0.0.1", 50000))) as web,
    ):
        for path in ("/", "/h/known/settings/people", "/app.js"):
            answer = web.get(path)
            assert (answer.status_code, answer.headers.get("cache-control")) == (200, None)
            assert "etag" in answer.headers


# Every household route an Editor may write to. Adding or moving one is a decision about roles.
_EDITOR_WRITES = {
    ("PATCH", "/accounts/{account_id}"),
    ("PUT", "/accounts/{account_id}/sources"),
    ("DELETE", "/accounts/{account_id}/snapshots/{day}"),
    ("PATCH", "/securities/{security_id}"),
    ("PUT", "/buckets/order"),
    ("POST", "/people"),
    ("PUT", "/people/{person_id}"),
    ("DELETE", "/people/{person_id}"),
    ("POST", "/employers"),
    ("PUT", "/employers/{employer_id}"),
    ("DELETE", "/employers/{employer_id}"),
    ("POST", "/awards"),
    ("PUT", "/awards/{award_id}"),
    ("DELETE", "/awards/{award_id}"),
    ("POST", "/deferred-comp"),
    ("PUT", "/deferred-comp/{plan_id}"),
    ("DELETE", "/deferred-comp/{plan_id}"),
    ("POST", "/income-streams"),
    ("PUT", "/income-streams/{stream_id}"),
    ("DELETE", "/income-streams/{stream_id}"),
    ("POST", "/real-estate"),
    ("PUT", "/real-estate/{real_estate_id}"),
    ("DELETE", "/real-estate/{real_estate_id}"),
    ("POST", "/key-dates"),
    ("PUT", "/key-dates/{key_date_id}"),
    ("DELETE", "/key-dates/{key_date_id}"),
    ("POST", "/imports/quicken"),
    ("POST", "/imports/snapshot"),
    ("POST", "/prices/refresh"),
}


def test_editors_keep_every_other_write(api_app, client_as, household_id):
    """Every household route that needs WRITE lets in an Editor and an Admin, and no Viewer."""
    clients = {role: client_as(role) for role in ("editor", "admin", "viewer")}
    declared = {
        (method, route.path.removeprefix("/api/households/{household_id}"))
        for route in _effective_api_routes(api_app)
        for method in route.methods
        if _declared_levels(route) == ["write"]
    }
    assert declared == _EDITOR_WRITES
    for method, path in sorted(_EDITOR_WRITES):
        # No such row, and a body no route takes: nothing is changed, and only the role matters.
        url = f"/api/households/{household_id}{path}".replace("{day}", "2026-01-01")
        url = url.replace("{", "").replace("_id}", "")
        for role, client in clients.items():
            answer = client.request(method, url, json=["not", "a", "body"])
            refused = answer.status_code == 403
            assert refused is (role == "viewer"), (method, path, role, answer.status_code)


def test_editors_change_bucket_order(client_as, hh):
    keys = ["taxable", "tax_free", "tax_deferred", "employer", "real_estate"]
    answer = client_as("editor").put(f"{hh}/buckets/order", json={"keys": keys})
    assert (answer.status_code, answer.json()) == (200, {"keys": [*keys, "liabilities"]})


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
    viewer = client_as("viewer")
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
                VALUES (:user_id, 'viewer', :viewer_until, '2026-12-20')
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
