import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from typing import Annotated

from fastapi import Depends, Request
from httpx2 import ASGITransport, AsyncClient
from sqlalchemy.orm import Session

from duckets.api import deps
from duckets.api.limits import MAX_UPLOAD_BYTES, SNAPSHOT_PATH, BodyLimitMiddleware

BODY_LIMIT = 1_048_576
DbSession = Annotated[Session, Depends(deps.get_session)]


def _http_scope(
    *,
    path="/api/test/body",
    method="POST",
    headers=(),
):
    return {
        "type": "http",
        "method": method,
        "scheme": "https",
        "path": path,
        "query_string": b"",
        "headers": list(headers),
        "client": ("127.0.0.1", 50000),
    }


async def _send_no_content(send):
    await send({"type": "http.response.start", "status": 204, "headers": []})
    await send({"type": "http.response.body", "body": b""})


def test_buffered_body_is_replayed_as_one_complete_message():
    received = []
    calls = []
    sent = []
    remaining = 65_536

    async def receive():
        nonlocal remaining
        if remaining:
            remaining -= 1
            return {
                "type": "http.request",
                "body": b"x",
                "more_body": remaining > 0,
            }
        return {"type": "http.disconnect"}

    async def send(message):
        sent.append(message)

    async def handler(_scope, forwarded, sender):
        calls.append("handled")
        received.append(await forwarded())
        received.append(await forwarded())
        await _send_no_content(sender)

    async def request():
        middleware = BodyLimitMiddleware(handler, default=BODY_LIMIT, uploads={})
        await middleware(_http_scope(), receive, send)

    asyncio.run(request())

    assert calls == ["handled"]
    assert received == [
        {
            "type": "http.request",
            "body": b"x" * 65_536,
            "more_body": False,
        },
        {"type": "http.disconnect"},
    ]
    assert sent[0]["status"] == 204


def test_disconnect_before_body_completes_never_calls_app():
    calls = []
    sent = []
    receive_calls = 0

    async def receive():
        nonlocal receive_calls
        receive_calls += 1
        if receive_calls == 1:
            return {"type": "http.request", "body": b"part", "more_body": True}
        return {"type": "http.disconnect"}

    async def send(message):
        sent.append(message)

    async def handler(_scope, _receive, _send):
        calls.append("handled")

    async def request():
        middleware = BodyLimitMiddleware(handler, default=BODY_LIMIT, uploads={})
        await middleware(_http_scope(), receive, send)

    asyncio.run(request())

    assert receive_calls == 2
    assert calls == []
    assert sent == []


def test_buffered_body_message_gap_answers_408(monkeypatch):
    calls = []
    sent = []
    receive_calls = 0

    async def receive():
        nonlocal receive_calls
        receive_calls += 1
        if receive_calls == 1:
            return {"type": "http.request", "body": b"part", "more_body": True}
        await asyncio.sleep(0.1)
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)

    async def handler(_scope, _receive, _send):
        calls.append("handled")

    async def request():
        middleware = BodyLimitMiddleware(handler, default=BODY_LIMIT, uploads={})
        await middleware(_http_scope(), receive, send)
        return middleware

    monkeypatch.setattr("duckets.api.limits.BODY_READ_TIMEOUT", 0.01, raising=False)
    middleware = asyncio.run(request())

    assert sent[0]["status"] == 408
    assert dict(sent[0]["headers"])[b"connection"] == b"close"
    assert calls == []
    assert middleware._buffering_bodies == 0


def test_body_buffering_cap_leaves_no_body_requests_available():
    async def request():
        handled = 0
        waiting = 0
        held = asyncio.Event()
        release = asyncio.Event()
        sent_by_busy = []

        async def handler(_scope, forwarded, sender):
            nonlocal handled
            await forwarded()
            handled += 1
            await _send_no_content(sender)

        middleware = BodyLimitMiddleware(handler, default=BODY_LIMIT, uploads={})

        def buffered_receive():
            calls = 0

            async def receive():
                nonlocal calls, waiting
                calls += 1
                if calls == 1:
                    return {"type": "http.request", "body": b"x", "more_body": True}
                waiting += 1
                if waiting == 32:
                    held.set()
                await release.wait()
                return {"type": "http.request", "body": b"", "more_body": False}

            return receive

        async def send_to_task(_message):
            pass

        tasks = [
            asyncio.create_task(
                middleware(
                    _http_scope(path=f"/api/test/body/{index}"), buffered_receive(), send_to_task
                )
            )
            for index in range(32)
        ]
        try:
            await asyncio.wait_for(held.wait(), 1)

            async def refusing_receive():
                raise AssertionError("The 33rd body was read")

            async def busy_send(message):
                sent_by_busy.append(message)

            await middleware(_http_scope(path="/api/test/body/busy"), refusing_receive, busy_send)

            no_body_sent = []

            async def no_body_receive():
                return {"type": "http.request", "body": b"", "more_body": False}

            async def no_body_send(message):
                no_body_sent.append(message)

            await middleware(
                _http_scope(method="GET", path="/api/test/no-body"),
                no_body_receive,
                no_body_send,
            )

            assert sent_by_busy[0]["status"] == 503
            assert dict(sent_by_busy[0]["headers"])[b"connection"] == b"close"
            assert no_body_sent[0]["status"] == 204
        finally:
            release.set()
            await asyncio.gather(*tasks)

        assert handled == 33
        assert middleware._buffering_bodies == 0

    asyncio.run(request())


