import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeoutError
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Annotated

from fastapi import Depends, Request
from fastapi.testclient import TestClient
from httpx2 import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.orm import Session

from duckets.api import deps
from duckets.api.limits import MAX_UPLOAD_BYTES, SNAPSHOT_PATH, BodyLimitMiddleware
from duckets.services import people_access as people_access_service

BODY_LIMIT = 1_048_576
DbSession = Annotated[Session, Depends(deps.get_session)]


def test_body_over_limit_refused_without_reading(
    api_app,
    api_client,
    household_id,
    monkeypatch,
):
    household = api_app.state.households.open(household_id)
    monkeypatch.setattr(deps, "WRITE_WAIT_SECONDS", 0.05, raising=False)
    calls = []

    def write(_session: DbSession):
        calls.append("handled")
        return {"ok": True}

    api_app.add_api_route(
        "/api/households/{household_id}/test/body-limit",
        write,
        methods=["POST"],
    )

    with household.writing():
        response = api_client.post(
            f"/api/households/{household_id}/test/body-limit",
            content=b"x" * (BODY_LIMIT + 1),
        )

    assert response.status_code == 413
    assert response.json()["error"]["code"] == "body_too_large"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert calls == []


def test_declared_body_limit_refused_before_receive():
    received = []
    sent = []

    async def receive():
        raise AssertionError("The declared over-limit body was read")

    async def send(message):
        sent.append(message)

    async def handler(_scope, _receive, _send):
        raise AssertionError("The declared over-limit handler ran")

    async def request():
        scope = {
            "type": "http",
            "method": "POST",
            "scheme": "https",
            "path": "/api/test/body",
            "query_string": b"",
            "headers": [(b"content-length", str(2 * BODY_LIMIT).encode())],
            "client": ("127.0.0.1", 50000),
        }
        middleware = BodyLimitMiddleware(handler, default=BODY_LIMIT, uploads={})
        await middleware(scope, receive, send)

    asyncio.run(request())
    assert sent[0]["status"] == 413
    headers = dict(sent[0]["headers"])
    assert headers[b"connection"] == b"close"
    assert received == []


def test_snapshot_session_lookup_runs_off_event_loop(monkeypatch):
    lookup_threads = []
    event_loop_threads = []
    sent = []

    def lookup(_scope):
        lookup_threads.append(threading.get_ident())
        return True

    async def receive():
        return {"type": "http.request", "body": b"{}", "more_body": False}

    async def send(message):
        sent.append(message)

    async def handler(_scope, forwarded, sender):
        await forwarded()
        await sender({"type": "http.response.start", "status": 204, "headers": []})
        await sender({"type": "http.response.body", "body": b""})

    async def request():
        event_loop_threads.append(threading.get_ident())
        scope = {
            "type": "http",
            "method": "POST",
            "scheme": "https",
            "path": "/api/households/0123456789abcdef/imports/snapshot",
            "query_string": b"",
            "headers": [(b"content-length", str(BODY_LIMIT + 1).encode())],
            "client": ("127.0.0.1", 50000),
        }
        middleware = BodyLimitMiddleware(
            handler,
            default=BODY_LIMIT,
            uploads={SNAPSHOT_PATH: MAX_UPLOAD_BYTES},
        )
        await middleware(scope, receive, send)

    monkeypatch.setattr("duckets.api.limits._has_live_session", lookup)
    asyncio.run(request())

    assert sent[0]["status"] == 204
    assert lookup_threads
    assert lookup_threads[0] != event_loop_threads[0]


def test_snapshot_over_upload_limit_skips_session_lookup(monkeypatch):
    lookup_calls = []
    sent = []

    def lookup(_scope):
        lookup_calls.append("lookup")
        return True

    async def receive():
        raise AssertionError("The declared over-limit body was read")

    async def send(message):
        sent.append(message)

    async def handler(_scope, _receive, _send):
        raise AssertionError("The declared over-limit handler ran")

    async def request():
        scope = {
            "type": "http",
            "method": "POST",
            "scheme": "https",
            "path": "/api/households/0123456789abcdef/imports/snapshot",
            "query_string": b"",
            "headers": [(b"content-length", str(MAX_UPLOAD_BYTES + 1).encode())],
            "client": ("127.0.0.1", 50000),
        }
        middleware = BodyLimitMiddleware(
            handler,
            default=BODY_LIMIT,
            uploads={SNAPSHOT_PATH: MAX_UPLOAD_BYTES},
        )
        await middleware(scope, receive, send)

    monkeypatch.setattr("duckets.api.limits._has_live_session", lookup)
    asyncio.run(request())

    assert sent[0]["status"] == 413
    assert lookup_calls == []


