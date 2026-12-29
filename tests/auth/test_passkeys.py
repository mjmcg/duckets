import asyncio
import base64
import hashlib
import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from duckets.app import create_app
from tests.auth.software_authenticator import SoftwareAuthenticator

REQUEST_HEADERS = {"X-Duckets-Request": "1"}
PASSWORD = "A-very-uncommon-secret-57391!"


def _client(app, base_url="https://localhost") -> TestClient:
    return TestClient(
        app,
        base_url=base_url,
        headers=REQUEST_HEADERS,
        client=("127.0.0.1", 50000),
    )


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


def _register(
    client: TestClient,
    *,
    name="Synthetic passkey",
    origin="https://localhost",
    extension_results=None,
) -> SoftwareAuthenticator:
    options = client.post("/api/auth/passkeys/options")
    assert options.status_code == 200
    authenticator = SoftwareAuthenticator()
    registered = client.post(
        "/api/auth/passkeys",
        json={
            "challenge_id": options.json()["challenge_id"],
            "name": name,
            "passkey": authenticator.register(
                options.json(),
                origin=origin,
                extension_results=extension_results,
            ),
        },
    )
    assert registered.status_code == 201
    return authenticator


def _invalid_client_data(credential):
    credential["response"]["clientDataJSON"] = "_w"
    return credential


def test_passkey_sign_in_round_trip(settings, tmp_path):
    app = create_app(settings, web_dist=tmp_path / "dist")
    with _client(app) as client:
        _setup(client, app.state.setup_code)
        assert client.post("/api/auth/confirm", json={"password": PASSWORD}).status_code == 204
        authenticator = _register(client)
        client.post("/api/auth/sign-out")

        options = client.post("/api/auth/passkey/sign-in/options")
        assert options.status_code == 200
        signed_in = client.post(
            "/api/auth/passkey/sign-in",
            json={
                "challenge_id": options.json()["challenge_id"],
                "passkey": authenticator.authenticate(
                    options.json(),
                    origin="https://localhost",
                ),
            },
        )

        assert signed_in.status_code == 200
        assert client.get("/api/auth/me").status_code == 200


def _passkey_sign_in(client, authenticator, origin="https://localhost"):
    options = client.post("/api/auth/passkey/sign-in/options")
    assert options.status_code == 200
    return client.post(
        "/api/auth/passkey/sign-in",
        json={
            "challenge_id": options.json()["challenge_id"],
            "passkey": authenticator.authenticate(options.json(), origin=origin),
        },
    )


def test_passkey_sign_in_works_while_the_password_waits(settings, tmp_path):
    app = create_app(settings, web_dist=tmp_path / "dist")
    with _client(app) as client:
        _setup(client, app.state.setup_code)
        assert client.post("/api/auth/confirm", json={"password": PASSWORD}).status_code == 204
        authenticator = _register(client)
        client.post("/api/auth/sign-out")
        password = {"email": "admin@example.test", "password": "not the password"}
        for _attempt in range(5):
            assert client.post("/api/auth/sign-in", json=password).status_code == 401
        assert client.post("/api/auth/sign-in", json=password).status_code == 429

        signed_in = _passkey_sign_in(client, authenticator)
        client.post("/api/auth/sign-out")

        assert signed_in.status_code == 200
        # The passkey didn't end the password's wait.
        assert client.post("/api/auth/sign-in", json=password).status_code == 429


@pytest.mark.parametrize("bad, expected", [(5, 200), (19, 200), (20, 429)])
def test_bad_passkeys_stop_an_address_only_at_twenty(settings, tmp_path, bad, expected):
    from duckets.auth.limits import PasskeyOptionsLimiter

    app = create_app(settings, web_dist=tmp_path / "dist")
    with _client(app) as client:
        _setup(client, app.state.setup_code)
        assert client.post("/api/auth/confirm", json={"password": PASSWORD}).status_code == 204
        authenticator = _register(client)
        client.post("/api/auth/sign-out")
        for _attempt in range(bad):
            refused = _passkey_sign_in(client, authenticator, "https://elsewhere.example.test")
            assert refused.status_code == 401
        # Asking for options has its own limit of twenty: start it again to reach this one.
        app.state.passkey_options_limiter = PasskeyOptionsLimiter()

        assert _passkey_sign_in(client, authenticator).status_code == expected


def test_passkey_for_another_host_refused(settings, tmp_path):
    host_settings = settings.model_copy(update={"hosts": ["passkeys.example.test"]})
    app = create_app(host_settings, web_dist=tmp_path / "dist")
    with _client(app) as client:
        _setup(client, app.state.setup_code)
        assert client.post("/api/auth/confirm", json={"password": PASSWORD}).status_code == 204
        authenticator = _register(client)
        client.post("/api/auth/sign-out")

        options = client.post(
            "/api/auth/passkey/sign-in/options",
            headers={"Host": "passkeys.example.test"},
        )
        refused = client.post(
            "/api/auth/passkey/sign-in",
            headers={"Host": "passkeys.example.test"},
            json={
                "challenge_id": options.json()["challenge_id"],
                "passkey": authenticator.authenticate(
                    options.json(),
                    origin="https://passkeys.example.test",
                ),
            },
        )

    assert refused.status_code == 401
    assert refused.json()["error"]["code"] == "sign_in_failed"


def test_challenge_cannot_move_between_approved_hosts(settings, tmp_path):
    host_settings = settings.model_copy(update={"hosts": ["passkeys.example.test"]})
    app = create_app(host_settings, web_dist=tmp_path / "dist")
    with _client(app) as client:
        _setup(client, app.state.setup_code)
        assert client.post("/api/auth/confirm", json={"password": PASSWORD}).status_code == 204
        authenticator = _register(client)
        client.post("/api/auth/sign-out")
        options = client.post("/api/auth/passkey/sign-in/options")

        moved = client.post(
            "/api/auth/passkey/sign-in",
            headers={"Host": "passkeys.example.test"},
            json={
                "challenge_id": options.json()["challenge_id"],
                "passkey": authenticator.authenticate(
                    options.json(),
                    origin="https://localhost",
                ),
            },
        )

    assert moved.status_code == 401
    assert moved.json()["error"]["code"] == "sign_in_failed"


def test_https_default_port_is_removed_from_passkey_origin(settings, tmp_path):
    host_settings = settings.model_copy(update={"hosts": ["passkeys.example.test"]})
    app = create_app(host_settings, web_dist=tmp_path / "dist")
    with _client(app) as client:
        _setup(client, app.state.setup_code)
        assert client.post("/api/auth/confirm", json={"password": PASSWORD}).status_code == 204
        host = {"Host": "passkeys.example.test:443"}
        options = client.post("/api/auth/passkeys/options", headers=host)
        authenticator = SoftwareAuthenticator()
        registered = client.post(
            "/api/auth/passkeys",
            headers=host,
            json={
                "challenge_id": options.json()["challenge_id"],
                "name": "Default port passkey",
                "passkey": authenticator.register(
                    options.json(),
                    origin="https://passkeys.example.test",
                ),
            },
        )
        assert registered.status_code == 201
        client.post("/api/auth/sign-out")
        sign_in_options = client.post(
            "/api/auth/passkey/sign-in/options",
            headers=host,
        )
        signed_in = client.post(
            "/api/auth/passkey/sign-in",
            headers=host,
            json={
                "challenge_id": sign_in_options.json()["challenge_id"],
                "passkey": authenticator.authenticate(
                    sign_in_options.json(),
                    origin="https://passkeys.example.test",
                ),
            },
        )

    assert signed_in.status_code == 200


