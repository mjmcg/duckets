from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy.exc import IntegrityError

from duckets.models import (
    Household,
    IncomeStream,
    KeyDate,
    Person,
    RealEstate,
    RealEstateImprovement,
)


@pytest.fixture
def person(session):
    hh = session.query(Household).one()
    p = Person(household_id=hh.id, name="Zelda", birth_date=date(1970, 1, 1))
    session.add(p)
    session.flush()
    return p


def _stream(person, **kw):
    base = dict(
        person_id=person.id,
        kind="pension",
        monthly_amount=Decimal("500"),
        cola=False,
        survivor_fraction=Decimal("0"),
        dollars="nominal",
        source="manual",
    )
    base.update(kw)
    return IncomeStream(**base)


def test_income_stream_start_xor(session, person):
    session.add(_stream(person, start_date=date(2038, 5, 1), start_age=Decimal("65")))
    with pytest.raises(ValueError):
        session.flush()


def test_income_stream_needs_a_start(session, person):
    session.add(_stream(person))
    with pytest.raises(ValueError):
        session.flush()


def test_income_stream_kind_restricted(session, person):
    session.add(_stream(person, kind="lottery", start_age=Decimal("65")))
    with pytest.raises(IntegrityError):
        session.flush()


def test_social_security_by_age_saves(session, person):
    session.add(
        _stream(
            person,
            kind="social_security",
            start_age=Decimal("70"),
            dollars="today",
            cola=True,
            survivor_fraction=Decimal("1"),
        )
    )
    session.flush()


def test_real_estate_with_improvements(session):
    home = RealEstate(
        name="Home", value=Decimal("500000"), cost_basis=Decimal("300000"), source="manual"
    )
    home.improvements = [
        RealEstateImprovement(date=date(2020, 6, 1), description="Kitchen", amount=Decimal("40000"))
    ]
    session.add(home)
    session.commit()
    session.expire_all()
    got = session.get(RealEstate, home.id)
    assert [i.amount for i in got.improvements] == [Decimal("40000")]


def test_key_date_kind_restricted(session, person):
    session.add(
        KeyDate(person_id=person.id, date=date(2031, 3, 31), label="Retire", kind="entered")
    )
    session.flush()
    session.add(KeyDate(person_id=None, date=date(2031, 3, 31), label="X", kind="guessed"))
    with pytest.raises(IntegrityError):
        session.flush()
