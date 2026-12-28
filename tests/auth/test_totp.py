import base64
import hashlib
import hmac
import logging
import struct
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from duckets.app import create_app
from duckets.auth.directory import DatabaseBusy

REQUEST_HEADERS = {"X-Duckets-Request": "1"}
PASSWORD = "A-very-uncommon-secret-57391!"


def _client(app) -> TestClient:
    return TestClient(
        app,
        base_url="https://localhost",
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
            how="password",
            address="127.0.0.1",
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


def test_code_session_busy_preserves_the_step_and_ticket(settings, tmp_path, monkeypatch):
    app = create_app(settings, web_dist=tmp_path / "dist")
    with _client(app) as client:
        _setup(client, app.state.setup_code)
        assert client.post("/api/auth/confirm", json={"password": PASSWORD}).status_code == 204
        started = client.post("/api/auth/totp/start")
        secret = started.json()["secret"]
        current = datetime.now(UTC)
        assert (
            client.post("/api/auth/totp/finish", json={"code": _code(secret, current)}).status_code
            == 204
        )
        client.post("/api/auth/sign-out")
        ticket = client.post(
            "/api/auth/sign-in",
            json={"email": "admin@example.test", "password": PASSWORD},
        ).json()["ticket"]
        original_insert = app.state.sessions._insert_session
        failed = False

        def busy_once(*args, **kwargs):
            nonlocal failed
            if not failed:
                failed = True
                raise DatabaseBusy()
            return original_insert(*args, **kwargs)

        monkeypatch.setattr(app.state.sessions, "_insert_session", busy_once)
        body = {
            "ticket": ticket,
            "code": _code(secret, datetime.now(UTC) + timedelta(seconds=30)),
        }

        first = client.post("/api/auth/sign-in/code", json=body)
        second = client.post("/api/auth/sign-in/code", json=body)

    assert first.status_code == 503
    assert second.status_code == 200


def test_ticket_attempt_budget_is_serialized(settings, tmp_path, monkeypatch):
    app = create_app(settings, web_dist=tmp_path / "dist")
    with _client(app) as client:
        _setup(client, app.state.setup_code)
        assert client.post("/api/auth/confirm", json={"password": PASSWORD}).status_code == 204
        started = client.post("/api/auth/totp/start")
        secret = started.json()["secret"]
        assert (
            client.post(
                "/api/auth/totp/finish",
                json={"code": _code(secret, datetime.now(UTC))},
            ).status_code
            == 204
        )
        client.post("/api/auth/sign-out")
        ticket = client.post(
            "/api/auth/sign-in",
            json={"email": "admin@example.test", "password": PASSWORD},
        ).json()["ticket"]
        evaluated = 0
        evaluated_lock = threading.Lock()
        release = threading.Event()
        one_started = threading.Event()

        def hold_then_refuse(_secret, _code, now, last_step):
            nonlocal evaluated
            with evaluated_lock:
                evaluated += 1
                if evaluated >= 1:
                    one_started.set()
            assert release.wait(5)
            return None

        monkeypatch.setattr("duckets.auth.sessions.totp.verify", hold_then_refuse)
        body = {"ticket": ticket, "code": "000000"}
        attempt_clients = [
            TestClient(
                app,
                base_url="https://localhost",
                headers=REQUEST_HEADERS,
                client=(f"127.0.0.{address}", 50000),
            )
            for address in range(2, 12)
        ]
        with ThreadPoolExecutor(max_workers=10) as pool:
            try:
                pending = [
                    pool.submit(attempt_client.post, "/api/auth/sign-in/code", json=body)
                    for attempt_client in attempt_clients
                ]
                assert one_started.wait(5)
                time.sleep(0.1)
                release.set()
                responses = [future.result(timeout=5) for future in pending]
            finally:
                for attempt_client in attempt_clients:
                    attempt_client.close()

    assert evaluated == 1
    assert all(response.status_code == 401 for response in responses)


def test_ticket_claim_keeps_losing_correct_code_valid(settings, tmp_path, monkeypatch):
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
            client.post(
                "/api/auth/totp/finish",
                json={"code": _code(secret, clock[0])},
            ).status_code
            == 204
        )
        client.post("/api/auth/sign-out")
        clock[0] += timedelta(seconds=90)
        ticket = client.post(
            "/api/auth/sign-in",
            json={"email": "admin@example.test", "password": PASSWORD},
        ).json()["ticket"]
        previous_code = _code(secret, clock[0] - timedelta(seconds=30))
        current_code = _code(secret, clock[0])
        original_start = app.state.sessions.start_code
        first_entered = threading.Event()
        second_entered = threading.Event()
        release_first = threading.Event()
        release_second = threading.Event()

        def coordinate_start(admitted, code, *args, **kwargs):
            if code == previous_code:
                first_entered.set()
                assert release_first.wait(5)
            elif code == current_code:
                second_entered.set()
                assert release_second.wait(5)
            return original_start(admitted, code, *args, **kwargs)

        monkeypatch.setattr(app.state.sessions, "start_code", coordinate_start)
        with ThreadPoolExecutor(max_workers=2) as pool:
            first_future = pool.submit(
                client.post,
                "/api/auth/sign-in/code",
                json={"ticket": ticket, "code": previous_code},
            )
            assert first_entered.wait(5)
            second_future = pool.submit(
                client.post,
                "/api/auth/sign-in/code",
                json={"ticket": ticket, "code": current_code},
            )
            second_entered.wait(0.2)
            release_first.set()
            first = first_future.result(timeout=5)
            release_second.set()
            second = second_future.result(timeout=5)

        user = app.state.directory.find("admin@example.test")
        assert user is not None
        assert first.status_code == 200
        assert second.status_code == 401
        assert len(app.state.sessions.list(user.id)) == 1

        retry_ticket = client.post(
            "/api/auth/sign-in",
            json={"email": "admin@example.test", "password": PASSWORD},
        ).json()["ticket"]
        retry = client.post(
            "/api/auth/sign-in/code",
            json={"ticket": retry_ticket, "code": current_code},
        )

    assert retry.status_code == 200


