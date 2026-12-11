import json
from datetime import date
from decimal import Decimal
from urllib.parse import parse_qs, urlsplit

import pytest

from tests.prices import CANDLES, FINNHUB_QUOTE, TOKEN, RecordingFetcher

START = date(2026, 1, 5)
END = date(2026, 1, 7)


def test_finnhub_latest() -> None:
    from duckets.prices.finnhub import FinnhubProvider
    from duckets.prices.provider import Quote

    fetcher = RecordingFetcher()
    provider = FinnhubProvider(TOKEN, fetcher)
    assert provider.latest("ABCX") == Quote("ABCX", END, Decimal("103.25"), "finnhub")


def test_finnhub_token_in_header_not_url() -> None:
    from duckets.prices.finnhub import FinnhubProvider
    from duckets.prices.provider import Quote

    fetcher = RecordingFetcher()

    def windowed_fetcher(url: str, headers: dict[str, str]) -> tuple[int, dict[str, str], bytes]:
        status, response_headers, body = fetcher(url, headers)
        parts = urlsplit(url)
        if parts.path != CANDLES:
            return status, response_headers, body
        query = parse_qs(parts.query)
        lower, upper = int(query["from"][0]), int(query["to"][0])
        payload = json.loads(body)
        rows = [i for i, timestamp in enumerate(payload["t"]) if lower <= timestamp <= upper]
        for field in ("c", "h", "l", "o", "t", "v"):
            payload[field] = [payload[field][i] for i in rows]
        return status, response_headers, json.dumps(payload).encode()

    provider = FinnhubProvider(TOKEN, windowed_fetcher)
    provider.latest("ABCX")
    assert provider.history("ABCX", START, END) == [
        Quote("ABCX", START, Decimal("101.25"), "finnhub"),
        Quote("ABCX", END, Decimal("103.25"), "finnhub"),
    ]
    for url, headers in fetcher.calls:
        assert TOKEN not in url
        assert urlsplit(url).netloc == "finnhub.io"
        assert headers == {"X-Finnhub-Token": TOKEN}
    assert [parse_qs(urlsplit(url).query) for url, _ in fetcher.calls] == [
        {"symbol": ["ABCX"]},
        {"symbol": ["ABCX"], "resolution": ["D"], "from": ["1767571200"], "to": ["1767830400"]},
    ]


def test_finnhub_no_data_raises() -> None:
    from duckets.prices.finnhub import FinnhubProvider
    from duckets.prices.provider import ProviderError

    fetcher = RecordingFetcher()
    provider = FinnhubProvider(TOKEN, fetcher)
    for status, fixture in ((200, "finnhub-no-data.json"), (403, "finnhub-forbidden.json")):
        fetcher.serve(CANDLES, fixture, status)
        with pytest.raises(ProviderError):
            provider.history("ABCX", START, END)
    for body in (b'{"t":1767796200}', b'{"c":0,"o":101.25,"t":1767796200}', b'{"c":101.25}'):
        fetcher.responses[FINNHUB_QUOTE] = (200, {}, body)
        with pytest.raises(ProviderError):
            provider.latest("ABCX")
