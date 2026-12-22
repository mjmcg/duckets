import asyncio
import gc
import threading
import time
import weakref
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeoutError
from contextlib import asynccontextmanager, contextmanager
from types import SimpleNamespace
from typing import Annotated

import pytest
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


def _http_scope(
    *,
    path="/api/test/body",
    method="POST",
    headers=None,
    client=("127.0.0.1", 50000),
):
    if headers is None:
        headers = [(b"transfer-encoding", b"chunked")]
    return {
        "type": "http",
        "method": method,
        "scheme": "https",
        "path": path,
        "query_string": b"",
        "headers": list(headers),
        "client": client,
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


def test_disconnect_before_body_completes_releases_slot(monkeypatch):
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

    async def handler(_scope, forwarded, sender):
        calls.append("handled")
        await forwarded()
        await _send_no_content(sender)

    async def request():
        middleware = BodyLimitMiddleware(handler, default=BODY_LIMIT, uploads={})
        await middleware(_http_scope(), receive, send)
        assert calls == []
        assert sent == []

        async def next_receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def next_send(message):
            sent.append(message)

        await middleware(_http_scope(path="/api/test/after-disconnect"), next_receive, next_send)

    monkeypatch.setattr("duckets.api.limits.MAX_BUFFERING_BODIES", 1)
    asyncio.run(request())

    assert receive_calls == 2
    assert calls == ["handled"]
    assert sent[0]["status"] == 204


def test_buffered_body_message_gap_answers_408(monkeypatch):
    calls = []
    sent = []
    receive_calls = 0

    async def receive():
        nonlocal receive_calls
        receive_calls += 1
        if receive_calls == 1:
            return {"type": "http.request", "body": b"part", "more_body": True}
        await asyncio.Future()

    async def send(message):
        sent.append(message)

    async def handler(_scope, forwarded, sender):
        calls.append("handled")
        await forwarded()
        await _send_no_content(sender)

    async def request():
        middleware = BodyLimitMiddleware(handler, default=BODY_LIMIT, uploads={})
        await middleware(_http_scope(), receive, send)
        assert sent[0]["status"] == 408

        async def next_receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def next_send(message):
            sent.append(message)

        await middleware(_http_scope(path="/api/test/after-timeout"), next_receive, next_send)

    monkeypatch.setattr("duckets.api.limits.BODY_READ_TIMEOUT", 0.01, raising=False)
    monkeypatch.setattr("duckets.api.limits.MAX_BUFFERING_BODIES", 1)
    asyncio.run(request())

    assert sent[0]["status"] == 408
    assert dict(sent[0]["headers"])[b"connection"] == b"close"
    assert [message["status"] for message in sent if message["type"] == "http.response.start"] == [
        408,
        204,
    ]
    assert calls == ["handled"]


@pytest.mark.parametrize(
    ("failure", "expected_status"),
    [
        ("timeout", 408),
        ("too-large", 413),
        ("directory", 503),
    ],
)
def test_read_refusal_drops_staging_before_reply(monkeypatch, failure, expected_status):
    class TrackedBuffer(bytearray):
        pass

    buffer_refs = []

    def tracked_buffer():
        buffer = TrackedBuffer()
        buffer_refs.append(weakref.ref(buffer))
        return buffer

    class FailingSessions:
        def is_live(self, _token, _now):
            raise OSError("synthetic directory failure")

    async def request():
        receive_calls = 0
        refusal_started = asyncio.Event()
        finish_refusal = asyncio.Event()
        refusal_sent = []
        next_sent = []
        calls = []

        async def failing_receive():
            nonlocal receive_calls
            receive_calls += 1
            if receive_calls == 1:
                return {"type": "http.request", "body": b"x", "more_body": True}
            if failure == "timeout":
                await asyncio.Future()
            return {"type": "http.request", "body": b"x", "more_body": False}

        async def refusal_send(message):
            refusal_sent.append(message)
            if message["type"] == "http.response.start":
                refusal_started.set()
                await finish_refusal.wait()

        async def handler(_scope, forwarded, sender):
            calls.append("handled")
            await forwarded()
            await _send_no_content(sender)

        uploads = {SNAPSHOT_PATH: 10} if failure == "directory" else {}
        middleware = BodyLimitMiddleware(handler, default=1, uploads=uploads)
        scope = _http_scope(path="/api/test/refused")
        if failure == "directory":
            scope = _http_scope(
                path="/api/households/0123456789abcdef/imports/snapshot",
                headers=[
                    (b"cookie", b"duckets_session=synthetic"),
                    (b"transfer-encoding", b"chunked"),
                ],
            )
            scope["app"] = SimpleNamespace(state=SimpleNamespace(sessions=FailingSessions()))

        refusal = asyncio.create_task(middleware(scope, failing_receive, refusal_send))
        try:
            await asyncio.wait_for(refusal_started.wait(), 1)
            staged_ref = buffer_refs[0]

            async def next_receive():
                return {"type": "http.request", "body": b"x", "more_body": False}

            async def next_send(message):
                next_sent.append(message)

            await middleware(
                _http_scope(path="/api/test/after-refusal"),
                next_receive,
                next_send,
            )
            gc.collect()
            assert next_sent[0]["status"] == 204
            assert staged_ref() is None
        finally:
            finish_refusal.set()
            await refusal

        assert [
            message["status"]
            for message in refusal_sent
            if message["type"] == "http.response.start"
        ] == [expected_status]
        assert calls == ["handled"]

    monkeypatch.setattr("duckets.api.limits.BODY_READ_TIMEOUT", 0.01)
    monkeypatch.setattr("duckets.api.limits.MAX_BUFFERING_BODIES", 1)
    monkeypatch.setattr("duckets.api.limits.bytearray", tracked_buffer, raising=False)
    asyncio.run(request())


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
                    _http_scope(
                        path=f"/api/test/body/{index}",
                        client=(f"198.51.100.{index + 1}", 50000),
                    ),
                    buffered_receive(),
                    send_to_task,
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

            await middleware(
                _http_scope(
                    path="/api/test/body/busy",
                    method="GET",
                    client=("198.51.100.250", 50000),
                ),
                refusing_receive,
                busy_send,
            )

            no_body_sent = []

            async def no_body_receive():
                return {"type": "http.request", "body": b"", "more_body": False}

            async def no_body_send(message):
                no_body_sent.append(message)

            await middleware(
                _http_scope(method="POST", path="/api/test/no-body", headers=()),
                no_body_receive,
                no_body_send,
            )

            assert sent_by_busy[0]["status"] == 503
            assert dict(sent_by_busy[0]["headers"])[b"connection"] == b"close"
            assert no_body_sent[0]["status"] == 204
        finally:
            release.set()
            await asyncio.gather(*tasks)

        after_release = []

        async def final_receive():
            return {"type": "http.request", "body": b"x", "more_body": False}

        async def final_send(message):
            after_release.append(message)

        await middleware(
            _http_scope(
                path="/api/test/body/after-release",
                client=("198.51.100.200", 50000),
            ),
            final_receive,
            final_send,
        )

        assert handled == 34
        assert after_release[0]["status"] == 204

    asyncio.run(request())


def test_buffering_slot_is_released_after_body_limit_refusal(monkeypatch):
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

        async def handler_after_refusal(scope, forwarded, sender):
            await forwarded()
            await _send_no_content(sender)

        middleware.app = handler_after_refusal

        async def next_receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def next_send(message):
            sent.append(message)

        await middleware(_http_scope(path="/api/test/after-413"), next_receive, next_send)

    monkeypatch.setattr("duckets.api.limits.MAX_BUFFERING_BODIES", 1)
    asyncio.run(request())

    assert sent[0]["status"] == 413
    assert [message["status"] for message in sent if message["type"] == "http.response.start"] == [
        413,
        204,
    ]


@pytest.mark.parametrize(
    ("path", "method"),
    [
        ("/api/test/chunked-zero", "POST"),
        ("/api/test/chunked-zero", "GET"),
        ("/api/households/0123456789abcdef/imports/snapshot", "DELETE"),
    ],
)
def test_content_length_zero_with_transfer_encoding_is_limited(path, method):
    sent = []
    handled_bodies = []
    receive_calls = 0

    async def receive():
        nonlocal receive_calls
        receive_calls += 1
        return {"type": "http.request", "body": b"xx", "more_body": False}

    async def send(message):
        sent.append(message)

    async def handler(_scope, forwarded, sender):
        message = await forwarded()
        handled_bodies.append(message.get("body", b""))
        await _send_no_content(sender)

    async def request():
        middleware = BodyLimitMiddleware(
            handler,
            default=1,
            uploads={SNAPSHOT_PATH: MAX_UPLOAD_BYTES},
        )
        await middleware(
            _http_scope(
                path=path,
                method=method,
                headers=[
                    (b"content-length", b"0"),
                    (b"transfer-encoding", b"chunked"),
                ],
            ),
            receive,
            send,
        )

    asyncio.run(request())

    assert receive_calls == 1
    assert sent[0]["status"] == 413
    assert handled_bodies == []


def test_per_address_body_limit_refuses_fifth_and_releases(monkeypatch):
    async def request():
        waiting = 0
        held = asyncio.Event()
        release = asyncio.Event()
        busy_sent = []
        other_sent = []

        async def handler(_scope, forwarded, sender):
            await forwarded()
            await _send_no_content(sender)

        middleware = BodyLimitMiddleware(handler, default=BODY_LIMIT, uploads={})

        def held_receive():
            calls = 0

            async def receive():
                nonlocal calls, waiting
                calls += 1
                if calls == 1:
                    return {"type": "http.request", "body": b"x", "more_body": True}
                waiting += 1
                if waiting == 4:
                    held.set()
                await release.wait()
                return {"type": "http.request", "body": b"", "more_body": False}

            return receive

        async def ignored_send(_message):
            pass

        tasks = [
            asyncio.create_task(
                middleware(
                    _http_scope(
                        path=f"/api/test/address/{index}",
                        client=("203.0.113.9", 50000 + index),
                    ),
                    held_receive(),
                    ignored_send,
                )
            )
            for index in range(4)
        ]
        try:
            await asyncio.wait_for(held.wait(), 1)

            async def refusing_receive():
                raise AssertionError("The fifth body from one address was read")

            async def busy_send(message):
                busy_sent.append(message)

            await middleware(
                _http_scope(
                    path="/api/test/address/fifth",
                    client=("203.0.113.9", 50004),
                ),
                refusing_receive,
                busy_send,
            )

            async def other_receive():
                return {"type": "http.request", "body": b"x", "more_body": False}

            async def other_send(message):
                other_sent.append(message)

            await middleware(
                _http_scope(
                    path="/api/test/address/other",
                    client=("203.0.113.10", 50000),
                ),
                other_receive,
                other_send,
            )

            assert busy_sent[0]["status"] == 503
            assert other_sent[0]["status"] == 204
        finally:
            release.set()
            await asyncio.gather(*tasks)

        retry_sent = []

        async def retry_receive():
            return {"type": "http.request", "body": b"x", "more_body": False}

        async def retry_send(message):
            retry_sent.append(message)

        await middleware(
            _http_scope(
                path="/api/test/address/retry",
                client=("203.0.113.9", 50005),
            ),
            retry_receive,
            retry_send,
        )
        assert retry_sent[0]["status"] == 204

    monkeypatch.setattr("duckets.api.limits.MAX_BUFFERING_PER_ADDRESS", 4)
    asyncio.run(request())


def test_body_slot_stays_taken_until_app_returns(monkeypatch):
    async def request():
        entered = asyncio.Event()
        release = asyncio.Event()
        second_sent = []
        final_sent = []

        async def handler(scope, forwarded, sender):
            await forwarded()
            if scope["path"] == "/api/test/waiting":
                entered.set()
                await release.wait()
            await _send_no_content(sender)

        middleware = BodyLimitMiddleware(handler, default=BODY_LIMIT, uploads={})

        async def first_receive():
            return {"type": "http.request", "body": b"x", "more_body": False}

        async def ignored_send(_message):
            pass

        first = asyncio.create_task(
            middleware(_http_scope(path="/api/test/waiting"), first_receive, ignored_send)
        )
        await asyncio.wait_for(entered.wait(), 1)

        async def refusing_receive():
            raise AssertionError("A second body was read while the first app call was active")

        async def second_send(message):
            second_sent.append(message)

        try:
            await middleware(_http_scope(path="/api/test/blocked"), refusing_receive, second_send)
            assert second_sent[0]["status"] == 503
        finally:
            release.set()
            await first

        async def final_receive():
            return {"type": "http.request", "body": b"x", "more_body": False}

        async def final_send(message):
            final_sent.append(message)

        await middleware(_http_scope(path="/api/test/after-app"), final_receive, final_send)
        assert final_sent[0]["status"] == 204

    monkeypatch.setattr("duckets.api.limits.MAX_BUFFERING_BODIES", 1)
    asyncio.run(request())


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
            headers=[
                (b"cookie", b"duckets_session=synthetic"),
                (b"transfer-encoding", b"chunked"),
            ],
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
            headers=[
                (b"cookie", b"duckets_session=synthetic"),
                (b"transfer-encoding", b"chunked"),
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
    api_client,
    admin_user_id,
    client_as,
    household_id,
    monkeypatch,
):
    deletion_target = client_as("member")
    concurrent_deletion_target = client_as("member")
    promotion_target = api_app.state.directory.create_user(
        "ordered-promotion@example.test",
        "Ordered Promotion",
    )
    concurrent_promotion_target = api_app.state.directory.create_user(
        "concurrent-promotion@example.test",
        "Concurrent Promotion",
    )
    second_id = api_app.state.households.create(
        "Second ordered writer household",
        creator=admin_user_id,
        admins=[admin_user_id],
    )
    registry_order = sorted([household_id, second_id], reverse=True)
    target_order = list(reversed(registry_order))
    deletion_targets = {deletion_target.user_id, concurrent_deletion_target.user_id}
    for target_id in deletion_targets:
        api_app.state.directory.add_household(target_id, second_id)
    second = api_app.state.households.open(second_id)
    with second.factory() as session:
        session.execute(
            text(
                """
                INSERT INTO membership (user_id, role, viewer_until, created_at)
                VALUES (:user_id, 'member', NULL, '2026-12-20T00:00:00+00:00')
                """
            ),
            [{"user_id": target_id} for target_id in deletion_targets],
        )
        session.commit()

    original_target_ids = people_access_service._target_household_ids

    def target_ids(registry, connection, target, target_is_admin):
        if target in deletion_targets:
            return target_order
        return original_target_ids(registry, connection, target, target_is_admin)

    monkeypatch.setattr(api_app.state.households, "ids", lambda: registry_order.copy())
    monkeypatch.setattr(people_access_service, "_target_household_ids", target_ids)

    writer_order = []
    patched_writers = []
    pause_writers = threading.Event()
    first_writer_started = threading.Event()
    release_first_writer = threading.Event()
    second_writer_started = threading.Event()
    writer_state_lock = threading.Lock()
    first_writer_thread = None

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
                nonlocal first_writer_thread
                pause_before_writer = False
                thread_id = threading.get_ident()
                writer_order.append(current_id)
                if pause_writers.is_set():
                    with writer_state_lock:
                        if first_writer_thread is None:
                            first_writer_thread = thread_id
                            pause_before_writer = True
                        elif thread_id != first_writer_thread:
                            second_writer_started.set()
                if pause_before_writer:
                    first_writer_started.set()
                    assert release_first_writer.wait(5)
                with original(timeout=1):
                    yield

            return writing()

        monkeypatch.setattr(household, "writing", controlled_writing)

    try:
        deleted = api_client.delete(f"/api/admin/users/{deletion_target.user_id}")
        deletion_order = writer_order.copy()
        writer_order.clear()
        promoted = api_client.patch(
            f"/api/admin/users/{promotion_target}",
            json={"admin": True},
        )
        promotion_order = writer_order.copy()

        underlying_admin_lock = api_app.state.households._admin_changes_lock
        second_admin_lock_attempted = threading.Event()
        lock_state = threading.Lock()
        first_admin_lock_thread = None

        class ObservedAdminLock:
            def acquire(self, *args, **kwargs):
                nonlocal first_admin_lock_thread
                thread_id = threading.get_ident()
                with lock_state:
                    if first_admin_lock_thread is None:
                        first_admin_lock_thread = thread_id
                    elif thread_id != first_admin_lock_thread and underlying_admin_lock.locked():
                        second_admin_lock_attempted.set()
                return underlying_admin_lock.acquire(*args, **kwargs)

            def release(self):
                underlying_admin_lock.release()

        monkeypatch.setattr(
            api_app.state.households,
            "_admin_changes_lock",
            ObservedAdminLock(),
        )
        pause_writers.set()
        writer_order.clear()
        with ThreadPoolExecutor(max_workers=2) as executor:
            concurrent_deletion = executor.submit(
                api_client.delete,
                f"/api/admin/users/{concurrent_deletion_target.user_id}",
            )
            assert first_writer_started.wait(5)
            concurrent_promotion = executor.submit(
                api_client.patch,
                f"/api/admin/users/{concurrent_promotion_target}",
                json={"admin": True},
            )
            assert second_admin_lock_attempted.wait(5)
            assert not second_writer_started.is_set()
            release_first_writer.set()
            deletion_result = concurrent_deletion.result(timeout=5)
            promotion_result = concurrent_promotion.result(timeout=5)
    finally:
        release_first_writer.set()
        for household, original_writing in patched_writers:
            monkeypatch.setattr(household, "writing", original_writing)

    assert deleted.status_code == 204
    assert promoted.status_code == 200
    assert deletion_order == registry_order
    assert promotion_order == registry_order
    assert deletion_result.status_code == 204
    assert promotion_result.status_code == 200
    assert api_app.state.directory.get(deletion_target.user_id) is None
    assert api_app.state.directory.get(concurrent_deletion_target.user_id) is None
    assert api_app.state.directory.get(promotion_target).is_admin
    assert api_app.state.directory.get(concurrent_promotion_target).is_admin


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
    followups_ready = threading.Barrier(9)
    coordinate_followups = False

    def refresh(current, _settings, *, wait):
        if coordinate_followups:
            followups_ready.wait(timeout=10)
        with current.writing(timeout=wait):
            return SimpleNamespace(fetched=1, failed=[], skipped_disabled=False)

    monkeypatch.setattr("duckets.api.imports.refresh_prices_now", refresh)
    with ThreadPoolExecutor(max_workers=8) as executor:
        with household.writing():
            timed_out = api_client.post(f"{hh}/prices/refresh")
            monkeypatch.setattr(deps, "WRITE_WAIT_SECONDS", 10, raising=False)
            coordinate_followups = True
            following = [executor.submit(api_client.post, f"{hh}/prices/refresh") for _ in range(8)]
            followups_ready.wait(timeout=10)

        assert [future.result(timeout=10).status_code for future in following] == [200] * 8

    assert timed_out.status_code == 503
    assert timed_out.json()["error"]["code"] == "household_busy"
    coordinate_followups = False
    assert api_client.post(f"{hh}/prices/refresh").status_code == 200


CHUNKED = ((b"transfer-encoding", b"chunked"),)
SNAPSHOT = "/api/households/0123456789abcdef/imports/snapshot"


def _declared(length):
    return ((b"content-length", str(length).encode()),)


def _one_message(body=b"x"):
    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}

    return receive


