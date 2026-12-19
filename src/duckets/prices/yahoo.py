# Ported from Wealthfolio (https://github.com/afadil/wealthfolio),
# crates/market-data/src/provider/yahoo/mod.rs at commit b756a98, AGPL-3.0. Copyright the
# Wealthfolio contributors. Modified for Duckets: USD chart-only quotes and instance-local
# auth with one refresh attempt when rejected.
"""Yahoo Finance daily closes."""

import re
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_HALF_EVEN, Context, Decimal, DecimalException, localcontext
from urllib.parse import quote, urlencode

from duckets.prices.provider import (
    _DAY_SECONDS,
    Fetcher,
    NoData,
    NotSupported,
    ProviderError,
    Quote,
    _fetch,
    _json_object,
    _raise_sanitized_error,
    _utc_day,
    _utc_midnight,
    urllib_fetcher,
)

_QUERY_URL = "https://query1.finance.yahoo.com"
_USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
_SYMBOL = re.compile(r"[A-Z0-9.\-^=]{1,12}")
_PRICE_UNIT = Decimal("0.000001")


class YahooProvider:
    id = "yahoo"
    priority = 1

    def __init__(self, fetcher: Fetcher = urllib_fetcher) -> None:
        self._fetcher = fetcher
        self._auth: tuple[str, str] | None = None

    def supports(self, symbol: str) -> bool:
        return _SYMBOL.fullmatch(symbol) is not None

    def _authenticate(self) -> tuple[str, str]:
        if self._auth is not None:
            return self._auth

        # The cookie endpoint can return a usable cookie even on HTTP 404.
        _, headers, _ = _fetch(
            self._fetcher, "Yahoo cookie", "https://fc.yahoo.com", {"User-Agent": _USER_AGENT}
        )
        cookie = headers.get("set-cookie", "").partition(";")[0].strip()
        if not cookie:
            raise ProviderError("Yahoo did not return a cookie")

        status, _, body = _fetch(
            self._fetcher,
            "Yahoo crumb",
            f"{_QUERY_URL}/v1/test/getcrumb",
            {"Cookie": cookie, "User-Agent": _USER_AGENT},
        )
        if status != 200:
            raise ProviderError("Yahoo crumb request failed")
        try:
            crumb = body.decode("utf-8").strip()
        except UnicodeError:
            crumb = None
        if crumb is None:
            _raise_sanitized_error("Yahoo returned an invalid crumb")
        if not crumb:
            raise ProviderError("Yahoo did not return a crumb")
        self._auth = (cookie, crumb)
        return self._auth

    def latest(self, symbol: str) -> Quote:
        today = datetime.now(UTC).date()
        return self.history(symbol, today - timedelta(days=4), today)[-1]

    def history(self, symbol: str, start: date, end: date) -> list[Quote]:
        if not self.supports(symbol):
            raise ProviderError("Yahoo does not support this symbol")
        if start > end:
            raise ProviderError("Yahoo history start is after end")

        for _ in range(2):
            cookie, crumb = self._authenticate()
            query = urlencode(
                {
                    "interval": "1d",
                    "period1": _utc_midnight(start),
                    "period2": _utc_midnight(end) + _DAY_SECONDS,
                    "crumb": crumb,
                }
            )
            status, _, body = _fetch(
                self._fetcher,
                "Yahoo chart",
                f"{_QUERY_URL}/v8/finance/chart/{quote(symbol, safe='')}?{query}",
                {"Cookie": cookie, "User-Agent": _USER_AGENT},
            )
            if status not in (401, 403):
                break
            self._auth = None
        else:
            raise ProviderError("Yahoo chart authentication failed")
        if status == 404:
            raise NoData("Yahoo found no chart")
        if status != 200:
            raise ProviderError("Yahoo chart request failed")
        chart = _json_object(body, "Yahoo chart").get("chart")
        if not isinstance(chart, dict):
            raise ProviderError("Yahoo returned an invalid chart")
        error = chart.get("error")
        if isinstance(error, dict) and error.get("code") == "Not Found":
            raise NoData("Yahoo found no chart")
        if error is not None:
            raise ProviderError("Yahoo rejected the chart request")

        quotes: list[tuple[int, Quote]] = []
        try:
            result = chart["result"][0]
            meta = result["meta"]
            if "currency" in meta and meta["currency"] != "USD":
                raise NotSupported("Yahoo chart currency is not USD")
            offset = meta["gmtoffset"]
            timestamps = result["timestamp"]
            closes = result["indicators"]["quote"][0]["close"]
            if (
                type(offset) is not int
                or not isinstance(timestamps, list)
                or not isinstance(closes, list)
            ):
                raise ValueError
            for timestamp, close in zip(timestamps, closes, strict=True):
                if close is None:
                    continue
                if type(timestamp) is not int or type(close) not in (int, float):
                    raise ValueError
                day = _utc_day(timestamp + offset)
                quotes.append((timestamp, Quote(symbol, day, _close_price(close), self.id)))
        except (
            IndexError,
            KeyError,
            TypeError,
            ValueError,
            OverflowError,
            OSError,
            DecimalException,
        ):
            pass
        else:
            if not quotes:
                raise NoData("Yahoo chart had no closes")
            return [item for _, item in sorted(quotes, key=lambda row: row[0])]
        _raise_sanitized_error("Yahoo returned invalid chart data")


def _close_price(raw: int | float) -> Decimal:
    close = Decimal(repr(raw))
    if not close.is_finite():
        raise ValueError
    # Allow for six fractional digits and a possible carry at the rounding boundary.
    with localcontext(Context(prec=max(28, close.adjusted() + 8), rounding=ROUND_HALF_EVEN)):
        return close.quantize(_PRICE_UNIT).normalize()