def test_buffering_slot_is_released_after_body_limit_refusal():
    sent = []

    async def receive():
        return {"type": "http.request", "body": b"xx", "more_body": False}

    async def send(message):
        sent.append(message)

    async def handler(_scope, _receive, _send):
        raise AssertionError("The oversized chunk reached the app")

    async def request():
        middleware = BodyLimitMiddleware(handler, default=1, uploads={})
        await middleware(_http_scope(), receive, send)
        return middleware

    middleware = asyncio.run(request())

    assert sent[0]["status"] == 413
    assert middleware._buffering_bodies == 0


def test_body_limit_still_counts_chunked_body_on_get():
    sent = []
    handled_bodies = []

    async def receive():
        return {"type": "http.request", "body": b"xx", "more_body": False}

    async def send(message):
        sent.append(message)

    async def handler(_scope, forwarded, sender):
        message = await forwarded()
        handled_bodies.append(message.get("body", b""))
        await _send_no_content(sender)

    async def request():
        middleware = BodyLimitMiddleware(handler, default=1, uploads={})
        await middleware(_http_scope(method="GET"), receive, send)

    asyncio.run(request())

    assert sent[0]["status"] == 413
    assert handled_bodies == []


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


def test_chunked_snapshot_session_lookup_runs_off_event_loop(monkeypatch):
    lookup_threads = []
    event_loop_threads = []
    sent = []
    receive_calls = 0

    def lookup(_scope):
        lookup_threads.append(threading.get_ident())
        return True

    async def receive():
        nonlocal receive_calls
        receive_calls += 1
        if receive_calls == 1:
            return {
                "type": "http.request",
                "body": b"x" * (BODY_LIMIT + 1),
                "more_body": False,
            }
        raise AssertionError("The app read past the replayed request")

    async def send(message):
        sent.append(message)

    async def handler(_scope, forwarded, sender):
        message = await forwarded()
        assert len(message["body"]) == BODY_LIMIT + 1
        await _send_no_content(sender)

    async def request():
        event_loop_threads.append(threading.get_ident())
        scope = _http_scope(
            path="/api/households/0123456789abcdef/imports/snapshot",
            headers=[(b"cookie", b"duckets_session=synthetic")],
        )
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


def test_snapshot_directory_failure_answers_503_without_reading_declared_body():
    receive_calls = 0
    sent = []

    class FailingSessions:
        def is_live(self, _token, _now):
            raise OSError("synthetic directory failure")

    async def receive():
        nonlocal receive_calls
        receive_calls += 1
        raise AssertionError("A failed session lookup read the body")

    async def send(message):
        sent.append(message)

    async def handler(_scope, _receive, _send):
        raise AssertionError("A failed session lookup reached the app")

    async def request():
        scope = _http_scope(
            path="/api/households/0123456789abcdef/imports/snapshot",
            headers=[
                (b"content-length", b"2097152"),
                (b"cookie", b"duckets_session=synthetic"),
            ],
        )
        scope["app"] = SimpleNamespace(state=SimpleNamespace(sessions=FailingSessions()))
        middleware = BodyLimitMiddleware(
            handler,
            default=BODY_LIMIT,
            uploads={SNAPSHOT_PATH: MAX_UPLOAD_BYTES},
        )
        await middleware(scope, receive, send)

    asyncio.run(request())

    assert receive_calls == 0
    assert sent[0]["status"] == 503
    assert b"busy_try_again" in b"".join(
        message.get("body", b"") for message in sent if message["type"] == "http.response.body"
    )
    assert dict(sent[0]["headers"])[b"connection"] == b"close"


def test_snapshot_directory_failure_answers_503_without_reading_more_chunks():
    receive_calls = 0
    sent = []

    class FailingSessions:
        def is_live(self, _token, _now):
            raise OSError("synthetic directory failure")

    async def receive():
        nonlocal receive_calls
        receive_calls += 1
        if receive_calls == 1:
            return {
                "type": "http.request",
                "body": b"x" * (BODY_LIMIT + 1),
                "more_body": True,
            }
        raise AssertionError("A failed session lookup read another chunk")

    async def send(message):
        sent.append(message)

    async def handler(_scope, _receive, _send):
        raise AssertionError("A failed session lookup reached the app")

    async def request():
        scope = _http_scope(
            path="/api/households/0123456789abcdef/imports/snapshot",
            headers=[(b"cookie", b"duckets_session=synthetic")],
        )
        scope["app"] = SimpleNamespace(state=SimpleNamespace(sessions=FailingSessions()))
        middleware = BodyLimitMiddleware(
            handler,
            default=BODY_LIMIT,
            uploads={SNAPSHOT_PATH: MAX_UPLOAD_BYTES},
        )
        await middleware(scope, receive, send)

    asyncio.run(request())

    assert receive_calls == 1
    assert sent[0]["status"] == 503
    assert b"busy_try_again" in b"".join(
        message.get("body", b"") for message in sent if message["type"] == "http.response.body"
    )
    assert dict(sent[0]["headers"])[b"connection"] == b"close"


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


def test_chunked_body_exactly_at_limit_is_allowed(api_app):
    calls = []

    async def receive(request: Request):
        body = await request.body()
        calls.append(len(body))
        return {"ok": True}

    api_app.add_api_route("/api/test/chunked-at-limit", receive, methods=["POST"])

    async def content():
        yield b"x" * (BODY_LIMIT // 2)
        yield b"x" * (BODY_LIMIT - BODY_LIMIT // 2)

    async def upload():
        async with AsyncClient(
            transport=ASGITransport(app=api_app, client=("127.0.0.1", 50000)),
            base_url="https://localhost",
            headers={"X-Duckets-Request": "1"},
        ) as client:
            return await client.post("/api/test/chunked-at-limit", content=content())

    response = asyncio.run(upload())

    assert response.status_code == 200
    assert calls == [BODY_LIMIT]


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
