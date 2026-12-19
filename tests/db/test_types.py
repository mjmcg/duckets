import warnings
from decimal import Decimal

import pytest
from sqlalchemy.exc import StatementError

from duckets.db.types import Money, Quantity
from duckets.models import Account, AccountSource, Bucket


def _account(session):
    acct = Account(
        name="Brokerage", account_type="brokerage", tracking_mode="transactions", source="manual"
    )
    session.add(acct)
    session.flush()
    return acct


def test_money_roundtrip_exact(session):
    acct = _account(session)
    bucket = session.query(Bucket).filter_by(key="taxable").one()
    src = AccountSource(
        account_id=acct.id,
        bucket_id=bucket.id,
        kind="whole",
        balance=Decimal("0.10") + Decimal("0.20"),
        source="manual",
    )
    session.add(src)
    session.commit()
    session.expire_all()
    assert session.get(AccountSource, src.id).balance == Decimal("0.30")


def test_money_keeps_large_values_exact(session):
    acct = _account(session)
    bucket = session.query(Bucket).filter_by(key="taxable").one()
    value = Decimal("123456789012.345678")
    src = AccountSource(
        account_id=acct.id, bucket_id=bucket.id, kind="whole", balance=value, source="manual"
    )
    session.add(src)
    session.commit()
    session.expire_all()
    assert session.get(AccountSource, src.id).balance == value


def test_money_rejects_float(session):
    acct = _account(session)
    bucket = session.query(Bucket).filter_by(key="taxable").one()
    session.add(
        AccountSource(
            account_id=acct.id, bucket_id=bucket.id, kind="whole", balance=0.1, source="manual"
        )
    )
    with pytest.raises((TypeError, StatementError)):
        session.flush()


@pytest.mark.parametrize("type_", [Money, Quantity])
def test_exact_types_are_cacheable(type_):
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        # SQLAlchemy warns unless the class itself (not a base class) sets cache_ok.
        assert type_()._static_cache_key is not None
