from datetime import date, datetime
from decimal import Decimal
from urllib.parse import parse_qs, urlsplit

import pytest

from tests.prices import CANDLES, CHART, COOKIE, CRUMB, FINNHUB_QUOTE, TOKEN, RecordingFetcher

START = date(2026, 1, 5)
END = date(2026, 1, 7)


def test_yahoo_latest_and_history(monkeypatch: pytest.MonkeyPatch) -> None:
    from duckets.prices import yahoo
    from duckets.prices.provider import Quote

    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 1, 7, 16, tzinfo=tz)

    monkeypatch.setattr(yahoo, "datetime", FixedDatetime)
    fetcher = RecordingFetcher()
    provider = yahoo.YahooProvider(fetcher)
    expected = [
        Quote("ABCX", START, Decimal("101.25"), "yahoo"),
        Quote("ABCX", date(2026, 1, 6), Decimal("102.123456"), "yahoo"),
        Quote("ABCX", END, Decimal("103.234568"), "yahoo"),
    ]
    quotes = provider.history("ABCX", START, END)
    assert quotes == expected
    assert quotes[0].close.as_tuple().exponent == -2
    assert provider.latest("ABCX") == expected[-1]
    assert [parse_qs(urlsplit(url).query) for url, _ in fetcher.calls[2:]] == [
        {
            "interval": ["1d"],
            "period1": ["1767571200"],
            "period2": ["1767830400"],
            "crumb": ["crumb-xyz"],
        },
        {
            "interval": ["1d"],
            "period1": ["1767398400"],
            "period2": ["1767830400"],
            "crumb": ["crumb-xyz"],
        },
    ]


def test_yahoo_skips_null_closes() -> None:
    from duckets.prices.provider import Quote
    from duckets.prices.yahoo import YahooProvider

    fetcher = RecordingFetcher()
    fetcher.serve(CHART, "yahoo-null-close.json")
    provider = YahooProvider(fetcher)
    expected = Quote("ABCX", START, Decimal("101.25"), "yahoo")
    assert provider.history("ABCX", START, END) == [expected]
    assert provider.latest("ABCX") == expected


def test_yahoo_crumb_fetched_once() -> None:
    from duckets.prices.yahoo import YahooProvider

    fetcher = RecordingFetcher()
    provider = YahooProvider(fetcher)
    provider.history("ABCX", START, END)
    provider.history("ABCX", START, END)
    assert [(urlsplit(url).netloc, urlsplit(url).path) for url, _ in fetcher.calls] == [
        ("fc.yahoo.com", ""),
        ("query1.finance.yahoo.com", CRUMB),
        ("query1.finance.yahoo.com", CHART),
        ("query1.finance.yahoo.com", CHART),
    ]
    assert "Cookie" not in fetcher.calls[0][1]
    assert fetcher.calls[1][1]["User-Agent"].startswith("Mozilla/5.0")
    assert [headers["Cookie"] for _, headers in fetcher.calls[1:]] == [COOKIE] * 3


def test_yahoo_error_raises_provider_error() -> None:
    from duckets.prices.provider import ProviderError
    from duckets.prices.yahoo import YahooProvider

    fetcher = RecordingFetcher()
    provider = YahooProvider(fetcher)
    for status in (200, 500):
        fetcher.serve(CHART, "yahoo-error.json", status)
        with pytest.raises(ProviderError):
            provider.history("ABCX", START, END)
    for body in (
        b'{"chart":{"result":[],"error":null}}',
        b'{"chart":{"result":[{"meta":{"gmtoffset":0},"timestamp":[1767623400],'
        b'"indicators":{"quote":[{"close":[null]}]}}],"error":null}}',
        b"not JSON",
    ):
        fetcher.responses[CHART] = (200, {}, body)
        with pytest.raises(ProviderError):
            provider.history("ABCX", START, END)
    fetcher.responses["/"] = (404, {}, b"")
    with pytest.raises(ProviderError):
        YahooProvider(fetcher).history("ABCX", START, END)


def test_requests_carry_only_symbol_and_dates() -> None:
    from duckets.prices.finnhub import FinnhubProvider
    from duckets.prices.provider import ProviderError
    from duckets.prices.yahoo import YahooProvider

    fetcher = RecordingFetcher()
    yahoo = YahooProvider(fetcher)
    finnhub = FinnhubProvider(TOKEN, fetcher)
    assert yahoo.supports("ABCX")
    assert yahoo.supports("^ABCX.A-2=Z")
    assert not yahoo.supports("ABCXABCDEFGHI")
    assert finnhub.supports("ABCX")
    assert finnhub.supports("ABCX-2.A")
    assert not finnhub.supports("^ABCX")
    assert not finnhub.supports("ABCXABCDEFG")
    for provider in (yahoo, finnhub):
        provider.latest("ABCX")
        provider.history("ABCX", START, END)
        for invalid in ("", "abcx", "ABCX?account=secret", "ABCX/secret", "ABCX\n"):
            assert not provider.supports(invalid)
            with pytest.raises(ProviderError):
                provider.latest(invalid)
            with pytest.raises(ProviderError):
                provider.history(invalid, START, END)

    allowed = {"interval", "period1", "period2", "crumb", "symbol", "resolution", "from", "to"}
    assert [urlsplit(url).path for url, _ in fetcher.calls] == [
        "",
        CRUMB,
        CHART,
        CHART,
        FINNHUB_QUOTE,
        CANDLES,
    ]
    for url, _ in fetcher.calls:
        parts = urlsplit(url)
        assert parts.scheme == "https"
        assert parts.netloc in {"fc.yahoo.com", "query1.finance.yahoo.com", "finnhub.io"}
        assert not parts.fragment
        assert set(parse_qs(parts.query, keep_blank_values=True)) <= allowed


def test_provider_error_message_has_no_secrets() -> None:
    from duckets.prices.finnhub import FinnhubProvider
    from duckets.prices.provider import ProviderError
    from duckets.prices.yahoo import YahooProvider

    fetcher = RecordingFetcher()
    fetcher.serve(CHART, "yahoo-error.json")
    fetcher.serve(CANDLES, "finnhub-forbidden.json", 403)
    fetcher.serve(FINNHUB_QUOTE, "finnhub-forbidden.json", 200)

    def failing_fetcher(url: str, headers: dict[str, str]) -> tuple[int, dict[str, str], bytes]:
        if urlsplit(url).path in {CHART, FINNHUB_QUOTE}:
            raise OSError(f"transport failed: {url} {headers}")
        return fetcher(url, headers)

    for yahoo in (YahooProvider(fetcher), YahooProvider(failing_fetcher)):
        with pytest.raises(ProviderError) as failure:
            yahoo.latest("ABCX")
        for secret in ("?symbol=", "?interval=", "crumb-xyz", COOKIE):
            assert secret not in str(failure.value)
    for finnhub in (FinnhubProvider(TOKEN, fetcher), FinnhubProvider(TOKEN, failing_fetcher)):
        with pytest.raises(ProviderError) as latest:
            finnhub.latest("ABCX")
        with pytest.raises(ProviderError) as history:
            finnhub.history("ABCX", START, END)
        for failure in (latest, history):
            assert TOKEN not in str(failure.value)
            assert "?symbol=" not in str(failure.value)
