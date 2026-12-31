# Ported from Wealthfolio (https://github.com/afadil/wealthfolio),
# crates/portfolio-engine/src/compile.rs (its tests) at commit b756a98, AGPL-3.0. Copyright the
# Wealthfolio contributors. Modified for Duckets: attribution, contribution and flow assertions
# dropped (Phase 2); Duckets' own tests added.
"""compile: ported from Wealthfolio compile.rs's tests (b756a98), plus Duckets' own.

Attribution, contribution and flow are not ported (Phase 2), so their assertions are dropped.
"""

from dataclasses import replace
from datetime import UTC, date, datetime
from decimal import Decimal as D

from duckets.engine.compile import compile_ledger
from duckets.engine.events import Charges, NotionalDistribution, ReturnOfCapital, Side, Trade
from duckets.engine.facts import (
    Policy,
    RawAccount,
    RawActivity,
    RawAsset,
    RawFacts,
    RawLotAssignment,
)
from duckets.engine.normalize import normalize


def raw(id, account, kind, when, **kw) -> RawActivity:
    return RawActivity(
        id=id,
        account_id=account,
        activity_type=kind,
        timestamp=datetime.fromisoformat(when).astimezone(UTC),
        currency="USD",
        created_at=datetime(2025, 1, 1, tzinfo=UTC),
        updated_at=datetime(2025, 1, 1, tzinfo=UTC),
        **kw,
    )


def ledger(activities, account_type="SECURITIES"):
    facts = RawFacts(
        policy=Policy(as_of=date(2025, 3, 5)),
        accounts=(RawAccount("a1", "USD", account_type=account_type),),
        assets=(RawAsset("aapl", "USD"),),
        activities=tuple(activities),
    )
    return compile_ledger(normalize(facts).facts)


def test_buy_books_final_cash_and_reverse_derives_gross():
    buy = raw("b", "a1", "BUY", "2025-01-02T10:00:00Z", asset_id="aapl", quantity=D(2),
              unit_price=D(10), fee=D(1), tax=D(2), amount=D(23))  # fmt: skip
    event = ledger([buy]).events[0]
    assert event.cash.amount == D(-23)
    assert event.cash.gross == D(-20)
    assert isinstance(event.action, Trade) and event.action.side is Side.BUY


def test_sell_reverses_only_when_economics_prove_it():
    proven = raw("s1", "a1", "SELL", "2025-01-02T10:00:00Z", asset_id="aapl", quantity=D(1),
                 unit_price=D(10), fee=D(12), amount=D(2))  # fmt: skip
    inconsistent = replace(
        proven, id="s2", timestamp=datetime(2025, 1, 2, 11, tzinfo=UTC), amount=D(100)
    )
    events = ledger([proven, inconsistent]).events
    assert events[0].cash.amount == D(-2)
    assert events[1].cash.amount == D(100)
    assert events[1].cash.gross == D(112)


def test_sell_for_nothing_reverses_only_when_its_fee_is_what_it_cost():
    proven = raw("s1", "a1", "SELL", "2025-01-02T10:00:00Z", asset_id="aapl", quantity=D(3),
                 unit_price=D(0), fee=D(5), amount=D(5))  # fmt: skip
    inconsistent = replace(
        proven, id="s2", timestamp=datetime(2025, 1, 2, 11, tzinfo=UTC), amount=D(100)
    )
    events = ledger([proven, inconsistent]).events
    assert [event.cash.amount for event in events] == [D(-5), D(100)]


def test_missing_final_cash_books_nothing_and_diagnoses():
    buy = raw("b", "a1", "BUY", "2025-01-02T10:00:00Z", asset_id="aapl", quantity=D(2),
              unit_price=D(10))  # fmt: skip
    out = ledger([buy])
    assert out.events[0].cash is None
    assert out.diagnostics[0].code == "MISSING_FINAL_CASH"


def test_credit_card_interest_is_a_charge():
    interest = raw("i", "a1", "INTEREST", "2025-01-02T10:00:00Z", amount=D(15))
    assert ledger([interest], "CREDIT_CARD").events[0].cash.amount == D(-15)


def test_drip_expands_into_income_and_cash_neutral_buy():
    drip = raw("d", "a1", "DIVIDEND", "2025-01-02T10:00:00Z", asset_id="aapl", subtype="DRIP",
               amount=D(50), tax=D(5), quantity=D(2), unit_price=D(0))  # fmt: skip
    events = ledger([drip]).events
    assert len(events) == 2
    assert events[0].id == "d:dividend"
    assert events[0].cash.amount == D(50)
    assert events[0].charges.tax == D(5)
    assert events[1].id == "d:buy"
    assert events[1].cash.amount == D(-50)
    assert events[1].charges == Charges()
    assert events[1].action.unit_price == D(25)


def test_returns_of_capital_recover_cost_and_notional_distributions_add_it():
    dividend = raw("d", "a1", "DIVIDEND", "2025-01-02T10:00:00Z", asset_id="aapl",
                   subtype="RETURN_OF_CAPITAL", amount=D(45), tax=D(5))  # fmt: skip
    adjustment = raw("r", "a1", "ADJUSTMENT", "2025-01-02T11:00:00Z", asset_id="aapl",
                     subtype="return_of_capital", amount=D(20))  # fmt: skip
    notional = raw("n", "a1", "ADJUSTMENT", "2025-01-02T12:00:00Z", asset_id="aapl",
                   subtype="NOTIONAL_DISTRIBUTION", amount=D(10))  # fmt: skip
    out = ledger([dividend, adjustment, notional])
    assert out.diagnostics == []
    assert out.events[0].cash.amount == D(45)
    assert out.events[0].action == ReturnOfCapital("aapl", D(50))
    assert out.events[1].cash is None
    assert out.events[1].action == ReturnOfCapital("aapl", D(20))
    assert out.events[2].cash is None
    assert out.events[2].action == NotionalDistribution("aapl", D(10))


def test_lot_assignments_survive_compile():
    lots = (RawLotAssignment("buy-2", D(10)), RawLotAssignment("buy-3", D(2)))
    sell = raw("s", "a1", "SELL", "2025-01-10T10:00:00Z", asset_id="aapl", quantity=D(12),
               unit_price=D(130), amount=D(1560), lot_assignments=lots)  # fmt: skip
    (event,) = ledger([sell]).events
    assert event.lot_assignments == lots
