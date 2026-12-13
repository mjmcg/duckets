"""Restrict HTTP requests to trusted hosts and require intent for writes."""

import re

from starlette.datastructures import Headers
from starlette.types import ASGIApp, Receive, Scope, Send

from duckets.api.errors import error_response
from duckets.settings import Settings

_HOST = re.compile(r"(?:\[([0-9A-Fa-f:.]+)\]|([A-Za-z0-9._-]+))(?::[0-9]+)?")
_MUTATING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})


def allowed_hosts(settings: Settings) -> frozenset[str]:
    return frozenset({"127.0.0.1", "localhost", "::1", settings.host})


class LocalOnlyMiddleware:
    def __init__(self, app: ASGIApp, hosts: frozenset[str]) -> None:
        self.app = app
        self.hosts = frozenset(host.lower() for host in hosts)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            headers = Headers(scope=scope)
            hosts = headers.getlist("host")
            host = _HOST.fullmatch(hosts[0]) if len(hosts) == 1 else None
            if host is None or (host[1] or host[2]).lower() not in self.hosts:
                response = error_response(400, "unknown_host", "This host is not allowed.")
                await response(scope, receive, send)
                return
            if scope["method"] in _MUTATING_METHODS and headers.getlist("x-duckets-request") != [
                "1"
            ]:
                response = error_response(
                    403, "missing_request_header", "This request requires X-Duckets-Request: 1."
                )
                await response(scope, receive, send)
                return
        await self.app(scope, receive, send)
