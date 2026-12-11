# Ported from Wealthfolio (https://github.com/afadil/wealthfolio),
# crates/portfolio-engine/src/resolve.rs at commit b756a98, AGPL-3.0. Copyright the Wealthfolio
# contributors. Modified for Duckets: no FX surface (USD only).
"""Stage 3: quote and split surfaces, resolved once over the run's range."""

from __future__ import annotations

import bisect
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

from duckets.engine import arith
from duckets.engine.canonical import Activity, ActivityKind, CanonicalFacts, QuoteObservation
from duckets.engine.facts import RawActivity
from duckets.engine.normalize import activity_out_of_range, effective_type, is_posted

ONE = Decimal(1)


class QuoteSurface:
    """Quote observations per asset, sorted by day (normalize keeps one per asset and day)."""

    def __init__(self) -> None:
        self._days: dict[str, list[date]] = {}
        self._quotes: dict[str, list[QuoteObservation]] = {}

    @classmethod
    def from_observations(cls, observations: list[QuoteObservation]) -> QuoteSurface:
        surface = cls()
        by_asset: dict[str, dict[date, QuoteObservation]] = {}
        for quote in observations:
            by_asset.setdefault(quote.asset, {})[quote.day] = quote
        for asset, days in by_asset.items():
            ordered = [days[d] for d in sorted(days)]
            surface._quotes[asset] = ordered
            surface._days[asset] = [q.day for q in ordered]
        return surface

    def has_quotes(self, asset: str) -> bool:
        return asset in self._quotes

    def latest_on_or_before(self, asset: str, day: date) -> QuoteObservation | None:
        """Unbounded carry-forward: the latest observation on or before `day`."""
        days = self._days.get(asset)
        if not days:
            return None
        index = bisect.bisect_right(days, day)
        return self._quotes[asset][index - 1] if index else None

    def positive_closes(self, asset: str) -> dict[date, Decimal]:
        return {q.day: q.close for q in self._quotes.get(asset, []) if q.close > 0}


@dataclass(frozen=True)
class SplitEvent:
    """A split of an asset: from `split_date`, each earlier unit is `ratio` units."""

    asset: str
    split_date: date
    ratio: Decimal


@dataclass
class ResolvedSurfaces:
    quotes: QuoteSurface
    # Splits whose quote series is already provider-adjusted: closes before the split are
    # multiplied by its ratio to price pre-split units.
    splits: list[SplitEvent] = field(default_factory=list)
    # Every split, whichever account recorded it: what holdings snapshot quantities are carried
    # across (rules R1.5).
    recorded_splits: list[SplitEvent] = field(default_factory=list)

    def split_price_factor(self, asset: str, day: date) -> Decimal | None:
        """Product of the ratios of adjusted splits strictly after `day`."""
        return arith.product(
            e.ratio for e in self.splits if e.asset == asset and day < e.split_date
        )

    def split_quantity_factor(self, asset: str, start: date, end: date) -> Decimal | None:
        return split_quantity_factor(self.recorded_splits, asset, start, end)


def resolve_surfaces(facts: CanonicalFacts, start: date, end: date) -> ResolvedSurfaces:
    quotes = QuoteSurface.from_observations(facts.quotes)
    recorded = [
        e
        for e in group_splits(r for r in map(SplitRow.from_activity, facts.activities) if r)
        if start <= e.split_date <= end
    ]
    adjusted = [
        e
        for e in recorded
        if quotes_appear_split_adjusted(quotes.positive_closes(e.asset), e.split_date, e.ratio)
    ]
    return ResolvedSurfaces(quotes=quotes, splits=adjusted, recorded_splits=recorded)


