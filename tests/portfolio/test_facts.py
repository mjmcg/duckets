from datetime import UTC, date, datetime
from decimal import Decimal as D

import pytest

from duckets.engine import run
from duckets.engine.facts import (
    Policy,
    RawAccount,
    RawActivity,
    RawAsset,
    RawLotAssignment,
    RawObservedPosition,
    RawObservedSnapshot,
    RawOpeningLot,
    RawOpeningState,
    RawQuote,
)
from duckets.models import (
    Account,
    Activity,
    HoldingSnapshot,
    Lot,
    LotAssignment,
    PositionMethod,
    Price,
    Security,
)
from duckets.portfolio.facts import build_facts

FIRST = date(2025, 1, 1)
SECOND = date(2025, 1, 2)
FOURTH = date(2025, 1, 4)
AS_OF = date(2025, 1, 5)
ZONE = "America/Los_Angeles"


def _store(session, record):
    session.add(record)
    session.flush()
    return record


def _account(session, **overrides):
    fields = dict(
        name="Example account",
        source="quicken",
        account_type="BROKERAGE",
        tracking_mode="transactions",
    )
    return _store(session, Account(**(fields | overrides)))


def _security(session, name="abc"):
    return _store(session, Security(name=name, security_type="stock", source="manual"))


def _activity(session, account, kind, day=FIRST, **fields):
    return _store(
        session,
        Activity(account_id=account.id, activity_type=kind, date=day, source="manual", **fields),
    )


def _snapshot(session, account, security, day, origin, units, cost=None):
    return _store(
        session,
        HoldingSnapshot(
            account_id=account.id,
            security_id=security.id if security else None,
            date=day,
            origin=origin,
            quantity=D(units),
            cost_basis=None if cost is None else D(cost),
        ),
    )


def _lot(session, account, security, units, origin="quicken"):
    return _store(
        session,
        Lot(
            account_id=account.id,
            security_id=security.id,
            acquired=FIRST,
            source=origin,
            origin=origin,
            quantity=D(2),
            cost_basis=D(20),
            open_quantity=D(units),
        ),
    )


def _facts(session):
    return build_facts(session, AS_OF, ZONE)


def test_a_price_after_as_of_is_left_out_of_the_engines_inputs(session):
    account = _account(session)
    security = _security(session)
    _snapshot(session, account, security, AS_OF, "snapshot", "10")
    _store(
        session,
        Price(
            security_id=security.id,
            date=AS_OF,
            close=D("10"),
            provider="manual",
        ),
    )
    _store(
        session,
        Price(
            security_id=security.id,
            date=AS_OF.fromordinal(AS_OF.toordinal() + 1),
            close=D("999"),
            provider="manual",
        ),
    )

    assert _facts(session).quotes == (
        RawQuote(f"sec{security.id}", AS_OF, D("10"), "USD", "MANUAL"),
    )


@pytest.mark.parametrize(
    ("kind", "stored_subtype", "engine_kind", "subtype", "external"),
    [
        ("add_shares", None, "TRANSFER_IN", None, True),
        ("remove_shares", None, "TRANSFER_OUT", None, True),
        ("reinvest", None, "DIVIDEND", "DRIP", None),
        ("capital_gain", None, "DIVIDEND", None, None),
        ("return_of_capital", None, "DIVIDEND", "RETURN_OF_CAPITAL", None),
        ("short_sell", None, "SELL", "POSITION_OPEN", None),
        ("buy_to_cover", None, "BUY", "POSITION_CLOSE", None),
        ("other", None, "UNKNOWN", None, None),
        ("buy", "BONUS", "BUY", "BONUS", None),
        ("sell", None, "SELL", None, None),
        ("dividend", "DIVIDEND_IN_KIND", "DIVIDEND", "DIVIDEND_IN_KIND", None),
        ("interest", None, "INTEREST", None, None),
        ("deposit", None, "DEPOSIT", None, None),
        ("withdrawal", None, "WITHDRAWAL", None, None),
        ("transfer_in", None, "TRANSFER_IN", None, True),
        ("transfer_out", None, "TRANSFER_OUT", None, True),
        ("split", None, "SPLIT", None, None),
        ("fee", None, "FEE", None, None),
        ("tax", None, "TAX", None, None),
    ],
)
def test_build_facts_maps_each_activity_type(
    session, kind, stored_subtype, engine_kind, subtype, external
):
    account = _account(session)
    security = _security(session)
    activity = _activity(
        session,
        account,
        kind,
        SECOND,
        security_id=security.id,
        subtype=stored_subtype,
        quantity=D(2),
        unit_price=D(10),
        amount=D(20),
        fee=D(1),
    )

    facts = _facts(session)

    assert facts.policy == Policy(as_of=AS_OF, base_currency="USD", timezone=ZONE)
    assert facts.activities == (
        RawActivity(
            f"act{activity.id}",
            f"acct{account.id}",
            engine_kind,
            SECOND,
            asset_id=f"sec{security.id}",
            subtype=subtype,
            quantity=D(2),
            unit_price=D(10),
            amount=D(20),
            fee=D(1),
            currency="USD",
            external_transfer=external,
        ),
    )
    assert type(facts.activities[0].timestamp) is date


