# Ported from Wealthfolio (https://github.com/afadil/wealthfolio),
# crates/portfolio-engine/src/value.rs at commit b756a98, AGPL-3.0. Copyright the Wealthfolio
# contributors. Modified for Duckets: USD only (every rate and minor-unit factor is 1), no base
# currency values, flows, performance eligibility or chunked windows. Each keyframe is prepared
# once, and quote lookups are cached across accounts within a run.
"""Stage 5: dense daily valuations from the projection's keyframes and the quote surface."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal

from duckets.engine import arith
from duckets.engine.canonical import CanonicalFacts, InstrumentClass
from duckets.engine.diagnostics import Code, Diagnostic
from duckets.engine.project import (
    Frame,
    FramePosition,
    ProjectionBundle,
    frame,
    holdings_accounts,
    observed_frames,
    reported_accounts,
)
from duckets.engine.resolve import ResolvedSurfaces
from duckets.engine.results import DailyValuation

ZERO = Decimal(0)
CARRIED_INFO_DAYS = 7

COMPLETE = "complete"
PARTIAL_UNPRICED = "partialUnpriced"
UNAVAILABLE = "unavailable"


def position_book_cost(position: FramePosition) -> Decimal:
    """The fold's book cost of a position: its lots' when it has lots, else its total."""
    if position.alternative:
        return ZERO
    if position.cost_basis_account is not None:
        return position.cost_basis_account
    return position.total_cost_basis


@dataclass(frozen=True, slots=True)
class _Price:
    close: Decimal
    split_factor: Decimal | None
    carry: tuple[int, date, date] | None


class _PriceCache:
    def __init__(self) -> None:
        self.by_asset: defaultdict[str, dict[date, _Price | None]] = defaultdict(dict)
        # Bound retained asset-days even when quotes are stale over a very long history.
        self.remaining = 131_072


@dataclass(frozen=True, slots=True)
class _Position:
    asset: str
    prices: dict[date, _Price | None] | None
    quantity: Decimal | None
    adjust_quantity: bool
    multiplier: Decimal | None
    at_cost: Decimal | None


@dataclass(frozen=True, slots=True)
class _PreparedFrame:
    source: Frame
    positions: list[_Position]
    cash: Decimal
    excluded_cash: list[tuple[str, Decimal]]
    cost_basis: Decimal


class Valuer:
    def __init__(
        self,
        facts: CanonicalFacts,
        surfaces: ResolvedSurfaces,
        account: str,
        prices: _PriceCache | None = None,
    ) -> None:
        self.facts = facts
        self.surfaces = surfaces
        self.account = account
        self.prices = prices
        self.split_assets = {event.asset for event in surfaces.recorded_splits}
        self.prepared: _PreparedFrame | None = None
        self.diagnostics: list[Diagnostic] = []
        self.reported: set[str] = set()
        # Longest carry seen per asset: (age in days, observation day, valued day).
        self.carried: dict[str, tuple[int, date, date]] = {}

    def report(self, code: str, key: str, message: str) -> None:
        report_key = f"{code}:{key}"
        if report_key not in self.reported:
            self.reported.add(report_key)
            self.diagnostics.append(Diagnostic(code, message, account_id=self.account))

    def report_carries(self) -> None:
        """One informational diagnostic per asset whose quote was carried a week or more:
        weekends and holidays stay silent, a stale series is visible without a row per day."""
        for asset, (age, observed, valued) in sorted(self.carried.items()):
            if age >= CARRIED_INFO_DAYS:
                self.report(
                    Code.CARRIED_QUOTE,
                    f"{self.account}:{asset}",
                    f"quote for {asset} carried up to {age} days (last observation {observed}, "
                    f"valued through {valued})",
                )
        self.carried = {}

    def _prepare(self, frame: Frame) -> _PreparedFrame:
        positions = []
        cost_basis = ZERO
        for asset, position in frame.positions.items():
            if position.quantity.is_zero():
                continue
            book_cost = position_book_cost(position)
            cost_basis += book_cost
            if position.alternative:
                continue
            info = self.facts.assets.get(asset)
            option = info is not None and info.instrument is InstrumentClass.OPTION
            multiplier = position.contract_multiplier
            positions.append(
                _Position(
                    asset,
                    self.prices.by_asset[asset] if self.prices is not None else None,
                    arith.mul(arith.ONE, position.quantity),
                    frame.observed and asset in self.split_assets,
                    None if multiplier.compare_total(arith.ONE).is_zero() else multiplier,
                    None if option or book_cost.is_zero() else book_cost,
                )
            )
        cash = ZERO
        excluded_cash = []
        for currency, amount in frame.cash.items():
            converted = arith.mul(arith.ONE, amount)
            if converted is None:
                excluded_cash.append((currency, amount))
            else:
                cash += converted
        return _PreparedFrame(frame, positions, cash, excluded_cash, cost_basis)

    def _price(self, asset: str, day: date) -> _Price | None:
        observation = self.surfaces.quotes.latest_on_or_before(asset, day)
        if observation is None:
            return None
        age = (day - observation.day).days
        return _Price(
            observation.close,
            self.surfaces.split_price_factor(asset, day),
            (age, observation.day, day) if age else None,
        )

    def value_day(self, frame: Frame, day: date) -> DailyValuation:
        """A snapshot states quantities as of its own date: on a later day they are carried
        across every split in between (rules R1.5). A projected state's lots are already split."""
        prepared = self.prepared
        if prepared is None or prepared.source is not frame:
            self.prepared = prepared = self._prepare(frame)
        investment = ZERO
        priced = unpriced = 0
        unavailable = False
        for position in prepared.positions:
            asset = position.asset
            prices = position.prices
            if prices is None:
                price = self._price(asset, day)
            else:
                try:
                    price = prices[day]
                except KeyError:
                    price = self._price(asset, day)
                    if self.prices is not None and self.prices.remaining:
                        prices[day] = price
                        self.prices.remaining -= 1
            if price is None:
                # No observation yet: the position is worth its book cost until a quote prices
                # it. Without a cost it stays unpriced, and so does an option contract.
                at_cost = position.at_cost
                if at_cost is None:
                    unpriced += 1
                    self.report(
                        Code.MISSING_QUOTE,
                        f"{self.account}:{asset}",
                        f"no quote on or before {day} for {asset}; position unpriced",
                    )
                    continue
                self.report(
                    Code.MISSING_QUOTE,
                    f"{self.account}:{asset}:cost",
                    f"no quote on or before {day} for {asset}; position valued at its cost",
                )
                investment += at_cost
                priced += 1
                continue
            carry = price.carry
            if carry is not None:
                seen = self.carried.get(asset)
                if seen is None or carry[0] > seen[0]:
                    self.carried[asset] = carry
            quantity = position.quantity
            market_value = None
            split_factor = price.split_factor
            if quantity is not None and split_factor is not None:
                # After the first bounded multiply, an unscaled 1 cannot change the
                # result's digits or exponent. Keep all other multiplies in their old order.
                if position.adjust_quantity:
                    factor = self.surfaces.split_quantity_factor(asset, frame.date, day)
                    if factor is None:
                        quantity = None
                    elif factor is not arith.ONE:
                        quantity = arith.mul(quantity, factor)
                if quantity is not None:
                    market_value = arith.mul(quantity, price.close)
                    if market_value is not None and split_factor is not arith.ONE:
                        market_value = arith.mul(market_value, split_factor)
                    if market_value is not None and position.multiplier is not None:
                        market_value = arith.mul(market_value, position.multiplier)
            if market_value is None:
                unpriced += 1
                unavailable = True
                self.report(
                    Code.VALUE_OUT_OF_RANGE,
                    f"{self.account}:value:{asset}",
                    f"the value of {asset} on {day} is outside the kernel range; position unpriced",
                )
                continue
            investment += market_value
            priced += 1
        cash = prepared.cash
        for currency, amount in prepared.excluded_cash:
            unavailable = True
            self.report(
                Code.VALUE_OUT_OF_RANGE,
                f"{self.account}:cash:{currency}",
                f"cash {amount} {currency} on {day} is outside the kernel range; "
                "cash bucket excluded",
            )
        if unavailable:
            status = UNAVAILABLE
        elif unpriced == 0:
            status = COMPLETE
        elif priced == 0 and cash.is_zero():
            status = UNAVAILABLE
        else:
            status = PARTIAL_UNPRICED
        return DailyValuation(
            date=day,
            cash_balance=cash,
            investment_market_value=investment,
            total_value=investment + cash,
            cost_basis=prepared.cost_basis,
            value_status=status,
        )


