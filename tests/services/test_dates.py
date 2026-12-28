from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy import select

from duckets.models import (
    AwardTranche,
    DeferredCompPayout,
    DeferredCompPlan,
    Employer,
    EquityAward,
    Household,
    IncomeStream,
    KeyDate,
    Person,
)
from duckets.services.dates import KeyDateItem, key_dates

TODAY = date(2026, 6, 15)


def _income(person, kind, *, start_age=None, start_date=None):
    return IncomeStream(
        person_id=person.id,
        kind=kind,
        start_age=start_age,
        start_date=start_date,
        monthly_amount=Decimal("1000"),
        cola=False,
        survivor_fraction=Decimal("0"),
        dollars="nominal",
        source="manual",
    )


@pytest.fixture
def records(session):
    household = session.scalars(select(Household)).one()
    alex = Person(household_id=household.id, name="Alex", birth_date=date(1970, 3, 15))
    sam = Person(household_id=household.id, name="Sam", birth_date=date(1972, 8, 1))
    employer = Employer(name="Acme Corp")
    session.add_all([alex, sam, employer])
    session.flush()

    rsu = EquityAward(
        person_id=alex.id,
        employer_id=employer.id,
        award_type="rsu",
        grant_date=date(2026, 3, 1),
        units=Decimal("1000"),
        source="manual",
        tranches=[
            AwardTranche(vest_date=date(2027, 3, 1), units=Decimal("200"), status="unvested"),
        ],
    )
    sar = EquityAward(
        person_id=alex.id,
        employer_id=employer.id,
        award_type="sar",
        grant_date=date(2026, 1, 15),
        units=Decimal("500"),
        strike=Decimal("10"),
        expires=date(2033, 1, 15),
        source="manual",
        tranches=[
            AwardTranche(vest_date=date(2027, 1, 15), units=Decimal("500"), status="unvested"),
        ],
    )
    plan = DeferredCompPlan(
        person_id=alex.id,
        employer_id=employer.id,
        name="Acme plan",
        balance=Decimal("2000"),
        source="manual",
        payouts=[
            DeferredCompPayout(year=2031, amount=Decimal("1000")),
            DeferredCompPayout(year=2032, amount=Decimal("1000")),
        ],
    )
    session.add_all(
        [
            rsu,
            sar,
            plan,
            _income(alex, "social_security", start_age=Decimal("67")),
            _income(sam, "pension", start_date=date(2035, 1, 1)),
            KeyDate(date=date(2028, 5, 1), label="Pay off car", kind="entered"),
        ]
    )
    session.flush()
    return alex, sam, rsu, sar, plan


def test_key_dates_order(session, records):
    alex, sam, rsu, sar, _ = records
    assert key_dates(session, TODAY)[:5] == [
        KeyDateItem(
            date(2027, 1, 15),
            "Acme Corp SAR vest: 500 units",
            alex.id,
            "derived",
            f"/awards/{sar.id}",
        ),
        KeyDateItem(
            date(2027, 3, 1),
            "Acme Corp RSU vest: 200 units",
            alex.id,
            "derived",
            f"/awards/{rsu.id}",
        ),
        KeyDateItem(date(2027, 8, 1), "Turns 55", sam.id, "derived", None),
        KeyDateItem(date(2028, 5, 1), "Pay off car", None, "entered", None),
        KeyDateItem(date(2029, 9, 15), "Turns 59½", alex.id, "derived", None),
    ]


def test_past_dates_left_out(session, records):
    alex, *_ = records
    items = key_dates(session, TODAY)
    assert KeyDateItem(date(2025, 3, 15), "Turns 55", alex.id, "derived", None) not in items
    assert all(item.day >= TODAY for item in items)


def test_today_kept_and_ties_sort_by_label(session, records):
    alex, *_ = records
    today = date(2029, 9, 15)
    session.add(KeyDate(date=today, label="Annual check-in", kind="entered"))
    assert key_dates(session, today)[:2] == [
        KeyDateItem(today, "Annual check-in", None, "entered", None),
        KeyDateItem(today, "Turns 59½", alex.id, "derived", None),
    ]


def test_only_unvested_tranches_give_vest_dates(session, records):
    alex, _, rsu, _, _ = records
    for status in ("vested", "released", "exercised", "forfeited"):
        rsu.tranches.append(
            AwardTranche(vest_date=date(2027, 4, 1), units=Decimal("25"), status=status)
        )
    assert [item for item in key_dates(session, TODAY) if item.link == f"/awards/{rsu.id}"] == [
        KeyDateItem(
            date(2027, 3, 1),
            "Acme Corp RSU vest: 200 units",
            alex.id,
            "derived",
            f"/awards/{rsu.id}",
        ),
    ]


def test_units_written_without_trailing_zeros(session, records):
    alex, _, rsu, *_ = records
    units = Decimal("12.50")
    vest_date = date(2027, 6, 1)
    award = EquityAward(
        person_id=alex.id,
        employer_id=rsu.employer_id,
        award_type="psu",
        grant_date=date(2026, 3, 1),
        units=units,
        source="manual",
        tranches=[AwardTranche(vest_date=vest_date, units=units, status="unvested")],
    )
    session.add(award)
    session.flush()

    assert KeyDateItem(
        vest_date, "Acme Corp PSU vest: 12.5 units", alex.id, "derived", f"/awards/{award.id}"
    ) in key_dates(session, TODAY)