@pytest.mark.parametrize(("amount", "kind"), [(-4, "CREDIT"), (9, "FEE"), (0, "FEE")])
def test_refunded_fee_is_a_credit_but_not_new_money(session, amount, kind):
    _activity(session, _account(session), "fee", amount=D(amount))
    (activity,) = _facts(session).activities
    assert (activity.activity_type, activity.amount) == (kind, amount)
    assert (activity.subtype, activity.external_transfer) == (None, None)


def test_lot_assignment_to_reinvest_names_buy_event(session):
    account = _account(session, cost_basis_method="specific")
    security = _security(session)
    reinvest = _activity(
        session,
        account,
        "reinvest",
        SECOND,
        security_id=security.id,
        quantity=D(2),
        unit_price=D(10),
        amount=D(20),
    )
    sell = _activity(
        session,
        account,
        "sell",
        FOURTH,
        security_id=security.id,
        quantity=D(1),
        unit_price=D(10),
        amount=D(10),
    )
    _store(session, LotAssignment(activity_id=sell.id, lot_activity_id=reinvest.id, quantity=D(1)))
    for day in (SECOND, date(2025, 1, 3), FOURTH, AS_OF):
        _store(session, Price(security_id=security.id, date=day, close=D(10), provider="manual"))

    facts = _facts(session)
    lot_id = f"act{reinvest.id}:buy"
    assert facts.activities[-1].lot_assignments == (RawLotAssignment(lot_id, D(1)),)
    result = run(facts)
    assert [d.code for d in result.diagnostics] == []
    (disposal,) = result.accounts[f"acct{account.id}"].disposals
    assert (disposal.lot_id, disposal.cost_basis) == (lot_id, D(10))


def test_lot_assignment_to_buy_names_activity(session):
    account = _account(session, cost_basis_method="specific")
    security = _security(session)
    sell = _activity(session, account, "sell", FOURTH, security_id=security.id, quantity=D(3))
    buy = _activity(session, account, "buy", FIRST, security_id=security.id, quantity=D(2))
    added = _activity(session, account, "add_shares", FIRST, security_id=security.id, quantity=D(1))
    _store(session, LotAssignment(activity_id=sell.id, lot_activity_id=added.id, quantity=D(1)))
    _store(session, LotAssignment(activity_id=sell.id, lot_activity_id=buy.id, quantity=D(2)))

    facts = _facts(session)

    assert [a.id for a in facts.activities] == [f"act{x.id}" for x in (buy, added, sell)]
    assert facts.activities[-1].lot_assignments == (
        RawLotAssignment(f"act{added.id}", D(1)),
        RawLotAssignment(f"act{buy.id}", D(2)),
    )


def test_account_type_mapping(session):
    cases = [
        ("quicken", "CHECKING", "CASH"),
        ("quicken", "SAVINGS", "CASH"),
        ("quicken", "CASH", "CASH"),
        ("quicken", "MONEYMRKT", "CASH"),
        ("quicken", "CREDITCARD", "CREDIT_CARD"),
        ("quicken", "BROKERAGE_IRA", "SECURITIES"),
        ("quicken", "RETIREMENT_401K", "SECURITIES"),
        ("quicken", "DEFERREDCOMP", "SECURITIES"),
        ("quicken", "LOAN", "OTHER"),
        ("manual", "LOAN", "SECURITIES"),
        ("manual", "CHECKING", "SECURITIES"),
    ]
    accounts = [
        _account(
            session,
            source=source,
            account_type=kind,
            is_closed=i == 0,
            cost_basis_method="wac" if i == 0 else None,
        )
        for i, (source, kind, _) in enumerate(cases)
    ]

    assert _facts(session).accounts == tuple(
        RawAccount(
            f"acct{account.id}",
            account_type=kind,
            is_archived=False,  # The first is closed: the engine calculates it all the same.
            cost_basis_method="WAC" if i == 0 else None,
        )
        for i, (account, (_, _, kind)) in enumerate(zip(accounts, cases, strict=True))
    )


