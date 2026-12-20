import base64
import hashlib
import hmac
import struct
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from duckets.app import create_app

REQUEST_HEADERS = {"X-Duckets-Request": "1"}
PASSWORD = "A-very-uncommon-secret-57391!"


def _client(app) -> TestClient:
    return TestClient(app, base_url="https://localhost", headers=REQUEST_HEADERS)


def _setup(client: TestClient, code) -> None:
    response = client.post(
        "/api/auth/setup",
        json={
            "code": code.code,
            "email": "admin@example.test",
            "display_name": "Test Admin",
            "password": PASSWORD,
        },
    )
    assert response.status_code == 201


def _code(secret: str, now: datetime) -> str:
    key = base64.b32decode(secret, casefold=True)
    counter = int(now.timestamp()) // 30
    digest = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    value = int.from_bytes(digest[offset : offset + 4], "big") & 0x7FFFFFFF
    return f"{value % 1_000_000:06d}"


def _wrong_code(valid: str) -> str:
    return "000000" if valid != "000000" else "999999"


@pytest.mark.parametrize(
    ("timestamp", "expected"),
    [
        (59, "287082"),
        (1_111_111_109, "081804"),
        (1_111_111_111, "050471"),
        (1_234_567_890, "005924"),
        (2_000_000_000, "279037"),
        (20_000_000_000, "353130"),
    ],
)
def test_totp_rfc6238_vectors(timestamp, expected):
    from duckets.auth.totp import verify

    secret = base64.b32encode(b"12345678901234567890").decode()
    now = datetime.fromtimestamp(timestamp, UTC)

    step = verify(secret, expected, now, last_step=None)

    assert step == timestamp // 30


def test_totp_step_reuse_refused():
    from duckets.auth.totp import verify

    secret = base64.b32encode(b"12345678901234567890").decode()
    now = datetime.fromtimestamp(59, UTC)
    first = verify(secret, "287082", now, last_step=None)

    assert first == 1
    assert verify(secret, "287082", now, last_step=first) is None


def test_totp_accepts_only_the_adjacent_step_window():
    from duckets.auth.totp import verify

    secret = base64.b32encode(b"12345678901234567890").decode()
    current = datetime.fromtimestamp(59, UTC)
    adjacent = datetime.fromtimestamp(29, UTC)
    outside = datetime.fromtimestamp(119, UTC)

    assert verify(secret, _code(secret, adjacent), current, last_step=None) == 0
    assert verify(secret, _code(secret, outside), current, last_step=None) is None


def test_password_then_code(settings, tmp_path, monkeypatch):
    from duckets.auth import totp

    clock = [datetime(2026, 12, 20, 12, 0, tzinfo=UTC)]
    monkeypatch.setattr(totp, "now", lambda: clock[0])
    app = create_app(settings, web_dist=tmp_path / "dist")
    with _client(app) as client:
        _setup(client, app.state.setup_code)
        assert client.post("/api/auth/confirm", json={"password": PASSWORD}).status_code == 204
        started = client.post("/api/auth/totp/start")
        assert started.status_code == 200
        secret = started.json()["secret"]
        assert (
            client.post("/api/auth/totp/finish", json={"code": _code(secret, clock[0])}).status_code
            == 204
        )

        client.post("/api/auth/sign-out")
        clock[0] += timedelta(seconds=30)
        signed_in = client.post(
            "/api/auth/sign-in",
            json={"email": "admin@example.test", "password": PASSWORD},
        )
        assert signed_in.status_code == 401
        assert signed_in.json()["error"]["code"] == "code_needed"
        ticket = signed_in.json()["ticket"]

        finished = client.post(
            "/api/auth/sign-in/code",
            json={"ticket": ticket, "code": _code(secret, clock[0])},
        )
        assert finished.status_code == 200
        assert client.get("/api/auth/me").json()["totp_on"] is True


def test_totp_start_needs_a_password(settings, tmp_path):
    app = create_app(settings, web_dist=tmp_path / "dist")
    with _client(app) as client:
        user_id = app.state.directory.create_user("passkey-only@example.test", "Passkey Only")
        token, record = app.state.sessions.start(
            user_id,
            kind="browser",
            device="Synthetic browser",
        )
        app.state.sessions.confirm(record.id, datetime.now(UTC))
        client.cookies.set("duckets_session", token)

        response = client.post("/api/auth/totp/start")

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "password_needed"


def test_five_wrong_totp_codes_consume_the_ticket(settings, tmp_path, monkeypatch):
    from duckets.auth import totp

    clock = [datetime(2026, 12, 20, 12, 0, tzinfo=UTC)]
    monkeypatch.setattr(totp, "now", lambda: clock[0])
    app = create_app(settings, web_dist=tmp_path / "dist")
    with _client(app) as client:
        _setup(client, app.state.setup_code)
        assert client.post("/api/auth/confirm", json={"password": PASSWORD}).status_code == 204
        started = client.post("/api/auth/totp/start")
        secret = started.json()["secret"]
        assert (
            client.post("/api/auth/totp/finish", json={"code": _code(secret, clock[0])}).status_code
            == 204
        )
        client.post("/api/auth/sign-out")
        clock[0] += timedelta(seconds=30)
        ticket = client.post(
            "/api/auth/sign-in",
            json={"email": "admin@example.test", "password": PASSWORD},
        ).json()["ticket"]

        for _attempt in range(5):
            valid = _code(secret, clock[0])
            refused = client.post(
                "/api/auth/sign-in/code",
                json={"ticket": ticket, "code": _wrong_code(valid)},
            )
            assert refused.status_code == 401

        consumed = client.post(
            "/api/auth/sign-in/code",
            json={"ticket": ticket, "code": _code(secret, clock[0])},
        )
    assert consumed.status_code == 401


def test_totp_enabled_before_session_transaction_blocks_password_sign_in(
    settings,
    tmp_path,
    monkeypatch,
):
    from duckets.auth.totp import new_secret

    app = create_app(settings, web_dist=tmp_path / "dist")
    with _client(app) as client:
        _setup(client, app.state.setup_code)
        client.post("/api/auth/sign-out")
        user = app.state.directory.find("admin@example.test")
        assert user is not None
        original_password_start = getattr(
            app.state.sessions,
            "start_password",
            app.state.sessions.start,
        )

        def enable_totp_then_start(*args, **kwargs):
            with app.state.directory.transaction() as connection:
                connection.exec_driver_sql(
                    """
                    INSERT INTO totp_credential (user_id, secret, last_step)
                    VALUES (?, ?, 0)
                    """,
                    (user.id, new_secret()),
                )
            return original_password_start(*args, **kwargs)

        monkeypatch.setattr(app.state.sessions, "start", enable_totp_then_start)
        monkeypatch.setattr(
            app.state.sessions,
            "start_password",
            enable_totp_then_start,
            raising=False,
        )

        response = client.post(
            "/api/auth/sign-in",
            json={"email": user.email, "password": PASSWORD},
        )

        assert response.status_code == 401
        assert response.json()["error"]["code"] == "code_needed"
        assert app.state.sessions.list(user.id) == []
