from datetime import UTC, date, datetime, timedelta

from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from sqlalchemy import inspect, text

from tests.api.conftest import _signed_client


def _client_for(app, user_id: str) -> TestClient:
    token, _record = app.state.sessions.start(
        user_id,
        kind="browser",
        device="Access test browser",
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