def test_non_served_passkey_port_is_refused_for_options_and_finish(settings, tmp_path):
    host_settings = settings.model_copy(update={"hosts": ["passkeys.example.test"]})
    app = create_app(host_settings, web_dist=tmp_path / "dist")
    with _client(app) as client:
        _setup(client, app.state.setup_code)
        assert client.post("/api/auth/confirm", json={"password": PASSWORD}).status_code == 204
        default_host = {"Host": "passkeys.example.test:443"}
        options = client.post("/api/auth/passkeys/options", headers=default_host)
        authenticator = SoftwareAuthenticator()

        refused_finish = client.post(
            "/api/auth/passkeys",
            headers={"Host": "passkeys.example.test:444"},
            json={
                "challenge_id": options.json()["challenge_id"],
                "name": "Wrong port passkey",
                "passkey": authenticator.register(
                    options.json(),
                    origin="https://passkeys.example.test",
                ),
            },
        )
        refused_options = client.post(
            "/api/auth/passkeys/options",
            headers={"Host": "passkeys.example.test:444"},
        )

    assert refused_finish.status_code == 401
    assert refused_options.status_code == 409
    assert refused_options.json()["error"]["code"] == "passkeys_need_a_name"


def test_passkey_completion_port_check_precedes_verification_and_storage(
    settings,
    tmp_path,
    monkeypatch,
):
    from duckets.api import auth as auth_module

    host_settings = settings.model_copy(update={"hosts": ["passkeys.example.test"]})
    app = create_app(host_settings, web_dist=tmp_path / "dist")
    with _client(app, base_url="https://localhost:8443") as client:
        _setup(client, app.state.setup_code)
        assert client.post("/api/auth/confirm", json={"password": PASSWORD}).status_code == 204
        host = {"Host": "passkeys.example.test:8443"}
        options = client.post("/api/auth/passkeys/options", headers=host)
        authenticator = SoftwareAuthenticator()
        credential = authenticator.register(
            options.json(),
            origin="https://passkeys.example.test:8443",
        )
        verification_calls = []
        storage_calls = []
        verify_registration = auth_module.verify_registration
        add_passkey = app.state.sessions.add_passkey

        def observed_verification(*args, **kwargs):
            verification_calls.append(True)
            return verify_registration(*args, **kwargs)

        def observed_storage(*args, **kwargs):
            storage_calls.append(True)
            return add_passkey(*args, **kwargs)

        monkeypatch.setattr(auth_module, "verify_registration", observed_verification)
        monkeypatch.setattr(app.state.sessions, "add_passkey", observed_storage)
        client.base_url = "https://localhost:9443"
        refused = client.post(
            "/api/auth/passkeys",
            headers=host,
            json={
                "challenge_id": options.json()["challenge_id"],
                "name": "Listener port passkey",
                "passkey": credential,
            },
        )

    assert refused.status_code == 401
    assert refused.json()["error"]["code"] == "passkey_failed"
    assert verification_calls == []
    assert storage_calls == []


def test_passkeys_accept_the_port_duckets_is_serving(settings, tmp_path):
    host_settings = settings.model_copy(update={"hosts": ["passkeys.example.test"]})
    app = create_app(host_settings, web_dist=tmp_path / "dist")
    with _client(app, base_url="https://localhost:8443") as client:
        _setup(client, app.state.setup_code)
        assert client.post("/api/auth/confirm", json={"password": PASSWORD}).status_code == 204
        host = {"Host": "passkeys.example.test:8443"}
        options = client.post("/api/auth/passkeys/options", headers=host)
        authenticator = SoftwareAuthenticator()
        registered = client.post(
            "/api/auth/passkeys",
            headers=host,
            json={
                "challenge_id": options.json()["challenge_id"],
                "name": "Served port passkey",
                "passkey": authenticator.register(
                    options.json(),
                    origin="https://passkeys.example.test:8443",
                ),
            },
        )

    assert registered.status_code == 201


def test_challenge_single_use_and_expires(settings, tmp_path, monkeypatch):
    from duckets.auth import passkeys

    clock = [datetime(2026, 12, 20, 12, 0, tzinfo=UTC)]
    monkeypatch.setattr(passkeys, "now", lambda: clock[0])
    app = create_app(settings, web_dist=tmp_path / "dist")
    with _client(app) as client:
        _setup(client, app.state.setup_code)
        assert client.post("/api/auth/confirm", json={"password": PASSWORD}).status_code == 204
        authenticator = _register(client)
        client.post("/api/auth/sign-out")

        first_options = client.post("/api/auth/passkey/sign-in/options")
        first_body = {
            "challenge_id": first_options.json()["challenge_id"],
            "passkey": authenticator.authenticate(
                first_options.json(),
                origin="https://localhost",
            ),
        }
        assert client.post("/api/auth/passkey/sign-in", json=first_body).status_code == 200
        assert client.post("/api/auth/passkey/sign-in", json=first_body).status_code == 401

        expired_options = client.post("/api/auth/passkey/sign-in/options")
        expired_body = {
            "challenge_id": expired_options.json()["challenge_id"],
            "passkey": authenticator.authenticate(
                expired_options.json(),
                origin="https://localhost",
            ),
        }
        clock[0] += timedelta(minutes=5, microseconds=1)
        assert client.post("/api/auth/passkey/sign-in", json=expired_body).status_code == 401


def test_sign_count_regression_refused(settings, tmp_path, caplog):
    app = create_app(settings, web_dist=tmp_path / "dist")
    with _client(app) as client:
        _setup(client, app.state.setup_code)
        assert client.post("/api/auth/confirm", json={"password": PASSWORD}).status_code == 204
        authenticator = _register(client)
        client.post("/api/auth/sign-out")
        first_options = client.post("/api/auth/passkey/sign-in/options")
        assert (
            client.post(
                "/api/auth/passkey/sign-in",
                json={
                    "challenge_id": first_options.json()["challenge_id"],
                    "passkey": authenticator.authenticate(
                        first_options.json(),
                        origin="https://localhost",
                    ),
                },
            ).status_code
            == 200
        )

        client.post("/api/auth/sign-out")
        second_options = client.post("/api/auth/passkey/sign-in/options")
        with caplog.at_level(logging.WARNING):
            refused = client.post(
                "/api/auth/passkey/sign-in",
                json={
                    "challenge_id": second_options.json()["challenge_id"],
                    "passkey": authenticator.authenticate(
                        second_options.json(),
                        origin="https://localhost",
                        sign_count=1,
                    ),
                },
            )

    assert refused.status_code == 401
    assert "A passkey's sign count went backwards." in caplog.messages


def test_zero_sign_count_can_stay_zero(settings, tmp_path):
    app = create_app(settings, web_dist=tmp_path / "dist")
    with _client(app) as client:
        _setup(client, app.state.setup_code)
        assert client.post("/api/auth/confirm", json={"password": PASSWORD}).status_code == 204
        authenticator = _register(client)
        client.post("/api/auth/sign-out")
        for _attempt in range(2):
            options = client.post("/api/auth/passkey/sign-in/options")
            signed_in = client.post(
                "/api/auth/passkey/sign-in",
                json={
                    "challenge_id": options.json()["challenge_id"],
                    "passkey": authenticator.authenticate(
                        options.json(),
                        origin="https://localhost",
                        sign_count=0,
                    ),
                },
            )
            assert signed_in.status_code == 200
            client.post("/api/auth/sign-out")


def test_registration_asks_for_no_extensions(settings, tmp_path):
    app = create_app(settings, web_dist=tmp_path / "dist")
    with _client(app) as client:
        _setup(client, app.state.setup_code)
        assert client.post("/api/auth/confirm", json={"password": PASSWORD}).status_code == 204
        options = client.post("/api/auth/passkeys/options")

    assert options.status_code == 200
    assert "extensions" not in options.json()


def test_registration_accepts_reported_extensions(settings, tmp_path):
    app = create_app(settings, web_dist=tmp_path / "dist")
    with _client(app) as client:
        _setup(client, app.state.setup_code)
        assert client.post("/api/auth/confirm", json={"password": PASSWORD}).status_code == 204
        authenticator = _register(client, extension_results={"prf": {"enabled": True}})
        client.post("/api/auth/sign-out")
        options = client.post("/api/auth/passkey/sign-in/options")
        signed_in = client.post(
            "/api/auth/passkey/sign-in",
            json={
                "challenge_id": options.json()["challenge_id"],
                "passkey": authenticator.authenticate(options.json(), origin="https://localhost"),
            },
        )

    assert signed_in.status_code == 200


