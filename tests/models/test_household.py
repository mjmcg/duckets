from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy.exc import IntegrityError

from duckets.models import (
    Account,
    AccountOwner,
    Bucket,
    Household,
    Institution,
    Person,
    reorder_buckets,
    validate_owner_shares,
)


def _people(session):
    hh = session.query(Household).one()
    a = Person(household_id=hh.id, name="Zelda", birth_date=date(1970, 1, 1))
    b = Person(household_id=hh.id, name="Bram", birth_date=date(1972, 2, 2))
    session.add_all([a, b])
    session.flush()
    return a, b


def test_source_ref_unique(session):
    session.add_all(
        [
            Institution(name="A", source="quicken", source_ref="G1"),
            Institution(name="B", source="quicken", source_ref="G1"),
        ]
    )
    with pytest.raises(IntegrityError):
        session.flush()


def test_manual_records_without_source_ref_can_repeat(session):
    session.add_all(
        [Institution(name="A", source="manual"), Institution(name="B", source="manual")]
    )
    session.flush()


def test_joint_shares_must_total_one(session):
    a, b = _people(session)
    acct = Account(
        name="Joint", account_type="brokerage", tracking_mode="transactions", source="manual"
    )
    acct.owners = [
        AccountOwner(person=a, share=Decimal("0.5")),
        AccountOwner(person=b, share=Decimal("0.5")),
    ]
    validate_owner_shares(acct)
    acct.owners[1].share = Decimal("0.4")
    with pytest.raises(ValueError):
        validate_owner_shares(acct)


def test_bad_shares_cannot_be_saved(session):
    a, b = _people(session)
    acct = Account(
        name="Joint", account_type="brokerage", tracking_mode="transactions", source="manual"
    )
    acct.owners = [
        AccountOwner(person=a, share=Decimal("0.6")),
        AccountOwner(person=b, share=Decimal("0.6")),
    ]
    session.add(acct)
    with pytest.raises(ValueError):
        session.flush()


def test_tracking_mode_restricted(session):
    session.add(Account(name="X", account_type="brokerage", tracking_mode="guess", source="manual"))
    with pytest.raises(IntegrityError):
        session.flush()


def test_reorder_buckets_keeps_liabilities_last(session):
    reorder_buckets(session, ["tax_free", "taxable", "tax_deferred", "employer", "real_estate"])
    order = [b.key for b in session.query(Bucket).order_by(Bucket.sort_order)]
    assert order == [
        "tax_free",
        "taxable",
        "tax_deferred",
        "employer",
        "real_estate",
        "liabilities",
    ]
    with pytest.raises(ValueError):
        reorder_buckets(session, ["tax_free", "taxable", "tax_deferred", "real_estate"])
    with pytest.raises(ValueError):
        reorder_buckets(
            session,
            ["tax_free", "taxable", "tax_deferred", "employer", "real_estate", "liabilities"],
        )


def test_owner_added_by_id_is_validated(session):
    a, b = _people(session)
    acct = Account(
        name="Joint", account_type="brokerage", tracking_mode="transactions", source="manual"
    )
    acct.owners = [AccountOwner(person=a, share=Decimal("1"))]
    session.add(acct)
    session.flush()
    session.add(AccountOwner(account_id=acct.id, person_id=b.id, share=Decimal("0.4")))
    with pytest.raises(ValueError):
        session.flush()


def test_deleting_an_owner_revalidates(session):
    a, b = _people(session)
    acct = Account(
        name="Joint", account_type="brokerage", tracking_mode="transactions", source="manual"
    )
    acct.owners = [
        AccountOwner(person=a, share=Decimal("0.5")),
        AccountOwner(person=b, share=Decimal("0.5")),
    ]
    session.add(acct)
    session.flush()
    session.delete(acct.owners[1])
    with pytest.raises(ValueError):
        session.flush()