def test_body_at_limit_allowed(api_app, api_client):
    calls = []

    def receive(_request: Request):
        calls.append("handled")
        return {"ok": True}

    api_app.add_api_route("/api/test/body-at-limit", receive, methods=["POST"])
    response = api_client.post("/api/test/body-at-limit", content=b"x" * BODY_LIMIT)

    assert response.status_code == 200
    assert calls == ["handled"]


def test_non_ascii_content_length_is_not_parsed():
    called = []
    sent = []

    async def receive():
        called.append("receive")
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)

    async def handler(scope, forwarded, sender):
        called.append("handler")
        await forwarded()
        await sender(
            {
                "type": "http.response.start",
                "status": 204,
                "headers": [],
            }
        )
        await sender({"type": "http.response.body", "body": b""})

    async def request():
        scope = {
            "type": "http",
            "method": "POST",
            "scheme": "https",
            "path": "/api/test/body",
            "query_string": b"",
            "headers": [(b"content-length", b"\xb2")],
            "client": ("127.0.0.1", 50000),
        }
        middleware = BodyLimitMiddleware(handler, default=BODY_LIMIT, uploads={})
        await middleware(scope, receive, send)

    asyncio.run(request())
    assert sent[0]["status"] == 204
    assert called == ["receive", "handler"]