def test_trailing_dot_host_refused_for_passkeys(settings, tmp_path):
    host_settings = settings.model_copy(update={"hosts": ["localhost."]})
    app = create_app(host_settings, web_dist=tmp_path / "dist")
    with _client(app) as client:
        response = client.post(
            "/api/auth/passkey/sign-in/options",
            headers={"Host": "localhost."},
        )

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "passkeys_need_a_name"


def test_ip_host_refused_for_passkeys(settings, tmp_path):
    app = create_app(settings, web_dist=tmp_path / "dist")
    with _client(app) as client:
        _setup(client, app.state.setup_code)

        response = client.post(
            "/api/auth/passkey/sign-in/options",
            headers={"Host": "127.0.0.1"},
        )

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "passkeys_need_a_name"


def test_last_sign_in_method_kept(settings, tmp_path):
    app = create_app(settings, web_dist=tmp_path / "dist")
    with _client(app) as client:
        _setup(client, app.state.setup_code)
        assert client.post("/api/auth/confirm", json={"password": PASSWORD}).status_code == 204
        assert client.delete("/api/auth/password").status_code == 409
        _register(client)
        user_id = app.state.directory.find("admin@example.test").id
        from duckets.auth.totp import new_secret

        secret = new_secret()
        with app.state.directory.transaction() as connection:
            connection.exec_driver_sql(
                """
                INSERT INTO totp_credential (user_id, secret, last_step)
                VALUES (?, ?, 0)
                """,
                (user_id, secret),
            )

        assert client.delete("/api/auth/password").status_code == 204
        assert client.get("/api/auth/me").json()["totp_on"] is False
        listed = client.get("/api/auth/passkeys").json()["passkeys"]
        assert set(listed[0]) == {"id", "name", "created_at", "last_used_at"}
        passkey_id = listed[0]["id"]
        assert (
            client.patch(
                f"/api/auth/passkeys/{passkey_id}",
                json={"name": "Renamed passkey"},
            ).status_code
            == 204
        )
        refused = client.delete(f"/api/auth/passkeys/{passkey_id}")

        assert refused.status_code == 409
        assert refused.json()["error"]["code"] == "last_sign_in"


def test_setup_accepts_a_passkey(settings, tmp_path):
    app = create_app(settings, web_dist=tmp_path / "dist")
    with _client(app) as client:
        options = client.post(
            "/api/auth/setup/passkey-options",
            json={"code": app.state.setup_code.code},
        )
        assert options.status_code == 200
        authenticator = SoftwareAuthenticator()
        created = client.post(
            "/api/auth/setup",
            json={
                "code": app.state.setup_code.code,
                "email": "admin@example.test",
                "display_name": "Test Admin",
                "challenge_id": options.json()["challenge_id"],
                "passkey": authenticator.register(
                    options.json(),
                    origin="https://localhost",
                ),
            },
        )

        assert created.status_code == 201
        assert app.state.directory.find("admin@example.test").has_password is False


def test_passkey_only_person_can_confirm_and_add_another(settings, tmp_path):
    app = create_app(settings, web_dist=tmp_path / "dist")
    with _client(app) as client:
        setup_options = client.post(
            "/api/auth/setup/passkey-options",
            json={"code": app.state.setup_code.code},
        )
        first = SoftwareAuthenticator()
        assert (
            client.post(
                "/api/auth/setup",
                json={
                    "code": app.state.setup_code.code,
                    "email": "admin@example.test",
                    "display_name": "Test Admin",
                    "challenge_id": setup_options.json()["challenge_id"],
                    "passkey": first.register(
                        setup_options.json(),
                        origin="https://localhost",
                    ),
                },
            ).status_code
            == 201
        )
        with app.state.directory.transaction() as connection:
            connection.exec_driver_sql("UPDATE session SET confirmed_at = NULL")
        assert client.post("/api/auth/passkeys/options").status_code == 403

        confirm_options = client.post("/api/auth/confirm/options")
        assert (
            client.post(
                "/api/auth/confirm",
                json={
                    "challenge_id": confirm_options.json()["challenge_id"],
                    "passkey": first.authenticate(
                        confirm_options.json(),
                        origin="https://localhost",
                    ),
                },
            ).status_code
            == 204
        )
        add_options = client.post("/api/auth/passkeys/options")
        second = SoftwareAuthenticator()
        added = client.post(
            "/api/auth/passkeys",
            json={
                "challenge_id": add_options.json()["challenge_id"],
                "name": "Second passkey",
                "passkey": second.register(
                    add_options.json(),
                    origin="https://localhost",
                ),
            },
        )

        assert added.status_code == 201
        assert len(client.get("/api/auth/passkeys").json()["passkeys"]) == 2


def test_setup_add_and_reset_share_the_account_user_handle(settings, tmp_path, monkeypatch):
    from duckets.api import auth as auth_api

    original_verify = auth_api.verify_registration
    on_event_loop = []

    def observe_verify(*args, **kwargs):
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            on_event_loop.append(False)
        else:
            on_event_loop.append(True)
        return original_verify(*args, **kwargs)

    monkeypatch.setattr(auth_api, "verify_registration", observe_verify)
    app = create_app(settings, web_dist=tmp_path / "dist")
    with _client(app) as client:
        setup_options = client.post(
            "/api/auth/setup/passkey-options",
            json={"code": app.state.setup_code.code},
        ).json()
        setup = SoftwareAuthenticator()
        assert (
            client.post(
                "/api/auth/setup",
                json={
                    "code": app.state.setup_code.code,
                    "email": "admin@example.test",
                    "display_name": "Test Admin",
                    "challenge_id": setup_options["challenge_id"],
                    "passkey": setup.register(setup_options, origin="https://localhost"),
                },
            ).status_code
            == 201
        )
        user = app.state.directory.find("admin@example.test")
        assert user is not None
        expected = bytes.fromhex(user.id)
        assert base64.urlsafe_b64decode(setup_options["user"]["id"] + "==") == expected

        confirm_options = client.post("/api/auth/confirm/options").json()
        assert (
            client.post(
                "/api/auth/confirm",
                json={
                    "challenge_id": confirm_options["challenge_id"],
                    "passkey": setup.authenticate(
                        confirm_options,
                        origin="https://localhost",
                    ),
                },
            ).status_code
            == 204
        )
        add_options = client.post("/api/auth/passkeys/options").json()
        assert base64.urlsafe_b64decode(add_options["user"]["id"] + "==") == expected
        second = SoftwareAuthenticator()
        assert (
            client.post(
                "/api/auth/passkeys",
                json={
                    "challenge_id": add_options["challenge_id"],
                    "name": "Second passkey",
                    "passkey": second.register(add_options, origin="https://localhost"),
                },
            ).status_code
            == 201
        )

        second_admin_id = app.state.directory.create_user(
            "second-admin@example.test",
            "Second Admin",
            PASSWORD,
        )
        app.state.directory.set_admin(second_admin_id, True)
        admin_token, admin_record = app.state.sessions.start(
            second_admin_id,
            kind="browser",
            device="Reset admin",
            how="password",
            address="127.0.0.1",
        )
        app.state.sessions.confirm(admin_record.id, datetime.now(UTC))
        reset_admin = _client(app)
        reset_admin.cookies.set("duckets_session", admin_token)
        reset = reset_admin.post(f"/api/admin/users/{user.id}/reset")
        assert reset.status_code == 201
        reset_token = reset.json()["link"].removeprefix("/reset/")
        reset_options = client.post(
            f"/api/auth/reset/{reset_token}/passkey-options",
        ).json()
        assert base64.urlsafe_b64decode(reset_options["user"]["id"] + "==") == expected
        third = SoftwareAuthenticator()
        finished = client.post(
            f"/api/auth/reset/{reset_token}",
            json={
                "challenge_id": reset_options["challenge_id"],
                "passkey": third.register(reset_options, origin="https://localhost"),
            },
        )

        assert finished.status_code == 200
        passkeys = app.state.directory.list_passkeys(user.id)
        assert len(passkeys) == 1
        assert passkeys[0].user_handle == expected

    assert on_event_loop == [False, False, False]


