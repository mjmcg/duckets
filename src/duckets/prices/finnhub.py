# Ported from Wealthfolio (https://github.com/afadil/wealthfolio),
# crates/market-data/src/provider/finnhub/mod.rs at commit b756a98, AGPL-3.0. Copyright the
# Wealthfolio contributors. Modified for Duckets: US tickers and daily closes, with distinct
# errors for missing prices and unavailable candles, skipping missing candle closes.
"""Finnhub quotes and daily candles."""

import re
from datetime import date
from decimal import Decimal
from urllib.parse import urlencode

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

_BASE_URL = "https://finnhub.io/api/v1"
_SYMBOL = re.compile(r"[A-Z][A-Z0-9.\-]{0,9}")


class FinnhubProvider:
    id = "finnhub"
    priority = 2

    def __init__(self, api_key: str, fetcher: Fetcher = urllib_fetcher) -> None:
        self._api_key = api_key
        self._fetcher = fetcher

    def supports(self, symbol: str) -> bool:
        return _SYMBOL.fullmatch(symbol) is not None

    def _request(
        self, path: str, symbol: str, params: tuple[tuple[str, str | int], ...] = ()
    ) -> dict[str, object]:
        if not self.supports(symbol):
            raise ProviderError("Finnhub does not support this symbol")

        query = urlencode((("symbol", symbol), *params))
        status, _, body = _fetch(
            self._fetcher,
            "Finnhub",
            f"{_BASE_URL}{path}?{query}",
            {"X-Finnhub-Token": self._api_key, "User-Agent": "duckets"},
        )
        if path == "/stock/candle" and status == 403:
            raise NotSupported("Finnhub candle access is not available")
        if status != 200:
            raise ProviderError("Finnhub request failed")
        return _json_object(body, "Finnhub", parse_float=Decimal)

    def latest(self, symbol: str) -> Quote:
        payload = self._request("/quote", symbol)
        close = payload.get("c")
        if close is None or close == 0:
            raise NoData("Finnhub returned no current close")
        return self._quote(symbol, payload.get("t"), close)

    def history(self, symbol: str, start: date, end: date) -> list[Quote]:
        if start > end:
            raise ProviderError("Finnhub history start is after end")

        payload = self._request(
            "/stock/candle",
            symbol,
            (
                ("resolution", "D"),
                ("from", _utc_midnight(start)),
                ("to", _utc_midnight(end) + _DAY_SECONDS),
            ),
        )
        status = payload.get("s")
        if status == "no_data":
            raise NoData("Finnhub did not return candle data")
        if status != "ok":
            raise ProviderError("Finnhub did not return candle data")
        timestamps, closes = payload.get("t"), payload.get("c")
        if not isinstance(timestamps, list) or not isinstance(closes, list):
            raise ProviderError("Finnhub returned invalid candle data")
        if len(timestamps) != len(closes):
            raise ProviderError("Finnhub returned mismatched candle arrays")
        quotes: list[Quote] = []
        for timestamp, close in zip(timestamps, closes, strict=True):
            if close is None:
                continue
            quote = self._quote(symbol, timestamp, close)
            if start <= quote.day <= end:
                quotes.append(quote)
        if not quotes:
            raise NoData("Finnhub candles had no closes in the requested dates")
        return sorted(quotes, key=lambda quote: quote.day)

    def _quote(self, symbol: str, timestamp: object, close: object) -> Quote:
        if type(timestamp) is not int or not (type(close) is int or isinstance(close, Decimal)):
            raise ProviderError("Finnhub returned an invalid quote")
        try:
            day = _utc_day(timestamp)
        except (ValueError, OverflowError, OSError):
            pass
        else:
            return Quote(symbol, day, Decimal(close), self.id)
        _raise_sanitized_error("Finnhub returned an invalid quote timestamp")
