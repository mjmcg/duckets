# Ported from Wealthfolio (https://github.com/afadil/wealthfolio),
# crates/portfolio-engine/src/normalize.rs (its tests) at commit b756a98, AGPL-3.0. Copyright the
# Wealthfolio contributors. Modified for Duckets: USD only (fixture account a2 is USD, not CAD);
# Duckets' own tests added.
"""normalize: ported from Wealthfolio normalize.rs's tests (b756a98), plus Duckets' own.

Wealthfolio's fixture account a2 is CAD; here it is USD (Phase 1 computes USD only).
"""

from dataclasses import replace
from datetime import UTC, date, datetime
from decimal import Decimal

import pytest

from duckets.engine.canonical import ActivityKind, CostBasisMethod, Subtype
from duckets.engine.diagnostics import Code, Diagnostic
from duckets.engine.errors import EngineError
from duckets.engine.facts import (
    Policy,
    RawAccount,
    RawActivity,
    RawFacts,
    RawOpeningLot,
    RawOpeningState,
)
from duckets.engine.normalize import activity_same_instant_rank, normalize


def ts(text: str) -> datetime:
    return datetime.fromisoformat(text).astimezone(UTC)


def activity(id: str, account: str, kind: str, when: str) -> RawActivity:
    return RawActivity(
        id=id,
        account_id=account,
        activity_type=kind,
        timestamp=ts(when),
        amount=Decimal(100),
        currency="USD",
        created_at=ts("2025-01-01T00:00:00Z"),
        updated_at=ts("2025-01-01T00:00:00Z"),
    )


def facts(activities, tz="UTC", **kw) -> RawFacts:
    return RawFacts(
        policy=Policy(as_of=date(2025, 3, 5), timezone=tz),
        accounts=(RawAccount("a1", "USD"), RawAccount("a2", "USD")),
        activities=tuple(activities),
        **kw,
    )


def ids(raw: RawFacts) -> list[str]:
    return [a.id for a in normalize(raw).facts.activities]


def test_same_instant_activities_fold_by_rank_then_created_at_then_id():
    first = replace(
        activity("z-first", "a1", "DEPOSIT", "2025-01-03T00:00:00Z"),
        created_at=ts("2025-01-03T15:00:00Z"),
    )
    second = replace(
        activity("a-second", "a1", "DEPOSIT", "2025-01-03T00:00:00Z"),
        created_at=ts("2025-01-03T15:00:01Z"),
    )
    assert ids(facts([second, first])) == ["z-first", "a-second"]


def test_same_instant_inflows_and_openings_precede_outflows_and_closings():
    sell = replace(
        activity("01-sell", "a1", "SELL", "2026-11-25T00:00:00Z"),
        created_at=ts("2026-11-27T23:05:19.001Z"),
    )
    buy = replace(
        activity("99-buy", "a1", "BUY", "2026-11-25T00:00:00Z"),
        created_at=ts("2026-11-27T23:05:19.002Z"),
    )
    split = replace(
        activity("zz-split", "a1", "SPLIT", "2026-11-25T00:00:00Z"),
        created_at=ts("2026-11-27T23:05:19.003Z"),
    )
    assert ids(facts([sell, buy, split])) == ["zz-split", "99-buy", "01-sell"]


def test_distinct_timestamps_never_reorder_sell_after_buy():
    sell = activity("01-sell", "a1", "SELL", "2026-11-25T14:30:00Z")
    buy = activity("02-buy", "a1", "BUY", "2026-11-25T19:00:00Z")
    assert ids(facts([buy, sell])) == ["01-sell", "02-buy"]


def test_same_instant_dividend_return_of_capital_runs_after_buy_and_before_sell():
    sell = replace(
        activity("01-sell", "a1", "SELL", "2026-11-25T00:00:00Z"),
        created_at=ts("2026-11-27T23:05:19.001Z"),
    )
    roc = replace(
        activity("02-roc", "a1", "DIVIDEND", "2026-11-25T00:00:00Z"),
        subtype="RETURN_OF_CAPITAL",
        created_at=ts("2026-11-27T23:05:19.002Z"),
    )
    buy = replace(
        activity("03-buy", "a1", "BUY", "2026-11-25T00:00:00Z"),
        created_at=ts("2026-11-27T23:05:19.003Z"),
    )
    assert ids(facts([sell, roc, buy])) == ["03-buy", "02-roc", "01-sell"]
    assert activity_same_instant_rank("SPLIT", None) == 0
    assert activity_same_instant_rank("BUY", None) == 1
    assert activity_same_instant_rank("SELL", "SELL_TO_OPEN") == 1
    assert activity_same_instant_rank("DIVIDEND", "RETURN_OF_CAPITAL") == 2
    assert activity_same_instant_rank("BUY", "BUY_TO_CLOSE") == 3
    assert activity_same_instant_rank("SELL", None) == 3