def test_challenges_and_tickets_share_the_oldest_first_limit(monkeypatch):
    from duckets.auth.passkeys import CeremonyStore

    clock = [datetime(2026, 12, 20, 12, 0, tzinfo=UTC)]
    monkeypatch.setattr("duckets.auth.passkeys.now", lambda: clock[0])
    store = CeremonyStore(limit=2)
    oldest = store.create_challenge(
        purpose="sign-in",
        challenge=hashlib.sha256(b"oldest").digest(),
        rp_id="localhost",
        origin="https://localhost",
    )
    ticket = store.create_ticket(
        user_id="0123456789abcdef",
        email="admin@example.test",
        expected_password_hash="synthetic-hash",
    )
    store.create_challenge(
        purpose="sign-in",
        challenge=hashlib.sha256(b"newest").digest(),
        rp_id="localhost",
        origin="https://localhost",
    )

    assert store.take_challenge(oldest, purpose="sign-in") is None
    assert store.read_ticket(ticket) is not None


def test_lookup_of_another_ceremony_kind_does_not_consume_it(monkeypatch):
    from duckets.auth.passkeys import CeremonyStore

    clock = [datetime(2026, 12, 20, 12, 0, tzinfo=UTC)]
    monkeypatch.setattr("duckets.auth.passkeys.now", lambda: clock[0])
    store = CeremonyStore()
    ticket = store.create_ticket(
        user_id="0123456789abcdef",
        email="admin@example.test",
        expected_password_hash="synthetic-hash",
    )
    challenge = store.create_challenge(
        purpose="sign-in",
        challenge=b"x" * 32,
        rp_id="localhost",
        origin="https://localhost",
    )

    assert store.take_challenge(ticket, purpose="sign-in") is None
    assert store.read_ticket(ticket) is not None
    assert store.consume_ticket(challenge) is None
    assert store.discard_ticket(challenge) is None
    assert store.take_challenge(challenge, purpose="sign-in") is not None


def test_store_full_of_in_flight_tickets_refuses_new_options(
    settings,
    tmp_path,
    monkeypatch,
):
    from duckets.auth.passkeys import CeremonyStore

    store = CeremonyStore(limit=2)
    for number, user_id in enumerate(("0123456789abcdef", "fedcba9876543210")):
        ticket = store.create_ticket(
            user_id=user_id,
            email=f"person-{number}@example.test",
            expected_password_hash="synthetic-hash",
        )
        assert store.admit_ticket(ticket) is not None

    with pytest.raises(Exception) as raised:
        store.create_challenge(
            purpose="sign-in",
            challenge=b"f" * 32,
            rp_id="localhost",
            origin="https://localhost",
        )
    assert type(raised.value).__name__ == "CeremonyStoreFull"

    monkeypatch.setattr("duckets.api.auth.ceremonies", store)
    monkeypatch.setattr("duckets.auth.passkeys.ceremonies", store)
    app = create_app(settings, web_dist=tmp_path / "dist")
    with _client(app) as client:
        refused = client.post("/api/auth/passkey/sign-in/options")

    assert refused.status_code == 503
    assert refused.json()["error"]["code"] == "busy_try_again"


def test_reset_revocation_before_passkey_session_insert_refused(
    settings,
    tmp_path,
    monkeypatch,
):
    app = create_app(settings, web_dist=tmp_path / "dist")
    with _client(app) as client:
        _setup(client, app.state.setup_code)
        assert client.post("/api/auth/confirm", json={"password": PASSWORD}).status_code == 204
        authenticator = _register(client)
        user = app.state.directory.find("admin@example.test")
        assert user is not None
        passkey_id = authenticator.credential_id
        client.post("/api/auth/sign-out")
        _token, calling_session = app.state.sessions.start(
            user.id,
            kind="browser",
            device="Revocation session",
            how="password",
            address="127.0.0.1",
        )
        original_atomic_start = getattr(
            app.state.sessions,
            "start_passkey",
            app.state.sessions.start,
        )

        def revoke_then_start(*args, **kwargs):
            assert app.state.directory.delete_passkey(
                user.id,
                passkey_id,
                rp_ids=frozenset({"localhost"}),
                except_session=calling_session.id,
            )
            app.state.sessions.end(calling_session.id, by=calling_session.id)
            return original_atomic_start(*args, **kwargs)

        monkeypatch.setattr(app.state.sessions, "start", revoke_then_start)
        monkeypatch.setattr(
            app.state.sessions,
            "start_passkey",
            revoke_then_start,
            raising=False,
        )
        options = client.post("/api/auth/passkey/sign-in/options")

        response = client.post(
            "/api/auth/passkey/sign-in",
            json={
                "challenge_id": options.json()["challenge_id"],
                "passkey": authenticator.authenticate(
                    options.json(),
                    origin="https://localhost",
                ),
            },
        )
        assert app.state.sessions.list(user.id) == []

    assert response.status_code == 401


def test_reset_revocation_before_passkey_add_is_refused(
    settings,
    tmp_path,
    monkeypatch,
):
    app = create_app(settings, web_dist=tmp_path / "dist")
    with _client(app) as client:
        _setup(client, app.state.setup_code)
        assert client.post("/api/auth/confirm", json={"password": PASSWORD}).status_code == 204
        user = app.state.directory.find("admin@example.test")
        assert user is not None
        current_record = app.state.sessions.list(user.id)[0]
        options = client.post("/api/auth/passkeys/options")
        authenticator = SoftwareAuthenticator()
        original_directory_add = app.state.directory.add_passkey
        original_atomic_add = getattr(app.state.sessions, "add_passkey", None)

        def revoke_then_add_directory(user_id, passkey):
            app.state.sessions.end(current_record.id, by=current_record.id)
            return original_directory_add(user_id, passkey)

        def revoke_then_add_atomic(record, passkey):
            app.state.sessions.end(current_record.id, by=current_record.id)
            assert original_atomic_add is not None
            return original_atomic_add(record, passkey)

        monkeypatch.setattr(
            app.state.directory,
            "add_passkey",
            revoke_then_add_directory,
        )
        if original_atomic_add is not None:
            monkeypatch.setattr(
                app.state.sessions,
                "add_passkey",
                revoke_then_add_atomic,
            )

        response = client.post(
            "/api/auth/passkeys",
            json={
                "challenge_id": options.json()["challenge_id"],
                "name": "Revoked session passkey",
                "passkey": authenticator.register(
                    options.json(),
                    origin="https://localhost",
                ),
            },
        )

        assert response.status_code == 401
        assert app.state.directory.list_passkeys(user.id) == []


def test_rs256_passkey_sign_in_round_trip(settings, tmp_path):
    app = create_app(settings, web_dist=tmp_path / "dist")
    with _client(app) as client:
        _setup(client, app.state.setup_code)
        assert client.post("/api/auth/confirm", json={"password": PASSWORD}).status_code == 204
        options = client.post("/api/auth/passkeys/options")
        assert -257 in [parameter["alg"] for parameter in options.json()["pubKeyCredParams"]]
        authenticator = SoftwareAuthenticator("RS256")
        assert (
            client.post(
                "/api/auth/passkeys",
                json={
                    "challenge_id": options.json()["challenge_id"],
                    "name": "RSA passkey",
                    "passkey": authenticator.register(
                        options.json(),
                        origin="https://localhost",
                    ),
                },
            ).status_code
            == 201
        )
        client.post("/api/auth/sign-out")
        sign_in_options = client.post("/api/auth/passkey/sign-in/options")
        signed_in = client.post(
            "/api/auth/passkey/sign-in",
            json={
                "challenge_id": sign_in_options.json()["challenge_id"],
                "passkey": authenticator.authenticate(
                    sign_in_options.json(),
                    origin="https://localhost",
                ),
            },
        )

        assert signed_in.status_code == 200


