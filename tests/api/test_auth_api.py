import asyncio
import hashlib
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from starlette.requests import Request

from duckets.api import access as access_api
from duckets.app import create_app
from duckets.households.errors import HouseholdUnavailable
from duckets.households.registry import HouseholdRegistry
from duckets.models.access import NotAllowed
from duckets.services.people_access import create_reset, delete_account, set_admin
from tests.api.conftest import _signed_client
from tests.api.test_admin_api import _session_id
from tests.api.test_security_log_api import (
    NEW_PASSWORD,
    ORIGIN,
    _add_passkey,
    _browser,
    _code,
    _need_code,
    _new_rows,
    _person,
    _refused,
    _reset_path,
    _try_passkey,
    _try_password,
    _turn_on_code,
)
from tests.auth.software_authenticator import SoftwareAuthenticator

REQUEST_HEADERS = {"X-Duckets-Request": "1"}
PASSWORD = "A-very-uncommon-secret-57391!"


def _client(app):
    return TestClient(
        app,
        base_url="https://localhost",
        client=("127.0.0.1", 50000),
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


def _invalid_client_data(credential):
    credential["response"]["clientDataJSON"] = "_w"
    return credential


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


def test_setup_adopts_existing_households(settings, tmp_path):
    registry = HouseholdRegistry(settings)
    first = registry.create("First existing household")
    second = registry.create("Second existing household")
    registry.close()

    app = create_app(settings, web_dist=tmp_path / "dist")
    with _client(app) as client:
        response = _setup(client, app.state.setup_code)
        assert response.status_code == 201

        for household_id in (first, second):
            assert client.get(f"/api/households/{household_id}/accounts").status_code == 200


def test_setup_ignores_an_existing_household_that_cannot_open(
    settings,
    tmp_path,
    monkeypatch,
):
    from duckets.households.errors import HouseholdUnavailable

    registry = HouseholdRegistry(settings)
    first = registry.create("First existing household")
    second = registry.create("Second existing household")
    registry.close()

    app = create_app(settings, web_dist=tmp_path / "dist")
    original_open = app.state.households.open

    def fail_second(household_id):
        if household_id == second:
            raise HouseholdUnavailable("synthetic setup refusal")
        return original_open(household_id)

    monkeypatch.setattr(app.state.households, "open", fail_second)
    with _client(app) as client:
        response = _setup(client, app.state.setup_code)
        assert response.status_code == 201
        assert app.state.directory.get(response.json()["id"]).is_admin is True
        assert client.get(f"/api/households/{first}/accounts").status_code == 200


def test_confirm_sets_the_session_and_uses_its_own_limiter(settings, tmp_path):
    app = create_app(settings, web_dist=tmp_path / "dist")
    with _client(app) as client:
        assert _setup(client, app.state.setup_code).status_code == 201
        user = app.state.directory.find("admin@example.test")
        assert user is not None
        with app.state.directory.transaction() as connection:
            connection.exec_driver_sql("UPDATE session SET confirmed_at = NULL")
        wrong = client.post("/api/auth/confirm", json={"password": "wrong-password"})
        assert wrong.status_code == 401
        assert app.state.sessions.list(user.id)[0].confirmed_at is None

        for _attempt in range(5):
            app.state.sign_in_limiter.failed(user.email, "testclient", datetime.now(UTC))

        confirmed = client.post("/api/auth/confirm", json={"password": PASSWORD})
        assert confirmed.status_code == 204
        assert app.state.sessions.list(user.id)[0].confirmed_at is not None


def test_confirm_failures_accumulate_without_blocking_another_user(settings, tmp_path):
    app = create_app(settings, web_dist=tmp_path / "dist")
    with _client(app) as admin:
        assert _setup(admin, app.state.setup_code).status_code == 201
        user_id = app.state.directory.create_user(
            "confirm-target@example.test",
            "Confirm Target",
            "Confirm-target-secret-8472!",
        )
        target = _signed_client(app, user_id)
        try:
            for _attempt in range(5):
                assert (
                    target.post(
                        "/api/auth/confirm",
                        json={"password": "wrong-confirm-secret"},
                    ).status_code
                    == 401
                )
            assert (
                target.post(
                    "/api/auth/confirm",
                    json={"password": "Confirm-target-secret-8472!"},
                ).status_code
                == 429
            )
            assert admin.post("/api/auth/confirm", json={"password": PASSWORD}).status_code == 204
        finally:
            target.close()


def test_confirm_write_runs_off_the_event_loop(settings, tmp_path, monkeypatch):
    app = create_app(settings, web_dist=tmp_path / "dist")
    with _client(app) as client:
        assert _setup(client, app.state.setup_code).status_code == 201
        original_confirm = app.state.sessions.confirm
        on_event_loop = []

        def observe_confirm(*args, **kwargs):
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                on_event_loop.append(False)
            else:
                on_event_loop.append(True)
            return original_confirm(*args, **kwargs)

        monkeypatch.setattr(app.state.sessions, "confirm", observe_confirm)

        confirmed = client.post("/api/auth/confirm", json={"password": PASSWORD})

        assert confirmed.status_code == 204
        assert on_event_loop == [False]


def test_reset_token_hashed_and_single_use(settings, tmp_path):
    app = create_app(settings, web_dist=tmp_path / "dist")
    with _client(app) as admin:
        assert _setup(admin, app.state.setup_code).status_code == 201
        assert admin.post("/api/auth/confirm", json={"password": PASSWORD}).status_code == 204
        admin_id = app.state.directory.find("admin@example.test").id
        user_id = app.state.directory.create_user("reset@example.test", "Reset User")
        app.state.directory.set_password(user_id, "Old-uncommon-secret-57391!")
        _token, old_session = app.state.sessions.start(
            user_id,
            kind="browser",
            device="Old browser",
            how="password",
            address="127.0.0.1",
        )

        reset = admin.post(f"/api/admin/users/{user_id}/reset")
        assert reset.status_code == 201
        token = reset.json()["link"].removeprefix("/reset/")
        with app.state.directory.read() as connection:
            stored, created_by = connection.exec_driver_sql(
                "SELECT token_hash, created_by FROM reset_token WHERE user_id = ?",
                (user_id,),
            ).one()
        assert stored == hashlib.sha256(token.encode()).hexdigest()
        assert created_by == admin_id

        admin.cookies.clear()
        preview = admin.get(f"/api/auth/reset/{token}")
        assert preview.status_code == 200
        assert preview.json() == {"expires_at": reset.json()["expires_at"]}
        finished = admin.post(
            f"/api/auth/reset/{token}",
            json={"password": "New-uncommon-secret-8472!"},
        )
        assert finished.status_code == 200
        assert old_session.id not in {session.id for session in app.state.sessions.list(user_id)}
        assert (
            admin.post(
                f"/api/auth/reset/{token}",
                json={"password": "Another-uncommon-secret-9473!"},
            ).status_code
            == 404
        )


def test_invalid_reset_precedes_password_hashing(settings, tmp_path, monkeypatch):
    app = create_app(settings, web_dist=tmp_path / "dist")
    with _client(app) as admin:
        assert _setup(admin, app.state.setup_code).status_code == 201
        calls = []

        def hash_password(password):
            calls.append(password)
            return "synthetic-hash"

        monkeypatch.setattr("duckets.api.auth.hash_password", hash_password)

        response = admin.post(
            "/api/auth/reset/not-a-valid-reset-token",
            json={"password": "Strong-invalid-reset-secret-8472!"},
        )

        assert response.status_code == 404
        assert response.json()["error"]["code"] == "reset_invalid"
        assert calls == []


def test_password_change_invalidates_unused_reset_links(settings, tmp_path):
    app = create_app(settings, web_dist=tmp_path / "dist")
    with _client(app) as admin:
        assert _setup(admin, app.state.setup_code).status_code == 201
        assert admin.post("/api/auth/confirm", json={"password": PASSWORD}).status_code == 204
        user_id = app.state.directory.create_user("change-reset@example.test", "Change Reset")
        app.state.directory.set_password(user_id, "Original-change-secret-8472!")
        reset = admin.post(f"/api/admin/users/{user_id}/reset")
        assert reset.status_code == 201
        token = reset.json()["link"].removeprefix("/reset/")

        app.state.directory.set_password(user_id, "Changed-password-secret-9473!")

        response = admin.post(
            f"/api/auth/reset/{token}",
            json={"password": "Reset-after-change-secret-0474!"},
        )
        assert response.status_code == 404
        assert response.json()["error"]["code"] == "reset_invalid"


def test_reset_final_check_rechecks_issuer_after_password_hashing(
    settings,
    tmp_path,
    monkeypatch,
):
    app = create_app(settings, web_dist=tmp_path / "dist")
    with _client(app) as admin:
        assert _setup(admin, app.state.setup_code).status_code == 201
        assert admin.post("/api/auth/confirm", json={"password": PASSWORD}).status_code == 204
        admin_user = app.state.directory.find("admin@example.test")
        assert admin_user is not None
        household_id = app.state.households.create("Final reset authority")
        target_id = app.state.directory.create_user(
            "final-reset@example.test",
            "Final Reset",
            "Original-final-reset-secret-8472!",
        )
        app.state.directory.add_household(target_id, household_id)
        reset = admin.post(f"/api/admin/users/{target_id}/reset")
        assert reset.status_code == 201
        token = reset.json()["link"].removeprefix("/reset/")
        with app.state.directory.read() as connection:
            original_hash = connection.exec_driver_sql(
                "SELECT password_hash FROM user WHERE id = ?",
                (target_id,),
            ).scalar_one()
        hash_started = threading.Event()
        release_hash = threading.Event()

        def delayed_hash(_password):
            hash_started.set()
            assert release_hash.wait(5)
            return "synthetic-final-reset-hash"

        monkeypatch.setattr("duckets.api.auth.hash_password", delayed_hash)
        pool = ThreadPoolExecutor(max_workers=1)
        try:
            pending = pool.submit(
                admin.post,
                f"/api/auth/reset/{token}",
                json={"password": "New-final-reset-secret-9473!"},
            )
            assert hash_started.wait(5)
            backup_id = app.state.directory.create_user("final-backup@example.test", "Backup")
            app.state.directory.set_admin(backup_id, True)
            app.state.directory.set_admin(admin_user.id, False)
            release_hash.set()
            finished = pending.result(timeout=5)
        finally:
            release_hash.set()
            pool.shutdown()

        assert finished.status_code == 404
        assert finished.json()["error"]["code"] == "reset_invalid"
        with app.state.directory.read() as connection:
            assert (
                connection.exec_driver_sql(
                    "SELECT password_hash FROM user WHERE id = ?",
                    (target_id,),
                ).scalar_one()
                == original_hash
            )
        assert app.state.sessions.list(target_id) == []


def test_a_reset_link_needs_its_maker_to_still_be_an_admin(api_app, admin_user_id):
    directory = api_app.state.directory
    maker_id = directory.create_user("former-admin@example.test", "Former Admin")

    with pytest.raises(NotAllowed):
        create_reset(directory, approver=maker_id, approver_session=None, user_id=admin_user_id)

    with directory.read() as connection:
        assert connection.exec_driver_sql("SELECT COUNT(*) FROM reset_token").scalar_one() == 0


def test_reset_nonadmin_ignores_unlinked_unreadable_household(
    settings,
    tmp_path,
    monkeypatch,
):
    app = create_app(settings, web_dist=tmp_path / "dist")
    with _client(app) as admin:
        assert _setup(admin, app.state.setup_code).status_code == 201
        assert admin.post("/api/auth/confirm", json={"password": PASSWORD}).status_code == 204
        first_id = app.state.households.create("Directory target household")
        second_id = app.state.households.create("Unlinked household")
        target_id = app.state.directory.create_user("trust-scope@example.test", "Trust Scope")
        app.state.directory.add_household(target_id, first_id)
        first = app.state.households.open(first_id)
        with first.factory() as session:
            session.execute(
                text(
                    """
                    INSERT INTO membership (user_id, role, viewer_until, created_at)
                    VALUES (:user_id, 'editor', NULL, '2026-12-20T00:00:00+00:00')
                    """
                ),
                {"user_id": target_id},
            )
            session.commit()
        original_open = app.state.households.open

        def refuse_unlinked(current_id):
            if current_id == second_id:
                raise HouseholdUnavailable("synthetic unrelated household failure")
            return original_open(current_id)

        monkeypatch.setattr(app.state.households, "open", refuse_unlinked)

        response = admin.post(f"/api/admin/users/{target_id}/reset")

        assert response.status_code == 201
        token = response.json()["link"].removeprefix("/reset/")
        assert admin.get(f"/api/auth/reset/{token}").status_code == 200
        assert (
            admin.post(
                f"/api/auth/reset/{token}",
                json={"password": "Unlinked-reset-secret-8472!"},
            ).status_code
            == 200
        )


def test_reset_ignores_an_unreadable_target_household(
    settings,
    tmp_path,
    monkeypatch,
):
    app = create_app(settings, web_dist=tmp_path / "dist")
    with _client(app) as admin:
        assert _setup(admin, app.state.setup_code).status_code == 201
        assert admin.post("/api/auth/confirm", json={"password": PASSWORD}).status_code == 204
        household_id = app.state.households.create("Unreadable reset household")
        target_id = app.state.directory.create_user("unreadable-reset@example.test", "Unreadable")
        app.state.directory.add_household(target_id, household_id)
        household = app.state.households.open(household_id)
        with household.factory() as session:
            session.execute(
                text(
                    """
                    INSERT INTO membership (user_id, role, viewer_until, created_at)
                    VALUES (:user_id, 'editor', NULL, '2026-12-20T00:00:00+00:00')
                    """
                ),
                {"user_id": target_id},
            )
            session.commit()
        original_open = app.state.households.open

        def refuse_target(current_id):
            if current_id == household_id:
                raise HouseholdUnavailable("synthetic reset read failure")
            return original_open(current_id)

        monkeypatch.setattr(app.state.households, "open", refuse_target)

        response = admin.post(f"/api/admin/users/{target_id}/reset")

        assert response.status_code == 201
        with app.state.directory.read() as connection:
            assert connection.exec_driver_sql("SELECT COUNT(*) FROM reset_token").scalar_one() == 1


def test_reset_finish_ignores_an_unreadable_household(
    settings,
    tmp_path,
    monkeypatch,
):
    app = create_app(settings, web_dist=tmp_path / "dist")
    with _client(app) as admin:
        assert _setup(admin, app.state.setup_code).status_code == 201
        assert admin.post("/api/auth/confirm", json={"password": PASSWORD}).status_code == 204
        household_id = app.state.households.create("Unreadable finish reset")
        target_id = app.state.directory.create_user(
            "unreadable-finish-reset@example.test",
            "Unreadable Finish Reset",
        )
        app.state.directory.add_household(target_id, household_id)
        reset = admin.post(f"/api/admin/users/{target_id}/reset")
        assert reset.status_code == 201
        token = reset.json()["link"].removeprefix("/reset/")
        calls = []

        def refuse_target(current_id):
            if current_id == household_id:
                raise HouseholdUnavailable("synthetic finish reset failure")
            raise AssertionError(f"unexpected household {current_id}")

        def hash_password(password):
            calls.append(password)
            return "synthetic-hash"

        monkeypatch.setattr(app.state.households, "open", refuse_target)
        monkeypatch.setattr("duckets.api.auth.hash_password", hash_password)

        finished = admin.post(
            f"/api/auth/reset/{token}",
            json={"password": "Unreadable-reset-secret-8472!"},
        )

        assert finished.status_code == 200
        assert calls == ["Unreadable-reset-secret-8472!"]


@pytest.mark.parametrize("loss", ["demote", "delete"])
def test_reset_dies_when_its_issuer_loses_authority(settings, tmp_path, loss):
    app = create_app(settings, web_dist=tmp_path / "dist")
    with _client(app) as admin:
        assert _setup(admin, app.state.setup_code).status_code == 201
        admin_id = app.state.directory.find("admin@example.test").id
        assert admin.post("/api/auth/confirm", json={"password": PASSWORD}).status_code == 204
        household_id = app.state.households.create("Reset authority household")
        target_id = app.state.directory.create_user(
            "authority-target@example.test",
            "Authority Target",
        )
        app.state.directory.add_household(target_id, household_id)
        reset = admin.post(f"/api/admin/users/{target_id}/reset")
        assert reset.status_code == 201
        token = reset.json()["link"].removeprefix("/reset/")
        replacement_id = app.state.directory.create_user(
            "replacement@example.test",
            "Replacement Admin",
        )
        set_admin(
            app.state.households,
            app.state.directory,
            approver=admin_id,
            approver_session=_session_id(app, admin_id),
            user_id=replacement_id,
            value=True,
        )
        if loss == "demote":
            set_admin(
                app.state.households,
                app.state.directory,
                approver=replacement_id,
                approver_session=_session_id(app, replacement_id),
                user_id=admin_id,
                value=False,
            )
        else:
            delete_account(
                app.state.households,
                app.state.directory,
                approver=replacement_id,
                approver_session=_session_id(app, replacement_id),
                user_id=admin_id,
                confirmed=True,
            )

        with _client(app) as anonymous:
            assert anonymous.get(f"/api/auth/reset/{token}").status_code == 404
            assert (
                anonymous.post(
                    f"/api/auth/reset/{token}",
                    json={"password": "Unused-reset-secret-8472!"},
                ).status_code
                == 404
            )


def test_reset_expiry_is_checked_after_the_writer_wait(settings, tmp_path, monkeypatch):
    app = create_app(settings, web_dist=tmp_path / "dist")
    with _client(app) as admin:
        assert _setup(admin, app.state.setup_code).status_code == 201
        assert admin.post("/api/auth/confirm", json={"password": PASSWORD}).status_code == 204
        user_id = app.state.directory.create_user("expiry-target@example.test", "Expiry Target")
        reset = admin.post(f"/api/admin/users/{user_id}/reset")
        token = reset.json()["link"].removeprefix("/reset/")
        original_transaction = app.state.directory.transaction
        attempted = threading.Event()

        @contextmanager
        def observe_transaction():
            attempted.set()
            with original_transaction() as connection:
                yield connection

        monkeypatch.setattr(app.state.directory, "transaction", observe_transaction)
        monkeypatch.setattr(
            "duckets.api.auth.hash_password",
            lambda _password: "synthetic-hash",
        )
        pool = ThreadPoolExecutor(max_workers=1)
        try:
            with original_transaction() as connection:
                connection.exec_driver_sql(
                    "UPDATE reset_token SET expires_at = ? WHERE token_hash = ?",
                    (
                        (datetime.now(UTC) + timedelta(seconds=0.5)).isoformat(
                            timespec="microseconds"
                        ),
                        hashlib.sha256(token.encode()).hexdigest(),
                    ),
                )
                future = pool.submit(
                    admin.post,
                    f"/api/auth/reset/{token}",
                    json={"password": "New-expiry-secret-8472!"},
                )
                assert attempted.wait(2)
                threading.Event().wait(0.6)

            assert future.result(timeout=3).status_code == 404
        finally:
            pool.shutdown()


def test_reset_releases_the_argon_permit_before_waiting_for_the_install_writer(
    settings,
    tmp_path,
    monkeypatch,
):
    app = create_app(settings, web_dist=tmp_path / "dist")
    with _client(app) as admin:
        assert _setup(admin, app.state.setup_code).status_code == 201
        assert admin.post("/api/auth/confirm", json={"password": PASSWORD}).status_code == 204
        target_id = app.state.directory.create_user(
            "reset-permit@example.test",
            "Reset Permit",
        )
        reset = admin.post(f"/api/admin/users/{target_id}/reset")
        token = reset.json()["link"].removeprefix("/reset/")
        app.state.sign_in_semaphore = asyncio.Semaphore(1)
        original_transaction = app.state.directory.transaction
        attempted = threading.Event()

        @contextmanager
        def observe_transaction():
            attempted.set()
            with original_transaction() as connection:
                yield connection

        monkeypatch.setattr(app.state.directory, "transaction", observe_transaction)
        pool = ThreadPoolExecutor(max_workers=1)
        try:
            with original_transaction():
                future = pool.submit(
                    admin.post,
                    f"/api/auth/reset/{token}",
                    json={"password": "Reset-permit-secret-8472!"},
                )
                assert attempted.wait(2)
                assert not app.state.sign_in_semaphore.locked()

            assert future.result(timeout=3).status_code == 200
        finally:
            pool.shutdown()


def test_reset_link_replaces_sign_in(settings, tmp_path):
    app = create_app(settings, web_dist=tmp_path / "dist")
    with _client(app) as admin:
        assert _setup(admin, app.state.setup_code).status_code == 201
        assert admin.post("/api/auth/confirm", json={"password": PASSWORD}).status_code == 204
        user_id = app.state.directory.create_user("replace@example.test", "Replace User")
        app.state.directory.set_password(user_id, "Old-replace-secret-57391!")
        old_token, _record = app.state.sessions.start(
            user_id,
            kind="browser",
            device="Old browser",
            how="password",
            address="127.0.0.1",
        )
        with _client(app) as old_client:
            old_client.cookies.set("duckets_session", old_token)
            assert old_client.get("/api/auth/me").status_code == 200

            reset = admin.post(f"/api/admin/users/{user_id}/reset")
            token = reset.json()["link"].removeprefix("/reset/")
            admin.cookies.clear()
            finished = admin.post(
                f"/api/auth/reset/{token}",
                json={"password": "New-replace-secret-8472!"},
            )
            assert finished.status_code == 200
            assert admin.get("/api/auth/me").status_code == 200
            assert old_client.get("/api/auth/me").status_code == 401

            old_password = old_client.post(
                "/api/auth/sign-in",
                json={
                    "email": "replace@example.test",
                    "password": "Old-replace-secret-57391!",
                },
            )
            assert old_password.status_code == 401
            new_password = old_client.post(
                "/api/auth/sign-in",
                json={
                    "email": "replace@example.test",
                    "password": "New-replace-secret-8472!",
                },
            )
            assert new_password.status_code == 200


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


def test_interactive_api_docs_are_disabled(settings, tmp_path):
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "index.html").write_text("<!doctype html>", encoding="utf-8")
    app = create_app(settings, web_dist=dist)
    with _client(app) as client:
        for path in ("/docs", "/redoc", "/openapi.json"):
            assert client.get(path).status_code == 404
    assert "/api/auth/setup" in app.openapi()["paths"]