async def _unread():
    raise AssertionError("A refused body was read")


async def _answer(app, receive, **scope):
    """The status `app` answers with, or None if it answers nothing."""
    sent = []

    async def send(message):
        sent.append(message)

    await asyncio.wait_for(app(_http_scope(**scope), receive, send), 5)
    return sent[0]["status"] if sent else None


async def _read_and_answer(_scope, forwarded, sender):
    await forwarded()
    await _send_no_content(sender)


async def _never_called(_scope, _receive, _send):
    raise AssertionError("The app was called")


@asynccontextmanager
async def _held_bodies(app, scopes):
    """Keep one unfinished body in progress for each scope."""
    waiting = 0
    held = asyncio.Event()
    release = asyncio.Event()

    def receiver():
        started = False

        async def receive():
            nonlocal started, waiting
            if not started:
                started = True
                return {"type": "http.request", "body": b"x", "more_body": True}
            waiting += 1
            if waiting == len(scopes):
                held.set()
            await release.wait()
            return {"type": "http.request", "body": b"", "more_body": False}

        return receive

    async def ignored_send(_message):
        pass

    tasks = [asyncio.create_task(app(scope, receiver(), ignored_send)) for scope in scopes]
    try:
        await asyncio.wait_for(held.wait(), 2)
        yield
    finally:
        release.set()
        await asyncio.wait_for(asyncio.gather(*tasks), 5)


