"""Bound request bodies before routing or request dependencies run."""

import re

from starlette.datastructures import Headers
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from duckets.api.errors import error_response

MAX_BODY_BYTES = 1_048_576
MAX_UPLOAD_BYTES = 10_485_760
SNAPSHOT_PATH = r"^/api/households/[0-9a-f]{16}/imports/snapshot$"


class BodyLimitMiddleware:
    def __init__(self, app: ASGIApp, default: int, uploads: dict[str, int]) -> None:
        self.app = app
        self.default = default
        self.uploads = tuple((re.compile(pattern), limit) for pattern, limit in uploads.items())

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        limit = next(
            (limit for pattern, limit in self.uploads if pattern.fullmatch(scope["path"])),
            self.default,
        )
        lengths = Headers(scope=scope).getlist("content-length")
        if any(length.isdigit() and int(length) > limit for length in lengths):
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
        )
        await response(scope, _receive, send)
