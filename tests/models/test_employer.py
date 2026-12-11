from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy.exc import IntegrityError

from duckets.models import (
    Account,
    AwardTranche,
    DeferredCompPayout,
    DeferredCompPlan,
    Employer,
    EquityAward,
    Household,
    Person,
)


@pytest.fixture
def person(session):
    hh = session.query(Household).one()
    p = Person(household_id=hh.id, name="Zelda", birth_date=date(1970, 1, 1))
    session.add(p)
    session.flush()
    return p


@pytest.fixture
def employer(session):
    e = Employer(name="Acme Widgets")
    session.add(e)
    session.flush()
    return e


def _award(person, employer, **kw):
    base = dict(
        person_id=person.id,
        employer_id=employer.id,
        award_type="rsu",
        grant_date=date(2025, 2, 1),
        units=Decimal("100"),
        source="manual",
    )
    base.update(kw)
    return EquityAward(**base)


def test_sar_requires_strike(session, person, employer):
    session.add(_award(person, employer, award_type="sar"))
    with pytest.raises(ValueError):
        session.flush()


def test_rsu_refuses_strike(session, person, employer):
    session.add(_award(person, employer, strike=Decimal("50")))
    with pytest.raises(ValueError):
        session.flush()


def test_sar_with_strike_saves(session, person, employer):
    session.add(
        _award(person, employer, award_type="sar", strike=Decimal("50"), expires=date(2035, 2, 1))
    )
    session.flush()


def test_tranches_cannot_exceed_award(session, person, employer):
    award = _award(person, employer)
    award.tranches = [
        AwardTranche(vest_date=date(2026, 2, 1), units=Decimal("60"), status="unvested"),
        AwardTranche(vest_date=date(2027, 2, 1), units=Decimal("50"), status="unvested"),
    ]
    session.add(award)
    with pytest.raises(ValueError):
        session.flush()


def test_tranche_status_restricted(session, person, employer):
    award = _award(person, employer)
    award.tranches = [AwardTranche(vest_date=date(2026, 2, 1), units=Decimal("10"), status="maybe")]
    session.add(award)
    with pytest.raises(IntegrityError):
        session.flush()


def test_deferred_comp_balance_xor_account(session, person, employer):
    acct = Account(
        name="Deferred", account_type="deferred_comp", tracking_mode="holdings", source="manual"
    )
    session.add(acct)
    session.flush()
    session.add(
        DeferredCompPlan(
            person_id=person.id,
            employer_id=employer.id,
            name="Plan",
            balance=Decimal("1000"),
            account_id=acct.id,
            source="manual",
        )
    )
    with pytest.raises(ValueError):
        session.flush()
    session.rollback()


def test_deferred_comp_needs_balance_or_account(session, person, employer):
    session.add(
        DeferredCompPlan(person_id=person.id, employer_id=employer.id, name="Plan", source="manual")
    )
    with pytest.raises(ValueError):
        session.flush()


def test_payout_year_unique(session, person, employer):
    plan = DeferredCompPlan(
        person_id=person.id,
        employer_id=employer.id,
        name="Plan",
        balance=Decimal("1000"),
        source="manual",
    )
    plan.payouts = [
        DeferredCompPayout(year=2032, amount=Decimal("100")),
        DeferredCompPayout(year=2032, amount=Decimal("200")),
    ]
    session.add(plan)
    with pytest.raises(IntegrityError):
        session.flush()


def test_hand_entered_award_keeps_provenance(session, person, employer):
    award = _award(
        person,
        employer,
        source_note="grant letter",
        as_of=date(2026, 9, 1),
        last_checked=date(2026, 12, 1),
    )
    session.add(award)
    session.commit()
    session.expire_all()
    got = session.get(EquityAward, award.id)
    assert (got.source, got.source_note, got.as_of, got.last_checked) == (
        "manual",
        "grant letter",
        date(2026, 9, 1),
        date(2026, 12, 1),
    )


def test_account_can_name_its_employer(session, employer):
    acct = Account(
        name="Stock plan",
        account_type="brokerage",
        tracking_mode="transactions",
        source="manual",
        employer_id=employer.id,
    )
    session.add(acct)
    session.commit()
    session.expire_all()
    assert session.get(Account, acct.id).employer_id == employer.id


def test_tranche_added_by_id_is_validated(session, person, employer):
    award = _award(person, employer, units=Decimal("10"))
    session.add(award)
    session.flush()
    session.add(
        AwardTranche(
            award_id=award.id, vest_date=date(2026, 2, 1), units=Decimal("50"), status="unvested"
        )
    )
    with pytest.raises(ValueError):
        session.flush()