def test_eddsa_registration_is_refused(settings, tmp_path):
    app = create_app(settings, web_dist=tmp_path / "dist")
    with _client(app) as client:
        _setup(client, app.state.setup_code)
        assert client.post("/api/auth/confirm", json={"password": PASSWORD}).status_code == 204
        options = client.post("/api/auth/passkeys/options")
        authenticator = SoftwareAuthenticator("EdDSA")

        refused = client.post(
            "/api/auth/passkeys",
            json={
                "challenge_id": options.json()["challenge_id"],
                "name": "Unsupported EdDSA passkey",
                "passkey": authenticator.register(
                    options.json(),
                    origin="https://localhost",
                ),
            },
        )

        assert refused.status_code == 401
        assert client.get("/api/auth/passkeys").json()["passkeys"] == []


def test_registration_rp_affinity_is_enforced(settings, tmp_path):
    host_settings = settings.model_copy(update={"hosts": ["passkeys.example.test"]})
    app = create_app(host_settings, web_dist=tmp_path / "dist")
    with _client(app) as client:
        _setup(client, app.state.setup_code)
        assert client.post("/api/auth/confirm", json={"password": PASSWORD}).status_code == 204
        authenticator = _register(client)
        client.post("/api/auth/sign-out")
        options = client.post(
            "/api/auth/passkey/sign-in/options",
            headers={"Host": "passkeys.example.test"},
        )
        authenticator.rp_id = "passkeys.example.test"
        refused = client.post(
            "/api/auth/passkey/sign-in",
            headers={"Host": "passkeys.example.test"},
            json={
                "challenge_id": options.json()["challenge_id"],
                "passkey": authenticator.authenticate(
                    options.json(),
                    origin="https://passkeys.example.test",
                ),
            },
        )

    assert refused.status_code == 401


def test_cross_origin_registration_is_refused(settings, tmp_path):
    app = create_app(settings, web_dist=tmp_path / "dist")
    with _client(app) as client:
        _setup(client, app.state.setup_code)
        assert client.post("/api/auth/confirm", json={"password": PASSWORD}).status_code == 204
        options = client.post("/api/auth/passkeys/options")
        authenticator = SoftwareAuthenticator()

        refused = client.post(
            "/api/auth/passkeys",
            json={
                "challenge_id": options.json()["challenge_id"],
                "name": "Cross-origin passkey",
                "passkey": authenticator.register(
                    options.json(),
                    origin="https://localhost",
                    cross_origin=True,
                ),
            },
        )
        user = app.state.directory.find("admin@example.test")

        assert refused.status_code == 401
        assert user is not None
        assert app.state.directory.list_passkeys(user.id) == []


def test_cross_origin_authentication_is_refused(settings, tmp_path):
    app = create_app(settings, web_dist=tmp_path / "dist")
    with _client(app) as client:
        _setup(client, app.state.setup_code)
        assert client.post("/api/auth/confirm", json={"password": PASSWORD}).status_code == 204
        authenticator = _register(client)
        client.post("/api/auth/sign-out")
        options = client.post("/api/auth/passkey/sign-in/options")

        refused = client.post(
            "/api/auth/passkey/sign-in",
            json={
                "challenge_id": options.json()["challenge_id"],
                "passkey": authenticator.authenticate(
                    options.json(),
                    origin="https://localhost",
                    cross_origin=True,
                ),
            },
        )

    assert refused.status_code == 401


def test_discoverable_user_handle_is_enforced(settings, tmp_path):
    app = create_app(settings, web_dist=tmp_path / "dist")
    with _client(app) as client:
        _setup(client, app.state.setup_code)
        assert client.post("/api/auth/confirm", json={"password": PASSWORD}).status_code == 204
        authenticator = _register(client)
        client.post("/api/auth/sign-out")
        options = client.post("/api/auth/passkey/sign-in/options")
        authenticator.user_handle = hashlib.sha256(b"different account").digest()

        refused = client.post(
            "/api/auth/passkey/sign-in",
            json={
                "challenge_id": options.json()["challenge_id"],
                "passkey": authenticator.authenticate(
                    options.json(),
                    origin="https://localhost",
                ),
            },
        )

    assert refused.status_code == 401


def test_passkey_sign_in_requires_a_user_handle(settings, tmp_path):
    app = create_app(settings, web_dist=tmp_path / "dist")
    with _client(app) as client:
        _setup(client, app.state.setup_code)
        assert client.post("/api/auth/confirm", json={"password": PASSWORD}).status_code == 204
        authenticator = _register(client)
        client.post("/api/auth/sign-out")
        options = client.post("/api/auth/passkey/sign-in/options")
        assertion = authenticator.authenticate(options.json(), origin="https://localhost")
        assertion["response"].pop("userHandle")

        refused = client.post(
            "/api/auth/passkey/sign-in",
            json={
                "challenge_id": options.json()["challenge_id"],
                "passkey": assertion,
            },
        )

    assert refused.status_code == 401
    assert refused.json()["error"]["code"] == "sign_in_failed"


def test_malformed_passkey_input_is_a_safe_failure(settings, tmp_path):
    app = create_app(settings, web_dist=tmp_path / "dist")
    with _client(app) as client:
        options = client.post("/api/auth/passkey/sign-in/options")

        refused = client.post(
            "/api/auth/passkey/sign-in",
            json={
                "challenge_id": options.json()["challenge_id"],
                "passkey": {"id": "AAAA"},
            },
        )

    assert refused.status_code == 401
    assert refused.json()["error"]["code"] == "sign_in_failed"


def test_current_sign_count_can_advance_past_a_stale_snapshot(
    settings,
    tmp_path,
    monkeypatch,
):
    app = create_app(settings, web_dist=tmp_path / "dist")
    with _client(app) as client:
        _setup(client, app.state.setup_code)
        assert client.post("/api/auth/confirm", json={"password": PASSWORD}).status_code == 204
        authenticator = _register(client)
        client.post("/api/auth/sign-out")
        original_start = app.state.sessions.start_passkey

        def advance_then_start(passkey, *args, **kwargs):
            assert app.state.directory.mark_passkey_used(passkey, 1)
            return original_start(passkey, *args, **kwargs)

        monkeypatch.setattr(app.state.sessions, "start_passkey", advance_then_start)
        options = client.post("/api/auth/passkey/sign-in/options")

        signed_in = client.post(
            "/api/auth/passkey/sign-in",
            json={
                "challenge_id": options.json()["challenge_id"],
                "passkey": authenticator.authenticate(
                    options.json(),
                    origin="https://localhost",
                    sign_count=2,
                ),
            },
        )

    assert signed_in.status_code == 200


def test_passkey_options_are_not_charged_as_assertion_failures(
    settings,
    tmp_path,
    monkeypatch,
):
    app = create_app(settings, web_dist=tmp_path / "dist")
    with _client(app) as client:
        calls = []
        original_failed = app.state.sign_in_limiter.failed

        def observe_failure(*args, **kwargs):
            calls.append((args, kwargs))
            return original_failed(*args, **kwargs)

        monkeypatch.setattr(app.state.sign_in_limiter, "failed", observe_failure)

        response = client.post("/api/auth/passkey/sign-in/options")

    assert response.status_code == 200
    assert calls == []


def test_zero_count_challenge_replay_is_refused(settings, tmp_path):
    app = create_app(settings, web_dist=tmp_path / "dist")
    with _client(app) as client:
        _setup(client, app.state.setup_code)
        assert client.post("/api/auth/confirm", json={"password": PASSWORD}).status_code == 204
        authenticator = _register(client)
        client.post("/api/auth/sign-out")
        options = client.post("/api/auth/passkey/sign-in/options")
        body = {
            "challenge_id": options.json()["challenge_id"],
            "passkey": authenticator.authenticate(
                options.json(),
                origin="https://localhost",
                sign_count=0,
            ),
        }
        assert client.post("/api/auth/passkey/sign-in", json=body).status_code == 200
        refused = client.post("/api/auth/passkey/sign-in", json=body)

    assert refused.status_code == 401