def test_an_account_takes_the_cost_basis_method_its_settings_name():
    def method(code):
        raw = facts([])
        raw = replace(
            raw, accounts=(raw.accounts[0], replace(raw.accounts[1], cost_basis_method=code))
        )
        out = normalize(raw)
        return out.facts.accounts["a2"].cost_basis_method, [d.code for d in out.diagnostics]

    assert normalize(facts([])).facts.accounts["a1"].cost_basis_method is CostBasisMethod.FIFO
    assert method(" fifo ") == (CostBasisMethod.FIFO, [])
    assert method("wac") == (CostBasisMethod.WAC, [])
    # Duckets: LIFO, HIFO and unknown codes are refused per account, not for the whole run.
    for code in ("lifo", "HIFO", "ACB"):
        assert method(code) == (None, ["UNSUPPORTED_COST_BASIS"])


def test_orders_by_local_date_then_timestamp_then_id():
    late = activity("b", "a1", "DEPOSIT", "2025-01-02T03:30:00Z")
    early = activity("a", "a1", "DEPOSIT", "2025-01-02T23:30:00Z")
    out = normalize(facts([early, late], tz="America/Toronto")).facts.activities
    assert (out[0].id, out[0].date) == ("b", date(2025, 1, 1))
    assert out[1].date == date(2025, 1, 2)


def test_rejects_duplicate_ids_and_drops_non_posted():
    draft = replace(activity("d", "a1", "DEPOSIT", "2025-01-03T10:00:00Z"), status="DRAFT")
    out = normalize(facts([activity("x", "a1", "DEPOSIT", "2025-01-02T10:00:00Z"), draft]))
    assert len(out.facts.activities) == 1
    with pytest.raises(EngineError, match="duplicate activity id x"):
        normalize(
            facts(
                [
                    activity("x", "a1", "DEPOSIT", "2025-01-02T10:00:00Z"),
                    activity("x", "a1", "DEPOSIT", "2025-01-03T10:00:00Z"),
                ]
            )
        )


def test_empty_currency_falls_back_to_account_currency_with_diagnostic():
    raw = replace(activity("x", "a2", "DEPOSIT", "2025-01-02T10:00:00Z"), currency="")
    out = normalize(facts([raw]))
    assert out.facts.activities[0].currency == "USD"
    assert out.diagnostics[0].code == "MISSING_CURRENCY"


def test_pairs_transfers_by_group_and_reports_invalid_groups():
    out_leg = replace(
        activity("out", "a1", "TRANSFER_OUT", "2025-01-02T10:00:00Z"), source_group_id="g1"
    )
    in_leg = replace(
        activity("in", "a2", "TRANSFER_IN", "2025-01-02T11:00:00Z"), source_group_id="g1"
    )
    lonely = replace(
        activity("lonely", "a1", "TRANSFER_OUT", "2025-01-03T10:00:00Z"), source_group_id="g2"
    )
    out = normalize(facts([out_leg, in_leg, lonely]))
    pair = out.facts.transfer_pairs.pair_for("in")
    assert pair.counterparty("in") == "a1"
    assert out.facts.transfer_pairs.pair_for("lonely") is None
    assert any(d.code == "INVALID_TRANSFER_GROUP" for d in out.diagnostics)


def test_trade_intent_aliases_canonicalize():
    sell = replace(activity("s", "a1", "SELL", "2025-01-02T10:00:00Z"), subtype="sell short")
    buy = replace(activity("b", "a1", "BUY", "2025-01-02T11:00:00Z"), subtype="BTC")
    out = normalize(facts([sell, buy])).facts.activities
    assert out[0].subtype is Subtype.POSITION_OPEN
    assert out[1].subtype is Subtype.POSITION_CLOSE


def test_cash_placeholder_transfers_are_cash():
    out_leg = replace(
        activity("out", "a1", "TRANSFER_OUT", "2025-01-02T10:00:00Z"), asset_id="$CASH-USD"
    )
    act = normalize(facts([out_leg])).facts.activities[0]
    assert act.asset is None
    assert not act.is_security_transfer
    assert act.kind is ActivityKind.TRANSFER_OUT


# ----------------------------------------------------------------- Duckets


