"""Value employer awards and deferred compensation without double-counting shares."""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal, localcontext

from sqlalchemy.orm import Session

from duckets.models import Employer, EngineRun
from duckets.models.employer import STRIKE_TYPES, DeferredCompPlan, EquityAward
from duckets.prices.service import current_price
from duckets.services.common import (
    EXPIRED_AWARD,
    NO_EMPLOYER_PRICE,
    NO_ENGINE_RUN,
    STALE_PRICE,
    UNSCHEDULED_UNITS,
    Note,
    Origin,
)
from duckets.services.valuation import value_account

_ZERO = Decimal("0")


@dataclass(frozen=True)
class TrancheValue:
    tranche_id: int | None
    vest_date: date | None
    units: Decimal
    status: str
    value: Decimal | None
    counted: bool


@dataclass(frozen=True)
class AwardValue:
    award_id: int
    person_id: int
    employer_id: int
    award_type: str
    price: Decimal | None
    price_origin: Origin | None
    counted_value: Decimal
    unvested_value: Decimal
    tranches: tuple[TrancheValue, ...]
    notes: tuple[Note, ...]


@dataclass(frozen=True)
class DeferredCompValue:
    plan_id: int
    person_id: int
    employer_id: int
    account_id: int | None
    value: Decimal | None
    origin: Origin
    payouts: tuple[tuple[int, Decimal], ...]
    notes: tuple[Note, ...]


def _sum_exact(amounts: list[Decimal]) -> Decimal:
    if not amounts:
        return _ZERO
    # Keep every input place and enough leading digits for a carry from all terms.
    least_place = min(0, *(int(amount.as_tuple().exponent) for amount in amounts))
    most_place = max(0, *(amount.adjusted() for amount in amounts))
    with localcontext(prec=most_place - least_place + len(str(len(amounts))) + 1):
        return sum(amounts, _ZERO)


def _priced_unit_value(award: EquityAward, price: Decimal) -> Decimal:
    if award.award_type not in STRIKE_TYPES:
        return price
    strike = award.strike
    if strike is None:
        raise ValueError(f"a {award.award_type} award needs a strike price")
    return max(_sum_exact([price, strike.copy_negate()]), _ZERO)


def _tranche_value(
    tranche_id: int | None,
    vest_date: date | None,
    units: Decimal,
    status: str,
    unit_value: Decimal | None,
) -> TrancheValue:
    value = None
    if status in ("vested", "unvested") and unit_value is not None:
        with localcontext(prec=len(units.as_tuple().digits) + len(unit_value.as_tuple().digits)):
            value = units * unit_value
    return TrancheValue(tranche_id, vest_date, units, status, value, status == "vested")


def value_award(session: Session, award: EquityAward, today: date) -> AwardValue:
    security_id = session.get_one(Employer, award.employer_id).security_id
    point = current_price(session, security_id, today) if security_id is not None else None
    price = point.value if point is not None else None
    price_origin = Origin(point.provider, point.day) if point is not None else None

    notes: list[Note] = []
    expires = award.expires
    if expires is not None and expires < today:
        unit_value = _ZERO
        notes.append(Note(EXPIRED_AWARD, f"expired on {expires.isoformat()}"))
    elif point is None:
        unit_value = None
        notes.append(Note(NO_EMPLOYER_PRICE, "not valued: no price for the employer's stock"))
    else:
        unit_value = _priced_unit_value(award, point.value)
        if point.stale:
            notes.append(Note(STALE_PRICE, f"last price from {point.day.isoformat()}"))

    tranches = [
        _tranche_value(row.id, row.vest_date, row.units, row.status, unit_value)
        for row in sorted(award.tranches, key=lambda row: (row.vest_date, row.id))
    ]
    unscheduled = _sum_exact([award.units, *(row.units.copy_negate() for row in tranches)])
    if unscheduled > _ZERO:
        tranches.append(_tranche_value(None, None, unscheduled, "unvested", unit_value))
        units_text = format(unscheduled, "f")
        if "." in units_text:
            units_text = units_text.rstrip("0").rstrip(".")
        notes.append(Note(UNSCHEDULED_UNITS, f"{units_text} units not in any vesting tranche"))

    return AwardValue(
        award.id,
        award.person_id,
        award.employer_id,
        award.award_type,
        price,
        price_origin,
        _sum_exact([row.value for row in tranches if row.counted and row.value is not None]),
        _sum_exact(
            [row.value for row in tranches if row.status == "unvested" and row.value is not None]
        ),
        tuple(tranches),
        tuple(notes),
    )


def value_deferred_comp(
    session: Session, plan: DeferredCompPlan, engine_run: EngineRun | None, today: date
) -> DeferredCompValue:
    account_id = plan.account_id
    notes: tuple[Note, ...] = ()
    if plan.balance is not None:
        value = plan.balance
        origin = Origin(plan.source, plan.as_of)
    elif account_id is None:
        raise ValueError("a deferred comp plan needs either a balance or an account")
    elif engine_run is None:
        value = None
        origin = Origin("engine", None)
        notes = (Note(NO_ENGINE_RUN, "no engine run yet"),)
    else:
        account = value_account(session, account_id, engine_run, today)
        value = account.total
        origin = Origin(account.units_origin, engine_run.as_of)
        notes = account.notes

    payouts = tuple(sorted((payout.year, payout.amount) for payout in plan.payouts))
    return DeferredCompValue(
        plan.id, plan.person_id, plan.employer_id, account_id, value, origin, payouts, notes
    )
