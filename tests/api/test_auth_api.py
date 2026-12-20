import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient

from duckets.app import create_app

REQUEST_HEADERS = {"X-Duckets-Request": "1"}
PASSWORD = "A-very-uncommon-secret-57391!"


def _client(app):
    return TestClient(
        app,
        base_url="https://localhost",
        headers=REQUEST_HEADERS,
    )


def _setup(client, code, *, password=PASSWORD):
    return client.post(
        "/api/auth/setup",
        json={
            "code": code.code,
            "email": "admin@example.test",
            "display_name": "Test Admin",
            "password": password,
        },
    )


def test_first_user_needs_the_printed_code(settings, tmp_path, capsys):
    app = create_app(settings, web_dist=tmp_path / "dist")
    with _client(app) as client:
        code = app.state.setup_code
        assert client.get("/api/auth/state").json() == {
            "setup_needed": True,
            "signed_in": False,
        }
        refused = _setup(client, type("WrongCode", (), {"code": "wrong"})())
        assert refused.status_code == 401
        assert refused.json()["error"]["code"] == "setup_failed"
        assert app.state.directory.has_users() is False

        created = _setup(client, code)
        assert created.status_code == 201
        assert app.state.setup_code is None
        assert client.get("/api/auth/me").json()["is_admin"] is True

    output = capsys.readouterr().err
    assert output.count(f"Duckets setup code: {code.formatted} (first sign-up only)") == 1


def test_setup_refused_once_a_user_exists(settings, tmp_path):
    app = create_app(settings, web_dist=tmp_path / "dist")
    with _client(app) as client:
        assert _setup(client, app.state.setup_code).status_code == 201
        refused = client.post(
            "/api/auth/setup",
            json={
                "code": "AAAAAAAAAAAA",
                "email": "second@example.test",
                "display_name": "Second User",
                "password": PASSWORD,
            },
        )
        assert refused.status_code == 409
        assert refused.json()["error"]["code"] == "setup_complete"
        assert app.state.directory.has_users() is True


def test_unknown_and_wrong_password_answer_alike(settings, tmp_path, monkeypatch):
    from argon2 import PasswordHasher

    app = create_app(settings, web_dist=tmp_path / "dist")
    with _client(app) as client:
        assert _setup(client, app.state.setup_code).status_code == 201
        client.post("/api/auth/sign-out")
        no_password_id = app.state.directory.create_user(
            "passkey-only@example.test", "Passkey Only"
        )
        assert app.state.directory.get(no_password_id).has_password is False

        calls = 0
        verify = PasswordHasher.verify

        def counted_verify(self, hash_value, password):
            nonlocal calls
            calls += 1
            return verify(self, hash_value, password)

        monkeypatch.setattr(PasswordHasher, "verify", counted_verify)
        responses = []
        for index, email in enumerate(
            (
                "unknown@example.test",
                "admin@example.test",
                "passkey-only@example.test",
            ),
            start=1,
        ):
            responses.append(
                client.post(
                    "/api/auth/sign-in",
                    json={"email": email, "password": "Definitely-wrong-8472!"},
                )
            )
            assert calls == index

    assert [response.status_code for response in responses] == [401, 401, 401]
    assert [response.json() for response in responses] == [responses[0].json()] * 3
    assert responses[0].json() == {
        "error": {
            "code": "sign_in_failed",
            "message": "That email and password don't match.",
        }
    }


def test_cookie_attributes(settings, tmp_path):
    app = create_app(settings, web_dist=tmp_path / "dist")
    with _client(app) as client:
        response = _setup(client, app.state.setup_code)

    cookie = response.headers["set-cookie"]
    assert "duckets_session=" in cookie
    assert "HttpOnly" in cookie
    assert "Secure" in cookie
    assert "SameSite=strict" in cookie
    assert "Path=/" in cookie
    assert "Max-Age" not in cookie
    assert "expires=" not in cookie.lower()


def test_sessions_and_password_change_are_private(settings, tmp_path):
    app = create_app(settings, web_dist=tmp_path / "dist")
    first = _client(app)
    second = _client(app)
    with first:
        assert _setup(first, app.state.setup_code).status_code == 201
        session_id = first.get("/api/auth/sessions").json()["sessions"][0]["id"]
        with second:
            signed_in = second.post(
                "/api/auth/sign-in",
                json={"email": "admin@example.test", "password": PASSWORD},
            )
            assert signed_in.status_code == 200
            sessions = second.get("/api/auth/sessions").json()["sessions"]
            assert len(sessions) == 2
            assert sum(session["current"] for session in sessions) == 1

            wrong = first.post(
                "/api/auth/password",
                json={"current": "wrong-password", "new": "Another-uncommon-secret-8472!"},
            )
            assert wrong.status_code == 401
            assert wrong.json()["error"]["code"] == "sign_in_failed"

            changed = first.post(
                "/api/auth/password",
                json={
                    "current": PASSWORD,
                    "new": "Another-uncommon-secret-8472!",
                },
            )
            assert changed.status_code == 200
            assert second.get("/api/auth/me").status_code == 401
            assert first.delete(f"/api/auth/sessions/{session_id}").status_code == 204
            assert first.get("/api/auth/me").status_code == 401


