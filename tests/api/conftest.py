from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from duckets.app import create_app
from duckets.dev.demo import seed_demo


def was(role: str, viewer_until: str | None = None) -> dict[str, object]:
    """What a role change says the list of people showed."""
    return {"was": {"role": role, "viewer_until": viewer_until}}


def sign_in_admin(app) -> tuple[TestClient, str]:
    with app.state.directory.read() as connection:
        user_id = connection.exec_driver_sql(
            "SELECT id FROM user WHERE is_admin = 1 ORDER BY created_at LIMIT 1"
        ).scalar_one_or_none()
    if user_id is None:
        user_id = app.state.directory.create_user("admin@example.test", "Admin")
    token, record = app.state.sessions.start(
        user_id,
        kind="browser",
        device="API test browser",
        how="password",
        address="127.0.0.1",
    )
    app.state.sessions.confirm(record.id, datetime.now(UTC))
    client = TestClient(
        app,
        base_url="https://localhost",
        client=("127.0.0.1", 50000),
        headers={"X-Duckets-Request": "1"},
    )
    client.cookies.set("duckets_session", token)
    return client, user_id


@pytest.fixture
def api_app(settings, tmp_path):
    app = create_app(settings, web_dist=tmp_path / "dist")
    yield app
    app.state.households.close()
    app.state.directory.close()


@pytest.fixture
def admin_user_id(api_app):
    return api_app.state.directory.create_user("admin@example.test", "Admin")


@pytest.fixture
def signed_in_client(api_app, admin_user_id):
    client, user_id = sign_in_admin(api_app)
    assert user_id == admin_user_id
    yield client
    client.close()


@pytest.fixture
def api_client(signed_in_client):
    return signed_in_client


@pytest.fixture
def anon_client(api_app):
    client = TestClient(
        api_app,
        base_url="https://localhost",
        client=("127.0.0.1", 50000),
        headers={"X-Duckets-Request": "1"},
    )
    yield client
    client.close()


@pytest.fixture
def client_as(api_app, household_id, admin_user_id):
    clients = []
    sequence = 0

    def make(role: str, target_household_id: str = household_id):
        nonlocal sequence
        if role == "admin":
            client = _signed_client(api_app, admin_user_id)
            client.user_id = admin_user_id
            clients.append(client)
            return client
        if role not in {"editor", "viewer"}:
            raise ValueError("unknown client role")
        sequence += 1
        user_id = api_app.state.directory.create_user(
            f"{role}-{sequence}@example.test",
            f"{role} user",
        )
        api_app.state.directory.add_household(user_id, target_household_id)
        household = api_app.state.households.open(target_household_id)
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
        client = _signed_client(api_app, user_id)
        client.user_id = user_id
        clients.append(client)
        return client

    yield make
    for client in clients:
        client.close()


@pytest.fixture
def household_id(api_app, admin_user_id):
    return api_app.state.households.create("Example household")


@pytest.fixture
def hh(household_id):
    return f"/api/households/{household_id}"


@pytest.fixture
def api_db(api_app, household_id):
    household = api_app.state.households.open(household_id)
    with household.factory() as session:
        yield session


@pytest.fixture
def demo_ids(api_db):
    ids = seed_demo(api_db)
    api_db.commit()
    api_db.expire_all()
    return ids


def _signed_client(app, user_id: str) -> TestClient:
    token, record = app.state.sessions.start(
        user_id,
        kind="browser",
        device="API test browser",
        how="password",
        address="127.0.0.1",
    )
    app.state.sessions.confirm(record.id, datetime.now(UTC))
    client = TestClient(
        app,
        base_url="https://localhost",
        client=("127.0.0.1", 50000),
        headers={"X-Duckets-Request": "1"},
    )
    client.cookies.set("duckets_session", token)
    return client
