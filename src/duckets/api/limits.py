"""Bound request bodies before routing or request dependencies run."""

import asyncio
import logging
import re
import threading
from datetime import UTC, datetime

from starlette.concurrency import run_in_threadpool
from starlette.datastructures import Headers
from starlette.requests import Request
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from duckets.api.access import DirectoryUnavailable
from duckets.api.errors import error_response

MAX_BODY_BYTES = 1_048_576
MAX_UPLOAD_BYTES = 10_485_760
BODY_READ_TIMEOUT = 30
MAX_BUFFERING_BODIES = 32
MAX_BUFFERING_PER_ADDRESS = 4
SMALL_BODY_BYTES = 65_536
MAX_SMALL_BODIES_PER_ADDRESS = 4
SNAPSHOT_PATH = r"^/api/households/[0-9a-f]{16}/imports/snapshot$"
logger = logging.getLogger("duckets")


class _BodyReadError(Exception):
    pass


class _BodyReadTimeout(_BodyReadError):
    pass


class _BodyDisconnected(_BodyReadError):
    pass


class _BodyTooLarge(_BodyReadError):
    def __init__(self, limit: int) -> None:
        super().__init__()
        self.limit = limit


class BodyLimitMiddleware:
    def __init__(self, app: ASGIApp, default: int, uploads: dict[str, int]) -> None:
        self.app = app
        self.default = default
        self.uploads = tuple((re.compile(pattern), limit) for pattern, limit in uploads.items())
        self._buffering_bodies = 0
        self._buffering_by_address: dict[tuple[str | None, bool], int] = {}
        self._buffering_lock = threading.Lock()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        upload_limit = next(
            (limit for pattern, limit in self.uploads if pattern.fullmatch(scope["path"])),
            None,
        )
        headers = Headers(scope=scope)
        content_length_values = headers.getlist("content-length")
        lengths = tuple(
            int(length) for length in content_length_values if length.isascii() and length.isdigit()
        )
        malformed_length = len(lengths) != len(content_length_values)
        has_body = (
            bool(headers.getlist("transfer-encoding"))
            or any(length > 0 for length in lengths)
            or malformed_length
        )
        if not has_body:
            await self.app(scope, receive, send)
            return

        if upload_limit is not None and any(length > upload_limit for length in lengths):
            await self._too_large(upload_limit, scope, receive, send)
            return

        limit = self.default
        session_checked = False
        if upload_limit is not None and any(length > self.default for length in lengths):
            try:
                live_session = await run_in_threadpool(_has_live_session, scope)
            except DirectoryUnavailable:
                await self._busy(scope, receive, send)
                return
            limit = upload_limit if live_session else self.default
            session_checked = True
        if any(length > limit for length in lengths):
            await self._too_large(limit, scope, receive, send)
            return

        client = scope.get("client")
        address = client[0] if client else None
        # Small bodies skip the shared slots, so nobody can block sign-in by filling them.
        small = (
            not headers.getlist("transfer-encoding")
            and not malformed_length
            and len(lengths) == 1
            and lengths[0] <= SMALL_BODY_BYTES
        )
        if not self._start_buffering(address, small):
            await self._busy(scope, receive, send)
            return

        read_error: type[Exception] | None = None
        read_limit = limit
        try:
            try:
                body = await self._read_body(
                    scope,
                    receive,
                    limit=limit,
                    upload_limit=upload_limit,
                    session_checked=session_checked,
                )
            except (_BodyReadError, DirectoryUnavailable) as error:
                read_error = type(error)
                if isinstance(error, _BodyTooLarge):
                    read_limit = error.limit
            else:
                replayed = False

                async def replay() -> Message:
                    nonlocal replayed
                    if not replayed:
                        replayed = True
                        return {
                            "type": "http.request",
                            "body": body,
                            "more_body": False,
                        }
                    return await receive()

                await self.app(scope, replay, send)
        finally:
            self._finish_buffering(address, small)

        if read_error is _BodyDisconnected:
            return
        if read_error is _BodyReadTimeout:
            await self._request_timeout(scope, receive, send)
            return
        if read_error is _BodyTooLarge:
            await self._too_large(read_limit, scope, receive, send)
            return
        if read_error is DirectoryUnavailable:
            await self._busy(scope, receive, send)

    async def _read_body(
        self,
        scope: Scope,
        receive: Receive,
        *,
        limit: int,
        upload_limit: int | None,
        session_checked: bool,
    ) -> bytes:
        body = bytearray()
        size = 0
        clock = asyncio.get_running_loop().time
        started = clock()
        while True:
            # The deadline is for the whole body, and moves when the session check raises the limit.
            deadline = started + BODY_READ_TIMEOUT * limit / self.default
            try:
                # With no time left, wait_for times out even if a message is waiting.
                message = await asyncio.wait_for(receive(), deadline - clock())
            except TimeoutError as error:
                raise _BodyReadTimeout() from error
            if message["type"] == "http.disconnect":
                raise _BodyDisconnected()
            if message["type"] != "http.request":
                raise _BodyDisconnected()
            # A receive that never yields can return late without wait_for noticing.
            if clock() >= deadline:
                raise _BodyReadTimeout()
            chunk = message.get("body", b"")
            next_size = size + len(chunk)
            if upload_limit is not None and not session_checked and next_size > self.default:
                limit = (
                    upload_limit
                    if await run_in_threadpool(_has_live_session, scope)
                    else self.default
                )
                session_checked = True
            if next_size > limit:
                raise _BodyTooLarge(limit)
            body.extend(chunk)
            size = next_size
            if not message.get("more_body", False):
                return bytes(body)

    def _start_buffering(self, address: str | None, small: bool) -> bool:
        per_address = MAX_SMALL_BODIES_PER_ADDRESS if small else MAX_BUFFERING_PER_ADDRESS
        with self._buffering_lock:
            held = self._buffering_by_address.get((address, small), 0)
            if held >= per_address:
                return False
            if not small:
                if self._buffering_bodies >= MAX_BUFFERING_BODIES:
                    return False
                self._buffering_bodies += 1
            self._buffering_by_address[address, small] = held + 1
            return True

    def _finish_buffering(self, address: str | None, small: bool) -> None:
        with self._buffering_lock:
            if not small:
                self._buffering_bodies -= 1
            remaining = self._buffering_by_address[address, small] - 1
            if remaining:
                self._buffering_by_address[address, small] = remaining
            else:
                del self._buffering_by_address[address, small]

    @staticmethod
    async def _busy(scope: Scope, receive: Receive, send: Send) -> None:
        response = error_response(
            503,
            "busy_try_again",
            "Duckets is busy. Try again.",
            headers={"Connection": "close"},
        )
        await response(scope, receive, send)

    @staticmethod
    async def _request_timeout(scope: Scope, receive: Receive, send: Send) -> None:
        response = error_response(
            408,
            "request_timeout",
            "The request took too long to send.",
            headers={"Connection": "close"},
        )
        await response(scope, receive, send)

    @staticmethod
    async def _too_large(limit: int, scope: Scope, _receive: Receive, send: Send) -> None:
        mebibytes = limit // 1_048_576
        response = error_response(
            413,
            "body_too_large",
            f"The request body is larger than {mebibytes} MB.",
            headers={"Connection": "close"},
        )
        await response(scope, _receive, send)


def _has_live_session(scope: Scope) -> bool:
    app = scope.get("app")
    if app is None:
        return False
    token = Request(scope).cookies.get("duckets_session")
    if token is None:
        return False
    try:
        return app.state.sessions.is_live(token, datetime.now(UTC))
    except Exception as error:
        logger.warning("Session lookup for body limit failed: %s", type(error).__name__)
        raise DirectoryUnavailable() from error
