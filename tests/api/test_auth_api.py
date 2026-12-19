from datetime import UTC, datetime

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
        responses = [
            client.post(
                "/api/auth/sign-in",
                json={"email": email, "password": "Definitely-wrong-8472!"},
            )
            for email in (
                "unknown@example.test",
                "admin@example.test",
                "passkey-only@example.test",
            )
        ]

    assert calls == 3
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