def test_auth_responses_are_not_stored(settings, tmp_path):
    app = create_app(settings, web_dist=tmp_path / "dist")
    with _client(app) as client:
        assert _setup(client, app.state.setup_code).status_code == 201
        assert client.post("/api/auth/confirm", json={"password": PASSWORD}).status_code == 204
        started = client.post("/api/auth/totp/start")
        invalid = client.post(
            "/api/auth/sign-in",
            json={
                "email": "admin@example.test",
                "password": PASSWORD,
                "unexpected": True,
            },
        )
        client.cookies.clear()
        refused = client.post("/api/auth/totp/start")

    assert started.status_code == 200
    assert invalid.status_code == 422
    assert refused.status_code == 401
    assert all(
        response.headers["cache-control"] == "no-store" for response in (started, invalid, refused)
    )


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

            assert first.post("/api/auth/confirm", json={"password": PASSWORD}).status_code == 204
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


@pytest.mark.parametrize("path", ["/api/auth/state", "/api/auth/me"])
def test_sign_in_checks_do_not_extend_a_session(api_app, api_client, admin_user_id, path):
    two_minutes_ago = datetime.now(UTC) - timedelta(minutes=2)
    with api_app.state.directory.transaction() as connection:
        connection.exec_driver_sql(
            "UPDATE session SET last_used_at = ?",
            (two_minutes_ago.isoformat(timespec="microseconds"),),
        )

    assert api_client.get(path).status_code == 200
    assert api_app.state.sessions.list(admin_user_id)[0].last_used_at == two_minutes_ago

    assert api_client.get("/api/households").status_code == 200
    assert api_app.state.sessions.list(admin_user_id)[0].last_used_at > two_minutes_ago