def test_removing_a_passkey_revokes_other_sessions(settings, tmp_path):
    app = create_app(settings, web_dist=tmp_path / "dist")
    with _client(app) as first, _client(app) as second:
        _setup(first, app.state.setup_code)
        assert first.post("/api/auth/confirm", json={"password": PASSWORD}).status_code == 204
        _register(first)
        user = app.state.directory.find("admin@example.test")
        assert user is not None
        token, _record = app.state.sessions.start(
            user.id,
            kind="browser",
            device="Second browser",
            how="password",
            address="127.0.0.1",
        )
        second.cookies.set("duckets_session", token)
        passkey_id = first.get("/api/auth/passkeys").json()["passkeys"][0]["id"]

        removed = first.delete(f"/api/auth/passkeys/{passkey_id}")

        assert removed.status_code == 204
        assert second.get("/api/auth/me").status_code == 401
        assert first.get("/api/auth/me").status_code == 200


def test_unapproved_passkey_does_not_keep_password_removable(settings, tmp_path):
    from duckets.auth.passkeys import Passkey

    app = create_app(settings, web_dist=tmp_path / "dist")
    with _client(app) as client:
        _setup(client, app.state.setup_code)
        assert client.post("/api/auth/confirm", json={"password": PASSWORD}).status_code == 204
        user = app.state.directory.find("admin@example.test")
        assert user is not None
        app.state.directory.add_passkey(
            user.id,
            Passkey(
                id=b"old-host-passkey",
                user_id=user.id,
                rp_id="old.example.test",
                user_handle=bytes.fromhex(user.id),
                public_key=b"synthetic-public-key",
                sign_count=0,
                name="Old host passkey",
                created_at=datetime.now(UTC),
            ),
        )

        refused = client.delete("/api/auth/password")

        assert refused.status_code == 409
        assert refused.json()["error"]["code"] == "last_sign_in"
        current = app.state.directory.get(user.id)
        assert current is not None and current.has_password is True


@pytest.mark.parametrize("credential", ["password", "passkey"])
def test_network_removal_refuses_the_last_non_loopback_sign_in(
    settings,
    tmp_path,
    credential,
):
    from duckets.auth.passkeys import Passkey

    host_settings = settings.model_copy(update={"hosts": ["passkeys.example.test"]})
    app = create_app(host_settings, web_dist=tmp_path / "dist")
    app.state.network_exposed = True
    with _client(app) as client:
        _setup(client, app.state.setup_code)
        assert client.post("/api/auth/confirm", json={"password": PASSWORD}).status_code == 204
        user = app.state.directory.find("admin@example.test")
        assert user is not None
        local = Passkey(
            id=b"local-passkey",
            user_id=user.id,
            rp_id="localhost",
            user_handle=bytes.fromhex(user.id),
            public_key=b"local-public-key",
            sign_count=0,
            name="Local passkey",
            created_at=datetime.now(UTC),
        )
        app.state.directory.add_passkey(user.id, local)
        if credential == "password":
            refused = client.delete("/api/auth/password")
        else:
            network = Passkey(
                id=b"network-passkey",
                user_id=user.id,
                rp_id="passkeys.example.test",
                user_handle=bytes.fromhex(user.id),
                public_key=b"network-public-key",
                sign_count=0,
                name="Network passkey",
                created_at=datetime.now(UTC) + timedelta(seconds=1),
            )
            app.state.directory.add_passkey(user.id, network)
            with app.state.directory.transaction() as connection:
                connection.exec_driver_sql(
                    "UPDATE user SET password_hash = NULL WHERE id = ?",
                    (user.id,),
                )
            passkey_id = base64.urlsafe_b64encode(network.id).decode().rstrip("=")
            refused = client.delete(f"/api/auth/passkeys/{passkey_id}")

        assert refused.status_code == 409
        assert refused.json()["error"]["code"] == "last_sign_in"
        current = app.state.directory.get(user.id)
        assert current is not None
        if credential == "password":
            assert current.has_password is True
        else:
            assert app.state.directory.get_passkey(network.id) is not None


def test_removing_an_absent_password_keeps_other_sessions(settings, tmp_path):
    app = create_app(settings, web_dist=tmp_path / "dist")
    with _client(app) as client, _client(app) as second:
        setup_options = client.post(
            "/api/auth/setup/passkey-options",
            json={"code": app.state.setup_code.code},
        ).json()
        authenticator = SoftwareAuthenticator()
        assert (
            client.post(
                "/api/auth/setup",
                json={
                    "code": app.state.setup_code.code,
                    "email": "admin@example.test",
                    "display_name": "Test Admin",
                    "challenge_id": setup_options["challenge_id"],
                    "passkey": authenticator.register(
                        setup_options,
                        origin="https://localhost",
                    ),
                },
            ).status_code
            == 201
        )
        user = app.state.directory.find("admin@example.test")
        assert user is not None
        confirm_options = client.post("/api/auth/confirm/options").json()
        assert (
            client.post(
                "/api/auth/confirm",
                json={
                    "challenge_id": confirm_options["challenge_id"],
                    "passkey": authenticator.authenticate(
                        confirm_options,
                        origin="https://localhost",
                    ),
                },
            ).status_code
            == 204
        )
        token, _record = app.state.sessions.start(
            user.id,
            kind="browser",
            device="Second browser",
            how="password",
            address="127.0.0.1",
        )
        second.cookies.set("duckets_session", token)

        removed = client.delete("/api/auth/password")

        assert removed.status_code == 204
        assert second.get("/api/auth/me").status_code == 200


def test_unapproved_remaining_passkey_does_not_allow_last_passkey_removal(
    settings,
    tmp_path,
):
    from duckets.auth.passkeys import Passkey

    app = create_app(settings, web_dist=tmp_path / "dist")
    with _client(app) as client:
        _setup(client, app.state.setup_code)
        assert client.post("/api/auth/confirm", json={"password": PASSWORD}).status_code == 204
        user = app.state.directory.find("admin@example.test")
        assert user is not None
        approved = Passkey(
            id=b"approved-passkey",
            user_id=user.id,
            rp_id="localhost",
            user_handle=bytes.fromhex(user.id),
            public_key=b"approved-public-key",
            sign_count=0,
            name="Approved passkey",
            created_at=datetime.now(UTC),
        )
        unapproved = Passkey(
            id=b"unapproved-passkey",
            user_id=user.id,
            rp_id="old.example.test",
            user_handle=bytes.fromhex(user.id),
            public_key=b"unapproved-public-key",
            sign_count=0,
            name="Unapproved passkey",
            created_at=datetime.now(UTC) + timedelta(seconds=1),
        )
        app.state.directory.add_passkey(user.id, approved)
        app.state.directory.add_passkey(user.id, unapproved)
        with app.state.directory.transaction() as connection:
            connection.exec_driver_sql(
                "UPDATE user SET password_hash = NULL WHERE id = ?",
                (user.id,),
            )

        refused = client.delete(
            "/api/auth/passkeys/YXBwcm92ZWQtcGFzc2tleQ",
        )

        assert refused.status_code == 409
        assert refused.json()["error"]["code"] == "last_sign_in"
        assert app.state.directory.get_passkey(approved.id) is not None