def test_mixed_position_methods_mark_account_mixed(session):
    security = _security(session)
    mixed = _account(session, cost_basis_method="fifo")
    same = _account(session, cost_basis_method="fifo")
    _store(session, PositionMethod(account_id=mixed.id, security_id=security.id, method="wac"))
    _store(session, PositionMethod(account_id=same.id, security_id=security.id, method="fifo"))

    facts = _facts(session)

    assert [a.cost_basis_method for a in facts.accounts] == ["MIXED", "FIFO"]
    assert [(d.code, d.account_id) for d in run(facts).diagnostics] == [
        ("UNSUPPORTED_COST_BASIS", f"acct{mixed.id}")
    ]


def test_quote_precedence(session):
    account = _account(session)
    security = _security(session)
    _activity(session, account, "buy", security_id=security.id)
    providers = ("yahoo", "finnhub", "quicken", "snapshot", "manual", "alpha", "zulu")
    for offset in reversed(range(6)):
        day = date(2025, 1, offset + 1)
        for i, provider in reversed(list(enumerate(providers[offset:], start=offset))):
            _store(
                session,
                Price(security_id=security.id, date=day, close=D(i + 10), provider=provider),
            )

    assert _facts(session).quotes == tuple(
        RawQuote(f"sec{security.id}", date(2025, 1, offset + 1), D(offset + 10), "USD", provider)
        for offset, provider in enumerate(("YAHOO", "FINNHUB", "QUICKEN", "SNAPSHOT", "MANUAL"))
    )


def test_holdings_account_from_snapshots(session):
    account = _account(session, tracking_mode="holdings")
    transactions = _account(session)
    abc, fund, cf = (_security(session, name) for name in ("abc", "fund", "cf"))
    _snapshot(session, account, None, FOURTH, "snapshot", 10)
    _snapshot(session, account, abc, FIRST, "snapshot", 4, 20)
    _snapshot(session, account, fund, FIRST, "snapshot", 3)
    _snapshot(session, account, cf, FIRST, "snapshot", 0, 10)
    _snapshot(session, account, None, FIRST, "quicken", 20)
    _snapshot(session, account, None, FIRST, "engine", 30)
    _snapshot(session, transactions, None, FIRST, "snapshot", 40)

    facts = _facts(session)

    assert facts.accounts[0].tracking_mode == "HOLDINGS"
    assert facts.observed_snapshots == (
        RawObservedSnapshot(
            f"acct{account.id}",
            FIRST,
            (
                RawObservedPosition(
                    f"sec{abc.id}", D(4), average_cost=D(5), total_cost_basis=D(20)
                ),
                RawObservedPosition(f"sec{fund.id}", D(3)),
                RawObservedPosition(f"sec{cf.id}", D(0), total_cost_basis=D(10)),
            ),
        ),
        RawObservedSnapshot(f"acct{account.id}", FOURTH, cash={"USD": D(10)}),
    )


def test_build_facts_uses_decimal_and_business_dates_for_cached_records(session):
    transactions = _account(session)
    observed = _account(session, tracking_mode="holdings")
    security = _security(session)
    instant = datetime(2025, 1, 2, 2, tzinfo=UTC)
    deposit = _activity(session, transactions, "deposit", instant, amount=D(100))
    holding = _store(
        session,
        HoldingSnapshot(
            account_id=observed.id,
            security_id=security.id,
            date=SECOND,
            origin="snapshot",
            quantity=D(2),
            cost_basis=D(10),
        ),
    )
    cash = _store(
        session,
        HoldingSnapshot(account_id=observed.id, date=instant, origin="snapshot", quantity=D(20)),
    )

    facts = _facts(session)

    (activity,) = facts.activities
    assert activity.id == f"act{deposit.id}"
    assert type(activity.timestamp) is date and activity.timestamp == SECOND
    assert isinstance(activity.amount, D) and activity.amount == D(100)
    (snapshot,) = facts.observed_snapshots
    assert snapshot.date == holding.date == SECOND
    (position,) = snapshot.positions
    assert isinstance(position.average_cost, D) and position.average_cost == D(5)
    assert isinstance(snapshot.cash["USD"], D) and snapshot.cash["USD"] == cash.quantity
    result = run(facts)
    assert result.accounts[f"acct{transactions.id}"].valuations[-1].cash_balance == D(100)


