from datetime import date
from decimal import Decimal, localcontext

import pytest
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from duckets.dev.demo import DEMO_TODAY, DemoIds
from duckets.models import AwardTranche, DeferredCompPlan, Employer, EquityAward, Price
from duckets.services.common import Note, Origin
from duckets.services.equity import TrancheValue, value_award, value_deferred_comp
from duckets.services.valuation import latest_engine_run, value_account


def _employer_price(session: Session, demo: DemoIds) -> Price:
    employer = session.get_one(Employer, demo.acme)
    return session.scalars(select(Price).where(Price.security_id == employer.security_id)).one()


def _one_tranche_award(
    session: Session, demo: DemoIds, award_type: str, units: str, strike: Decimal | None = None
) -> EquityAward:
    award = EquityAward(
        person_id=demo.alex,
        employer_id=demo.acme,
        award_type=award_type,
        grant_date=date(2025, 1, 1),
        units=Decimal(units),
        strike=strike,
        source="manual",
        tranches=[AwardTranche(vest_date=date(2026, 1, 1), units=Decimal(units), status="vested")],
    )
    session.add(award)
    session.flush()
    return award


def test_demo_rsu_counts_vested_only(session: Session, demo: DemoIds):
    rsu = session.get_one(EquityAward, demo.rsu)
    result = value_award(session, rsu, DEMO_TODAY)

    assert (result.award_id, result.person_id, result.employer_id, result.award_type) == (
        demo.rsu,
        demo.alex,
        demo.acme,
        "rsu",
    )
    assert result.price == Decimal("80")
    assert result.price_origin == Origin("manual", DEMO_TODAY)
    assert result.counted_value == Decimal("8000")
    assert result.unvested_value == Decimal("16000")
    assert result.notes == ()


def test_released_tranche_not_counted(session: Session, demo: DemoIds):
    rsu = session.get_one(EquityAward, demo.rsu)
    released, vested, unvested = value_award(session, rsu, DEMO_TODAY).tranches

    assert (released.status, released.value, released.counted) == ("released", None, False)
    assert (vested.status, vested.value, vested.counted) == ("vested", Decimal("8000"), True)
    assert (unvested.status, unvested.value, unvested.counted) == (
        "unvested",
        Decimal("16000"),
        False,
    )


def test_tranche_date_and_id_order_includes_inactive_statuses(session: Session, demo: DemoIds):
    sar = session.get_one(EquityAward, demo.sar)
    first, second = sar.tranches
    first.status = "exercised"
    second.status = "forfeited"
    second.vest_date = first.vest_date
    sar.tranches.reverse()

    result = value_award(session, sar, DEMO_TODAY)

    assert result.tranches == (
        TrancheValue(first.id, first.vest_date, Decimal("500"), "exercised", None, False),
        TrancheValue(second.id, first.vest_date, Decimal("500"), "forfeited", None, False),
    )
    assert result.counted_value == result.unvested_value == Decimal("0")
    assert result.notes == ()


def test_tranches_sorted_by_vest_date_not_id(session: Session, demo: DemoIds):
    rsu = session.get_one(EquityAward, demo.rsu)
    released, vested, unvested = sorted(rsu.tranches, key=lambda row: row.id)
    released.vest_date = date(2028, 1, 1)

    result = value_award(session, rsu, DEMO_TODAY)

    assert [row.tranche_id for row in result.tranches] == [vested.id, unvested.id, released.id]


def test_demo_sar_intrinsic(session: Session, demo: DemoIds):
    sar = session.get_one(EquityAward, demo.sar)
    result = value_award(session, sar, DEMO_TODAY)

    assert result.counted_value == Decimal("15000")
    assert result.unvested_value == Decimal("15000")


@pytest.mark.parametrize("award_type", ["sar", "option"])
def test_sar_under_water_is_zero(session: Session, demo: DemoIds, award_type: str):
    sar = session.get_one(EquityAward, demo.sar)
    sar.award_type = award_type
    _employer_price(session, demo).close = Decimal("40")

    result = value_award(session, sar, DEMO_TODAY)

    assert result.counted_value == result.unvested_value == Decimal("0")
    assert [row.value for row in result.tranches] == [Decimal("0"), Decimal("0")]


@pytest.mark.parametrize(
    ("award_type", "strike", "expected"),
    [
        ("rsu", None, Decimal("800")),
        ("psu", None, Decimal("800")),
        ("espp", None, Decimal("800")),
        ("option", Decimal("50"), Decimal("300")),
    ],
)
def test_unit_value_by_type(session, demo, award_type, strike, expected):
    award = _one_tranche_award(session, demo, award_type, "10", strike)

    assert value_award(session, award, DEMO_TODAY).counted_value == expected


@pytest.mark.parametrize("has_security", [True, False], ids=["no-price", "no-security"])
def test_award_without_employer_price(session: Session, demo: DemoIds, has_security: bool):
    rsu = session.get_one(EquityAward, demo.rsu)
    if has_security:
        employer = session.get_one(Employer, demo.acme)
        session.execute(delete(Price).where(Price.security_id == employer.security_id))
    else:
        session.get_one(Employer, demo.acme).security_id = None

    result = value_award(session, rsu, DEMO_TODAY)

    assert result.price is result.price_origin is None
    assert result.counted_value == result.unvested_value == Decimal("0")
    assert [row.value for row in result.tranches] == [None, None, None]
    assert result.notes == (
        Note("NO_EMPLOYER_PRICE", "not valued: no price for the employer's stock"),
    )


