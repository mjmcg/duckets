# Ported from Wealthfolio (https://github.com/afadil/wealthfolio),
# crates/portfolio-engine/src/value.rs at commit b756a98, AGPL-3.0. Copyright the Wealthfolio
# contributors. Modified for Duckets: USD only (every rate and minor-unit factor is 1), no base
# currency values, flows, performance eligibility or chunked windows.
"""Stage 5: dense daily valuations from the projection's keyframes and the quote surface."""

from __future__ import annotations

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
    projected_accounts,
)
from duckets.engine.resolve import ResolvedSurfaces
from duckets.engine.results import DailyValuation

ZERO = Decimal(0)
ONE = Decimal(1)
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


class Valuer:
    def __init__(self, facts: CanonicalFacts, surfaces: ResolvedSurfaces, account: str) -> None:
        self.facts = facts
        self.surfaces = surfaces
        self.account = account
        self.diagnostics: list[Diagnostic] = []
        self.reported: set[str] = set()
        # Longest carry seen per asset: (age in days, observation day, valued day).
        self.carried: dict[str, tuple[int, date, date]] = {}

    def report(self, code: str, key: str, message: str) -> None:
        if f"{code}:{key}" not in self.reported:
            self.reported.add(f"{code}:{key}")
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

    def value_day(self, frame: Frame, day: date) -> DailyValuation:
        """A snapshot states quantities as of its own date: on a later day they are carried
        across every split in between (rules R1.5). A projected state's lots are already split."""
        investment = ZERO
        priced = unpriced = 0
        unavailable = False
        for asset, position in frame.positions.items():
            if position.alternative or position.quantity.is_zero():
                continue
            quote = self.surfaces.quotes.latest_on_or_before(asset, day)
            if quote is None:
                # No observation yet: the position is worth its book cost until a quote prices
                # it. Without a cost it stays unpriced, and so does an option contract.
                info = self.facts.assets.get(asset)
                option = info is not None and info.instrument is InstrumentClass.OPTION
                at_cost = None if option else position_book_cost(position)
                if at_cost is None or at_cost.is_zero():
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
            age = (day - quote.day).days
            if age > 0:
                seen = self.carried.get(asset, (0, quote.day, day))
                if age > seen[0]:
                    seen = (age, quote.day, day)
                self.carried[asset] = seen
            quantity_factor = (
                self.surfaces.split_quantity_factor(asset, frame.date, day)
                if frame.observed
                else ONE
            )
            split_factor = self.surfaces.split_price_factor(asset, day)
            market_value = None
            if split_factor is not None and quantity_factor is not None:
                market_value = arith.product(
                    [
                        position.quantity,
                        quantity_factor,
                        quote.close,
                        split_factor,
                        position.contract_multiplier,
                    ]
                )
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
        cash = ZERO
        for currency, amount in frame.cash.items():
            converted = arith.product([amount])
            if converted is None:
                unavailable = True
                self.report(
                    Code.VALUE_OUT_OF_RANGE,
                    f"{self.account}:cash:{currency}",
                    f"cash {amount} {currency} on {day} is outside the kernel range; "
                    "cash bucket excluded",
                )
            else:
                cash += converted
        cost_basis = sum(
            (position_book_cost(p) for p in frame.positions.values() if not p.quantity.is_zero()),
            ZERO,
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
            cost_basis=cost_basis,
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
    frames = {account: frames_for(account, bundle, end) for account in projected_accounts(facts)}
    frames.update({a: observed_frames(facts, a, end) for a in holdings_accounts(facts)})
    for account in sorted(frames):
        valuer = Valuer(facts, surfaces, account)
        series[account] = value_series(frames[account], valuer, end)
        diagnostics.extend(valuer.diagnostics)
    return series, diagnostics
