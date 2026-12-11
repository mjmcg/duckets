from datetime import UTC, date, datetime
from decimal import Decimal

import pytest
from sqlalchemy.exc import IntegrityError

from duckets.models import (
    Account,
    Activity,
    HoldingSnapshot,
    ImportRun,
    Lot,
    Price,
    Security,
)

D = date(2026, 1, 2)


@pytest.fixture
def acct(session):
    a = Account(
        name="Brokerage", account_type="brokerage", tracking_mode="transactions", source="manual"
    )
    session.add(a)
    session.flush()
    return a


@pytest.fixture
def sec(session):
    s = Security(symbol="ZZZT", name="Test Fund", security_type="etf", source="manual")
    session.add(s)
    session.flush()
    return s


def test_price_unique_per_provider_and_date(session, sec):
    session.add_all(
        [
            Price(security_id=sec.id, date=D, close=Decimal("10"), provider="yahoo"),
            Price(security_id=sec.id, date=D, close=Decimal("10"), provider="quicken"),
        ]
    )
    session.flush()
    session.add(Price(security_id=sec.id, date=D, close=Decimal("11"), provider="yahoo"))
    with pytest.raises(IntegrityError):
        session.flush()


def test_activity_upsert_key(session, acct, sec):
    for _ in range(2):
        session.add(
            Activity(
                account_id=acct.id,
                security_id=sec.id,
                date=D,
                activity_type="buy",
                quantity=Decimal("1"),
                amount=Decimal("10"),
                source="quicken",
                source_ref="T1",
            )
        )
    with pytest.raises(IntegrityError):
        session.flush()


def test_activity_type_restricted(session, acct):
    session.add(Activity(account_id=acct.id, date=D, activity_type="moonshot", source="manual"))
    with pytest.raises(IntegrityError):
        session.flush()


def test_lots_from_two_origins_coexist(session, acct, sec):
    for origin in ("quicken", "engine"):
        session.add(
            Lot(
                account_id=acct.id,
                security_id=sec.id,
                origin=origin,
                acquired=D,
                quantity=Decimal("5"),
                cost_basis=Decimal("50"),
                open_quantity=Decimal("5"),
                source=origin,
            )
        )
    session.flush()
    assert session.query(Lot).count() == 2


def test_cash_holding_has_no_security(session, acct):
    session.add(
        HoldingSnapshot(
            account_id=acct.id,
            security_id=None,
            date=D,
            quantity=Decimal("1234.56"),
            origin="quicken",
        )
    )
    session.commit()
    session.expire_all()
    (h,) = session.query(HoldingSnapshot).all()
    assert h.security_id is None and h.quantity == Decimal("1234.56")


def test_cash_holding_unique_per_date_and_origin(session, acct):
    for _ in range(2):
        session.add(
            HoldingSnapshot(
                account_id=acct.id,
                security_id=None,
                date=D,
                quantity=Decimal("1"),
                origin="quicken",
            )
        )
    with pytest.raises(IntegrityError):
        session.flush()


def test_quantity_keeps_precision(session, acct, sec):
    session.add(
        HoldingSnapshot(
            account_id=acct.id,
            security_id=sec.id,
            date=D,
            quantity=Decimal("12.345678"),
            origin="engine",
        )
    )
    session.commit()
    session.expire_all()
    assert session.query(HoldingSnapshot).one().quantity == Decimal("12.345678")


def test_import_run_status_restricted(session):
    session.add(ImportRun(source="quicken", started_at=datetime.now(UTC), status="maybe"))
    with pytest.raises(IntegrityError):
        session.flush()