def _scopes(count, headers, *, address=None):
    return [
        _http_scope(headers=headers, client=(address or f"198.51.100.{index + 1}", 50000 + index))
        for index in range(count)
    ]


@pytest.mark.parametrize(
    ("held", "address"), [(32, None), (4, "203.0.113.9")], ids=["every-slot", "own-slots"]
)
def test_small_declared_bodies_pass_while_every_slot_is_held(held, address):
    async def request():
        middleware = BodyLimitMiddleware(_read_and_answer, default=BODY_LIMIT, uploads={})
        sender = {"client": ("203.0.113.9", 51000)}
        async with _held_bodies(middleware, _scopes(held, CHUNKED, address=address)):
            small = await _answer(
                middleware, _one_message(b"x" * 65_536), headers=_declared(65_536), **sender
            )
            # The small body has ended: it mustn't have given back a slot it never took.
            larger = await _answer(middleware, _unread, headers=_declared(65_537), **sender)
        assert (small, larger) == (204, 503)

    asyncio.run(request())


def test_small_bodies_have_no_total():
    async def request():
        middleware = BodyLimitMiddleware(_read_and_answer, default=BODY_LIMIT, uploads={})
        async with _held_bodies(middleware, _scopes(40, _declared(65_536))):
            for headers in (_declared(1), CHUNKED):
                assert (
                    await _answer(
                        middleware, _one_message(), headers=headers, client=("203.0.113.9", 50000)
                    )
                    == 204
                )

    asyncio.run(request())


