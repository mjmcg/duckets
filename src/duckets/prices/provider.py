# Ported from Wealthfolio (https://github.com/afadil/wealthfolio),
# crates/market-data/src/provider/traits.rs at commit b756a98, AGPL-3.0. Copyright the
# Wealthfolio contributors. Modified for Duckets: synchronous daily closes, injectable HTTP,
# and sanitized errors that distinguish no data from provider failures.
"""Shared interfaces and HTTP transport for daily market prices."""

import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal, DecimalException
from http.client import HTTPException
from typing import Never, Protocol
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, Request, build_opener

_EPOCH = date(1970, 1, 1)
_DAY_SECONDS = 86_400


@dataclass(frozen=True)
class Quote:
    symbol: str
    day: date
    close: Decimal
    provider: str


class ProviderError(Exception):
    """A provider failure described without credentials or request URLs."""


class NoData(ProviderError):
    """The provider answered but has no prices for the requested symbol or range."""


class NotSupported(ProviderError):
    """The provider cannot serve this request."""


class Fetcher(Protocol):
    def __call__(self, url: str, headers: dict[str, str]) -> tuple[int, dict[str, str], bytes]: ...


class _NoRedirect(HTTPRedirectHandler):
    # urllib would otherwise forward the supplied credentials to the redirect target.
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def urllib_fetcher(url: str, headers: dict[str, str]) -> tuple[int, dict[str, str], bytes]:
    try:
        response = build_opener(_NoRedirect()).open(Request(url, headers=headers), timeout=20)
    except HTTPError as error:
        response = error
    with response:
        response_headers: dict[str, str] = {}
        for name, value in response.headers.items():
            response_headers.setdefault(name.lower(), value)
        return response.code, response_headers, response.read()


class PriceProvider(Protocol):
    id: str
    priority: int

    def supports(self, symbol: str) -> bool: ...
    def latest(self, symbol: str) -> Quote: ...
    def history(self, symbol: str, start: date, end: date) -> list[Quote]: ...


def _raise_sanitized_error(message: str) -> Never:
    try:
        raise ProviderError(message)
    except ProviderError as error:
        # Even outside our handlers, Python may chain an exception the caller is handling.
        error.__context__ = None
        raise


def _fetch(
    fetcher: Fetcher, operation: str, url: str, headers: dict[str, str]
) -> tuple[int, dict[str, str], bytes]:
    try:
        return fetcher(url, headers)
    except (OSError, HTTPException, ValueError, ProviderError):
        pass
    _raise_sanitized_error(f"{operation} request failed")


def _json_object(
    body: bytes, operation: str, *, parse_float: Callable[[str], float | Decimal] = float
) -> dict[str, object]:
    try:
        payload = json.loads(body, parse_float=parse_float)
    except (ValueError, DecimalException, RecursionError):
        pass
    else:
        if isinstance(payload, dict):
            return payload
        raise ProviderError(f"{operation} returned an invalid response")
    _raise_sanitized_error(f"{operation} returned invalid JSON")


def _utc_midnight(day: date) -> int:
    return (day - _EPOCH).days * _DAY_SECONDS


def _utc_day(timestamp: int) -> date:
    return datetime.fromtimestamp(timestamp, UTC).date()
