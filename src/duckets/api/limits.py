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
SNAPSHOT_PATH = r"^/api/households/[0-9a-f]{16}/imports/snapshot$"
logger = logging.getLogger("duckets")
_BODYLESS_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


class BodyLimitMiddleware:
    def __init__(self, app: ASGIApp, default: int, uploads: dict[str, int]) -> None:
        self.app = app
        self.default = default
        self.uploads = tuple((re.compile(pattern), limit) for pattern, limit in uploads.items())
        self._buffering_bodies = 0
        self._buffering_lock = threading.Lock()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        upload_limit = next(
            (limit for pattern, limit in self.uploads if pattern.fullmatch(scope["path"])),
            None,
        )
        lengths = tuple(
            int(length)
            for length in Headers(scope=scope).getlist("content-length")
            if length.isascii() and length.isdigit()
        )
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

        if lengths and not any(length > 0 for length in lengths):
            await self.app(scope, receive, send)
            return

        pending_message: Message | None = None
        if not lengths and scope["method"] in _BODYLESS_METHODS:
            try:
                pending_message = await asyncio.wait_for(receive(), BODY_READ_TIMEOUT)
            except TimeoutError:
                await self._request_timeout(scope, receive, send)
                return
            if pending_message["type"] == "http.disconnect":
                return
            if pending_message["type"] != "http.request":
                return
            if not pending_message.get("body") and not pending_message.get("more_body", False):
                replayed = False
                empty_message = pending_message

                async def replay_empty() -> Message:
                    nonlocal replayed
                    if not replayed:
                        replayed = True
                        return empty_message
                    return await receive()

                await self.app(scope, replay_empty, send)
                return

        if not self._start_buffering():
            await self._busy(scope, receive, send)
            return

        body = bytearray()
        size = 0
        try:
            while True:
                if pending_message is not None:
                    message = pending_message
                    pending_message = None
                else:
                    try:
                        message = await asyncio.wait_for(receive(), BODY_READ_TIMEOUT)
                    except TimeoutError:
                        await self._request_timeout(scope, receive, send)
                        return
                if message["type"] == "http.disconnect":
                    return
                if message["type"] != "http.request":
                    return
                body.extend(message.get("body", b""))
                size += len(message.get("body", b""))
                if upload_limit is not None and not session_checked and size > self.default:
                    try:
                        live_session = await run_in_threadpool(_has_live_session, scope)
                    except DirectoryUnavailable:
                        await self._busy(scope, receive, send)
                        return
                    limit = upload_limit if live_session else self.default
                    session_checked = True
                if size > limit:
                    await self._too_large(limit, scope, receive, send)
                    return
                if not message.get("more_body", False):
                    break
        finally:
            self._finish_buffering()

        replayed = False

        async def replay() -> Message:
            nonlocal replayed
            if not replayed:
                replayed = True
                return {
                    "type": "http.request",
                    "body": bytes(body),
                    "more_body": False,
                }
            return await receive()

        await self.app(scope, replay, send)

    def _start_buffering(self) -> bool:
        with self._buffering_lock:
            if self._buffering_bodies >= MAX_BUFFERING_BODIES:
                return False
            self._buffering_bodies += 1
            return True

    def _finish_buffering(self) -> None:
        with self._buffering_lock:
            self._buffering_bodies -= 1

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