def test_stale_employer_price_noted(session: Session, demo: DemoIds):
    rsu = session.get_one(EquityAward, demo.rsu)
    price_day = date(2026, 6, 5)
    _employer_price(session, demo).date = price_day

    result = value_award(session, rsu, DEMO_TODAY)

    assert result.price_origin == Origin("manual", price_day)
    assert result.counted_value == Decimal("8000")
    assert result.unvested_value == Decimal("16000")
    assert result.notes == (Note("STALE_PRICE", "last price from 2026-06-05"),)


def test_expired_award_worth_zero(session: Session, demo: DemoIds):
    sar = session.get_one(EquityAward, demo.sar)
    sar.expires = date(2026, 6, 14)

    expired = value_award(session, sar, DEMO_TODAY)

    assert expired.counted_value == expired.unvested_value == Decimal("0")
    assert [row.value for row in expired.tranches] == [Decimal("0"), Decimal("0")]
    assert expired.notes == (Note("EXPIRED_AWARD", "expired on 2026-06-14"),)

    for day in (15, 16):
        sar.expires = date(2026, 6, day)
        active = value_award(session, sar, DEMO_TODAY)

        assert active.counted_value == active.unvested_value == Decimal("15000")
        assert active.notes == ()


@pytest.mark.parametrize("quote", ["stale", "missing"])
def test_expiry_takes_precedence_over_quote_notes(session: Session, demo: DemoIds, quote: str):
    rsu = session.get_one(EquityAward, demo.rsu)
    rsu.expires = date(2026, 6, 14)
    rsu.units = Decimal("400.0500")
    price = _employer_price(session, demo)
    if quote == "stale":
        price.date = date(2026, 6, 5)
    else:
        session.delete(price)

    result = value_award(session, rsu, DEMO_TODAY)

    assert [row.value for row in result.tranches] == [
        None,
        Decimal("0"),
        Decimal("0"),
        Decimal("0"),
    ]
    assert result.counted_value == result.unvested_value == Decimal("0")
    assert result.notes == (
        Note("EXPIRED_AWARD", "expired on 2026-06-14"),
        Note("UNSCHEDULED_UNITS", "0.05 units not in any vesting tranche"),
    )


def test_unscheduled_units_shown_unvested(session: Session, demo: DemoIds):
    rsu = session.get_one(EquityAward, demo.rsu)
    rsu.units = Decimal("450.00")

    result = value_award(session, rsu, DEMO_TODAY)

    assert result.tranches[-1] == TrancheValue(
        None, None, Decimal("50"), "unvested", Decimal("4000"), False
    )
    assert result.counted_value == Decimal("8000")
    assert result.unvested_value == Decimal("20000")
    assert result.notes == (Note("UNSCHEDULED_UNITS", "50 units not in any vesting tranche"),)


def test_whole_number_unscheduled_units(session: Session, demo: DemoIds):
    rsu = session.get_one(EquityAward, demo.rsu)
    rsu.units = Decimal("450")

    assert value_award(session, rsu, DEMO_TODAY).notes == (
        Note("UNSCHEDULED_UNITS", "50 units not in any vesting tranche"),
    )


def test_tranche_value_exact(session: Session, demo: DemoIds):
    _employer_price(session, demo).close = Decimal("80.17")
    award = _one_tranche_award(session, demo, "rsu", "0.333")

    with localcontext(prec=4):
        result = value_award(session, award, DEMO_TODAY)

    assert result.tranches[0].value == result.counted_value == Decimal("26.69661")


def test_deferred_comp_hand_entered(session: Session, demo: DemoIds):
    plan = session.get_one(DeferredCompPlan, demo.deferred_comp)
    plan.payouts.reverse()
    run = latest_engine_run(session)
    assert run is not None

    result = value_deferred_comp(session, plan, run, DEMO_TODAY)

    assert (result.plan_id, result.person_id, result.employer_id, result.account_id) == (
        demo.deferred_comp,
        demo.alex,
        demo.acme,
        None,
    )
    assert result.value == Decimal("100000")
    assert result.origin == Origin("manual", DEMO_TODAY)
    assert result.payouts == ((2031, Decimal("50000")), (2032, Decimal("50000")))
    assert result.notes == ()


def test_deferred_comp_from_account(session: Session, demo: DemoIds):
    plan = session.get_one(DeferredCompPlan, demo.deferred_comp)
    plan.balance = None
    plan.account_id = demo.alex_brokerage
    run = latest_engine_run(session)
    assert run is not None
    account = value_account(session, demo.alex_brokerage, run, DEMO_TODAY)

    result = value_deferred_comp(session, plan, run, DEMO_TODAY)

    assert result.account_id == demo.alex_brokerage
    assert result.value == account.total == Decimal("8000")
    assert result.origin == Origin(account.units_origin, run.as_of)
    assert result.notes == ()

    missing_run = value_deferred_comp(session, plan, None, DEMO_TODAY)

    assert missing_run.value is None
    assert missing_run.origin == Origin("engine", None)
    assert missing_run.notes == (Note("NO_ENGINE_RUN", "no engine run yet"),)

    _employer_price(session, demo).date = date(2026, 6, 5)
    stale = value_deferred_comp(session, plan, run, DEMO_TODAY)

    assert stale.notes == (Note("STALE_PRICE", "last price from 2026-06-05"),)


def test_equity_valuations_leave_transaction_open(session: Session, demo: DemoIds):
    rsu = session.get_one(EquityAward, demo.rsu)
    plan = session.get_one(DeferredCompPlan, demo.deferred_comp)
    transaction = session.get_transaction()
    assert transaction is not None

    value_award(session, rsu, DEMO_TODAY)
    value_deferred_comp(session, plan, None, DEMO_TODAY)

    assert session.get_transaction() is transaction