def test_an_address_has_its_own_small_body_limit():
    async def request():
        middleware = BodyLimitMiddleware(_read_and_answer, default=BODY_LIMIT, uploads={})
        own = {"client": ("203.0.113.9", 51000)}
        other = {"client": ("203.0.113.10", 51000)}
        small = _declared(65_536)
        async with _held_bodies(middleware, _scopes(4, small, address="203.0.113.9")):
            assert await _answer(middleware, _unread, headers=small, **own) == 503
            assert await _answer(middleware, _one_message(), headers=small, **other) == 204
            assert await _answer(middleware, _one_message(), headers=CHUNKED, **own) == 204
            # Neither the refusal nor the chunked body gave back a small body's place.
            assert await _answer(middleware, _unread, headers=small, **own) == 503

    asyncio.run(request())


@pytest.mark.parametrize("ending", ["answered", "timeout", "disconnect", "app-raises"])
def test_the_small_body_count_is_free_again_however_a_body_ends(monkeypatch, ending):
    async def stalled():
        await asyncio.Future()

    async def disconnected():
        return {"type": "http.disconnect"}

    async def failing(_scope, _receive, _send):
        raise RuntimeError("synthetic failure")

    async def request():
        app = failing if ending == "app-raises" else _read_and_answer
        middleware = BodyLimitMiddleware(app, default=BODY_LIMIT, uploads={})
        receive = {"timeout": stalled, "disconnect": disconnected}.get(ending, _one_message())
        small = _declared(10)
        for _ in range(4):
            if ending == "app-raises":
                with pytest.raises(RuntimeError, match="synthetic failure"):
                    await _answer(middleware, receive, headers=small)
            else:
                expected = {"timeout": 408, "disconnect": None}.get(ending, 204)
                assert await _answer(middleware, receive, headers=small) == expected

        middleware.app = _read_and_answer
        monkeypatch.setattr("duckets.api.limits.BODY_READ_TIMEOUT", 30)
        async with _held_bodies(middleware, _scopes(4, small, address="127.0.0.1")):
            assert await _answer(middleware, _unread, headers=small) == 503

    monkeypatch.setattr("duckets.api.limits.BODY_READ_TIMEOUT", 0.05)
    asyncio.run(request())