def test_twelve_hours_of_sign_in_checks_alone_end_the_session(
    api_app, api_client, admin_user_id, monkeypatch
):
    started_at = api_app.state.sessions.list(admin_user_id)[0].started_at

    class Clock(datetime):
        current = started_at

        @classmethod
        def now(cls, _timezone=None):
            return cls.current

    monkeypatch.setattr(access_api, "datetime", Clock)
    for half_hours in range(24):
        Clock.current = started_at + timedelta(minutes=30 * half_hours)
        assert api_client.get("/api/auth/state").json()["signed_in"] is True
        assert api_client.get("/api/auth/me").status_code == 200

    Clock.current = started_at + timedelta(hours=12)
    assert api_client.get("/api/auth/state").json()["signed_in"] is False
    assert api_client.get("/api/auth/me").status_code == 401


def test_user_cannot_delete_another_users_session(settings, tmp_path):
    app = create_app(settings, web_dist=tmp_path / "dist")
    first = _client(app)
    second = _client(app)
    with first:
        assert _setup(first, app.state.setup_code).status_code == 201
        other_id = app.state.directory.create_user("other@example.test", "Other User")
        app.state.directory.set_password(other_id, "Another-uncommon-secret-8472!")
        with second:
            assert (
                second.post(
                    "/api/auth/sign-in",
                    json={
                        "email": "other@example.test",
                        "password": "Another-uncommon-secret-8472!",
                    },
                ).status_code
                == 200
            )
            other_session = second.get("/api/auth/sessions").json()["sessions"][0]
            refused = first.delete(f"/api/auth/sessions/{other_session['id']}")
            assert refused.status_code == 404
            assert second.get("/api/auth/me").status_code == 200