@dataclass(frozen=True)
class SplitRow:
    """A row recording a split, as split grouping reads it."""

    id: str
    asset: str
    date: date  # its business date
    ratio: Decimal
    is_user_modified: bool
    source_system: str | None
    updated_at: datetime

    @classmethod
    def from_raw(cls, raw: RawActivity, timezone: str) -> SplitRow | None:
        """A stored activity read as normalize reads it."""
        if (
            not is_posted(raw.status)
            or activity_out_of_range(raw)
            or ActivityKind.parse(effective_type(raw)) is not ActivityKind.SPLIT
        ):
            return None
        asset = (raw.asset_id or "").strip()
        if not asset:
            return None
        if isinstance(raw.timestamp, datetime):
            day = raw.timestamp.astimezone(ZoneInfo(timezone)).date()
        else:
            day = raw.timestamp
        return cls._new(
            raw.id,
            asset,
            day,
            None if raw.amount is None else abs(raw.amount),
            abs(raw.quantity or Decimal(0)),
            raw.is_user_modified,
            (raw.source_system or "").strip() or None,
            raw.updated_at or datetime.min.replace(tzinfo=UTC),
        )

    @classmethod
    def from_activity(cls, activity: Activity) -> SplitRow | None:
        if activity.kind is not ActivityKind.SPLIT or activity.asset is None:
            return None
        return cls._new(
            activity.id,
            activity.asset,
            activity.date,
            activity.amount,
            activity.quantity,
            activity.is_user_modified,
            activity.source_system,
            activity.updated_at,
        )

    @classmethod
    def _new(cls, id, asset, day, amount, quantity, user_modified, source, updated):
        ratio = amount if amount is not None and amount > 0 else quantity
        if ratio <= 0:
            return None
        return cls(id, asset, day, ratio, user_modified, source, updated)

    def rank(self) -> int:
        """User-modified / MANUAL / CSV / untagged first, then other sources, then GENERATED."""
        if self.is_user_modified or self.source_system is None:
            return 3
        source = self.source_system.upper()
        if source in ("MANUAL", "CSV"):
            return 3
        return 1 if source == "GENERATED" else 2


def group_splits(rows) -> list[SplitEvent]:
    """One event per split the rows record (rules R1.5): rows of one asset within a day of each
    other are one split; its best-ranked row (then latest updated, then id) gives day and ratio."""
    by_asset: dict[str, list[SplitRow]] = {}
    for row in rows:
        by_asset.setdefault(row.asset, []).append(row)
    events = []
    for asset in sorted(by_asset):
        clusters: list[list[SplitRow]] = []
        for row in sorted(by_asset[asset], key=lambda r: r.date):
            if clusters and (row.date - clusters[-1][-1].date).days <= 1:
                clusters[-1].append(row)
            else:
                clusters.append([row])
        for cluster in clusters:
            best = min(cluster, key=lambda r: (-r.rank(), _neg_time(r.updated_at), r.id))
            events.append(SplitEvent(asset, best.date, best.ratio))
    events.sort(key=lambda e: (e.split_date, e.asset))
    return events


def _neg_time(moment: datetime) -> float:
    return -moment.timestamp()


def split_quantity_factor(splits, asset: str, start: date, end: date) -> Decimal | None:
    """Product of the ratios of splits of `asset` after `start` up to `end` (rules R1.5)."""
    return arith.product(
        e.ratio for e in splits if e.asset == asset and start < e.split_date <= end
    )


def _relative_distance(value: Decimal, target: Decimal) -> Decimal:
    return abs(value - target) / max(abs(target), ONE)


def quotes_appear_split_adjusted(
    closes: dict[date, Decimal], split_date: date, ratio: Decimal
) -> bool:
    if ratio <= 0 or ratio == ONE:
        return False
    before = [d for d in closes if d < split_date]
    after = [d for d in closes if d >= split_date]
    if not before or not after:
        return False
    previous, following = closes[max(before)], closes[min(after)]
    if previous <= 0 or following <= 0:
        return False
    observed = arith.div(previous, following)
    if observed is None:
        return False
    return _relative_distance(observed, ONE) < _relative_distance(observed, ratio)