def test_an_address_has_at_most_eight_bodies_in_the_app():
    async def request():
        entered = 0
        full = asyncio.Event()
        release = asyncio.Event()

        async def handler(_scope, forwarded, sender):
            nonlocal entered
            await forwarded()
            entered += 1
            if entered == 8:
                full.set()
            await release.wait()
            await _send_no_content(sender)

        middleware = BodyLimitMiddleware(handler, default=BODY_LIMIT, uploads={})
        tasks = [
            asyncio.create_task(_answer(middleware, _one_message(), headers=headers))
            for headers in [_declared(10), CHUNKED] * 4
        ]
        try:
            await asyncio.wait_for(full.wait(), 2)
            for headers in (_declared(10), CHUNKED, _declared(65_537)):
                assert await _answer(middleware, _unread, headers=headers) == 503
        finally:
            release.set()
            statuses = await asyncio.wait_for(asyncio.gather(*tasks), 5)
        assert statuses == [204] * 8

    asyncio.run(request())


@pytest.mark.parametrize(
    "headers",
    [
        (*_declared(10), *CHUNKED),
        (*_declared(10), *_declared(10)),
        ((b"content-length", b"10x"),),
        (*_declared(10), (b"content-length", b"10x")),
    ],
    ids=["length-and-chunked", "repeated-length", "malformed-length", "one-malformed-of-two"],
)
def test_framing_that_needs_a_slot_still_takes_one(headers):
    async def request():
        middleware = BodyLimitMiddleware(_read_and_answer, default=BODY_LIMIT, uploads={})
        async with _held_bodies(middleware, _scopes(32, CHUNKED)):
            assert (
                await _answer(middleware, _unread, headers=headers, client=("203.0.113.9", 50000))
                == 503
            )

    asyncio.run(request())