@pytest.mark.parametrize("email", ["admin@example.test", "nobody@example.test"])
def test_sign_in_rate_limit_response_has_retry_after(settings, tmp_path, email):
    app = create_app(settings, web_dist=tmp_path / "dist")
    with _client(app) as client:
        assert _setup(client, app.state.setup_code).status_code == 201
        client.post("/api/auth/sign-out")
        for _attempt in range(5):
            response = client.post(
                "/api/auth/sign-in",
                json={"email": email, "password": "wrong-password"},
            )
            assert response.status_code == 401

        limited = client.post(
            "/api/auth/sign-in",
            json={"email": email, "password": "wrong-password"},
        )
    assert limited.status_code == 429
    assert 295 <= int(limited.headers["retry-after"]) <= 300
    assert limited.json()["error"]["code"] == "too_many_attempts"


def test_sign_in_rate_limit_uses_shared_email_key(settings, tmp_path):
    app = create_app(settings, web_dist=tmp_path / "dist")
    with _client(app) as client:
        assert _setup(client, app.state.setup_code).status_code == 201
        client.post("/api/auth/sign-out")
        user_id = app.state.directory.create_user("café@example.test", "Unicode User")
        app.state.directory.set_password(user_id, PASSWORD)
        variants = (" CAFÉ@example.test ", "\tcafé@EXAMPLE.TEST\r\n")

        for index in range(5):
            response = client.post(
                "/api/auth/sign-in",
                json={
                    "email": variants[index % 2],
                    "password": "wrong-password",
                },
            )
            assert response.status_code == 401

        limited = client.post(
            "/api/auth/sign-in",
            json={"email": variants[1], "password": "wrong-password"},
        )
    assert limited.status_code == 429


@pytest.mark.parametrize("char", ["\u3164", "\ufe0f", "\u00a0"], ids=["hidden", "mark", "space"])
def test_a_saved_email_no_new_invite_may_have_still_signs_in(api_app, char):
    email = f"sam{char}ple@example.test"
    user_id = api_app.state.directory.create_user(email, "Saved before", PASSWORD)

    assert _try_password(api_app, email, PASSWORD).status_code == 200
    assert len(api_app.state.sessions.list(user_id)) == 1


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
            app.state.sessions.end_all(user.id, by="no session left to ask")
            release_verify.set()
            response = pending.result(timeout=5)

        assert response.status_code == 401
        assert app.state.sessions.list(user.id) == []