def test_committed_code_session_survives_ticket_settlement_fault(
    settings,
    tmp_path,
    monkeypatch,
    caplog,
):
    from duckets.auth import totp
    from duckets.auth.passkeys import ceremonies

    clock = [datetime(2026, 12, 20, 12, 0, tzinfo=UTC)]
    monkeypatch.setattr(totp, "now", lambda: clock[0])
    app = create_app(settings, web_dist=tmp_path / "dist")
    with _client(app) as client:
        _setup(client, app.state.setup_code)
        assert client.post("/api/auth/confirm", json={"password": PASSWORD}).status_code == 204
        started = client.post("/api/auth/totp/start")
        secret = started.json()["secret"]
        assert (
            client.post(
                "/api/auth/totp/finish",
                json={"code": _code(secret, clock[0])},
            ).status_code
            == 204
        )
        client.post("/api/auth/sign-out")
        clock[0] += timedelta(seconds=30)
        ticket = client.post(
            "/api/auth/sign-in",
            json={"email": "admin@example.test", "password": PASSWORD},
        ).json()["ticket"]

        def fail_before_removal(_ticket_id):
            raise RuntimeError("synthetic settlement failure")

        monkeypatch.setattr(ceremonies, "settle_ticket", fail_before_removal)
        with caplog.at_level(logging.ERROR):
            finished = client.post(
                "/api/auth/sign-in/code",
                json={"ticket": ticket, "code": _code(secret, clock[0])},
            )

        assert finished.status_code == 200
        assert finished.cookies.get("duckets_session") is not None
        assert client.get("/api/auth/me").status_code == 200
        clock[0] += timedelta(seconds=30)
        assert (
            client.post(
                "/api/auth/sign-in/code",
                json={"ticket": ticket, "code": _code(secret, clock[0])},
            ).status_code
            == 401
        )

    assert "synthetic settlement failure" not in caplog.text
    assert "RuntimeError" in caplog.text