@pytest.mark.parametrize("headers", [CHUNKED, _declared(65_536)], ids=["chunked", "small"])
def test_a_trickled_body_answers_408_at_the_deadline(monkeypatch, headers):
    async def trickle():
        await asyncio.sleep(0.03)
        return {"type": "http.request", "body": b"x", "more_body": True}

    async def request():
        middleware = BodyLimitMiddleware(_never_called, default=BODY_LIMIT, uploads={})
        assert await _answer(middleware, trickle, headers=headers) == 408
        middleware.app = _read_and_answer
        assert await _answer(middleware, _one_message(), headers=headers) == 204

    monkeypatch.setattr("duckets.api.limits.BODY_READ_TIMEOUT", 0.2)
    monkeypatch.setattr("duckets.api.limits.MAX_BUFFERING_BODIES", 1)
    monkeypatch.setattr("duckets.api.limits.MAX_SMALL_BODIES_PER_ADDRESS", 1, raising=False)
    asyncio.run(request())


def test_the_deadline_ends_a_body_whose_next_message_is_always_waiting(monkeypatch):
    messages = 0

    async def ready():
        nonlocal messages
        messages += 1
        # It never yields to the event loop, so the test itself has to bound the read.
        assert messages < 100, "The read went on past its deadline"
        time.sleep(0.01)
        return {"type": "http.request", "body": b"x", "more_body": True}

    async def request():
        middleware = BodyLimitMiddleware(_never_called, default=BODY_LIMIT, uploads={})
        assert await _answer(middleware, ready) == 408

    monkeypatch.setattr("duckets.api.limits.BODY_READ_TIMEOUT", 0.1)
    asyncio.run(request())


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ({"type": "http.request", "body": b"x", "more_body": False}, 408),
        ({"type": "http.disconnect"}, None),
    ],
    ids=["final-piece", "disconnect"],
)
def test_a_final_piece_received_after_the_deadline_answers_408(monkeypatch, message, expected):
    async def late():
        # Blocking, not yielding: the event loop never gets to end the wait at the deadline.
        time.sleep(0.1)
        return message

    async def request():
        middleware = BodyLimitMiddleware(_never_called, default=BODY_LIMIT, uploads={})
        assert await _answer(middleware, late) == expected

    monkeypatch.setattr("duckets.api.limits.BODY_READ_TIMEOUT", 0.05)
    asyncio.run(request())


