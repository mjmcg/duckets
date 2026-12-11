from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from duckets.prices.provider import Quote

DAY = date(2026, 1, 7)


class StubProvider:
    def __init__(
        self, id: str, priority: int, *, failing: bool = False, supported: bool = True
    ) -> None:
        self.id = id
        self.priority = priority
        self.failing = failing
        self.supported = supported
        self.calls: list[tuple[str, ...]] = []

    def supports(self, symbol: str) -> bool:
        return self.supported

    def _quote(self, symbol: str) -> Quote:
        from duckets.prices.provider import ProviderError, Quote

        if self.failing:
            raise ProviderError("Synthetic provider failure")
        return Quote(symbol, DAY, Decimal("103.25"), self.id)

    def latest(self, symbol: str) -> Quote:
        self.calls.append((symbol,))
        return self._quote(symbol)

    def history(self, symbol: str, start: date, end: date) -> list[Quote]:
        self.calls.append((symbol, start.isoformat(), end.isoformat()))
        return [self._quote(symbol)]


def test_registry_falls_back_on_error() -> None:
    from duckets.prices.registry import ProviderRegistry

    first = StubProvider("first", 1, failing=True)
    second = StubProvider("second", 2)
    registry = ProviderRegistry([second, first])
    quote = registry.latest("ABCX")
    assert quote is not None and quote.provider == "second"
    assert registry.history("ABCX", DAY, DAY) == [quote]
    assert first.calls == second.calls == [("ABCX",), ("ABCX", "2026-01-07", "2026-01-07")]
    assert registry.failures() == {"first": 2, "second": 0}


def test_registry_skips_unsupported() -> None:
    from duckets.prices.registry import ProviderRegistry

    unsupported = StubProvider("unsupported", 1, supported=False)
    second = StubProvider("second", 2)
    registry = ProviderRegistry([second, unsupported])
    quote = registry.latest("ABCX")
    assert quote is not None and quote.provider == "second"
    assert registry.history("ABCX", DAY, DAY) == [quote]
    assert unsupported.calls == []
    assert registry.failures() == {"unsupported": 0, "second": 0}


def test_registry_skips_failing_provider_then_retries_after_10_minutes() -> None:
    from duckets.prices.registry import ProviderRegistry

    now = 100.0
    provider = StubProvider("first", 1, failing=True)
    registry = ProviderRegistry([provider], clock=lambda: now)
    assert registry.latest("ABCX") is None
    assert registry.history("ABCX", DAY, DAY) == []
    assert registry.latest("ABCX") is None
    assert registry.latest("ABCX") is None
    now = 699.99
    assert registry.latest("ABCX") is None
    assert len(provider.calls) == 3
    assert registry.failures() == {"first": 3}

    now = 700.0
    assert registry.latest("ABCX") is None
    assert len(provider.calls) == 4
    assert registry.failures() == {"first": 4}
    provider.failing = False
    now = 1299.99
    assert registry.history("ABCX", DAY, DAY) == []
    assert len(provider.calls) == 4

    now = 1300.0
    assert registry.latest("ABCX") is not None
    assert len(provider.calls) == 5
    assert registry.failures() == {"first": 0}
    provider.failing = True
    assert registry.latest("ABCX") is None
    assert len(provider.calls) == 6
    assert registry.failures() == {"first": 1}