def test_expired_idle_ticket_does_not_release_an_active_reservation(monkeypatch):
    from duckets.auth.passkeys import CeremonyStore

    clock = [datetime(2026, 12, 20, 12, 0, tzinfo=UTC)]
    monkeypatch.setattr("duckets.auth.passkeys.now", lambda: clock[0])
    store = CeremonyStore()
    first = store.create_ticket(
        user_id="0123456789abcdef",
        email="admin@example.test",
        expected_password_hash="synthetic-hash",
    )
    store.create_ticket(
        user_id="0123456789abcdef",
        email="admin@example.test",
        expected_password_hash="synthetic-hash",
    )
    assert store.admit_ticket(first) is not None
    clock[0] += timedelta(minutes=5, microseconds=1)
    third = store.create_ticket(
        user_id="0123456789abcdef",
        email="admin@example.test",
        expected_password_hash="synthetic-hash",
    )

    assert store.admit_ticket(third) is None
    store.release_ticket(first)
    assert store.admit_ticket(third) is not None
    store.release_ticket(third)


def test_failed_ticket_stays_reserved_until_cleanup(settings, tmp_path, monkeypatch):
    from duckets.auth import totp
    from duckets.auth.passkeys import ceremonies

    clock = [datetime(2026, 12, 20, 12, 0, tzinfo=UTC)]
    monkeypatch.setattr(totp, "now", lambda: clock[0])
    app = create_app(settings, web_dist=tmp_path / "dist")
    with _client(app) as client:
        _setup(client, app.state.setup_code)
        assert client.post("/api/auth/confirm", json={"password": PASSWORD}).status_code == 204
        started = client.post("/api/auth/totp/start")
        secret = started.json()["secret"]
        assert (
            client.post(
                "/api/auth/totp/finish",
                json={"code": _code(secret, clock[0])},
            ).status_code
            == 204
        )
        client.post("/api/auth/sign-out")
        clock[0] += timedelta(seconds=30)
        tickets = [
            client.post(
                "/api/auth/sign-in",
                json={"email": "admin@example.test", "password": PASSWORD},
            ).json()["ticket"]
            for _number in range(2)
        ]
        unrelated = ceremonies.create_ticket(
            user_id="fedcba9876543210",
            email="other@example.test",
            expected_password_hash="synthetic-hash",
        )
        original_release = ceremonies.release_ticket
        cleanup_started = threading.Event()
        allow_cleanup = threading.Event()

        def pause_before_cleanup(ticket_id):
            if ticket_id == tickets[0]:
                cleanup_started.set()
                assert allow_cleanup.wait(5)
            original_release(ticket_id)

        monkeypatch.setattr(ceremonies, "release_ticket", pause_before_cleanup)
        eligible_codes = {
            _code(secret, clock[0] + timedelta(seconds=offset)) for offset in (-30, 0, 30)
        }
        wrong_code = next(
            code
            for code in (f"{candidate:06d}" for candidate in range(4))
            if code not in eligible_codes
        )
        body = {"ticket": tickets[0], "code": wrong_code}
        with ThreadPoolExecutor(max_workers=1) as pool:
            refused_future = pool.submit(client.post, "/api/auth/sign-in/code", json=body)
            assert cleanup_started.wait(5)
            sibling_admitted = ceremonies.admit_ticket(tickets[1])
            if sibling_admitted is not None:
                original_release(tickets[1])
            same_ticket_admitted = ceremonies.admit_ticket(tickets[0])
            if same_ticket_admitted is not None:
                original_release(tickets[0])
            unrelated_admitted = ceremonies.admit_ticket(unrelated)
            if unrelated_admitted is not None:
                original_release(unrelated)
            allow_cleanup.set()
            refused = refused_future.result(timeout=5)

        sibling_after_cleanup = ceremonies.admit_ticket(tickets[1])
        if sibling_after_cleanup is not None:
            original_release(tickets[1])

    assert refused.status_code == 401
    assert same_ticket_admitted is None
    assert sibling_admitted is None
    assert unrelated_admitted is not None
    assert ceremonies.read_ticket(tickets[1]).failures == 0
    assert sibling_after_cleanup is not None