def _snapshot_middleware(app):
    return BodyLimitMiddleware(app, default=BODY_LIMIT, uploads={SNAPSHOT_PATH: MAX_UPLOAD_BYTES})


@pytest.mark.parametrize("framing", ["declared", "chunked"])
def test_a_signed_in_snapshot_has_ten_times_as_long(monkeypatch, framing):
    chunks = [b"a" * (BODY_LIMIT + 1), *(bytes([index]) * 1000 for index in range(15))]
    whole = b"".join(chunks)
    received = []

    async def handler(_scope, forwarded, sender):
        received.append((await forwarded())["body"])
        await _send_no_content(sender)

    async def request():
        pending = iter(chunks)

        async def receive():
            await asyncio.sleep(0.03)
            chunk = next(pending, b"")
            return {"type": "http.request", "body": chunk, "more_body": bool(chunk)}

        headers = _declared(len(whole)) if framing == "declared" else CHUNKED
        status = await _answer(
            _snapshot_middleware(handler), receive, path=SNAPSHOT, headers=headers
        )
        assert status == 204

    monkeypatch.setattr("duckets.api.limits._has_live_session", lambda _scope: True)
    monkeypatch.setattr("duckets.api.limits.BODY_READ_TIMEOUT", 0.2)
    asyncio.run(request())

    assert received == [whole]


@pytest.mark.parametrize("framing", ["declared", "chunked"])
def test_a_signed_in_snapshot_still_ends(monkeypatch, framing):
    async def request():
        started = False

        async def endless():
            nonlocal started
            if not started:
                started = True
                return {"type": "http.request", "body": b"x" * (BODY_LIMIT + 1), "more_body": True}
            await asyncio.sleep(0.03)
            return {"type": "http.request", "body": b"x", "more_body": True}

        headers = _declared(MAX_UPLOAD_BYTES) if framing == "declared" else CHUNKED
        begun = time.monotonic()
        status = await _answer(
            _snapshot_middleware(_never_called), endless, path=SNAPSHOT, headers=headers
        )
        assert status == 408
        assert time.monotonic() - begun > 0.9

    monkeypatch.setattr("duckets.api.limits._has_live_session", lambda _scope: True)
    monkeypatch.setattr("duckets.api.limits.BODY_READ_TIMEOUT", 0.1)
    asyncio.run(request())


def _middleware_clock(monkeypatch):
    """A clock for the middleware's deadline only: `_answer`'s limit stays on the real one."""
    clock = SimpleNamespace(now=0.0)
    loop = SimpleNamespace(time=lambda: clock.now)
    monkeypatch.setattr(
        "duckets.api.limits.asyncio",
        SimpleNamespace(get_running_loop=lambda: loop, wait_for=asyncio.wait_for),
    )
    return clock


@pytest.mark.parametrize("framing", ["declared", "chunked"])
@pytest.mark.parametrize(
    ("finished_at", "expected"),
    [(2.499, 204), (2.5, 408), (2.501, 408)],
    ids=["just-before", "at-the-deadline", "just-after"],
)
def test_a_signed_in_snapshot_ends_at_ten_times_the_ordinary_limit(
    monkeypatch, framing, finished_at, expected
):
    clock = _middleware_clock(monkeypatch)
    first = b"x" * (BODY_LIMIT + 1)

    async def request():
        pieces = [(finished_at, b"x", False), (0.0, first, True)]

        async def receive():
            clock.now, body, more = pieces.pop()
            return {"type": "http.request", "body": body, "more_body": more}

        app = _read_and_answer if expected == 204 else _never_called
        headers = _declared(len(first) + 1) if framing == "declared" else CHUNKED
        status = await _answer(_snapshot_middleware(app), receive, path=SNAPSHOT, headers=headers)
        assert status == expected
        assert pieces == []

    monkeypatch.setattr("duckets.api.limits._has_live_session", lambda _scope: True)
    monkeypatch.setattr("duckets.api.limits.BODY_READ_TIMEOUT", 0.25)
    asyncio.run(request())