def test_quicken_lots_opening_state(session):
    account = _account(session, opening_mode="quicken_lots")
    no_quicken = _account(session, opening_mode="quicken_lots")
    security = _security(session)
    _snapshot(session, account, None, FIRST, "quicken", 10)
    _snapshot(session, account, None, SECOND, "quicken", 20)
    _snapshot(session, account, None, FOURTH, "snapshot", 40)
    _snapshot(session, no_quicken, None, FOURTH, "snapshot", 40)
    remaining = _lot(session, account, security, 1)
    _lot(session, account, security, 0)
    _lot(session, account, security, 1, origin="engine")
    second = _lot(session, account, security, 2)

    assert _facts(session).opening_states == (
        RawOpeningState(
            f"acct{account.id}",
            SECOND,
            {"USD": D(20)},
            (
                RawOpeningLot(f"ql{remaining.id}", f"sec{security.id}", FIRST, D(1), D(20)),
                RawOpeningLot(f"ql{second.id}", f"sec{security.id}", FIRST, D(2), D(20)),
            ),
        ),
    )


def test_excluded_account_left_out(session):
    excluded = _account(session, is_included=False, tracking_mode="holdings")
    included = _account(session)
    only_quote, hidden, from_lot, from_snapshot, from_trade = (
        _security(session, name) for name in ("vti", "abc", "fund", "cf", "xyz")
    )
    for security in (only_quote, hidden, from_lot, from_snapshot, from_trade):
        _store(session, Price(security_id=security.id, date=AS_OF, close=D(10), provider="manual"))
    _activity(session, excluded, "buy", security_id=hidden.id)
    _snapshot(session, excluded, hidden, AS_OF, "snapshot", 1)
    _lot(session, excluded, hidden, 1)
    trade = _activity(session, included, "buy", security_id=from_trade.id)
    _snapshot(session, included, from_snapshot, AS_OF, "quicken", 1)
    _lot(session, included, from_lot, 1)

    facts = _facts(session)

    assert [a.id for a in facts.accounts] == [f"acct{included.id}"]
    assert [a.id for a in facts.activities] == [f"act{trade.id}"]
    asset_ids = [f"sec{s.id}" for s in (from_lot, from_snapshot, from_trade)]
    assert facts.assets == tuple(RawAsset(asset_id) for asset_id in asset_ids)
    assert [quote.asset_id for quote in facts.quotes] == asset_ids
    assert not facts.observed_snapshots


def test_transfer_to_excluded_account_is_external(session):
    included = _account(session)
    excluded = _account(session, is_included=False)
    hidden = _activity(session, excluded, "transfer_in", amount=D(10))
    visible = _activity(session, included, "transfer_out", amount=D(10), transfer_pair_id=hidden.id)
    hidden.transfer_pair_id = visible.id

    (activity,) = _facts(session).activities

    assert activity.id == f"act{visible.id}"
    assert activity.external_transfer is True
    assert activity.source_group_id is None


def _cash_transfer(session, out_day, in_day):
    sender = _account(session, account_type="CHECKING")
    receiver = _account(session, account_type="SAVINGS")
    outgoing = _activity(session, sender, "transfer_out", out_day, amount=D(40))
    incoming = _activity(
        session, receiver, "transfer_in", in_day, amount=D(40), transfer_pair_id=outgoing.id
    )
    outgoing.transfer_pair_id = incoming.id
    _activity(session, sender, "deposit", FIRST, amount=D(100))
    return sender, receiver, outgoing, incoming


def test_paired_transfer_shares_a_group(session):
    _, _, outgoing, incoming = _cash_transfer(session, FIRST, FIRST)

    facts = _facts(session)

    assert [(a.id, a.source_group_id, a.external_transfer) for a in facts.activities[:2]] == [
        (f"act{outgoing.id}", f"pair{outgoing.id}", False),
        (f"act{incoming.id}", f"pair{outgoing.id}", False),
    ]


@pytest.mark.parametrize(
    ("out_day", "in_day"), [(FIRST, FOURTH), (FOURTH, FIRST)], ids=["out-first", "in-first"]
)
def test_cash_transfer_legs_on_different_days(session, out_day, in_day):
    sender, receiver, _, _ = _cash_transfer(session, out_day, in_day)

    result = run(_facts(session))

    for account, expected in ((sender, D(60)), (receiver, D(40))):
        value = result.accounts[f"acct{account.id}"].valuations[-1]
        assert (value.date, value.cash_balance) == (AS_OF, expected)
    assert [d.code for d in result.diagnostics] == []
