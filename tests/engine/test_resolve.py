# Ported from Wealthfolio (https://github.com/afadil/wealthfolio),
# crates/portfolio-engine/src/normalize.rs (a_stored_split_row_reads_as_normalize_reads_it) at
# commit b756a98, AGPL-3.0. Copyright the Wealthfolio contributors. Modified for Duckets: the other
# tests are Duckets' own.
"""resolve: quote surface and split grouping. The split-row test is ported from Wealthfolio
normalize.rs's a_stored_split_row_reads_as_normalize_reads_it (b756a98); the rest are Duckets'."""

from datetime import UTC, date, datetime
from decimal import Decimal as D

from duckets.engine.canonical import QuoteObservation
from duckets.engine.facts import Policy, RawAccount, RawActivity, RawFacts
from duckets.engine.normalize import normalize
from duckets.engine.resolve import (
    QuoteSurface,
    SplitEvent,
    SplitRow,
    group_splits,
    quotes_appear_split_adjusted,
    resolve_surfaces,
    split_quantity_factor,
)


def split(id, when, asset, **kw) -> RawActivity:
    return RawActivity(
        id=id,
        account_id="a1",
        activity_type="SPLIT",
        timestamp=datetime.fromisoformat(when).astimezone(UTC),
        asset_id=asset,
        amount=kw.pop("amount", D(-2)),
        currency="USD",
        created_at=datetime(2025, 1, 1, tzinfo=UTC),
        updated_at=kw.pop("updated_at", datetime(2025, 1, 1, tzinfo=UTC)),
        **kw,
    )


def test_a_stored_split_row_reads_as_normalize_reads_it():
    tz = "America/New_York"
    rows = [
        split("s1", "2025-01-03T03:00:00Z", "x"),  # 01-02 in New York
        # A blank override is none; a provider's row a day later is the same split; the user's wins.
        split(
            "s2",
            "2025-01-03T15:00:00Z",
            "x",
            activity_type_override=" ",
            source_system="GENERATED",
            amount=D(3),
        ),  # fmt: skip
        split("s3", "2025-01-10T15:00:00Z", "x", status="DRAFT"),
        split("s4", "2025-01-20T15:00:00Z", "y", amount=None, quantity=D(4)),
        split("s5", "2025-02-10T15:00:00Z", "z", fee=D("1e30")),  # rejected whole
        RawActivity(
            "b1", "a1", "BUY", datetime(2025, 1, 5, 15, tzinfo=UTC), amount=D(100), currency="USD"
        ),
    ]
    stored = [r for r in (SplitRow.from_raw(row, tz) for row in rows) if r]
    facts = normalize(
        RawFacts(
            Policy(as_of=date(2025, 3, 5), timezone=tz), (RawAccount("a1"),), activities=tuple(rows)
        )  # fmt: skip
    ).facts
    resolved = resolve_surfaces(facts, date(2025, 1, 1), date(2025, 12, 31)).recorded_splits
    assert group_splits(stored) == resolved
    assert resolved == [
        SplitEvent("x", date(2025, 1, 2), D(2)),
        SplitEvent("y", date(2025, 1, 20), D(4)),
    ]


def test_rows_more_than_a_day_apart_are_two_splits():
    rows = [
        SplitRow("a", "x", date(2025, 1, 2), D(2), False, None, datetime(2025, 1, 1, tzinfo=UTC)),
        SplitRow("b", "x", date(2025, 1, 4), D(3), False, None, datetime(2025, 1, 1, tzinfo=UTC)),
    ]
    assert [e.ratio for e in group_splits(rows)] == [D(2), D(3)]


def test_quote_surface_lookups():
    quotes = [
        QuoteObservation("x", date(2025, 1, 3), D(10), "USD", "MANUAL"),
        QuoteObservation("x", date(2025, 1, 6), D(12), "USD", "MANUAL"),
    ]
    surface = QuoteSurface.from_observations(quotes)
    assert surface.latest_on_or_before("x", date(2025, 1, 2)) is None
    assert surface.latest_on_or_before("x", date(2025, 1, 3)).close == D(10)
    assert surface.latest_on_or_before("x", date(2025, 1, 5)).close == D(10)
    assert surface.latest_on_or_before("x", date(2025, 2, 1)).close == D(12)
    assert surface.latest_on_or_before("nope", date(2025, 2, 1)) is None
    assert surface.has_quotes("x") and not surface.has_quotes("nope")


def test_quotes_appear_split_adjusted():
    adjusted = {date(2025, 1, 2): D(50), date(2025, 1, 3): D(51)}
    unadjusted = {date(2025, 1, 2): D(100), date(2025, 1, 3): D(51)}
    assert quotes_appear_split_adjusted(adjusted, date(2025, 1, 3), D(2))
    assert not quotes_appear_split_adjusted(unadjusted, date(2025, 1, 3), D(2))
    assert not quotes_appear_split_adjusted(adjusted, date(2025, 1, 3), D(1))


def test_split_quantity_factor_counts_splits_after_from_up_to_to():
    splits = [SplitEvent("x", date(2025, 1, 2), D(2)), SplitEvent("x", date(2025, 1, 9), D(3))]
    assert split_quantity_factor(splits, "x", date(2025, 1, 1), date(2025, 1, 2)) == D(2)
    assert split_quantity_factor(splits, "x", date(2025, 1, 2), date(2025, 1, 31)) == D(3)
    assert split_quantity_factor(splits, "x", date(2025, 1, 1), date(2025, 1, 31)) == D(6)
    assert split_quantity_factor(splits, "y", date(2025, 1, 1), date(2025, 1, 31)) == D(1)
