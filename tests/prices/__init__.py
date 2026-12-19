"""Synthetic responses for the price providers."""

from pathlib import Path
from urllib.parse import urlsplit

CHART = "/v8/finance/chart/ABCX"
CRUMB = "/v1/test/getcrumb"
FINNHUB_QUOTE = "/api/v1/quote"
CANDLES = "/api/v1/stock/candle"
COOKIE = "A1=test-cookie"
TOKEN = "test-key-123"
FIXTURES = Path(__file__).with_name("fixtures")

type Response = tuple[int, dict[str, str], bytes]


class RecordingFetcher:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, str]]] = []
        self.responses: dict[str, Response] = {
            "/": (404, {"set-cookie": f"{COOKIE}; Path=/; Secure"}, b""),
            CRUMB: (200, {}, b"crumb-xyz"),
        }
        self.serve(CHART, "yahoo-chart.json")
        self.serve(FINNHUB_QUOTE, "finnhub-quote.json")
        self.serve(CANDLES, "finnhub-candles.json")

    def serve(self, path: str, filename: str, status: int = 200) -> None:
        self.responses[path] = (status, {}, (FIXTURES / filename).read_bytes())

    def __call__(self, url: str, headers: dict[str, str]) -> Response:
        self.calls.append((url, headers.copy()))
        return self.responses[urlsplit(url).path or "/"]