def test_a_sender_that_goes_quiet_is_waited_for_only_until_the_deadline(monkeypatch):
    clock = _middleware_clock(monkeypatch)
    waits = []

    async def recorded_wait_for(awaitable, timeout):
        waits.append(timeout)
        return await asyncio.wait_for(awaitable, timeout)

    async def one_late_piece():
        if clock.now:
            await asyncio.Future()
        clock.now = 29.875
        return {"type": "http.request", "body": b"x", "more_body": True}

    async def request():
        middleware = BodyLimitMiddleware(_never_called, default=BODY_LIMIT, uploads={})
        assert await _answer(middleware, one_late_piece) == 408

    monkeypatch.setattr("duckets.api.limits.asyncio.wait_for", recorded_wait_for)
    monkeypatch.setattr("duckets.api.limits.BODY_READ_TIMEOUT", 30)
    asyncio.run(request())

    assert waits == [30, 0.125]


def test_a_declared_snapshot_without_a_session_is_refused_unread():
    async def request():
        status = await _answer(
            _snapshot_middleware(_never_called),
            _unread,
            path=SNAPSHOT,
            headers=_declared(BODY_LIMIT + 1),
        )
        assert status == 413

    asyncio.run(request())


@pytest.mark.parametrize(
    ("live", "timeout", "expected", "expected_reads"),
    [(True, 0.2, 204, 3), (True, 0.04, 408, 1), (False, 0.2, 413, 1)],
    ids=["moved-deadline", "past-moved-deadline", "no-session"],
)
def test_the_deadline_can_pass_during_the_session_check(
    monkeypatch, live, timeout, expected, expected_reads
):
    reads = 0

    def slow_lookup(_scope):
        time.sleep(0.6)
        return live

    async def request():
        messages = iter([(b"x" * (BODY_LIMIT + 1), True), (b"x", True), (b"x", False)])

        async def receive():
            nonlocal reads
            reads += 1
            body, more = next(messages)
            return {"type": "http.request", "body": body, "more_body": more}

        app = _read_and_answer if expected == 204 else _never_called
        assert await _answer(_snapshot_middleware(app), receive, path=SNAPSHOT) == expected

    monkeypatch.setattr("duckets.api.limits._has_live_session", slow_lookup)
    monkeypatch.setattr("duckets.api.limits.BODY_READ_TIMEOUT", timeout)
    asyncio.run(request())

    # With the time used up, not even a waiting message is read.
    assert reads == expected_reads


def test_a_snapshot_received_in_time_is_accepted_when_the_session_check_ends_late(monkeypatch):
    # The deadline is for how long the sender takes, not for how long Duckets' own check does.
    clock = _middleware_clock(monkeypatch)
    whole = b"x" * (BODY_LIMIT + 1)
    received = []

    def late_lookup(_scope):
        clock.now = 100.0
        return True

    async def handler(_scope, forwarded, sender):
        received.append((await forwarded())["body"])
        await _send_no_content(sender)

    async def request():
        middleware = _snapshot_middleware(handler)
        assert await _answer(middleware, _one_message(whole), path=SNAPSHOT) == 204

    monkeypatch.setattr("duckets.api.limits._has_live_session", late_lookup)
    monkeypatch.setattr("duckets.api.limits.BODY_READ_TIMEOUT", 0.25)
    asyncio.run(request())

    assert received == [whole]
    assert clock.now == 100.0


def test_sign_in_is_answered_while_every_slot_is_held(api_app, admin_user_id):
    api_app.state.directory.set_password(admin_user_id, "Correct-uncommon-secret-8472!")
    base = [(b"host", b"localhost"), (b"x-duckets-request", b"1"), *CHUNKED]

    async def request():
        # Only loopback addresses get past the host check to the limiter.
        scopes = [
            _http_scope(headers=base, client=(f"127.0.0.{index + 2}", 50000)) for index in range(32)
        ]
        async with _held_bodies(api_app, scopes):
            refused = await _answer(api_app, _unread, headers=base, client=("127.0.0.1", 50000))
            assert refused == 503, "All 32 slots should be held"
            async with AsyncClient(
                transport=ASGITransport(app=api_app, client=("127.0.0.1", 50000)),
                base_url="https://localhost",
                headers={"X-Duckets-Request": "1"},
            ) as client:
                return await asyncio.wait_for(
                    client.post(
                        "/api/auth/sign-in",
                        json={"email": "admin@example.test", "password": "Wrong-secret-8472!"},
                    ),
                    5,
                )

    response = asyncio.run(request())
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "sign_in_failed"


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