def test_ticket_failures_keep_reservation_until_fifth_cleanup(monkeypatch):
    from duckets.auth.passkeys import CeremonyStore

    store = CeremonyStore()
    first = store.create_ticket(
        user_id="0123456789abcdef",
        email="admin@example.test",
        expected_password_hash="synthetic-hash",
    )
    sibling = store.create_ticket(
        user_id="0123456789abcdef",
        email="admin@example.test",
        expected_password_hash="synthetic-hash",
    )
    third = store.create_ticket(
        user_id="0123456789abcdef",
        email="admin@example.test",
        expected_password_hash="synthetic-hash",
    )

    for _failure in range(4):
        assert store.admit_ticket(first) is not None
        assert store.failed_ticket(first) is False
        assert store.admit_ticket(sibling) is None
        pending = store.read_ticket(sibling)
        assert pending is not None
        assert pending.failures == 0
        store.release_ticket(first)

    assert store.admit_ticket(first) is not None
    assert store.failed_ticket(first) is True
    assert store.read_ticket(first) is None
    assert store.admit_ticket(sibling) is not None
    store.release_ticket(first)
    assert store.admit_ticket(third) is None
    store.release_ticket(sibling)
    assert store.admit_ticket(third) is not None
    store.release_ticket(third)


def test_expired_failed_ticket_stays_reserved_until_cleanup(monkeypatch):
    from duckets.auth.passkeys import CeremonyStore

    clock = [datetime(2026, 12, 20, 12, 0, tzinfo=UTC)]
    monkeypatch.setattr("duckets.auth.passkeys.now", lambda: clock[0])
    store = CeremonyStore()
    first = store.create_ticket(
        user_id="0123456789abcdef",
        email="admin@example.test",
        expected_password_hash="synthetic-hash",
    )
    assert store.admit_ticket(first) is not None
    assert store.failed_ticket(first) is False
    clock[0] += timedelta(minutes=5, microseconds=1)
    sibling = store.create_ticket(
        user_id="0123456789abcdef",
        email="admin@example.test",
        expected_password_hash="synthetic-hash",
    )

    assert store.admit_ticket(sibling) is None
    store.release_ticket(first)
    assert store.admit_ticket(sibling) is not None
    store.release_ticket(sibling)


def test_retryable_failed_ticket_prevents_capacity_eviction(monkeypatch):
    from duckets.auth.passkeys import CeremonyStore, CeremonyStoreFull

    store = CeremonyStore(limit=1)
    first = store.create_ticket(
        user_id="0123456789abcdef",
        email="admin@example.test",
        expected_password_hash="synthetic-hash",
    )
    assert store.admit_ticket(first) is not None
    assert store.failed_ticket(first) is False

    with pytest.raises(CeremonyStoreFull):
        store.create_ticket(
            user_id="fedcba9876543210",
            email="other@example.test",
            expected_password_hash="synthetic-hash",
        )

    store.release_ticket(first)
    sibling = store.create_ticket(
        user_id="fedcba9876543210",
        email="other@example.test",
        expected_password_hash="synthetic-hash",
    )
    assert store.admit_ticket(sibling) is not None
    store.release_ticket(sibling)


