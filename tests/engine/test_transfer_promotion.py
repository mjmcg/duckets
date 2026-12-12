"""Same-instant projection preserves asset order while breaking transfer cycles."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

from duckets.engine import run
from duckets.engine.facts import Policy, RawAccount, RawActivity, RawAsset, RawFacts
from duckets.engine.results import EngineResult

INSTANT = datetime(2025, 1, 3, 10, tzinfo=UTC)
PREVIOUS_DAY = INSTANT - timedelta(days=1)
LATER = INSTANT + timedelta(hours=1)


def _activity(
    id: str,
    account: str,
    kind: str,
    asset: str,
    price: int,
    *,
    when: datetime = INSTANT,
    group: str | None = None,
) -> RawActivity:
    return RawActivity(
        id=id,
        account_id=account,
        activity_type=kind,
        timestamp=when,
        asset_id=asset,
        currency="USD",
        quantity=Decimal(1),
        unit_price=Decimal(price),
        amount=Decimal(price),
        source_group_id=group,
    )


def _run(*activities: RawActivity) -> EngineResult:
    return run(
        RawFacts(
            policy=Policy(as_of=INSTANT.date()),
            accounts=(RawAccount("a1"), RawAccount("a2")),
            assets=(RawAsset("abc"), RawAsset("vti"), RawAsset("fund")),
            activities=activities,
        )
    )


def _later_transfer_cycle() -> tuple[RawActivity, ...]:
    # Neither outgoing leg is at the blocked instant, so neither can be promoted.
    return (
        _activity("buy-fund", "a1", "BUY", "fund", 10, when=PREVIOUS_DAY),
        _activity("buy-abc", "a2", "BUY", "abc", 20, when=PREVIOUS_DAY),
        _activity("abc-in", "a1", "TRANSFER_IN", "abc", 100, group="move-abc"),
        _activity("abc-out", "a2", "TRANSFER_OUT", "abc", 100, when=LATER, group="move-abc"),
        _activity("fund-in", "a2", "TRANSFER_IN", "fund", 100, group="move-fund"),
        _activity("fund-out", "a1", "TRANSFER_OUT", "fund", 100, when=LATER, group="move-fund"),
    )


def test_ready_leg_on_another_asset_is_promoted():
    # The vti buy funds the outgoing leg that releases a2. Without promotion, a1 is
    # forced to book abc before a2 sends it, at the incoming price instead of sender basis.
    result = _run(
        _activity("buy-abc", "a2", "BUY", "abc", 20, when=PREVIOUS_DAY),
        _activity("abc-in", "a1", "TRANSFER_IN", "abc", 100, group="move-abc"),
        _activity("abc-out", "a2", "TRANSFER_OUT", "abc", 100, when=LATER, group="move-abc"),
        _activity("buy-vti", "a1", "BUY", "vti", 10),
        _activity("vti-out", "a1", "TRANSFER_OUT", "vti", 100, group="move-vti"),
        _activity("vti-in", "a2", "TRANSFER_IN", "vti", 100, group="move-vti"),
    )

    abc_lot = next(lot for lot in result.accounts["a1"].lots if lot.id == "abc-in")
    assert (abc_lot.open_date, abc_lot.remaining_cost_basis) == (PREVIOUS_DAY.date(), Decimal(20))


def test_ready_leg_on_the_same_asset_stays_put():
    result = _run(
        *_later_transfer_cycle(),
        _activity("sell-abc", "a1", "SELL", "abc", 110),
    )

    sales = [d for d in result.accounts["a1"].disposals if d.activity_id == "sell-abc"]
    assert [(d.lot_id, d.quantity) for d in sales] == [("abc-in", Decimal(1))]


def test_blocked_asset_blocks_later_groups():
    # The vti sell is independent of the head's abc, but not of the second blocked group.
    result = _run(
        *_later_transfer_cycle(),
        _activity("buy-vti", "a2", "BUY", "vti", 10, when=PREVIOUS_DAY),
        _activity("vti-in", "a1", "TRANSFER_IN", "vti", 100, group="move-vti"),
        _activity("vti-out", "a2", "TRANSFER_OUT", "vti", 100, when=LATER, group="move-vti"),
        _activity("sell-vti", "a1", "SELL", "vti", 110),
    )

    sales = [d for d in result.accounts["a1"].disposals if d.activity_id == "sell-vti"]
    assert [(d.lot_id, d.quantity) for d in sales] == [("vti-in", Decimal(1))]


def test_nothing_blocked_keeps_order():
    result = _run(
        _activity("sell-abc", "a1", "SELL", "abc", 110),
        _activity("buy-abc", "a1", "BUY", "abc", 20),
    )

    assert [(d.activity_id, d.lot_id, d.quantity) for d in result.accounts["a1"].disposals] == [
        ("sell-abc", "buy-abc", Decimal(1))
    ]