def frames_for(account: str, bundle: ProjectionBundle, end: date) -> list[Frame]:
    """The account's keyframes up to `end`. An account with no events has none: its (empty)
    final state is presented on the range end, as one row."""
    own = [f for f in bundle.keyframes.get(account, []) if f.date <= end]
    if own:
        return own
    state = bundle.states.get(account)
    if state is None:
        return []
    return [frame(end, state)]


def value_series(frames: list[Frame], valuer: Valuer, end: date) -> list[DailyValuation]:
    """One row per day from the first keyframe to `end`, each valued from the latest keyframe
    on or before it."""
    if not frames:
        return []
    days = []
    active = 0
    day = frames[0].date
    while day <= end:
        while active + 1 < len(frames) and frames[active + 1].date <= day:
            active += 1
        days.append(valuer.value_day(frames[active], day))
        day += timedelta(days=1)
    valuer.report_carries()
    return days


def value(
    facts: CanonicalFacts, surfaces: ResolvedSurfaces, bundle: ProjectionBundle, end: date
) -> tuple[dict[str, list[DailyValuation]], list[Diagnostic]]:
    """Dense daily valuations per account (transactions-mode from the projection, holdings-mode
    from observed snapshots), and the diagnostics of pricing."""
    series: dict[str, list[DailyValuation]] = {}
    diagnostics: list[Diagnostic] = []
    frames = {account: frames_for(account, bundle, end) for account in reported_accounts(facts)}
    frames.update({a: observed_frames(facts, a, end) for a in holdings_accounts(facts)})
    prices = _PriceCache() if len(frames) > 1 else None
    for account in sorted(frames):
        valuer = Valuer(facts, surfaces, account, prices)
        series[account] = value_series(frames[account], valuer, end)
        diagnostics.extend(valuer.diagnostics)
    return series, diagnostics