def test_two_tickets_share_one_account_verification_reservation(
    settings,
    tmp_path,
    monkeypatch,
):
    from duckets.auth import totp
    from duckets.auth.passkeys import ceremonies

    clock = [datetime(2026, 12, 20, 12, 0, tzinfo=UTC)]
    monkeypatch.setattr(totp, "now", lambda: clock[0])
    app = create_app(settings, web_dist=tmp_path / "dist")
    with _client(app) as client:
        _setup(client, app.state.setup_code)
        assert client.post("/api/auth/confirm", json={"password": PASSWORD}).status_code == 204
        started = client.post("/api/auth/totp/start")
        secret = started.json()["secret"]
        assert (
            client.post(
                "/api/auth/totp/finish",
                json={"code": _code(secret, clock[0])},
            ).status_code
            == 204
        )
        client.post("/api/auth/sign-out")
        clock[0] += timedelta(seconds=30)
        tickets = [
            client.post(
                "/api/auth/sign-in",
                json={"email": "admin@example.test", "password": PASSWORD},
            ).json()["ticket"]
            for _number in range(2)
        ]
        original_start = app.state.sessions.start_code
        entered = threading.Event()
        release = threading.Event()
        start_lock = threading.Lock()
        starts = 0

        def coordinate(admitted, code, *args, **kwargs):
            nonlocal starts
            with start_lock:
                starts += 1
                first = starts == 1
            if first:
                entered.set()
                assert release.wait(5)
            return original_start(admitted, code, *args, **kwargs)

        monkeypatch.setattr(app.state.sessions, "start_code", coordinate)
        charges = []
        original_failed = app.state.sign_in_limiter.failed

        def record_failed(*args, **kwargs):
            charges.append(args)
            return original_failed(*args, **kwargs)

        monkeypatch.setattr(app.state.sign_in_limiter, "failed", record_failed)
        body = {"code": _wrong_code(_code(secret, clock[0]))}
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(
                client.post,
                "/api/auth/sign-in/code",
                json={"ticket": tickets[0], **body},
            )
            assert entered.wait(5)
            second = pool.submit(
                client.post,
                "/api/auth/sign-in/code",
                json={"ticket": tickets[1], **body},
            )
            second_response = second.result(timeout=5)
            release.set()
            first_response = first.result(timeout=5)

        assert first_response.status_code == 401
        assert second_response.status_code == 401
        assert starts == 1
        assert len(charges) == 1
        for ticket in tickets:
            assert ceremonies.admit_ticket(ticket) is not None
            ceremonies.release_ticket(ticket)


def test_code_ticket_rechecks_limiter_after_admission(settings, tmp_path, monkeypatch):
    from duckets.auth import totp
    from duckets.auth.limits import TooManyAttempts
    from duckets.auth.passkeys import ceremonies

    clock = [datetime(2026, 12, 20, 12, 0, tzinfo=UTC)]
    monkeypatch.setattr(totp, "now", lambda: clock[0])
    app = create_app(settings, web_dist=tmp_path / "dist")
    with _client(app) as client:
        _setup(client, app.state.setup_code)
        assert client.post("/api/auth/confirm", json={"password": PASSWORD}).status_code == 204
        started = client.post("/api/auth/totp/start")
        secret = started.json()["secret"]
        assert (
            client.post(
                "/api/auth/totp/finish",
                json={"code": _code(secret, clock[0])},
            ).status_code
            == 204
        )
        client.post("/api/auth/sign-out")
        clock[0] += timedelta(seconds=30)
        ticket = client.post(
            "/api/auth/sign-in",
            json={"email": "admin@example.test", "password": PASSWORD},
        ).json()["ticket"]
        original_check = app.state.sign_in_limiter.check
        checks = 0

        def admit_then_refuse(*args, **kwargs):
            nonlocal checks
            checks += 1
            if checks == 2:
                raise TooManyAttempts(37)
            return original_check(*args, **kwargs)

        monkeypatch.setattr(app.state.sign_in_limiter, "check", admit_then_refuse)
        refused = client.post(
            "/api/auth/sign-in/code",
            json={"ticket": ticket, "code": _code(secret, clock[0])},
        )

        assert refused.status_code == 429
        assert refused.headers["Retry-After"] == "37"
        assert ceremonies.admit_ticket(ticket) is not None
        ceremonies.release_ticket(ticket)