def test_award_expiry(session, records):
    alex, _, _, sar, _ = records
    assert KeyDateItem(
        date(2033, 1, 15), "Acme Corp SAR expires", alex.id, "derived", f"/awards/{sar.id}"
    ) in key_dates(session, TODAY)


def test_social_security_from_start_age(session, records):
    alex, *_ = records
    assert KeyDateItem(date(2037, 3, 15), "Social Security starts", alex.id, "derived", None) in (
        key_dates(session, TODAY)
    )


def test_fractional_start_age(session, records):
    alex, *_ = records
    session.add(_income(alex, "other", start_age=Decimal("62.5")))
    assert KeyDateItem(date(2032, 9, 15), "Income starts", alex.id, "derived", None) in key_dates(
        session, TODAY
    )


def test_pension_from_start_date(session, records):
    _, sam, *_ = records
    assert KeyDateItem(date(2035, 1, 1), "Pension starts", sam.id, "derived", None) in key_dates(
        session, TODAY
    )


def test_payouts_dated_first_of_january(session, records):
    alex, *_, plan = records
    items = key_dates(session, TODAY)
    assert [item for item in items if item.link == f"/deferred-comp/{plan.id}"] == [
        KeyDateItem(
            date(2031, 1, 1),
            "Deferred comp payout 2031",
            alex.id,
            "derived",
            f"/deferred-comp/{plan.id}",
        ),
        KeyDateItem(
            date(2032, 1, 1),
            "Deferred comp payout 2032",
            alex.id,
            "derived",
            f"/deferred-comp/{plan.id}",
        ),
    ]


@pytest.mark.skipif(not hasattr(Person, "planned_retirement"), reason="needs p4-01")
def test_planned_retirement_entered(session, records):
    alex, *_ = records
    alex.planned_retirement = date(2030, 6, 30)
    assert KeyDateItem(date(2030, 6, 30), "Planned retirement", alex.id, "entered", None) in (
        key_dates(session, TODAY)
    )


def test_derived_rows_in_table_ignored(session, records):
    session.add(KeyDate(date=date(2027, 1, 1), label="Stale milestone", kind="derived"))
    assert all(item.label != "Stale milestone" for item in key_dates(session, TODAY))


def test_rmd_label(session, records):
    alex, *_ = records
    assert KeyDateItem(date(2045, 3, 15), "RMDs begin (age 75)", alex.id, "derived", None) in (
        key_dates(session, TODAY)
    )


def test_turns_65(session, records):
    alex, *_ = records
    assert KeyDateItem(date(2035, 3, 15), "Turns 65", alex.id, "derived", None) in key_dates(
        session, TODAY
    )


def test_fifty_nine_and_a_half_detail(session, demo):
    from duckets.models import Account, Bucket

    def details():
        return {(item.person_id, item.label): item.detail for item in key_dates(session, TODAY)}

    alex_key = (demo.alex, "Turns 59½")
    sam_key = (demo.sam, "Turns 59½")
    detail = details()
    assert detail[alex_key] == "Penalty-free: Alex 401(k)"
    assert detail[sam_key] == "Penalty-free: Sam Roth IRA earnings"
    assert all(text == "" for key, text in detail.items() if key not in (alex_key, sam_key))

    retirement = session.get_one(Account, demo.alex_401k)
    retirement.is_closed = True
    assert details()[alex_key] == ""
    retirement.is_closed = False
    retirement.is_included = False
    assert details()[alex_key] == ""

    retirement.is_included = True
    brokerage = session.get_one(Account, demo.alex_brokerage)
    brokerage.name = "IRA 123456"
    brokerage.sources[0].bucket = session.scalars(
        select(Bucket).where(Bucket.key == "tax_free")
    ).one()
    assert details()[alex_key] == "Penalty-free: Alex 401(k)"

    brokerage.sources[0].kind = "roth"
    assert details()[alex_key] == "Penalty-free: Alex 401(k), IRA …3456 earnings"


def test_409a_not_in_penalty_free(session, demo):
    from duckets.models import Account

    def detail():
        return next(
            item.detail
            for item in key_dates(session, TODAY)
            if (item.person_id, item.label) == (demo.alex, "Turns 59½")
        )

    account = session.get_one(Account, demo.alex_401k)
    # An account with no kind or plan type still counts.
    account.kind, account.plan_type = None, None
    assert detail() == "Penalty-free: Alex 401(k)"
    account.kind, account.plan_type = "retirement", "409a"
    assert detail() == ""


def test_dependents_get_no_age_dates(session, records):
    _, sam, *_ = records
    kit = Person(household_id=1, name="Kit", birth_date=date(2015, 1, 2), is_dependent=True)
    session.add(kit)
    session.flush()
    session.add(KeyDate(date=date(2033, 1, 2), label="Turns 18", kind="entered", person_id=kit.id))
    items = key_dates(session, TODAY)
    assert [item.label for item in items if item.person_id == kit.id] == ["Turns 18"]
    assert {"Turns 55", "Turns 59½", "Turns 65", "RMDs begin (age 75)"} <= {
        item.label for item in items if item.person_id == sam.id
    }