def test_add_challenge_is_bound_to_its_request_host(settings, tmp_path):
    host_settings = settings.model_copy(update={"hosts": ["passkeys.example.test"]})
    app = create_app(host_settings, web_dist=tmp_path / "dist")
    with _client(app) as client:
        _setup(client, app.state.setup_code)
        assert client.post("/api/auth/confirm", json={"password": PASSWORD}).status_code == 204
        options = client.post("/api/auth/passkeys/options")
        authenticator = SoftwareAuthenticator()

        refused = client.post(
            "/api/auth/passkeys",
            headers={"Host": "passkeys.example.test"},
            json={
                "challenge_id": options.json()["challenge_id"],
                "name": "Moved registration",
                "passkey": authenticator.register(
                    options.json(),
                    origin="https://localhost",
                ),
            },
        )

    assert refused.status_code == 401


def test_ceremony_purpose_user_and_subject_are_bound(monkeypatch):
    from duckets.auth.passkeys import CeremonyStore

    clock = [datetime(2026, 12, 20, 12, 0, tzinfo=UTC)]
    monkeypatch.setattr("duckets.auth.passkeys.now", lambda: clock[0])
    store = CeremonyStore()
    identifier = store.create_challenge(
        purpose="reset",
        challenge=b"x" * 32,
        rp_id="localhost",
        origin="https://localhost",
        user_id="0123456789abcdef",
        subject="reset-token",
    )

    assert (
        store.take_challenge(
            identifier,
            purpose="add-passkey",
            user_id="0123456789abcdef",
            subject="reset-token",
        )
        is None
    )
    assert (
        store.take_challenge(
            identifier,
            purpose="reset",
            user_id="0123456789abcdef",
            subject="reset-token",
        )
        is None
    )


def test_setup_challenge_is_bound_to_its_request_host(settings, tmp_path):
    host_settings = settings.model_copy(update={"hosts": ["passkeys.example.test"]})
    app = create_app(host_settings, web_dist=tmp_path / "dist")
    with _client(app) as client:
        options = client.post(
            "/api/auth/setup/passkey-options",
            json={"code": app.state.setup_code.code},
        )
        authenticator = SoftwareAuthenticator()

        refused = client.post(
            "/api/auth/setup",
            headers={"Host": "passkeys.example.test"},
            json={
                "code": app.state.setup_code.code,
                "email": "admin@example.test",
                "display_name": "Test Admin",
                "challenge_id": options.json()["challenge_id"],
                "passkey": authenticator.register(
                    options.json(),
                    origin="https://localhost",
                ),
            },
        )

        assert refused.status_code == 401
        assert app.state.directory.find("admin@example.test") is None


def test_confirm_challenge_is_bound_to_its_request_host(settings, tmp_path):
    host_settings = settings.model_copy(update={"hosts": ["passkeys.example.test"]})
    app = create_app(host_settings, web_dist=tmp_path / "dist")
    with _client(app) as client:
        _setup(client, app.state.setup_code)
        assert client.post("/api/auth/confirm", json={"password": PASSWORD}).status_code == 204
        authenticator = _register(client)
        options = client.post("/api/auth/confirm/options")

        refused = client.post(
            "/api/auth/confirm",
            headers={"Host": "passkeys.example.test"},
            json={
                "challenge_id": options.json()["challenge_id"],
                "passkey": authenticator.authenticate(
                    options.json(),
                    origin="https://localhost",
                ),
            },
        )

    assert refused.status_code == 401
    assert refused.json()["error"]["code"] == "passkey_failed"


def test_confirm_accepts_a_passkey_without_a_user_handle(settings, tmp_path):
    app = create_app(settings, web_dist=tmp_path / "dist")
    with _client(app) as client:
        _setup(client, app.state.setup_code)
        assert client.post("/api/auth/confirm", json={"password": PASSWORD}).status_code == 204
        authenticator = _register(client)
        options = client.post("/api/auth/confirm/options")
        assertion = authenticator.authenticate(options.json(), origin="https://localhost")
        assertion["response"].pop("userHandle")

        confirmed = client.post(
            "/api/auth/confirm",
            json={
                "challenge_id": options.json()["challenge_id"],
                "passkey": assertion,
            },
        )

    assert confirmed.status_code == 204


def test_confirm_rechecks_the_account_limiter_after_credential_lookup(
    settings,
    tmp_path,
    monkeypatch,
):
    from duckets.auth.limits import TooManyAttempts

    app = create_app(settings, web_dist=tmp_path / "dist")
    with _client(app) as client:
        _setup(client, app.state.setup_code)
        assert client.post("/api/auth/confirm", json={"password": PASSWORD}).status_code == 204
        authenticator = _register(client)
        options = client.post("/api/auth/confirm/options")
        original_check = app.state.confirm_limiter.check
        checks = 0

        def refuse_after_lookup(*args, **kwargs):
            nonlocal checks
            checks += 1
            if checks == 2:
                raise TooManyAttempts(23)
            return original_check(*args, **kwargs)

        monkeypatch.setattr(app.state.confirm_limiter, "check", refuse_after_lookup)
        refused = client.post(
            "/api/auth/confirm",
            json={
                "challenge_id": options.json()["challenge_id"],
                "passkey": authenticator.authenticate(
                    options.json(),
                    origin="https://localhost",
                ),
            },
        )

    assert refused.status_code == 429
    assert refused.headers["Retry-After"] == "23"


def test_confirm_refuses_a_present_wrong_user_handle(settings, tmp_path):
    app = create_app(settings, web_dist=tmp_path / "dist")
    with _client(app) as client:
        _setup(client, app.state.setup_code)
        assert client.post("/api/auth/confirm", json={"password": PASSWORD}).status_code == 204
        authenticator = _register(client)
        options = client.post("/api/auth/confirm/options")
        authenticator.user_handle = hashlib.sha256(b"different account").digest()

        refused = client.post(
            "/api/auth/confirm",
            json={
                "challenge_id": options.json()["challenge_id"],
                "passkey": authenticator.authenticate(
                    options.json(),
                    origin="https://localhost",
                ),
            },
        )

    assert refused.status_code == 401
    assert refused.json()["error"]["code"] == "passkey_failed"


def test_confirm_refuses_another_users_passkey(settings, tmp_path):
    app = create_app(settings, web_dist=tmp_path / "dist")
    with _client(app) as client:
        _setup(client, app.state.setup_code)
        assert client.post("/api/auth/confirm", json={"password": PASSWORD}).status_code == 204
        _register(client)
        other_id = app.state.directory.create_user(
            "other-confirm@example.test",
            "Other Confirm",
        )
        token, record = app.state.sessions.start(
            other_id,
            kind="browser",
            device="Other browser",
            how="password",
            address="127.0.0.1",
        )
        app.state.sessions.confirm(record.id, datetime.now(UTC))
        other = _client(app)
        other.cookies.set("duckets_session", token)
        try:
            other_options = other.post("/api/auth/passkeys/options")
            authenticator = SoftwareAuthenticator()
            registered = other.post(
                "/api/auth/passkeys",
                json={
                    "challenge_id": other_options.json()["challenge_id"],
                    "name": "Other passkey",
                    "passkey": authenticator.register(
                        other_options.json(),
                        origin="https://localhost",
                    ),
                },
            )
            assert registered.status_code == 201
            confirm_options = client.post("/api/auth/confirm/options")

            refused = client.post(
                "/api/auth/confirm",
                json={
                    "challenge_id": confirm_options.json()["challenge_id"],
                    "passkey": authenticator.authenticate(
                        confirm_options.json(),
                        origin="https://localhost",
                    ),
                },
            )
        finally:
            other.close()

    assert refused.status_code == 401
    assert refused.json()["error"]["code"] == "passkey_failed"


def test_setup_decoder_error_is_a_safe_failure(settings, tmp_path):
    app = create_app(settings, web_dist=tmp_path / "dist")
    with _client(app) as client:
        options = client.post(
            "/api/auth/setup/passkey-options",
            json={"code": app.state.setup_code.code},
        )
        authenticator = SoftwareAuthenticator()
        credential = authenticator.register(options.json(), origin="https://localhost")

        refused = client.post(
            "/api/auth/setup",
            json={
                "code": app.state.setup_code.code,
                "email": "admin@example.test",
                "display_name": "Test Admin",
                "challenge_id": options.json()["challenge_id"],
                "passkey": _invalid_client_data(credential),
            },
        )

    assert refused.status_code == 401
    assert refused.json() == {
        "error": {
            "code": "passkey_failed",
            "message": "That passkey couldn't be confirmed.",
        }
    }


