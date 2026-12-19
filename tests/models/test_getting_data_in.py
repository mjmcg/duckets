from datetime import UTC, date, datetime
from decimal import Decimal

import pytest
from sqlalchemy.exc import IntegrityError

from duckets.models import Account, Activity

D = date(2026, 1, 2)


def _account(**kwargs):
    return Account(
        name="Brokerage",
        account_type="brokerage",
        tracking_mode="transactions",
        source="manual",
        **kwargs,
    )


@pytest.fixture
def acct(session):
    account = _account()
    session.add(account)
    session.flush()
    return account


def _engine_run(session):
    from duckets.models import EngineRun

    engine_run = EngineRun(started_at=datetime(2026, 1, 2, tzinfo=UTC), as_of=D, status="ok")
    session.add(engine_run)
    session.flush()
    return engine_run


def test_lot_assignment_unique(session, acct):
    from duckets.models import LotAssignment

    buy = Activity(account_id=acct.id, date=D, activity_type="buy", source="manual")
    sell = Activity(account_id=acct.id, date=D, activity_type="sell", source="manual")
    session.add_all([buy, sell])
    session.flush()
    assignment = dict(activity_id=sell.id, lot_activity_id=buy.id, quantity=Decimal("1"))
    session.add(LotAssignment(**assignment))
    session.flush()
    session.add(LotAssignment(**assignment))
    with pytest.raises(IntegrityError, match="UNIQUE constraint failed"):
        session.flush()


def test_opening_mode_restricted(session):
    session.add(_account(opening_mode="weird"))
    with pytest.raises(IntegrityError, match="ck_account_opening_mode"):
        session.flush()


def test_opening_mode_defaults_to_full_history(session, acct):
    session.refresh(acct)
    assert acct.opening_mode == "full_history"
    assert acct.mapping_confirmed is False


@pytest.mark.parametrize(
    "activity_type", ["return_of_capital", "capital_gain", "short_sell", "buy_to_cover"]
)
def test_new_activity_types_accepted(session, acct, activity_type):
    activity = Activity(account_id=acct.id, date=D, activity_type=activity_type, source="manual")
    session.add(activity)
    session.flush()
    session.refresh(activity)
    assert activity.activity_type == activity_type
    assert activity.is_placeholder is False


def test_valuation_unique_per_run_account_date(session, acct):
    from duckets.models import AccountValuation

    engine_run = _engine_run(session)
    valuation = dict(
        engine_run_id=engine_run.id,
        account_id=acct.id,
        date=D,
        cash=Decimal("10"),
        market_value=Decimal("100"),
        cost_basis=Decimal("80"),
        status="unpriced",
    )
    session.add(AccountValuation(**valuation))
    session.flush()
    session.add(AccountValuation(**valuation))
    with pytest.raises(IntegrityError, match="UNIQUE constraint failed"):
        session.flush()


def test_reconciliation_status_restricted(session, acct):
    from duckets.models import ReconciliationRow

    engine_run = _engine_run(session)
    session.add(
        ReconciliationRow(engine_run_id=engine_run.id, account_id=acct.id, status="unknown")
    )
    with pytest.raises(IntegrityError, match="ck_reconciliation_row_status"):
        session.flush()