def test_non_usd_is_refused():
    raw = facts([])
    raw = replace(raw, accounts=(RawAccount("cad", "CAD"),))
    with pytest.raises(EngineError, match="USD only"):
        normalize(raw)
    other = replace(activity("x", "a1", "DEPOSIT", "2025-01-02T10:00:00Z"), currency="EUR")
    with pytest.raises(EngineError, match="USD only"):
        normalize(facts([other]))


def test_business_date_is_kept_in_any_zone():
    on_date = replace(
        activity("d", "a1", "DEPOSIT", "2025-01-02T12:00:00Z"), timestamp=date(2025, 1, 2)
    )
    at_noon_utc = activity("t", "a1", "DEPOSIT", "2025-01-02T12:00:00Z")
    out = {
        a.id: a
        for a in normalize(facts([on_date, at_noon_utc], tz="Pacific/Kiritimati")).facts.activities
    }
    assert out["d"].date == date(2025, 1, 2)
    assert out["t"].date == date(2025, 1, 3)


def test_mixed_date_kinds_in_one_account_on_one_day_warns():
    on_date = replace(
        activity("d", "a1", "DEPOSIT", "2025-01-10T12:00:00Z"), timestamp=date(2025, 1, 10)
    )
    at_instant = activity("t", "a1", "WITHDRAWAL", "2025-01-10T09:00:00Z")
    out = normalize(facts([on_date, at_instant]))

    assert out.diagnostics == [
        Diagnostic(
            "MIXED_DATE_KINDS",
            "a1 on 2025-01-10 mixes business dates (sorted at local noon) and timestamped "
            "activities; their order may not be the one intended",
            account_id="a1",
        )
    ]
    assert [a.id for a in out.facts.activities] == ["t", "d"]


def test_mixed_date_kinds_across_accounts_or_days_is_quiet():
    on_date = replace(
        activity("d", "a1", "DEPOSIT", "2025-01-10T12:00:00Z"), timestamp=date(2025, 1, 10)
    )
    other_account = activity("t1", "a2", "WITHDRAWAL", "2025-01-10T09:00:00Z")
    other_day = activity("t2", "a1", "WITHDRAWAL", "2025-01-11T09:00:00Z")

    for at_instant in (other_account, other_day):
        out = normalize(facts([on_date, at_instant]))
        assert Code.MIXED_DATE_KINDS not in {d.code for d in out.diagnostics}


def test_mixed_date_kinds_warns_once_per_account_and_day():
    on_date = replace(
        activity("d1", "a1", "DEPOSIT", "2025-01-10T12:00:00Z"), timestamp=date(2025, 1, 10)
    )
    out = normalize(
        facts(
            [
                on_date,
                replace(on_date, id="d2"),
                activity("t1", "a1", "WITHDRAWAL", "2025-01-10T09:00:00Z"),
                activity("t2", "a1", "WITHDRAWAL", "2025-01-10T10:00:00Z"),
            ]
        )
    )

    assert [d.code for d in out.diagnostics].count("MIXED_DATE_KINDS") == 1


def test_specific_is_a_method():
    raw = facts([])
    raw = replace(raw, accounts=(RawAccount("a1", "USD", cost_basis_method="specific "),))
    assert normalize(raw).facts.accounts["a1"].cost_basis_method is CostBasisMethod.SPECIFIC


def test_opening_state_duplicate_lot_ids_refused():
    lot = RawOpeningLot("L1", "vti", date(2020, 1, 1), Decimal(1), Decimal(10))
    opening = RawOpeningState("a1", date(2025, 1, 31), {"USD": Decimal(0)}, (lot, lot))
    with pytest.raises(EngineError, match="lot id L1"):
        normalize(facts([], opening_states=(opening,)))


def test_opening_cash_with_empty_currency_is_the_accounts():
    opening = RawOpeningState("a1", date(2025, 1, 31), {"": Decimal(100)}, ())
    out = normalize(facts([], opening_states=(opening,)))
    assert out.facts.opening_states["a1"].cash == {"USD": Decimal(100)}


def test_opening_cash_naming_the_account_currency_twice_is_refused():
    opening = RawOpeningState("a1", date(2025, 1, 31), {"": Decimal(1), "USD": Decimal(2)}, ())
    with pytest.raises(EngineError, match="twice"):
        normalize(facts([], opening_states=(opening,)))


def test_opening_lot_fee_above_cost_basis_refused():
    lot = RawOpeningLot("L1", "vti", date(2020, 1, 1), Decimal(1), Decimal(10), Decimal(11))
    opening = RawOpeningState("a1", date(2025, 1, 31), {}, (lot,))
    with pytest.raises(EngineError, match="fee"):
        normalize(facts([], opening_states=(opening,)))