def test_pending_totp_secret_expires_after_ten_minutes(settings, tmp_path, monkeypatch):
    from duckets.auth import totp

    clock = [datetime(2026, 12, 20, 12, 0, tzinfo=UTC)]
    monkeypatch.setattr(totp, "now", lambda: clock[0])
    app = create_app(settings, web_dist=tmp_path / "dist")
    with _client(app) as client:
        _setup(client, app.state.setup_code)
        assert client.post("/api/auth/confirm", json={"password": PASSWORD}).status_code == 204
        started = client.post("/api/auth/totp/start")
        secret = started.json()["secret"]
        clock[0] += timedelta(minutes=10, microseconds=1)

        expired = client.post(
            "/api/auth/totp/finish",
            json={"code": _code(secret, clock[0])},
        )
        pending = app.state.directory.pending_totp_secret(
            app.state.directory.find("admin@example.test").id
        )

    assert expired.status_code == 401
    assert pending is None


def test_pending_totp_secret_is_expired_without_write_on_read(settings, tmp_path, monkeypatch):
    from duckets.auth import totp

    clock = [datetime(2026, 12, 20, 12, 0, tzinfo=UTC)]
    monkeypatch.setattr(totp, "now", lambda: clock[0])
    app = create_app(settings, web_dist=tmp_path / "dist")
    with _client(app) as client:
        _setup(client, app.state.setup_code)
        assert client.post("/api/auth/confirm", json={"password": PASSWORD}).status_code == 204
        assert client.post("/api/auth/totp/start").status_code == 200
        user = app.state.directory.find("admin@example.test")
        assert user is not None
        clock[0] += timedelta(minutes=10, microseconds=1)

        pending = app.state.directory.pending_totp_secret(user.id)
        with app.state.directory.read() as connection:
            stored = connection.exec_driver_sql(
                "SELECT secret FROM totp_pending WHERE user_id = ?",
                (user.id,),
            ).scalar_one_or_none()

    assert pending is None
    assert stored is not None


def test_me_reads_totp_state_while_an_install_writer_is_held(settings, tmp_path):
    from tests.conftest import connect_accounts

    app = create_app(settings, web_dist=tmp_path / "dist")
    with _client(app) as client:
        _setup(client, app.state.setup_code)
        assert client.post("/api/auth/confirm", json={"password": PASSWORD}).status_code == 204
        with connect_accounts(settings, isolation_level=None) as database:
            database.execute("BEGIN IMMEDIATE")
            with ThreadPoolExecutor(max_workers=1) as pool:
                pending = pool.submit(client.get, "/api/auth/me")
                try:
                    response = pending.result(timeout=0.5)
                except TimeoutError:
                    response = None
                finally:
                    database.execute("ROLLBACK")

    assert response is not None
    assert response.status_code == 200


def test_code_needed_commits_expired_pending_cleanup(settings, tmp_path, monkeypatch):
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
            client.post(
                "/api/auth/totp/finish",
                json={"code": _code(secret, clock[0])},
            ).status_code
            == 204
        )
        assert client.post("/api/auth/totp/start").status_code == 200
        client.post("/api/auth/sign-out")
        clock[0] += timedelta(minutes=10, microseconds=1)

        refused = client.post(
            "/api/auth/sign-in",
            json={"email": "admin@example.test", "password": PASSWORD},
        )
        with app.state.directory.read() as connection:
            pending = connection.exec_driver_sql(
                "SELECT secret FROM totp_pending"
            ).scalar_one_or_none()

    assert refused.status_code == 401
    assert refused.json()["error"]["code"] == "code_needed"
    assert pending is None