def test_chunked_body_counted(api_app):
    calls = []

    async def receive(request: Request):
        calls.append("handled")
        await request.body()
        return {"ok": True}

    api_app.add_api_route("/api/test/chunked", receive, methods=["POST"])

    async def content():
        yield b"x" * (BODY_LIMIT // 2)
        yield b"x" * (BODY_LIMIT // 2)
        yield b"x"
        raise AssertionError("The body was read after the limit")

    async def upload():
        async with AsyncClient(
            transport=ASGITransport(app=api_app, client=("127.0.0.1", 50000)),
            base_url="https://localhost",
            headers={"X-Duckets-Request": "1"},
        ) as client:
            return await client.post("/api/test/chunked", content=content())

    response = asyncio.run(upload())
    assert response.status_code == 413
    assert response.json()["error"]["code"] == "body_too_large"
    assert calls == []


class _RecordingLock:
    def __init__(self):
        self._lock = threading.Lock()
        self._guard = threading.Lock()
        self.waiting = 0
        self.at_capacity = threading.Event()

    def acquire(self, *args, **kwargs):
        if self._lock.locked():
            with self._guard:
                self.waiting += 1
                if self.waiting == 8:
                    self.at_capacity.set()
        return self._lock.acquire(*args, **kwargs)

    def release(self):
        self._lock.release()

    def locked(self):
        return self._lock.locked()


def test_ninth_waiting_write_is_busy(
    api_app,
    api_client,
    household_id,
    monkeypatch,
):
    household = api_app.state.households.open(household_id)
    lock = _RecordingLock()
    monkeypatch.setattr(household, "write_lock", lock)
    monkeypatch.setattr(deps, "WRITE_WAIT_SECONDS", 10, raising=False)

    def write(_session: DbSession):
        return {"ok": True}

    path = f"/api/households/{household_id}/test/waiting-write"
    api_app.add_api_route(
        "/api/households/{household_id}/test/waiting-write",
        write,
        methods=["POST"],
    )

    with ThreadPoolExecutor(max_workers=9) as executor:
        with household.writing():
            waiting = [executor.submit(api_client.post, path) for _ in range(8)]
            assert lock.at_capacity.wait(3)
            refused = executor.submit(api_client.post, path).result(timeout=1)
            assert refused.status_code == 503
            assert refused.json()["error"]["code"] == "household_busy"

        assert [future.result(timeout=3).status_code for future in waiting] == [200] * 8


def test_ninth_waiting_price_refresh_is_busy(
    api_app,
    api_client,
    household_id,
    hh,
    monkeypatch,
):
    household = api_app.state.households.open(household_id)
    lock = _RecordingLock()
    monkeypatch.setattr(household, "write_lock", lock)
    monkeypatch.setattr(deps, "WRITE_WAIT_SECONDS", 10, raising=False)
    monkeypatch.setattr(api_app.state.settings, "prices_enabled", True)
    path = f"{hh}/prices/refresh"

    with ThreadPoolExecutor(max_workers=9) as executor:
        with household.writing():
            waiting = [executor.submit(api_client.post, path) for _ in range(8)]
            assert lock.at_capacity.wait(3)
            refused = executor.submit(api_client.post, path).result(timeout=1)
            assert refused.status_code == 503
            assert refused.json()["error"]["code"] == "household_busy"

        assert [future.result(timeout=3).status_code for future in waiting] == [200] * 8


def test_admin_promotion_is_busy_before_waiting_for_a_writer(
    api_app,
    api_client,
    household_id,
    monkeypatch,
):
    target_id = api_app.state.directory.create_user("busy-promotion@example.test", "Busy Target")
    household = api_app.state.households.open(household_id)
    lock = _RecordingLock()
    monkeypatch.setattr(household, "write_lock", lock)
    monkeypatch.setattr(deps, "WRITE_WAIT_SECONDS", 10, raising=False)

    def write(_session: DbSession):
        return {"ok": True}

    path = f"/api/households/{household_id}/test/promotion-waiting-write"
    api_app.add_api_route(
        "/api/households/{household_id}/test/promotion-waiting-write",
        write,
        methods=["POST"],
    )

    with ThreadPoolExecutor(max_workers=9) as executor:
        with household.writing():
            waiting = [executor.submit(api_client.post, path) for _ in range(8)]
            assert lock.at_capacity.wait(3)
            promotion = executor.submit(
                api_client.patch,
                f"/api/admin/users/{target_id}",
                json={"admin": True},
            )
            try:
                response = promotion.result(timeout=0.5)
                immediate = True
            except FutureTimeoutError:
                immediate = False

        if not immediate:
            response = promotion.result(timeout=3)
        assert [future.result(timeout=3).status_code for future in waiting] == [200] * 8

    assert immediate
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "household_busy"
    assert api_app.state.directory.get(target_id).is_admin is False
    with household.factory() as session:
        assert (
            session.execute(
                text("SELECT 1 FROM install_admin WHERE user_id = :user_id"),
                {"user_id": target_id},
            ).first()
            is None
        )


def test_invite_acceptance_is_busy_before_creating_a_user(
    api_app,
    api_client,
    anon_client,
    household_id,
    hh,
    monkeypatch,
):
    email = "busy-invite@example.test"
    created = api_client.post(
        f"{hh}/access/invites",
        json={"email": email, "role": "member"},
    )
    token = created.json()["link"].removeprefix("/invite/")
    original_create_user = api_app.state.directory.create_user
    create_calls = []

    def record_create(*args, **kwargs):
        create_calls.append((args, kwargs))
        return original_create_user(*args, **kwargs)

    monkeypatch.setattr(api_app.state.directory, "create_user", record_create)
    monkeypatch.setattr("duckets.api.auth.hash_password", lambda _password: "synthetic-hash")
    household = api_app.state.households.open(household_id)
    lock = _RecordingLock()
    monkeypatch.setattr(household, "write_lock", lock)
    monkeypatch.setattr(deps, "WRITE_WAIT_SECONDS", 10, raising=False)

    def write(_session: DbSession):
        return {"ok": True}

    path = f"/api/households/{household_id}/test/invite-waiting-write"
    api_app.add_api_route(
        "/api/households/{household_id}/test/invite-waiting-write",
        write,
        methods=["POST"],
    )

    with ThreadPoolExecutor(max_workers=9) as executor:
        with household.writing():
            waiting = [executor.submit(api_client.post, path) for _ in range(8)]
            assert lock.at_capacity.wait(3)
            acceptance = executor.submit(
                anon_client.post,
                f"/api/auth/invite/{token}",
                json={"display_name": "Busy Invite", "password": "synthetic-password"},
            )
            try:
                response = acceptance.result(timeout=0.5)
                immediate = True
            except FutureTimeoutError:
                immediate = False

        if not immediate:
            response = acceptance.result(timeout=3)
        assert [future.result(timeout=3).status_code for future in waiting] == [200] * 8

    assert immediate
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "household_busy"
    assert create_calls == []
    assert api_app.state.directory.find(email) is None


def test_account_delete_is_atomic_before_a_full_second_household(
    api_app,
    api_client,
    admin_user_id,
    client_as,
    household_id,
    monkeypatch,
):
    target = client_as("member")
    second_id = api_app.state.households.create(
        "Second busy deletion household",
        creator=admin_user_id,
        admins=[admin_user_id],
    )
    api_app.state.directory.add_household(target.user_id, second_id)
    second = api_app.state.households.open(second_id)
    with second.factory() as session:
        session.execute(
            text(
                """
                INSERT INTO membership (user_id, role, viewer_until, created_at)
                VALUES (:user_id, 'member', NULL, '2026-12-20T00:00:00+00:00')
                """
            ),
            {"user_id": target.user_id},
        )
        session.commit()

    original_target_ids = people_access_service._target_household_ids

    def ordered_target_ids(registry, connection, user_id, target_is_admin):
        if user_id == target.user_id:
            return [household_id, second_id]
        return original_target_ids(registry, connection, user_id, target_is_admin)

    monkeypatch.setattr(people_access_service, "_target_household_ids", ordered_target_ids)
    lock = _RecordingLock()
    monkeypatch.setattr(second, "write_lock", lock)
    monkeypatch.setattr(deps, "WRITE_WAIT_SECONDS", 10, raising=False)

    def write(_session: DbSession):
        return {"ok": True}

    path = f"/api/households/{second_id}/test/deletion-waiting-write"
    api_app.add_api_route(
        "/api/households/{household_id}/test/deletion-waiting-write",
        write,
        methods=["POST"],
    )

    with ThreadPoolExecutor(max_workers=9) as executor:
        with second.writing():
            waiting = [executor.submit(api_client.post, path) for _ in range(8)]
            assert lock.at_capacity.wait(3)
            deletion = executor.submit(api_client.delete, f"/api/admin/users/{target.user_id}")
            try:
                response = deletion.result(timeout=0.5)
                immediate = True
            except FutureTimeoutError:
                immediate = False

        if not immediate:
            response = deletion.result(timeout=3)
        assert [future.result(timeout=3).status_code for future in waiting] == [200] * 8

    assert immediate
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "household_busy"
    assert api_app.state.directory.get(target.user_id) is not None
    assert api_app.state.directory.household_ids(target.user_id) == sorted(
        [household_id, second_id]
    )
    for current_id in (household_id, second_id):
        household = api_app.state.households.open(current_id)
        with household.factory() as session:
            assert (
                session.execute(
                    text("SELECT role FROM membership WHERE user_id = :user_id"),
                    {"user_id": target.user_id},
                ).scalar_one()
                == "member"
            )


def test_account_delete_and_promotion_take_household_writers_in_one_order(
    api_app,
    admin_user_id,
    client_as,
    household_id,
    monkeypatch,
):
    deletion_target = client_as("member")
    promotion_target = api_app.state.directory.create_user(
        "ordered-promotion@example.test",
        "Ordered Promotion",
    )
    second_id = api_app.state.households.create(
        "Second ordered writer household",
        creator=admin_user_id,
        admins=[admin_user_id],
    )
    registry_order = sorted([household_id, second_id], reverse=True)
    target_order = list(reversed(registry_order))
    api_app.state.directory.add_household(deletion_target.user_id, second_id)
    second = api_app.state.households.open(second_id)
    with second.factory() as session:
        session.execute(
            text(
                """
                INSERT INTO membership (user_id, role, viewer_until, created_at)
                VALUES (:user_id, 'member', NULL, '2026-12-20T00:00:00+00:00')
                """
            ),
            {"user_id": deletion_target.user_id},
        )
        session.commit()

    original_target_ids = people_access_service._target_household_ids

    def target_ids(registry, connection, target, target_is_admin):
        if target == deletion_target.user_id:
            return target_order
        return original_target_ids(registry, connection, target, target_is_admin)

    monkeypatch.setattr(api_app.state.households, "ids", lambda: registry_order.copy())
    monkeypatch.setattr(people_access_service, "_target_household_ids", target_ids)

    first_ids = []
    first_ids_lock = threading.Lock()
    first_ids_ready = threading.Barrier(2)
    opposite_locks_ready = threading.Barrier(2)
    local = threading.local()
    patched_writers = []

    for current_id in registry_order:
        household = api_app.state.households.open(current_id)
        original_writing = household.writing
        patched_writers.append((household, original_writing))

        def controlled_writing(
            original=original_writing,
            current_id=current_id,
            *,
            timeout=None,
        ):
            @contextmanager
            def writing():
                first = not getattr(local, "entered", False)
                different_orders = False
                if first:
                    local.entered = True
                    with first_ids_lock:
                        first_ids.append(current_id)
                    first_ids_ready.wait(3)
                    different_orders = first_ids[0] != first_ids[1]
                with original(timeout=1):
                    if first and different_orders:
                        opposite_locks_ready.wait(3)
                    yield

            return writing()

        monkeypatch.setattr(household, "writing", controlled_writing)

    try:
        with ThreadPoolExecutor(max_workers=2) as executor:
            deletion = executor.submit(
                people_access_service.delete_account,
                api_app.state.households,
                api_app.state.directory,
                approver=admin_user_id,
                user_id=deletion_target.user_id,
            )
            promotion = executor.submit(
                people_access_service.set_admin,
                api_app.state.households,
                api_app.state.directory,
                approver=admin_user_id,
                user_id=promotion_target,
                value=True,
            )
            deletion.result(timeout=4)
            promotion.result(timeout=4)
    finally:
        for household, original_writing in patched_writers:
            monkeypatch.setattr(household, "writing", original_writing)

    assert first_ids == [registry_order[0], registry_order[0]]
    assert api_app.state.directory.get(deletion_target.user_id) is None
    assert api_app.state.directory.get(promotion_target).is_admin


def test_running_price_refresh_releases_waiting_slot(
    api_app,
    api_client,
    household_id,
    hh,
    monkeypatch,
):
    household = api_app.state.households.open(household_id)
    lock = _RecordingLock()
    refresh_started = threading.Event()
    finish_refresh = threading.Event()
    monkeypatch.setattr(household, "write_lock", lock)
    monkeypatch.setattr(deps, "WRITE_WAIT_SECONDS", 10, raising=False)
    monkeypatch.setattr(api_app.state.settings, "prices_enabled", True)

    def refresh(current, _settings, *, wait):
        with current.writing(timeout=wait):
            refresh_started.set()
            assert finish_refresh.wait(5)
        return SimpleNamespace(fetched=0, failed=[], skipped_disabled=0)

    def write(_session: DbSession):
        return {"ok": True}

    monkeypatch.setattr("duckets.api.imports.refresh_prices_now", refresh)
    write_path = f"/api/households/{household_id}/test/mixed-waiting-write"
    api_app.add_api_route(
        "/api/households/{household_id}/test/mixed-waiting-write",
        write,
        methods=["POST"],
    )

    with ThreadPoolExecutor(max_workers=10) as executor:
        running = executor.submit(api_client.post, f"{hh}/prices/refresh")
        assert refresh_started.wait(3)
        waiting = [executor.submit(api_client.post, write_path) for _ in range(8)]
        try:
            assert lock.at_capacity.wait(3)
            refused = executor.submit(api_client.post, write_path).result(timeout=1)
            assert refused.status_code == 503
            assert refused.json()["error"]["code"] == "household_busy"
        finally:
            finish_refresh.set()

        assert running.result(timeout=3).status_code == 200
        assert [future.result(timeout=3).status_code for future in waiting] == [200] * 8


def test_disabled_price_refresh_does_not_take_waiting_slot(
    api_app,
    api_client,
    household_id,
    hh,
    monkeypatch,
):
    household = api_app.state.households.open(household_id)
    lock = _RecordingLock()
    monkeypatch.setattr(household, "write_lock", lock)
    monkeypatch.setattr(deps, "WRITE_WAIT_SECONDS", 10, raising=False)
    monkeypatch.setattr(api_app.state.settings, "prices_enabled", False)

    def write(_session: DbSession):
        return {"ok": True}

    write_path = f"/api/households/{household_id}/test/disabled-refresh-waiting-write"
    api_app.add_api_route(
        "/api/households/{household_id}/test/disabled-refresh-waiting-write",
        write,
        methods=["POST"],
    )

    with ThreadPoolExecutor(max_workers=9) as executor:
        with household.writing():
            waiting = [executor.submit(api_client.post, write_path) for _ in range(8)]
            assert lock.at_capacity.wait(3)
            refresh = executor.submit(api_client.post, f"{hh}/prices/refresh").result(timeout=1)
            assert refresh.status_code == 200

        assert [future.result(timeout=3).status_code for future in waiting] == [200] * 8


def test_waiting_write_slots_release_after_gate_entry(
    api_app,
    api_client,
    household_id,
):
    def write(_session: DbSession):
        return {"ok": True}

    path = f"/api/households/{household_id}/test/released-write"
    api_app.add_api_route(
        "/api/households/{household_id}/test/released-write",
        write,
        methods=["POST"],
    )

    assert [api_client.post(path).status_code for _ in range(9)] == [200] * 9


def test_waiting_write_slots_release_after_timeout(
    api_app,
    api_client,
    household_id,
    monkeypatch,
):
    household = api_app.state.households.open(household_id)
    monkeypatch.setattr(deps, "WRITE_WAIT_SECONDS", 0.05, raising=False)

    def write(_session: DbSession):
        return {"ok": True}

    path = f"/api/households/{household_id}/test/timed-write"
    api_app.add_api_route(
        "/api/households/{household_id}/test/timed-write",
        write,
        methods=["POST"],
    )

    with ThreadPoolExecutor(max_workers=8) as executor, household.writing():
        responses = list(executor.map(api_client.post, [path] * 8))
    assert [response.status_code for response in responses] == [503] * 8
    assert api_client.post(path).status_code == 200


def test_nine_sequential_price_refreshes_keep_a_waiting_slot(
    api_app,
    api_client,
    hh,
    monkeypatch,
):
    monkeypatch.setattr(api_app.state.settings, "prices_enabled", True)

    def refresh(current, _settings, *, wait):
        with current.writing(timeout=wait):
            return SimpleNamespace(fetched=1, failed=[], skipped_disabled=False)

    monkeypatch.setattr("duckets.api.imports.refresh_prices_now", refresh)

    responses = [api_client.post(f"{hh}/prices/refresh") for _ in range(9)]

    assert [response.status_code for response in responses] == [200] * 9


def test_price_refresh_timeout_releases_its_admission_for_eight_more(
    api_app,
    api_client,
    household_id,
    hh,
    monkeypatch,
):
    household = api_app.state.households.open(household_id)
    monkeypatch.setattr(deps, "WRITE_WAIT_SECONDS", 0.05, raising=False)
    monkeypatch.setattr(api_app.state.settings, "prices_enabled", True)
    all_eight_started = threading.Event()
    started = 0
    started_lock = threading.Lock()

    def refresh(current, _settings, *, wait):
        nonlocal started
        with started_lock:
            started += 1
            if started == 8:
                all_eight_started.set()
        with current.writing(timeout=wait):
            return SimpleNamespace(fetched=1, failed=[], skipped_disabled=False)

    monkeypatch.setattr("duckets.api.imports.refresh_prices_now", refresh)
    with ThreadPoolExecutor(max_workers=8) as executor:
        with household.writing():
            timed_out = api_client.post(f"{hh}/prices/refresh")
            with started_lock:
                started = 0
                all_eight_started.clear()
            following = [executor.submit(api_client.post, f"{hh}/prices/refresh") for _ in range(8)]
            assert all_eight_started.wait(3)

        assert [future.result(timeout=3).status_code for future in following] == [200] * 8

    assert timed_out.status_code == 503
    assert timed_out.json()["error"]["code"] == "household_busy"
    assert api_client.post(f"{hh}/prices/refresh").status_code == 200


def test_exception_handler_keeps_fixed_500_body(api_app, api_client):
    @api_app.get("/api/test/limits-unexpected-error")
    def fail() -> None:
        raise RuntimeError("secret 1234")

    client = TestClient(
        api_app,
        base_url="https://localhost",
        client=("127.0.0.1", 50000),
        headers={"X-Duckets-Request": "1"},
        raise_server_exceptions=False,
    )
    client.cookies.set("duckets_session", api_client.cookies["duckets_session"])
    try:
        response = client.get("/api/test/limits-unexpected-error")
    finally:
        client.close()

    assert response.status_code == 500
    assert response.text == "Internal Server Error"
    assert "secret 1234" not in response.text
