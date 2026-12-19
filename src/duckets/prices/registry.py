# Ported from Wealthfolio (https://github.com/afadil/wealthfolio),
# crates/market-data/src/registry/provider_registry.rs and registry/circuit_breaker.rs at
# commit b756a98, AGPL-3.0. Copyright the Wealthfolio contributors.
# Modified for Duckets: synchronous priority fallback and a fixed cooldown for provider failures.
"""Priority-ordered price providers with per-provider failure tracking."""

import time
from collections.abc import Callable
from datetime import date

from duckets.prices.provider import NoData, NotSupported, PriceProvider, ProviderError, Quote

_FAILURE_LIMIT = 3
_COOLDOWN_SECONDS = 600


class ProviderRegistry:
    def __init__(
        self, providers: list[PriceProvider], clock: Callable[[], float] = time.monotonic
    ) -> None:
        self._providers = sorted(providers, key=lambda provider: provider.priority)
        self._clock = clock
        self._failures = dict.fromkeys((provider.id for provider in providers), 0)
        self._retry_at: dict[str, float] = {}

    def latest(self, symbol: str) -> Quote | None:
        return self._try_providers(symbol, lambda provider: provider.latest(symbol), None)

    def history(self, symbol: str, start: date, end: date) -> list[Quote]:
        return self._try_providers(
            symbol, lambda provider: provider.history(symbol, start, end), []
        )

    def failures(self) -> dict[str, int]:
        return self._failures.copy()

    def _try_providers[T](
        self, symbol: str, request: Callable[[PriceProvider], T], default: T
    ) -> T:
        for provider in self._providers:
            provider_id = provider.id
            retry_at = self._retry_at.get(provider_id)
            if (retry_at is not None and self._clock() < retry_at) or not provider.supports(symbol):
                continue
            try:
                result = request(provider)
            except (NoData, NotSupported):
                continue
            except ProviderError:
                self._failures[provider_id] += 1
                if self._failures[provider_id] >= _FAILURE_LIMIT:
                    self._retry_at[provider_id] = self._clock() + _COOLDOWN_SECONDS
            else:
                self._failures[provider_id] = 0
                self._retry_at.pop(provider_id, None)
                return result
        return default