def test_totp_start_rechecks_a_revoked_session_inside_the_write(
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
        current = app.state.sessions.list(user.id)[0]
        original_transaction = app.state.directory._transaction
        revoked = False

        @contextmanager
        def revoke_before_write():
            nonlocal revoked
            if not revoked:
                revoked = True
                with original_transaction() as connection:
                    connection.exec_driver_sql(
                        "DELETE FROM session WHERE id = ?",
                        (current.id,),
                    )
            with original_transaction() as connection:
                yield connection

        monkeypatch.setattr(app.state.directory, "_transaction", revoke_before_write)
        refused = client.post("/api/auth/totp/start")
        with original_transaction() as connection:
            pending = connection.exec_driver_sql(
                "SELECT secret FROM totp_pending WHERE user_id = ?",
                (user.id,),
            ).scalar_one_or_none()

    assert refused.status_code == 401
    assert refused.json()["error"]["code"] == "signed_out"
    assert pending is None


def test_totp_start_reads_expiry_after_waiting_for_the_writer(
    settings,
    tmp_path,
    monkeypatch,
):
    from duckets.api import access
    from duckets.auth import sessions, totp

    clock = [datetime(2026, 12, 20, 12, 0, tzinfo=UTC)]
    monkeypatch.setattr(totp, "now", lambda: clock[0])

    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock[0].astimezone(tz) if tz is not None else clock[0].replace(tzinfo=None)

    monkeypatch.setattr(sessions, "datetime", FrozenDateTime)
    monkeypatch.setattr(access, "datetime", FrozenDateTime)
    app = create_app(settings, web_dist=tmp_path / "dist")
    with _client(app) as client:
        _setup(client, app.state.setup_code)
        user = app.state.directory.find("admin@example.test")
        assert user is not None
        current = app.state.sessions.list(user.id)[0]
        app.state.sessions.confirm(current.id, clock[0])
        original_transaction = app.state.directory._transaction
        entered = threading.Event()
        release = threading.Event()

        @contextmanager
        def wait_before_write():
            entered.set()
            assert release.wait(5)
            with original_transaction() as connection:
                yield connection

        monkeypatch.setattr(app.state.directory, "_transaction", wait_before_write)
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(client.post, "/api/auth/totp/start")
            assert entered.wait(5)
            clock[0] += timedelta(minutes=31)
            release.set()
            refused = pending.result(timeout=5)
        with original_transaction() as connection:
            stored = connection.exec_driver_sql(
                "SELECT secret FROM totp_pending WHERE user_id = ?",
                (user.id,),
            ).scalar_one_or_none()

    assert refused.status_code == 401
    assert refused.json()["error"]["code"] == "signed_out"
    assert stored is None


def test_pending_totp_secret_is_discarded_on_restart(settings, tmp_path, monkeypatch):
    from duckets.auth import totp

    clock = [datetime(2026, 12, 20, 12, 0, tzinfo=UTC)]
    monkeypatch.setattr(totp, "now", lambda: clock[0])
    app = create_app(settings, web_dist=tmp_path / "dist")
    with _client(app) as client:
        _setup(client, app.state.setup_code)
        assert client.post("/api/auth/confirm", json={"password": PASSWORD}).status_code == 204
        user = app.state.directory.find("admin@example.test")
        assert user is not None
        assert client.post("/api/auth/totp/start").status_code == 200
        clock[0] += timedelta(minutes=10, microseconds=1)

    restarted = create_app(settings, web_dist=tmp_path / "restarted-dist")
    with _client(restarted):
        with restarted.state.directory.read() as connection:
            pending = connection.exec_driver_sql(
                "SELECT secret FROM totp_pending WHERE user_id = ?",
                (user.id,),
            ).scalar_one_or_none()

    assert pending is None


def test_pending_totp_expiry_uses_time_after_writer_wait(settings, tmp_path, monkeypatch):
    from duckets.auth import directory, totp

    clock = [datetime(2026, 12, 20, 12, 0, tzinfo=UTC)]
    monkeypatch.setattr(totp, "now", lambda: clock[0])

    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock[0].astimezone(tz) if tz is not None else clock[0].replace(tzinfo=None)

    monkeypatch.setattr(directory, "datetime", FrozenDateTime)
    app = create_app(settings, web_dist=tmp_path / "dist")
    with _client(app) as client:
        _setup(client, app.state.setup_code)
        assert client.post("/api/auth/confirm", json={"password": PASSWORD}).status_code == 204
        started = client.post("/api/auth/totp/start")
        secret = started.json()["secret"]
        clock[0] += timedelta(minutes=9, seconds=59)
        code = _code(secret, clock[0])
        entered = threading.Event()
        release = threading.Event()
        original_transaction = app.state.directory._transaction

        @contextmanager
        def delayed_transaction():
            entered.set()
            assert release.wait(5)
            with original_transaction() as connection:
                yield connection

        monkeypatch.setattr(app.state.directory, "_transaction", delayed_transaction)
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(
                client.post,
                "/api/auth/totp/finish",
                json={"code": code},
            )
            assert entered.wait(5)
            clock[0] += timedelta(seconds=2)
            release.set()
            refused = pending.result(timeout=5)

    assert refused.status_code == 401


def test_changing_totp_revokes_other_sessions(settings, tmp_path):
    app = create_app(settings, web_dist=tmp_path / "dist")
    with _client(app) as first, _client(app) as second:
        _setup(first, app.state.setup_code)
        assert first.post("/api/auth/confirm", json={"password": PASSWORD}).status_code == 204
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
        started = first.post("/api/auth/totp/start")
        secret = started.json()["secret"]

        finished = first.post(
            "/api/auth/totp/finish",
            json={"code": _code(secret, datetime.now(UTC))},
        )

        assert finished.status_code == 204
        assert second.get("/api/auth/me").status_code == 401
        assert first.get("/api/auth/me").status_code == 200


def test_removing_totp_revokes_other_sessions(settings, tmp_path):
    app = create_app(settings, web_dist=tmp_path / "dist")
    with _client(app) as first, _client(app) as second:
        _setup(first, app.state.setup_code)
        assert first.post("/api/auth/confirm", json={"password": PASSWORD}).status_code == 204
        user = app.state.directory.find("admin@example.test")
        assert user is not None
        started = first.post("/api/auth/totp/start")
        secret = started.json()["secret"]
        assert (
            first.post(
                "/api/auth/totp/finish",
                json={"code": _code(secret, datetime.now(UTC))},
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

        removed = first.delete("/api/auth/totp")

        assert removed.status_code == 204
        assert second.get("/api/auth/me").status_code == 401
        assert first.get("/api/auth/me").status_code == 200


def test_removing_only_a_pending_totp_secret_keeps_other_sessions(settings, tmp_path):
    app = create_app(settings, web_dist=tmp_path / "dist")
    with _client(app) as first, _client(app) as second:
        _setup(first, app.state.setup_code)
        assert first.post("/api/auth/confirm", json={"password": PASSWORD}).status_code == 204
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
        assert first.post("/api/auth/totp/start").status_code == 200

        removed = first.delete("/api/auth/totp")

        assert removed.status_code == 204
        assert second.get("/api/auth/me").status_code == 200
        assert first.get("/api/auth/me").status_code == 200


def test_pending_totp_deletion_rechecks_a_revoked_session(settings, tmp_path, monkeypatch):
    app = create_app(settings, web_dist=tmp_path / "dist")
    with _client(app) as client:
        _setup(client, app.state.setup_code)
        assert client.post("/api/auth/confirm", json={"password": PASSWORD}).status_code == 204
        assert client.post("/api/auth/totp/start").status_code == 200
        user = app.state.directory.find("admin@example.test")
        assert user is not None
        current = app.state.sessions.list(user.id)[0]
        original_transaction = app.state.directory._transaction
        revoked = False

        @contextmanager
        def revoke_before_write():
            nonlocal revoked
            if not revoked:
                revoked = True
                with original_transaction() as connection:
                    connection.exec_driver_sql(
                        "DELETE FROM session WHERE id = ?",
                        (current.id,),
                    )
            with original_transaction() as connection:
                yield connection

        monkeypatch.setattr(app.state.directory, "_transaction", revoke_before_write)
        refused = client.delete("/api/auth/totp")
        with original_transaction() as connection:
            pending = connection.exec_driver_sql(
                "SELECT secret FROM totp_pending WHERE user_id = ?",
                (user.id,),
            ).scalar_one_or_none()

    assert refused.status_code == 401
    assert refused.json()["error"]["code"] == "signed_out"
    assert pending is not None
