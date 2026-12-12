"""Refresh prices for held securities and choose the current stored close."""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Protocol

from sqlalchemy import case, func, select
from sqlalchemy.orm import Session

from duckets.db.types import utcnow
from duckets.models.household import Account
from duckets.models.portfolio import HoldingSnapshot, Price, Security
from duckets.prices.calendar import is_trading_day, last_trading_day
from duckets.prices.provider import Quote

PROVIDER_PRECEDENCE = ("yahoo", "finnhub", "quicken", "snapshot", "manual")


@dataclass(frozen=True)
class PricePoint:
    security_id: int
    value: Decimal
    day: date
    provider: str
    stale: bool


@dataclass(frozen=True)
class PriceRefresh:
    fetched: int
    failed: list[str]
    skipped_disabled: bool


class _Registry(Protocol):
    def latest(self, symbol: str) -> Quote | None: ...

    def history(self, symbol: str, start: date, end: date) -> list[Quote]: ...


def current_price(session: Session, security_id: int, today: date) -> PricePoint | None:
    precedence = case(
        {provider: rank for rank, provider in enumerate(PROVIDER_PRECEDENCE)},
        value=Price.provider,
        else_=len(PROVIDER_PRECEDENCE),
    )
    price = session.scalar(
        select(Price)
        .where(Price.security_id == security_id)
        .order_by(Price.date.desc(), precedence, Price.provider)
        .limit(1)
    )
    if price is None:
        return None
    return PricePoint(
        security_id, price.close, price.date, price.provider, price.date < last_trading_day(today)
    )


def _held_symbols(session: Session) -> dict[int, str]:
    latest = (
        select(
            HoldingSnapshot.account_id,
            HoldingSnapshot.origin,
            func.max(HoldingSnapshot.date).label("day"),
        )
        .join(Account, Account.id == HoldingSnapshot.account_id)
        .where(Account.is_included.is_(True), Account.is_closed.is_(False))
        .group_by(HoldingSnapshot.account_id, HoldingSnapshot.origin)
        .subquery()
    )
    rows = session.execute(
        select(Security.id, Security.quote_symbol, Security.symbol, HoldingSnapshot)
        .join(HoldingSnapshot, HoldingSnapshot.security_id == Security.id)
        .join(
            latest,
            (latest.c.account_id == HoldingSnapshot.account_id)
            & (latest.c.origin == HoldingSnapshot.origin)
            & (latest.c.day == HoldingSnapshot.date),
        )
        .order_by(Security.id)
    )
    symbols: dict[int, str] = {}
    for security_id, quote_symbol, symbol, holding in rows:
        requested = quote_symbol or symbol
        # Quantity is stored as text, so a scaled zero must be compared as a Decimal.
        if requested and holding.quantity:
            symbols[security_id] = requested
    return symbols


def _history_gap(priced_days: set[date], start: date, end: date) -> tuple[date, date] | None:
    days = (date.fromordinal(n) for n in range(start.toordinal(), end.toordinal() + 1))
    missing = [day for day in days if day not in priced_days and is_trading_day(day)]
    return (missing[0], missing[-1]) if missing else None


def _upsert_quotes(
    session: Session, security_id: int, prices: dict[tuple[date, str], Price], quotes: list[Quote]
) -> int:
    if not quotes:
        return 0
    now = utcnow()
    changed = 0
    for key, quote in {(q.day, q.provider): q for q in quotes}.items():
        existing = prices.get(key)
        if existing is None:
            session.add(
                Price(
                    security_id=security_id,
                    date=quote.day,
                    provider=quote.provider,
                    close=quote.close,
                    fetched_at=now,
                )
            )
        elif existing.close != quote.close or existing.fetched_at != now:
            existing.close = quote.close
            existing.fetched_at = now
        else:
            continue
        changed += 1
    return changed


def refresh_prices(
    session: Session,
    registry: _Registry | None,
    today: date,
    *,
    enabled: bool,
    history_from: date | None = None,
) -> PriceRefresh:
    """Fetch closes and flush them without committing the caller's transaction."""
    if not enabled:
        return PriceRefresh(0, [], True)

    symbols = _held_symbols(session)
    if registry is None:
        return PriceRefresh(0, sorted(set(symbols.values())), False)

    end = last_trading_day(today)
    fetched = 0
    failed: set[str] = set()
    for security_id, symbol in symbols.items():
        latest = registry.latest(symbol)
        prices = {
            (price.date, price.provider): price
            for price in session.scalars(select(Price).where(Price.security_id == security_id))
        }
        priced_days = {day for day, _ in prices}
        quotes = []
        if latest is None:
            failed.add(symbol)
        else:
            quotes.append(latest)
            priced_days.add(latest.day)

        start = history_from if history_from is not None else min(priced_days, default=None)
        if start is not None:
            gap = _history_gap(priced_days, start, end)
            if gap is not None:
                quotes.extend(registry.history(symbol, *gap))

        fetched += _upsert_quotes(session, security_id, prices, quotes)

    session.flush()
    return PriceRefresh(fetched, sorted(failed), False)
