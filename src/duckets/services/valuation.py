"""Value displayed account holdings and allocate their total across sources."""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal, localcontext
from fractions import Fraction

from sqlalchemy import select
from sqlalchemy.orm import Session

from duckets.models import Account, EngineRun
from duckets.portfolio.numbers import ShownHolding, shown_holdings
from duckets.prices.service import PricePoint, current_price
from duckets.services.common import (
    MISSING_QUOTE,
    SPLIT_MISSING,
    SPLIT_STALE_DAYS,
    STALE_PRICE,
    STALE_SPLIT,
    Note,
    Origin,
)

_ZERO = Decimal("0")


@dataclass(frozen=True)
class HoldingValue:
    security_id: int
    units: Decimal
    price: Decimal | None
    price_origin: Origin | None
    market_value: Decimal
    cost_basis: Decimal | None
    notes: tuple[Note, ...]


@dataclass(frozen=True)
class AccountValue:
    account_id: int
    cash: Decimal
    holdings: tuple[HoldingValue, ...]
    total: Decimal
    units_origin: str
    notes: tuple[Note, ...]


@dataclass(frozen=True)
class SourceValue:
    source_id: int
    account_id: int
    bucket_key: str
    kind: str
    value: Decimal
    split_as_of: date | None
    notes: tuple[Note, ...]


def latest_engine_run(session: Session) -> EngineRun | None:
    return session.scalar(
        select(EngineRun).where(EngineRun.status == "ok").order_by(EngineRun.id.desc()).limit(1)
    )


def _sum_exact(amounts: list[Decimal]) -> Decimal:
    # Keep every input place and enough leading digits for a carry from all terms.
    least_place = min(0, *(int(amount.as_tuple().exponent) for amount in amounts))
    most_place = max(0, *(amount.adjusted() for amount in amounts))
    with localcontext(prec=most_place - least_place + len(str(len(amounts))) + 1):
        return sum(amounts, _ZERO)


def _holding_value(row: ShownHolding, security_id: int, point: PricePoint | None) -> HoldingValue:
    notes: tuple[Note, ...] = ()
    if point is None:
        price = price_origin = None
        if row.cost_basis is None:
            market_value = _ZERO
            notes = (Note(MISSING_QUOTE, "not valued: no price or cost"),)
        else:
            market_value = row.cost_basis
            notes = (Note(MISSING_QUOTE, "valued at its cost"),)
    else:
        price = point.value
        price_origin = Origin(point.provider, point.day)
        with localcontext(prec=len(row.units.as_tuple().digits) + len(price.as_tuple().digits)):
            market_value = row.units * price
        if point.stale:
            notes = (Note(STALE_PRICE, f"last price from {point.day.isoformat()}"),)
    return HoldingValue(
        security_id, row.units, price, price_origin, market_value, row.cost_basis, notes
    )


def value_account(
    session: Session, account_id: int, engine_run: EngineRun, today: date
) -> AccountValue:
    # A closed account is worth nothing today, even with money or shares left in it.
    closed = session.get_one(Account, account_id).is_closed
    rows = [] if closed else shown_holdings(session, account_id, engine_run)
    cash = _ZERO
    holdings: list[HoldingValue] = []
    notes: dict[str, Note] = {}
    for row in rows:
        security_id = row.security_id
        if security_id is None:
            cash = row.units
        else:
            holding = _holding_value(row, security_id, current_price(session, security_id, today))
            holdings.append(holding)
            for note in holding.notes:
                notes.setdefault(note.code, note)
    total = _sum_exact([cash, *(holding.market_value for holding in holdings)])
    units_origin = rows[0].units_source if rows else "none"
    return AccountValue(
        account_id, cash, tuple(holdings), total, units_origin, tuple(notes.values())
    )


def _round_share(amount: Fraction) -> Decimal:
    # Round exact rational cents half-even; a rounded decimal quotient could move a tie.
    cents = Decimal(round(amount * 100))
    with localcontext(prec=len(cents.as_tuple().digits)):
        return cents.scaleb(-2)


def source_values(account: Account, value: AccountValue, today: date) -> list[SourceValue]:
    sources = sorted(account.sources, key=lambda source: source.id)
    if not sources:
        return []

    split_as_of = None
    notes: tuple[Note, ...] = ()
    if len(sources) == 1:
        amounts = [value.total]
    else:
        balances = [Fraction(source.balance) for source in sources if source.balance is not None]
        balance_total = sum(balances, Fraction(0))
        if len(balances) != len(sources) or balance_total <= 0:
            amounts = [value.total, *([_ZERO] * (len(sources) - 1))]
            notes = (
                Note(
                    SPLIT_MISSING, "source balances missing; whole value shown in the first source"
                ),
            )
        else:
            total = Fraction(value.total)
            amounts = [_round_share(total * balance / balance_total) for balance in balances[:-1]]
            amounts.append(_sum_exact([value.total, *(amount.copy_negate() for amount in amounts)]))
            split_as_of = min(
                (source.as_of for source in sources if source.as_of is not None), default=None
            )
            if split_as_of is not None and (today - split_as_of).days > SPLIT_STALE_DAYS:
                notes = (Note(STALE_SPLIT, f"source balances from {split_as_of.isoformat()}"),)

    return [
        SourceValue(
            source.id, account.id, source.bucket.key, source.kind, amount, split_as_of, notes
        )
        for source, amount in zip(sources, amounts, strict=True)
    ]
