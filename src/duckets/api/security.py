"""Restrict HTTP requests to trusted hosts and require intent for writes."""

import ipaddress
import re
from collections.abc import Sequence

from starlette.datastructures import Headers
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from duckets.api.errors import error_response
from duckets.settings import Settings

_HOST = re.compile(r"(?:\[([0-9A-Fa-f:.]+)\]|([A-Za-z0-9._-]+))(?::[0-9]+)?")
_MUTATING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
_SECURITY_HEADERS = (
    (
        b"content-security-policy",
        b"default-src 'self'; img-src 'self' data:; object-src 'none'; "
        b"base-uri 'none'; frame-ancestors 'none'; form-action 'self'",
    ),
    (b"x-content-type-options", b"nosniff"),
    (b"referrer-policy", b"same-origin"),
)


def allowed_hosts(settings: Settings) -> frozenset[str]:
    hosts = {_normalize_host(host) for host in ("127.0.0.1", "localhost", "::1", *settings.hosts)}
    if _is_loopback(settings.host):
        hosts.add(_normalize_host(settings.host))
    return frozenset(hosts)


def _is_loopback(value: str) -> bool:
    if value == "localhost":
        return True
    try:
        return ipaddress.ip_address(value).is_loopback
    except ValueError:
        return False


def _normalize_host(value: str) -> str:
    try:
        return str(ipaddress.ip_address(value))
    except ValueError:
        return value.lower()


class LocalOnlyMiddleware:
    def __init__(
        self,
        app: ASGIApp,
        hosts: frozenset[str],
        trusted_proxies: Sequence[str] = (),
    ) -> None:
        self.app = app
        self.hosts = frozenset(host.lower() for host in hosts)
        self.proxy_headers_enabled = bool(trusted_proxies)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            headers = Headers(scope=scope)
            hosts = headers.getlist("host")
            match = _HOST.fullmatch(hosts[0]) if len(hosts) == 1 else None
            host = _normalize_host(match[1] or match[2]) if match is not None else None
            client = scope.get("client")
            local_client = client is not None and _is_loopback(client[0])
            if host is None or host not in self.hosts or (_is_loopback(host) and not local_client):
                response = error_response(400, "unknown_host", "This host is not allowed.")
                await response(scope, receive, send)
                return
            forwarded = (
                headers.getlist("x-forwarded-for"),
                headers.getlist("x-forwarded-proto"),
                headers.getlist("forwarded"),
            )
            direct = not any(forwarded) and local_client and _is_loopback(host)
            forwarded_proto = forwarded[1][-1].strip() if forwarded[1] else None
            if (
                self.proxy_headers_enabled
                and not direct
                and (scope.get("scheme", "http") != "https" or forwarded_proto != "https")
            ):
                response = error_response(
                    400,
                    "https_required",
                    "Use the https address.",
                )
                await response(scope, receive, send)
                return
        await self.app(scope, receive, send)


class RequestIntentMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            headers = Headers(scope=scope)
            if scope["method"] in _MUTATING_METHODS and headers.getlist("x-duckets-request") != [
                "1"
            ]:
                response = error_response(
                    403, "missing_request_header", "This request requires X-Duckets-Request: 1."
                )
                await response(scope, receive, send)
                return
        await self.app(scope, receive, send)


class SecurityHeadersMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def secured(message: Message) -> None:
            if message["type"] == "http.response.start":
                existing = [
                    (name, value)
                    for name, value in message["headers"]
                    if name.lower() not in {header[0] for header in _SECURITY_HEADERS}
                    and not name.lower().startswith(b"access-control-")
                ]
                additions = list(_SECURITY_HEADERS)
                if scope.get("scheme", "http") == "https":
                    additions.append((b"strict-transport-security", b"max-age=31536000"))
                message["headers"] = [*existing, *additions]
            await send(message)

        await self.app(scope, receive, secured)