def test_sign_in_rate_limit_response_has_retry_after(settings, tmp_path):
    app = create_app(settings, web_dist=tmp_path / "dist")
    with _client(app) as client:
        assert _setup(client, app.state.setup_code).status_code == 201
        client.post("/api/auth/sign-out")
        for _attempt in range(5):
            response = client.post(
                "/api/auth/sign-in",
                json={"email": "admin@example.test", "password": "wrong-password"},
            )
            assert response.status_code == 401

        limited = client.post(
            "/api/auth/sign-in",
            json={"email": "admin@example.test", "password": "wrong-password"},
        )
    assert limited.status_code == 429
    assert limited.headers["retry-after"] == "1"
    assert limited.json()["error"]["code"] == "too_many_attempts"


def test_session_timestamp_is_utc(settings, tmp_path):
    app = create_app(settings, web_dist=tmp_path / "dist")
    with _client(app) as client:
        assert _setup(client, app.state.setup_code).status_code == 201
        record = app.state.sessions.list(app.state.directory.find("admin@example.test").id)[0]
    assert record.started_at.tzinfo == UTC
    assert abs((datetime.now(UTC) - record.started_at).total_seconds()) < 5


def test_setup_rolls_back_when_session_creation_fails(settings, tmp_path, monkeypatch):
    app = create_app(settings, web_dist=tmp_path / "dist")

    def fail_session(*_args, **_kwargs):
        raise RuntimeError("synthetic session failure")

    with _client(app) as client:
        code = app.state.setup_code
        with monkeypatch.context() as failure:
            failure.setattr(app.state.sessions, "start", fail_session)
            failure.setattr(
                app.state.sessions,
                "_insert_session",
                fail_session,
                raising=False,
            )
            with pytest.raises(RuntimeError, match="synthetic session failure"):
                _setup(client, code)

        assert app.state.directory.has_users() is False
        assert app.state.setup_code is code
        assert code.active is True
        assert _setup(client, code).status_code == 201


def test_queued_sign_in_rechecks_the_rate_limit(settings, tmp_path, monkeypatch):
    app = create_app(settings, web_dist=tmp_path / "dist")
    with _client(app) as client:
        assert _setup(client, app.state.setup_code).status_code == 201
        client.post("/api/auth/sign-out")
        directory = app.state.directory
        limiter = app.state.sign_in_limiter
        now = datetime.now(UTC)
        for _attempt in range(4):
            limiter.failed("admin@example.test", "testclient", now)

        app.state.sign_in_semaphore = asyncio.Semaphore(1)
        verify_started = threading.Event()
        release_verify = threading.Event()
        calls = 0

        original_snapshot = directory.verify_password_snapshot

        def delayed_snapshot(*args):
            nonlocal calls
            calls += 1
            verify_started.set()
            assert release_verify.wait(5)
            return original_snapshot(*args)

        monkeypatch.setattr(directory, "verify_password_snapshot", delayed_snapshot)

        body = {"email": "admin@example.test", "password": "wrong-password"}
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(client.post, "/api/auth/sign-in", json=body)
            assert verify_started.wait(5)
            second = pool.submit(client.post, "/api/auth/sign-in", json=body)
            threading.Event().wait(0.1)
            release_verify.set()
            first_response = first.result(timeout=5)
            second_response = second.result(timeout=5)

    assert first_response.status_code == 401
    assert second_response.status_code == 429
    assert calls == 1


def test_in_flight_sign_in_cannot_survive_password_change(settings, tmp_path, monkeypatch):
    app = create_app(settings, web_dist=tmp_path / "dist")
    with _client(app) as client:
        assert _setup(client, app.state.setup_code).status_code == 201
        client.post("/api/auth/sign-out")
        directory = app.state.directory
        user = directory.find("admin@example.test")
        assert user is not None

        verify_started = threading.Event()
        release_verify = threading.Event()
        original_verify = directory.verify_password
        original_snapshot = getattr(directory, "verify_password_snapshot", None)

        def delay(result):
            verify_started.set()
            assert release_verify.wait(5)
            return result

        def delayed_verify(*args):
            return delay(original_verify(*args))

        monkeypatch.setattr(directory, "verify_password", delayed_verify)
        if original_snapshot is not None:
            monkeypatch.setattr(
                directory,
                "verify_password_snapshot",
                lambda *args: delay(original_snapshot(*args)),
            )

        body = {"email": user.email, "password": PASSWORD}
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(client.post, "/api/auth/sign-in", json=body)
            assert verify_started.wait(5)
            directory.set_password(user.id, "Another-uncommon-secret-8472!")
            app.state.sessions.end_all(user.id)
            release_verify.set()
            response = pending.result(timeout=5)

        assert response.status_code == 401
        assert app.state.sessions.list(user.id) == []


def test_password_hashing_does_not_block_other_requests(settings, tmp_path, monkeypatch):
    app = create_app(settings, web_dist=tmp_path / "dist")
    with _client(app) as client:
        assert _setup(client, app.state.setup_code).status_code == 201
        directory = app.state.directory
        original_set_password = directory.set_password
        hashing_started = threading.Event()
        release_hashing = threading.Event()

        def slow_set_password(*args, **kwargs):
            hashing_started.set()
            assert release_hashing.wait(5)
            return original_set_password(*args, **kwargs)

        monkeypatch.setattr(directory, "set_password", slow_set_password)
        body = {
            "current": PASSWORD,
            "new": "Another-uncommon-secret-8472!",
        }
        with ThreadPoolExecutor(max_workers=2) as pool:
            changed = pool.submit(client.post, "/api/auth/password", json=body)
            assert hashing_started.wait(5)
            state = pool.submit(client.get, "/api/auth/state")
            try:
                state_response = state.result(timeout=0.2)
            finally:
                release_hashing.set()
            assert changed.result(timeout=5).status_code == 200

        assert state_response.status_code == 200
