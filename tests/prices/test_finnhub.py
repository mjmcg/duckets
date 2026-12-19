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
    from duckets.prices.provider import ProviderError, Quote

    fetcher = RecordingFetcher()
    provider = FinnhubProvider(TOKEN, fetcher)
    assert provider.latest("ABCX") == Quote("ABCX", END, Decimal("103.25"), "finnhub")
    fetcher.responses[FINNHUB_QUOTE] = (200, {}, b'{"c":101.25}')
    with pytest.raises(ProviderError) as failure:
        provider.latest("ABCX")
    assert type(failure.value) is ProviderError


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
        assert headers == {"X-Finnhub-Token": TOKEN, "User-Agent": "duckets"}
    assert [parse_qs(urlsplit(url).query) for url, _ in fetcher.calls] == [
        {"symbol": ["ABCX"]},
        {"symbol": ["ABCX"], "resolution": ["D"], "from": ["1767571200"], "to": ["1767830400"]},
    ]


def test_finnhub_candle_403_is_not_supported() -> None:
    from duckets.prices.finnhub import FinnhubProvider
    from duckets.prices.provider import ProviderError

    fetcher = RecordingFetcher()
    fetcher.serve(CANDLES, "finnhub-forbidden.json", 403)
    fetcher.serve(FINNHUB_QUOTE, "finnhub-forbidden.json", 403)
    provider = FinnhubProvider(TOKEN, fetcher)
    with pytest.raises(ProviderError) as candle_failure:
        provider.history("ABCX", START, END)
    assert type(candle_failure.value).__name__ == "NotSupported"
    with pytest.raises(ProviderError) as quote_failure:
        provider.latest("ABCX")
    assert type(quote_failure.value) is ProviderError


@pytest.mark.parametrize("fixture", ["finnhub-no-data.json", "finnhub-candles.json"])
def test_finnhub_no_data_is_no_data(fixture: str) -> None:
    from duckets.prices.finnhub import FinnhubProvider
    from duckets.prices.provider import ProviderError

    fetcher = RecordingFetcher()
    fetcher.serve(CANDLES, fixture)
    outside_candle_dates = date(2026, 1, 12)
    with pytest.raises(ProviderError) as failure:
        FinnhubProvider(TOKEN, fetcher).history("ABCX", outside_candle_dates, outside_candle_dates)
    assert type(failure.value).__name__ == "NoData"


def test_finnhub_candles_with_no_closes_are_no_data() -> None:
    from duckets.prices.finnhub import FinnhubProvider
    from duckets.prices.provider import NoData

    fetcher = RecordingFetcher()
    fetcher.responses[CANDLES] = (200, {}, b'{"s":"ok","t":[1767796200],"c":[null]}')
    with pytest.raises(NoData):
        FinnhubProvider(TOKEN, fetcher).history("ABCX", START, END)


@pytest.mark.parametrize("body", [b'{"t":1767796200}', b'{"c":0,"o":101.25,"t":1767796200}'])
def test_finnhub_unknown_symbol_latest_is_no_data(body: bytes) -> None:
    from duckets.prices.finnhub import FinnhubProvider
    from duckets.prices.provider import ProviderError

    fetcher = RecordingFetcher()
    fetcher.responses[FINNHUB_QUOTE] = (200, {}, body)
    with pytest.raises(ProviderError) as failure:
        FinnhubProvider(TOKEN, fetcher).latest("ABCX")
    assert type(failure.value).__name__ == "NoData"


def test_finnhub_sends_user_agent() -> None:
    from duckets.prices.finnhub import FinnhubProvider

    fetcher = RecordingFetcher()
    provider = FinnhubProvider(TOKEN, fetcher)
    provider.latest("ABCX")
    provider.history("ABCX", START, END)
    assert [headers.get("User-Agent") for _, headers in fetcher.calls] == ["duckets"] * 2