def test_password_change_rechecks_the_calling_session(settings, tmp_path, monkeypatch):
    app = create_app(settings, web_dist=tmp_path / "dist")
    with _client(app) as client:
        assert _setup(client, app.state.setup_code).status_code == 201
        directory = app.state.directory
        user = directory.find("admin@example.test")
        assert user is not None
        assert client.post("/api/auth/confirm", json={"password": PASSWORD}).status_code == 204
        calling_session = app.state.sessions.list(user.id)[0]
        verified = threading.Event()
        release = threading.Event()
        original_snapshot = directory.verify_password_snapshot

        def delayed_snapshot(*args):
            result = original_snapshot(*args)
            verified.set()
            assert release.wait(5)
            return result

        monkeypatch.setattr(directory, "verify_password_snapshot", delayed_snapshot)
        body = {
            "current": PASSWORD,
            "new": "Requested-new-secret-8472!",
        }
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(client.post, "/api/auth/password", json=body)
            assert verified.wait(5)
            directory.set_password(user.id, "Concurrent-new-secret-9473!")
            app.state.sessions.end(calling_session.id, by=calling_session.id)
            release.set()
            response = pending.result(timeout=5)

        assert response.status_code == 401
        assert response.json()["error"]["code"] == "signed_out"
        assert directory.verify_password(user.id, "Concurrent-new-secret-9473!")
        assert not directory.verify_password(user.id, "Requested-new-secret-8472!")
        now = datetime.now(UTC)
        for _attempt in range(4):
            app.state.sign_in_limiter.failed(user.email, "testclient", now)
        app.state.sign_in_limiter.check(user.email, "testclient", now)


def test_read_survives_a_writer_lock_and_busy_write_is_503(settings, tmp_path):
    from tests.conftest import connect_accounts

    app = create_app(settings, web_dist=tmp_path / "dist")
    with _client(app) as client:
        assert _setup(client, app.state.setup_code).status_code == 201
        with connect_accounts(settings, isolation_level=None) as database:
            database.execute("BEGIN IMMEDIATE")
            try:
                with ThreadPoolExecutor(max_workers=2) as pool:
                    state = pool.submit(client.get, "/api/auth/state").result(timeout=0.75)
                    signed_out = pool.submit(client.post, "/api/auth/sign-out").result(timeout=2)
            finally:
                database.execute("ROLLBACK")

        assert state.status_code == 200
        assert signed_out.status_code == 503
        assert signed_out.json() == {
            "error": {
                "code": "busy_try_again",
                "message": "Duckets is busy. Try again.",
            }
        }
        assert client.get("/api/auth/state").json()["signed_in"] is True


def test_sign_in_database_reads_do_not_block_other_requests(settings, tmp_path, monkeypatch):
    app = create_app(settings, web_dist=tmp_path / "dist")
    with _client(app) as client:
        assert _setup(client, app.state.setup_code).status_code == 201
        client.post("/api/auth/sign-out")
        directory = app.state.directory
        original_find = directory.find
        reading = threading.Event()
        release = threading.Event()

        def slow_find(*args):
            reading.set()
            assert release.wait(5)
            return original_find(*args)

        monkeypatch.setattr(directory, "find", slow_find)
        body = {"email": "admin@example.test", "password": "wrong-password"}
        with ThreadPoolExecutor(max_workers=2) as pool:
            signing_in = pool.submit(client.post, "/api/auth/sign-in", json=body)
            assert reading.wait(5)
            state = pool.submit(client.get, "/api/auth/state")
            try:
                state_response = state.result(timeout=0.2)
            finally:
                release.set()
            assert signing_in.result(timeout=5).status_code == 401

        assert state_response.status_code == 200


def test_password_hashing_does_not_block_other_requests(settings, tmp_path, monkeypatch):
    app = create_app(settings, web_dist=tmp_path / "dist")
    with _client(app) as client:
        assert _setup(client, app.state.setup_code).status_code == 201
        directory = app.state.directory
        assert client.post("/api/auth/confirm", json={"password": PASSWORD}).status_code == 204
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


def test_sign_out_clears_the_session_cookie(settings, tmp_path):
    app = create_app(settings, web_dist=tmp_path / "dist")
    with _client(app) as client:
        assert _setup(client, app.state.setup_code).status_code == 201
        response = client.post("/api/auth/sign-out")
    assert response.status_code == 204
    assert response.headers["set-cookie"].startswith("duckets_session=")
    assert "Max-Age=0" in response.headers["set-cookie"]


def test_surrogate_password_uses_fixed_sign_in_failure(settings, tmp_path):
    app = create_app(settings, web_dist=tmp_path / "dist")
    with _client(app) as client:
        assert _setup(client, app.state.setup_code).status_code == 201
        client.post("/api/auth/sign-out")
        response = client.post(
            "/api/auth/sign-in",
            content=b'{"email":"admin@example.test","password":"\\ud800"}',
            headers={
                "Content-Type": "application/json",
                "X-Duckets-Request": "1",
            },
        )
    assert response.status_code == 401
    assert response.json() == {
        "error": {
            "code": "sign_in_failed",
            "message": "That email and password don't match.",
        }
    }


@pytest.mark.parametrize(
    ("user_agent", "device"),
    [
        ("Mozilla/5.0 (iPhone) CriOS/120.0 Mobile/1 Safari/605.1.15", "Chrome on iPhone"),
        ("Mozilla/5.0 (iPhone) FxiOS/120.0 Mobile/1 Safari/605.1.15", "Firefox on iPhone"),
        ("Mozilla/5.0 (Linux; Android 14) EdgA/120.0 Mobile Safari", "Edge on Android"),
    ],
)
def test_device_name_recognises_mobile_browser_tokens(user_agent, device):
    from duckets.api.auth import _device

    request = Request(
        {
            "type": "http",
            "headers": [(b"user-agent", user_agent.encode())],
        }
    )
    assert _device(request) == device