def test_add_passkey_decoder_error_is_a_counted_safe_failure(
    settings,
    tmp_path,
    monkeypatch,
    caplog,
):
    app = create_app(settings, web_dist=tmp_path / "dist")
    with _client(app) as client:
        _setup(client, app.state.setup_code)
        assert client.post("/api/auth/confirm", json={"password": PASSWORD}).status_code == 204
        options = client.post("/api/auth/passkeys/options")
        authenticator = SoftwareAuthenticator()
        credential = authenticator.register(options.json(), origin="https://localhost")
        charges = []
        original_failed = app.state.sign_in_limiter.failed

        def record_failed(*args, **kwargs):
            charges.append(args)
            return original_failed(*args, **kwargs)

        monkeypatch.setattr(app.state.sign_in_limiter, "failed", record_failed)
        with caplog.at_level(logging.WARNING):
            refused = client.post(
                "/api/auth/passkeys",
                json={
                    "challenge_id": options.json()["challenge_id"],
                    "name": "Invalid client data",
                    "passkey": _invalid_client_data(credential),
                },
            )

    assert refused.status_code == 401
    assert refused.json()["error"]["code"] == "passkey_failed"
    assert len(charges) == 1
    assert charges[0][:2] == (None, "127.0.0.1")
    assert "Passkey rejected: UnicodeDecodeError" in caplog.messages


def test_adding_and_renaming_a_passkey_keep_other_sessions(settings, tmp_path):
    app = create_app(settings, web_dist=tmp_path / "dist")
    with _client(app) as client, _client(app) as second:
        _setup(client, app.state.setup_code)
        assert client.post("/api/auth/confirm", json={"password": PASSWORD}).status_code == 204
        user = app.state.directory.find("admin@example.test")
        assert user is not None
        token, _record = app.state.sessions.start(
            user.id,
            kind="browser",
            device="Second browser",
            how="password",
            address="127.0.0.1",
        )
        second.cookies.set("duckets_session", token)
        authenticator = SoftwareAuthenticator()
        options = client.post("/api/auth/passkeys/options")
        added = client.post(
            "/api/auth/passkeys",
            json={
                "challenge_id": options.json()["challenge_id"],
                "name": "Initial name",
                "passkey": authenticator.register(
                    options.json(),
                    origin="https://localhost",
                ),
            },
        )
        assert added.status_code == 201
        renamed = client.patch(
            f"/api/auth/passkeys/{added.json()['id']}",
            json={"name": "Renamed passkey"},
        )

        assert renamed.status_code == 204
        assert second.get("/api/auth/me").status_code == 200


def test_confirm_decoder_error_is_a_safe_failure(settings, tmp_path):
    app = create_app(settings, web_dist=tmp_path / "dist")
    with _client(app) as client:
        _setup(client, app.state.setup_code)
        assert client.post("/api/auth/confirm", json={"password": PASSWORD}).status_code == 204
        authenticator = _register(client)
        options = client.post("/api/auth/confirm/options")
        credential = authenticator.authenticate(options.json(), origin="https://localhost")

        refused = client.post(
            "/api/auth/confirm",
            json={
                "challenge_id": options.json()["challenge_id"],
                "passkey": _invalid_client_data(credential),
            },
        )

    assert refused.status_code == 401
    assert refused.json()["error"]["code"] == "passkey_failed"


def test_sign_in_decoder_error_is_a_counted_safe_failure(settings, tmp_path):
    app = create_app(settings, web_dist=tmp_path / "dist")
    with _client(app) as client:
        _setup(client, app.state.setup_code)
        assert client.post("/api/auth/confirm", json={"password": PASSWORD}).status_code == 204
        authenticator = _register(client)
        client.post("/api/auth/sign-out")
        expected = {
            "error": {
                "code": "sign_in_failed",
                "message": "That passkey isn't recognised.",
            }
        }
        for _attempt in range(5):
            options = client.post("/api/auth/passkey/sign-in/options")
            credential = authenticator.authenticate(
                options.json(),
                origin="https://localhost",
            )
            refused = client.post(
                "/api/auth/passkey/sign-in",
                json={
                    "challenge_id": options.json()["challenge_id"],
                    "passkey": _invalid_client_data(credential),
                },
            )
            assert refused.status_code == 401
            assert refused.json() == expected

        options = client.post("/api/auth/passkey/sign-in/options")
        credential = authenticator.authenticate(options.json(), origin="https://localhost")
        signed_in = client.post(
            "/api/auth/passkey/sign-in",
            json={
                "challenge_id": options.json()["challenge_id"],
                "passkey": credential,
            },
        )

    # Counted against the address, which twenty stop, and not against a name.
    assert len(app.state.sign_in_limiter._addresses["127.0.0.1"].failed_at) == 5
    assert app.state.sign_in_limiter._emails == {}
    assert signed_in.status_code == 200


def test_challenge_user_binding_is_checked_without_consuming_another_case(monkeypatch):
    from duckets.auth.passkeys import CeremonyStore

    clock = [datetime(2026, 12, 20, 12, 0, tzinfo=UTC)]
    monkeypatch.setattr("duckets.auth.passkeys.now", lambda: clock[0])
    store = CeremonyStore()
    identifier = store.create_challenge(
        purpose="confirm",
        challenge=b"u" * 32,
        rp_id="localhost",
        origin="https://localhost",
        user_id="0123456789abcdef",
    )

    refused = store.take_challenge(
        identifier,
        purpose="confirm",
        user_id="fedcba9876543210",
    )
    fresh = store.create_challenge(
        purpose="confirm",
        challenge=b"v" * 32,
        rp_id="localhost",
        origin="https://localhost",
        user_id="0123456789abcdef",
    )

    assert refused is None
    assert (
        store.take_challenge(
            fresh,
            purpose="confirm",
            user_id="0123456789abcdef",
        )
        is not None
    )


def test_challenge_subject_binding_is_checked_without_consuming_another_case(monkeypatch):
    from duckets.auth.passkeys import CeremonyStore

    clock = [datetime(2026, 12, 20, 12, 0, tzinfo=UTC)]
    monkeypatch.setattr("duckets.auth.passkeys.now", lambda: clock[0])
    store = CeremonyStore()
    identifier = store.create_challenge(
        purpose="reset",
        challenge=b"s" * 32,
        rp_id="localhost",
        origin="https://localhost",
        subject="reset-token-one",
    )

    refused = store.take_challenge(
        identifier,
        purpose="reset",
        subject="reset-token-two",
    )
    fresh = store.create_challenge(
        purpose="reset",
        challenge=b"t" * 32,
        rp_id="localhost",
        origin="https://localhost",
        subject="reset-token-one",
    )

    assert refused is None
    assert (
        store.take_challenge(
            fresh,
            purpose="reset",
            subject="reset-token-one",
        )
        is not None
    )


def test_passkey_options_admission_is_twenty_per_address(settings, tmp_path):
    app = create_app(settings, web_dist=tmp_path / "dist")
    with _client(app) as client:
        _setup(client, app.state.setup_code)
        client.post("/api/auth/sign-out")
        for _attempt in range(19):
            assert client.post("/api/auth/passkey/sign-in/options").status_code == 200
        with ThreadPoolExecutor(max_workers=2) as pool:
            responses = list(
                pool.map(
                    lambda _index: client.post("/api/auth/passkey/sign-in/options"),
                    range(2),
                )
            )
        signed_in = client.post(
            "/api/auth/sign-in",
            json={
                "email": "admin@example.test",
                "password": PASSWORD,
            },
        )

    assert sorted(response.status_code for response in responses) == [200, 429]
    assert signed_in.status_code == 200
