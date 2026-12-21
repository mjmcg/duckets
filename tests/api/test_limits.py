import asyncio
import gc
import threading
import weakref
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from typing import Annotated

import pytest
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
                        client=("203.0.113.9", 50000),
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
                    client=("203.0.113.9", 50000),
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
                client=("203.0.113.9", 50000),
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