def test_reset_accepts_a_passkey(settings, tmp_path):
    from tests.auth.software_authenticator import SoftwareAuthenticator

    app = create_app(settings, web_dist=tmp_path / "dist")
    with _client(app) as admin:
        assert _setup(admin, app.state.setup_code).status_code == 201
        assert admin.post("/api/auth/confirm", json={"password": PASSWORD}).status_code == 204
        user_id = app.state.directory.create_user(
            "reset-passkey@example.test",
            "Reset Passkey",
            "Old-reset-secret-57391!",
        )
        reset = admin.post(f"/api/admin/users/{user_id}/reset")
        token = reset.json()["link"].removeprefix("/reset/")
        options = admin.post(f"/api/auth/reset/{token}/passkey-options")
        assert options.status_code == 200
        authenticator = SoftwareAuthenticator()
        finished = admin.post(
            f"/api/auth/reset/{token}",
            json={
                "challenge_id": options.json()["challenge_id"],
                "passkey": authenticator.register(
                    options.json(),
                    origin="https://localhost",
                ),
            },
        )

        assert finished.status_code == 200
        with app.state.directory.read() as connection:
            password_hash = connection.exec_driver_sql(
                "SELECT password_hash FROM user WHERE id = ?",
                (user_id,),
            ).scalar_one()
        assert password_hash is None
        admin.cookies.clear()
        sign_in_options = admin.post("/api/auth/passkey/sign-in/options")
        signed_in = admin.post(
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
        assert admin.get("/api/auth/me").json()["id"] == user_id


def test_household_password_invite_can_add_and_use_a_passkey(
    api_app,
    signed_in_client,
    anon_client,
    household_id,
):
    from tests.auth.software_authenticator import SoftwareAuthenticator

    invited = signed_in_client.post(
        f"/api/households/{household_id}/access/invites",
        json={"email": "password-invite@example.test", "role": "editor"},
    )
    assert invited.status_code == 201
    token = invited.json()["link"].removeprefix("/invite/")

    removed_options = anon_client.post(f"/api/auth/invite/{token}/passkey-options")
    assert removed_options.status_code == 404

    password = "Password-invite-secret-8472!"
    accepted = anon_client.post(
        f"/api/auth/invite/{token}",
        json={"display_name": "Password Invite", "password": password},
    )
    assert accepted.status_code == 201
    user = api_app.state.directory.find("password-invite@example.test")
    assert user is not None
    assert anon_client.post("/api/auth/confirm", json={"password": password}).status_code == 204

    authenticator = SoftwareAuthenticator()
    add_options = anon_client.post("/api/auth/passkeys/options")
    assert add_options.status_code == 200
    added = anon_client.post(
        "/api/auth/passkeys",
        json={
            "challenge_id": add_options.json()["challenge_id"],
            "name": "Invitee passkey",
            "passkey": authenticator.register(
                add_options.json(),
                origin="https://localhost",
            ),
        },
    )
    assert added.status_code == 201

    anon_client.cookies.clear()
    sign_in_options = anon_client.post("/api/auth/passkey/sign-in/options")
    signed_in = anon_client.post(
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
    assert anon_client.get("/api/auth/me").json()["id"] == user.id


@pytest.mark.parametrize("kind", ("household", "admin"))
def test_invite_rejects_passkey_field(
    api_app,
    signed_in_client,
    anon_client,
    household_id,
    kind,
):
    if kind == "admin":
        invited = signed_in_client.post(
            "/api/admin/invites",
            json={"email": "admin-passkey-field@example.test", "admin": True},
        )
    else:
        invited = signed_in_client.post(
            f"/api/households/{household_id}/access/invites",
            json={"email": "household-passkey-field@example.test", "role": "editor"},
        )
    assert invited.status_code == 201
    token = invited.json()["link"].removeprefix("/invite/")

    refused = anon_client.post(
        f"/api/auth/invite/{token}",
        json={
            "display_name": "Passkey Field",
            "password": "Strong-passkey-field-secret-8472!",
            "passkey": {},
        },
    )

    assert refused.status_code == 422
    assert refused.json()["error"]["code"] == "invalid"
    assert anon_client.get(f"/api/auth/invite/{token}").status_code == 200
    invited_email = (
        "admin-passkey-field@example.test"
        if kind == "admin"
        else "household-passkey-field@example.test"
    )
    assert api_app.state.directory.find(invited_email) is None


def test_admin_reset_clears_old_passkeys_and_totp(settings, tmp_path):
    from tests.auth.software_authenticator import SoftwareAuthenticator

    app = create_app(settings, web_dist=tmp_path / "dist")
    with _client(app) as admin:
        assert _setup(admin, app.state.setup_code).status_code == 201
        assert admin.post("/api/auth/confirm", json={"password": PASSWORD}).status_code == 204
        user_id = app.state.directory.create_user(
            "old-credentials@example.test",
            "Old Credentials",
            "Old-credentials-secret-57391!",
        )
        target = _signed_client(app, user_id)
        try:
            options = target.post("/api/auth/passkeys/options")
            authenticator = SoftwareAuthenticator()
            assert (
                target.post(
                    "/api/auth/passkeys",
                    json={
                        "challenge_id": options.json()["challenge_id"],
                        "name": "Old passkey",
                        "passkey": authenticator.register(
                            options.json(),
                            origin="https://localhost",
                        ),
                    },
                ).status_code
                == 201
            )
        finally:
            target.close()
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
        reset = admin.post(f"/api/admin/users/{user_id}/reset")
        token = reset.json()["link"].removeprefix("/reset/")
        finished = admin.post(
            f"/api/auth/reset/{token}",
            json={"password": "New-reset-secret-8472!"},
        )

        assert finished.status_code == 200
        assert app.state.directory.list_passkeys(user_id) == []
        assert app.state.directory.totp_on(user_id) is False


def test_password_removal_revokes_sessions_and_reset_links(settings, tmp_path):
    from tests.auth.software_authenticator import SoftwareAuthenticator

    app = create_app(settings, web_dist=tmp_path / "dist")
    with _client(app) as admin:
        assert _setup(admin, app.state.setup_code).status_code == 201
        assert admin.post("/api/auth/confirm", json={"password": PASSWORD}).status_code == 204
        user_id = app.state.directory.create_user(
            "remove-password@example.test",
            "Remove Password",
            "Remove-password-secret-8472!",
        )
        first = _signed_client(app, user_id)
        second = _signed_client(app, user_id)
        try:
            options = first.post("/api/auth/passkeys/options")
            authenticator = SoftwareAuthenticator()
            assert (
                first.post(
                    "/api/auth/passkeys",
                    json={
                        "challenge_id": options.json()["challenge_id"],
                        "name": "Fallback passkey",
                        "passkey": authenticator.register(
                            options.json(),
                            origin="https://localhost",
                        ),
                    },
                ).status_code
                == 201
            )
            reset = admin.post(f"/api/admin/users/{user_id}/reset")
            token = reset.json()["link"].removeprefix("/reset/")

            removed = first.delete("/api/auth/password")

            assert removed.status_code == 204
            assert first.get("/api/auth/me").status_code == 200
            assert second.get("/api/auth/me").status_code == 401
            assert admin.get(f"/api/auth/reset/{token}").status_code == 404
        finally:
            first.close()
            second.close()


def test_reset_duplicate_passkey_is_a_client_error(settings, tmp_path):
    from tests.auth.software_authenticator import SoftwareAuthenticator

    app = create_app(settings, web_dist=tmp_path / "dist")
    with _client(app) as admin:
        assert _setup(admin, app.state.setup_code).status_code == 201
        assert admin.post("/api/auth/confirm", json={"password": PASSWORD}).status_code == 204
        authenticator = SoftwareAuthenticator()
        existing_options = admin.post("/api/auth/passkeys/options")
        assert (
            admin.post(
                "/api/auth/passkeys",
                json={
                    "challenge_id": existing_options.json()["challenge_id"],
                    "name": "Existing credential",
                    "passkey": authenticator.register(
                        existing_options.json(),
                        origin="https://localhost",
                    ),
                },
            ).status_code
            == 201
        )
        user_id = app.state.directory.create_user(
            "duplicate-reset@example.test",
            "Duplicate Reset",
            "Duplicate-reset-secret-8472!",
        )
        reset = admin.post(f"/api/admin/users/{user_id}/reset")
        token = reset.json()["link"].removeprefix("/reset/")
        reset_options = admin.post(f"/api/auth/reset/{token}/passkey-options")

        refused = admin.post(
            f"/api/auth/reset/{token}",
            json={
                "challenge_id": reset_options.json()["challenge_id"],
                "passkey": authenticator.register(
                    reset_options.json(),
                    origin="https://localhost",
                ),
            },
        )
        reset_still_valid = admin.get(f"/api/auth/reset/{token}")

    assert refused.status_code == 409
    assert refused.json()["error"]["code"] == "passkey_taken"
    assert reset_still_valid.status_code == 200


def test_reset_passkey_options_do_not_disclose_email(settings, tmp_path):
    app = create_app(settings, web_dist=tmp_path / "dist")
    with _client(app) as admin:
        assert _setup(admin, app.state.setup_code).status_code == 201
        assert admin.post("/api/auth/confirm", json={"password": PASSWORD}).status_code == 204
        user_id = app.state.directory.create_user(
            "private-reset@example.test",
            "Private Reset",
            "Private-reset-secret-8472!",
        )
        reset = admin.post(f"/api/admin/users/{user_id}/reset")
        token = reset.json()["link"].removeprefix("/reset/")

        options = admin.post(f"/api/auth/reset/{token}/passkey-options")

    assert options.status_code == 200
    assert options.json()["user"]["name"] == "Duckets account"
    assert options.json()["user"]["displayName"] == "Duckets account"


def test_reset_challenge_is_bound_to_its_request_host(settings, tmp_path):
    from tests.auth.software_authenticator import SoftwareAuthenticator

    host_settings = settings.model_copy(update={"hosts": ["passkeys.example.test"]})
    app = create_app(host_settings, web_dist=tmp_path / "dist")
    with _client(app) as admin:
        assert _setup(admin, app.state.setup_code).status_code == 201
        assert admin.post("/api/auth/confirm", json={"password": PASSWORD}).status_code == 204
        user_id = app.state.directory.create_user(
            "moved-reset@example.test",
            "Moved Reset",
            "Moved-reset-secret-8472!",
        )
        reset = admin.post(f"/api/admin/users/{user_id}/reset")
        token = reset.json()["link"].removeprefix("/reset/")
        options = admin.post(f"/api/auth/reset/{token}/passkey-options")
        authenticator = SoftwareAuthenticator()

        refused = admin.post(
            f"/api/auth/reset/{token}",
            headers={"Host": "passkeys.example.test"},
            json={
                "challenge_id": options.json()["challenge_id"],
                "passkey": authenticator.register(
                    options.json(),
                    origin="https://localhost",
                ),
            },
        )

    assert refused.status_code == 401
    assert refused.json()["error"]["code"] == "passkey_failed"


def test_reset_decoder_error_is_a_safe_failure(settings, tmp_path):
    from tests.auth.software_authenticator import SoftwareAuthenticator

    app = create_app(settings, web_dist=tmp_path / "dist")
    with _client(app) as admin:
        assert _setup(admin, app.state.setup_code).status_code == 201
        assert admin.post("/api/auth/confirm", json={"password": PASSWORD}).status_code == 204
        user_id = app.state.directory.create_user(
            "invalid-reset@example.test",
            "Invalid Reset",
            "Invalid-reset-secret-8472!",
        )
        reset = admin.post(f"/api/admin/users/{user_id}/reset")
        token = reset.json()["link"].removeprefix("/reset/")
        options = admin.post(f"/api/auth/reset/{token}/passkey-options")
        authenticator = SoftwareAuthenticator()
        credential = authenticator.register(options.json(), origin="https://localhost")

        refused = admin.post(
            f"/api/auth/reset/{token}",
            json={
                "challenge_id": options.json()["challenge_id"],
                "passkey": _invalid_client_data(credential),
            },
        )

        assert refused.status_code == 401
        assert admin.get(f"/api/auth/reset/{token}").status_code == 200


def test_admin_invite_waits_for_household_creation(
    api_app,
    api_client,
    anon_client,
    admin_user_id,
    household_id,
    monkeypatch,
):
    from duckets.services import people_access as people_access_service

    invited = api_client.post(
        "/api/admin/invites",
        json={"email": "invite-race-target@example.test", "admin": True},
    )
    assert invited.status_code == 201
    token = invited.json()["link"].removeprefix("/invite/")
    create_reached = threading.Event()
    release_creation = threading.Event()
    lock_attempted = threading.Event()
    acceptance_started = threading.Event()
    acceptance_progress = threading.Event()
    original_create = api_app.state.households.create
    original_is_admin = people_access_service._is_admin

    def pause_before_create(name, fill):
        create_reached.set()
        assert release_creation.wait(5)
        return original_create(name, fill)

    def observe_first_check(*args, **kwargs):
        acceptance_started.set()
        acceptance_progress.set()
        return original_is_admin(*args, **kwargs)

    monkeypatch.setattr(api_app.state.households, "create", pause_before_create)
    creator = _signed_client(api_app, admin_user_id)
    observed_before_release = None
    creation_result = None
    acceptance_result = None
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            creation = pool.submit(
                creator.post,
                "/api/households",
                json={"name": "Creation before Admin invite"},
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
                        acceptance_progress.set()
                    return underlying_lock.acquire(*args, **kwargs)

                def release(self):
                    underlying_lock.release()

            monkeypatch.setattr(
                api_app.state.households,
                "_admin_changes_lock",
                ObservedLock(),
                raising=False,
            )
            monkeypatch.setattr(people_access_service, "_is_admin", observe_first_check)
            acceptance = pool.submit(
                anon_client.post,
                f"/api/auth/invite/{token}",
                json={
                    "display_name": "Invite Race Target",
                    "password": "Invite-race-secret-8472!",
                },
            )
            assert acceptance_progress.wait(5)
            observed_before_release = (
                lock_attempted.is_set(),
                acceptance_started.is_set(),
            )
            release_creation.set()
            creation_result = creation.result(timeout=5)
            acceptance_result = acceptance.result(timeout=5)
    finally:
        release_creation.set()
        creator.close()

    assert creation_result is not None and creation_result.status_code == 201
    assert acceptance_result is not None and acceptance_result.status_code == 201
    assert observed_before_release == (True, False)
    assert acceptance_started.is_set()
    target = api_app.state.directory.find("invite-race-target@example.test")
    assert target is not None and target.is_admin


@contextmanager
def _started(settings, tmp_path):
    """Duckets started on the same data: a restart forgets the waits, not the wrong tries."""
    app = create_app(settings, web_dist=tmp_path / "dist")
    with _client(app):
        yield app


def _wrong_tries(app, email="admin@example.test"):
    with app.state.directory.read() as connection:
        return connection.exec_driver_sql(
            "SELECT wrong_tries FROM user WHERE email = ?", (email,)
        ).scalar_one()


def _set_wrong_tries(app, person, count):
    with app.state.directory.transaction() as connection:
        connection.exec_driver_sql(
            "UPDATE user SET wrong_tries = ? WHERE id = ?", (count, person.user_id)
        )


def _try_code(app, ticket, code):
    return _browser(app).post("/api/auth/sign-in/code", json={"ticket": ticket, "code": code})


def _wrong_code(secret):
    return f"{(int(_code(secret)) + 500_000) % 1_000_000:06d}"


def _answer(response):
    return response.status_code, response.json(), dict(response.headers)


@pytest.mark.parametrize("with_code", [False, True])
def test_ten_wrong_tries_lock_the_password(settings, tmp_path, with_code):
    with _started(settings, tmp_path) as app:
        person = _person(app, password=PASSWORD)
        if with_code:
            secret, finish = _turn_on_code(person)
            assert finish().status_code == 204
        for _try in range(5):
            assert _try_password(app, person.email).status_code == 401
        assert _try_password(app, person.email).status_code == 429
        assert _wrong_tries(app) == 5

    with _started(settings, tmp_path) as app:
        for number in range(5):
            if with_code and number % 2:
                ticket = _need_code(_browser(app), person.email)
                refused = _try_code(app, ticket, _wrong_code(secret))
            else:
                refused = _try_password(app, person.email)
            assert refused.status_code == 401
        assert _wrong_tries(app) == 10

    with _started(settings, tmp_path) as app:
        right, right_rows = _new_rows(app, lambda: _try_password(app, person.email, PASSWORD))
        wrong, wrong_rows = _new_rows(app, lambda: _try_password(app, person.email))
        unknown = _try_password(app, "nobody@example.test", PASSWORD)

        assert _answer(right) == _answer(wrong) == _answer(unknown)
        assert right.status_code == 401
        assert right.json()["error"]["code"] == "sign_in_failed"
        assert right_rows == wrong_rows == [_refused(person, "password")]
        assert _wrong_tries(app) == 12

        # The wait comes at the same try as for a name nobody has.
        for name, left in ((person.email, 3), ("nobody@example.test", 4)):
            for _try in range(left):
                assert _try_password(app, name, PASSWORD).status_code == 401
            stopped = _try_password(app, name, PASSWORD)
            assert stopped.status_code == 429
            assert 295 <= int(stopped.headers["Retry-After"]) <= 300
        assert _wrong_tries(app) == 15


def test_a_passkey_signs_in_while_the_password_is_locked(settings, tmp_path):
    with _started(settings, tmp_path) as app:
        person = _person(app, password=PASSWORD)
        authenticator, add = _add_passkey(person)
        assert add().status_code == 201
        _set_wrong_tries(app, person, 10)

        assert _try_passkey(app, authenticator, origin=ORIGIN).status_code == 200

        assert _wrong_tries(app) == 10
        assert _try_password(app, person.email, PASSWORD).status_code == 401


@pytest.mark.parametrize(
    "refused",
    [
        "code_needed",
        "passkey",
        "current-password",
        "confirm-password",
        "confirm-passkey",
        "unknown-name",
        "no-password",
    ],
)
def test_what_does_not_count(api_app, refused):
    person = _person(api_app, password=PASSWORD)
    without = _person(api_app, "without@example.test")
    authenticator, add = _add_passkey(person)
    assert add().status_code == 201
    if refused == "code_needed":
        assert _turn_on_code(person)[1]().status_code == 204

    def confirm_with_passkey():
        options = person.post("/api/auth/confirm/options").json()
        passkey = authenticator.authenticate(options, origin="https://elsewhere.example.test")
        body = {"challenge_id": options["challenge_id"], "passkey": passkey}
        return person.post("/api/auth/confirm", json=body)

    wrong = "Not-the-password-4821!"
    act = {
        "code_needed": lambda: _try_password(api_app, person.email, PASSWORD),
        "passkey": lambda: _try_passkey(api_app, authenticator),
        "current-password": lambda: person.post(
            "/api/auth/password", json={"current": wrong, "new": NEW_PASSWORD}
        ),
        "confirm-password": lambda: person.post("/api/auth/confirm", json={"password": wrong}),
        "confirm-passkey": confirm_with_passkey,
        "unknown-name": lambda: _try_password(api_app, "nobody@example.test"),
        "no-password": lambda: _try_password(api_app, without.email),
    }[refused]
    answer, rows = _new_rows(api_app, act)

    assert answer.status_code == 401
    assert [row["outcome"] for row in rows] == ["refused"]
    assert _wrong_tries(api_app, person.email) == 0
    assert _wrong_tries(api_app, without.email) == 0


@pytest.mark.parametrize("how", ["password", "code", "passkey"])
def test_a_right_sign_in_starts_the_count_again(api_app, how):
    person = _person(api_app, password=PASSWORD)
    authenticator, add = _add_passkey(person)
    assert add().status_code == 201
    if how == "code":
        secret, finish = _turn_on_code(person)
        assert finish().status_code == 204
    _set_wrong_tries(api_app, person, 9)

    if how == "password":
        assert _try_password(api_app, person.email, PASSWORD).status_code == 200
    elif how == "passkey":
        assert _try_passkey(api_app, authenticator, origin=ORIGIN).status_code == 200
    else:
        ticket = _need_code(_browser(api_app), person.email)
        assert _wrong_tries(api_app) == 9  # The password alone isn't a sign-in yet.
        assert _try_code(api_app, ticket, _code(secret, later=30)).status_code == 200

    assert _wrong_tries(api_app) == (9 if how == "passkey" else 0)


def test_a_code_ticket_from_before_the_lock_is_refused(api_app):
    person = _person(api_app, password=PASSWORD)
    secret, finish = _turn_on_code(person)
    assert finish().status_code == 204
    _set_wrong_tries(api_app, person, 8)
    ticket = _need_code(_browser(api_app), person.email)
    wrong = _try_code(api_app, ticket, _wrong_code(secret))
    assert _try_password(api_app, person.email).status_code == 401
    assert _wrong_tries(api_app) == 10

    right, rows = _new_rows(api_app, lambda: _try_code(api_app, ticket, _code(secret, later=30)))

    assert _answer(right) == _answer(wrong)
    assert right.status_code == 401
    assert rows == [_refused(person, "code")]
    assert _wrong_tries(api_app) == 11


@pytest.mark.parametrize("method", ["password", "passkey"])
def test_a_reset_link_unlocks(settings, tmp_path, method):
    with _started(settings, tmp_path) as app:
        admin = _person(app)
        person = _person(app, "locked@example.test", password=PASSWORD)
        _set_wrong_tries(app, person, 5)
        for _try in range(5):
            assert _try_password(app, person.email).status_code == 401
        assert _wrong_tries(app, person.email) == 10
        assert person.get("/api/auth/me").status_code == 200  # Signed in already, and still is.

        path = _reset_path(admin, person)
        assert _wrong_tries(app, person.email) == 10  # Only using the link unlocks.
        if method == "password":
            body = {"password": NEW_PASSWORD}
        else:
            options = _browser(app).post(f"{path}/passkey-options").json()
            body = {
                "challenge_id": options["challenge_id"],
                "passkey": SoftwareAuthenticator().register(options, origin=ORIGIN),
            }
        chosen = _browser(app)
        assert chosen.post(path, json=body).status_code == 200
        assert _wrong_tries(app, person.email) == 0
        if method == "passkey":
            [session] = app.state.sessions.list(person.user_id)
            app.state.sessions.confirm(session.id, datetime.now(UTC))
            added = chosen.post("/api/auth/password", json={"new": NEW_PASSWORD})
            assert added.status_code == 200

    with _started(settings, tmp_path) as app:  # Without the wait for that name.
        assert _try_password(app, person.email, NEW_PASSWORD).status_code == 200


@pytest.mark.parametrize("change", ["changed", "removed-and-added"])
def test_changing_the_password_does_not_unlock(api_app, change):
    person = _person(api_app, password=PASSWORD)
    assert _add_passkey(person)[1]().status_code == 201
    _set_wrong_tries(api_app, person, 10)
    if change == "changed":
        body = {"current": PASSWORD, "new": NEW_PASSWORD}
    else:
        assert person.delete("/api/auth/password").status_code == 204
        body = {"new": NEW_PASSWORD}
    assert person.post("/api/auth/password", json=body).status_code == 200

    assert _try_password(api_app, person.email, NEW_PASSWORD).status_code == 401
    assert _wrong_tries(api_app) == 11
