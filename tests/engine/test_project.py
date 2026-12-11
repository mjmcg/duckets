"""project: Duckets' rules for what the Phase 1 fold refuses or reports."""

from dataclasses import replace
from datetime import UTC, date, datetime
from decimal import Decimal as D

import pytest

from duckets.engine import RawLotAssignment, run
from duckets.engine.facts import Policy, RawAccount, RawActivity, RawAsset, RawFacts


def act(id, kind, when, **kw) -> RawActivity:
    return RawActivity(
        id=id,
        account_id="a1",
        activity_type=kind,
        timestamp=datetime.fromisoformat(when).astimezone(UTC),
        currency="USD",
        **kw,
    )


BASE = [
    act("dep", "DEPOSIT", "2025-01-02T09:00:00Z", amount=D(1000)),
    act(
        "buy",
        "BUY",
        "2025-01-02T10:00:00Z",
        asset_id="abc",
        quantity=D(5),
        unit_price=D(100),
        amount=D(500),
    ),  # fmt: skip
]


def facts(*extra) -> RawFacts:
    return RawFacts(
        policy=Policy(as_of=date(2025, 1, 3)),
        accounts=(RawAccount("a1"),),
        assets=(RawAsset("abc"),),
        activities=(*BASE, *extra),
    )


def test_short_open_is_rejected():
    short = act("short", "SELL", "2025-01-03T10:00:00Z", asset_id="abc", subtype="POSITION_OPEN",
                quantity=D(10), unit_price=D(100), amount=D(1000))  # fmt: skip
    with_short, without = run(facts(short)), run(facts())
    codes = [(d.code, d.activity_id) for d in with_short.diagnostics]
    assert ("ACTIVITY_REJECTED", "short") in codes
    rejected = next(d for d in with_short.diagnostics if d.activity_id == "short")
    assert "short positions are not supported" in rejected.message
    # Nothing changed: no cash, lot or disposal, and the same last state as without it.
    a, b = with_short.accounts["a1"], without.accounts["a1"]
    assert a.lots == b.lots and a.disposals == b.disposals == []
    assert a.keyframes[-1].cash == b.keyframes[-1].cash == {"USD": D(500)}
    assert a.keyframes[-1].positions == b.keyframes[-1].positions


def test_sell_without_position_books_cash_only():
    sell = act("sell", "SELL", "2025-01-03T10:00:00Z", asset_id="zzz", quantity=D(1),
               unit_price=D(10), amount=D(10))  # fmt: skip
    out = run(facts(sell))
    assert ("NO_POSITION_TO_REDUCE", "sell") in [(d.code, d.activity_id) for d in out.diagnostics]
    account = out.accounts["a1"]
    assert account.disposals == []
    assert account.keyframes[-1].cash == {"USD": D(510)}
    assert "zzz" not in account.keyframes[-1].positions


def test_unsupported_cost_basis_account_has_no_results():
    raw = facts()
    raw = RawFacts(raw.policy, (RawAccount("a1", cost_basis_method="LIFO"),), raw.assets,
                   raw.activities)  # fmt: skip
    out = run(raw)
    assert "a1" not in out.accounts
    assert [d.code for d in out.diagnostics] == ["UNSUPPORTED_COST_BASIS"]


def test_rejected_activity_changes_nothing():
    # A DRIP's dividend leg books cash before its buy leg is refused (options are out of
    # scope): the whole activity rolls back, the dividend's cash with it.
    drip = act("drip", "DIVIDEND", "2025-01-03T10:00:00Z", asset_id="opt", subtype="DRIP",
               quantity=D(1), unit_price=D(10), amount=D(10))  # fmt: skip
    raw = facts(drip)
    option = RawAsset("opt", instrument_type="OPTION")
    raw = RawFacts(raw.policy, raw.accounts, (*raw.assets, option), raw.activities)
    out = run(raw)
    assert ("ACTIVITY_REJECTED", "drip") in [(d.code, d.activity_id) for d in out.diagnostics]
    last = out.accounts["a1"].keyframes[-1]
    assert last.cash == {"USD": D(500)}
    assert "opt" not in last.positions
    assert [lot.asset_id for lot in out.accounts["a1"].lots] == ["abc"]


def test_lot_assignments_on_a_fifo_account_are_ignored():
    sell = act("sell", "SELL", "2025-01-03T10:00:00Z", asset_id="abc", quantity=D(2),
               unit_price=D(110), amount=D(220),
               lot_assignments=(RawLotAssignment("buy", D(2)),))  # fmt: skip
    out = run(facts(sell))
    unmatched = [d for d in out.diagnostics if d.code == "LOT_ASSIGNMENT_UNMATCHED"]
    assert [d.activity_id for d in unmatched] == ["sell"]
    assert [(d.lot_id, d.quantity) for d in out.accounts["a1"].disposals] == [("buy", D(2))]


@pytest.mark.parametrize(
    "lot_assignments",
    [
        pytest.param((RawLotAssignment("buy", D(-5)),), id="fifo-fallback"),
        pytest.param(
            (RawLotAssignment("buy", D(-5)), RawLotAssignment("buy", D(2))),
            id="fully-assigned",
        ),
    ],
)
def test_negative_lot_assignment_is_reported_and_relieved_first_in_first_out(lot_assignments):
    sell = act(
        "sell",
        "SELL",
        "2025-01-03T10:00:00Z",
        asset_id="abc",
        quantity=D(2),
        unit_price=D(110),
        amount=D(220),
        lot_assignments=lot_assignments,
    )
    raw = replace(facts(sell), accounts=(RawAccount("a1", cost_basis_method="SPECIFIC"),))
    out = run(raw)
    codes = [(d.code, d.activity_id) for d in out.diagnostics]
    assert ("LOT_ASSIGNMENT_UNMATCHED", "sell") in codes
    assert [(d.lot_id, d.quantity) for d in out.accounts["a1"].disposals] == [("buy", D(2))]
