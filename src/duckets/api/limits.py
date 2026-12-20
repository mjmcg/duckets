"""Bound request bodies before routing or request dependencies run."""

import logging
import re
from datetime import UTC, datetime

from starlette.concurrency import run_in_threadpool
from starlette.datastructures import Headers
from starlette.requests import Request
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from duckets.api.errors import error_response
from duckets.auth.sessions import (
    _ABSOLUTE_LIFETIME,
    _IDLE_LIFETIME,
    _lookup_session,
    _stamp,
    _token_hash,
)

MAX_BODY_BYTES = 1_048_576
MAX_UPLOAD_BYTES = 10_485_760
SNAPSHOT_PATH = r"^/api/households/[0-9a-f]{16}/imports/snapshot$"
logger = logging.getLogger("duckets")


class BodyLimitMiddleware:
    def __init__(self, app: ASGIApp, default: int, uploads: dict[str, int]) -> None:
        self.app = app
        self.default = default
        self.uploads = tuple((re.compile(pattern), limit) for pattern, limit in uploads.items())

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
            limit = (
                upload_limit if await run_in_threadpool(_has_live_session, scope) else self.default
            )
            session_checked = True
        if any(length > limit for length in lengths):
            await self._too_large(limit, scope, receive, send)
            return

        messages: list[Message] = []
        size = 0
        while True:
            message = await receive()
            messages.append(message)
            if message["type"] != "http.request":
                break
            size += len(message.get("body", b""))
            if upload_limit is not None and not session_checked and size > self.default:
                limit = (
                    upload_limit
                    if await run_in_threadpool(_has_live_session, scope)
                    else self.default
                )
                session_checked = True
            if size > limit:
                await self._too_large(limit, scope, receive, send)
                return
            if not message.get("more_body", False):
                break

        pending = iter(messages)

        async def replay() -> Message:
            try:
                return next(pending)
            except StopIteration:
                return await receive()

        await self.app(scope, replay, send)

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
    now = datetime.now(UTC)
    try:
        with app.state.directory.read() as connection:
            return (
                _lookup_session(
                    connection,
                    _token_hash(token),
                    absolute_cutoff=_stamp(now - _ABSOLUTE_LIFETIME),
                    idle_cutoff=_stamp(now - _IDLE_LIFETIME),
                )
                is not None
            )
    except Exception as error:
        logger.warning("Session lookup for body limit failed: %s", type(error).__name__)
        return False
