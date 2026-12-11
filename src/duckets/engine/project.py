# Ported from Wealthfolio (https://github.com/afadil/wealthfolio),
# crates/portfolio-engine/src/project.rs at commit b756a98, AGPL-3.0. Copyright the Wealthfolio
# contributors. Modified for Duckets: USD only, no short positions or options, no net
# contribution or incremental checkpoints; LIFO/HIFO refused; opening states and SPECIFIC lots.
"""Stage 4: fold economic events into daily account state.

Every activity is applied whole or not at all: a rejected one contributes a diagnostic and no
change. Keyframes are emitted on each day an account's activities change it.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time
from decimal import Decimal

from duckets.engine import arith
from duckets.engine.adjust import AdjustmentRules
from duckets.engine.arith import is_significant
from duckets.engine.canonical import (
    ActivityKind,
    AssetFacts,
    CanonicalFacts,
    CostBasisMethod,
    InstrumentClass,
    TrackingMode,
)
from duckets.engine.compile import CompiledLedger
from duckets.engine.diagnostics import Code, Diagnostic
from duckets.engine.events import (
    Contribution,
    Direction,
    EconomicEvent,
    Intent,
    NotionalDistribution,
    OptionExpiry,
    ReturnOfCapital,
    SecurityTransfer,
    Side,
    Split,
    Trade,
)
from duckets.engine.lots import (
    AT_COST,
    Reduction,
    Rejection,
    add_lot,
    checked,
    original_fees,
    original_taxes,
    pool_lots,
    positive_effective,
    proportional,
    recalculate_aggregates,
    relieve,
    round8,
    sort_lots,
)
from duckets.engine.resolve import ResolvedSurfaces
from duckets.engine.results import Keyframe, LotDisposal, LotRecord, PositionView
from duckets.engine.state import ZERO, AccountState, Lot, Position
from duckets.engine.transfers import (
    TransferEffects,
    TransferRules,
    order_by_transfer_dependencies,
    promote_funded_same_instant_outgoing_transfer,
    promote_independent_same_instant,
)

SHORTS_REFUSED = "short positions are not supported in Phase 1"


@dataclass(frozen=True)
class LotClosure:
    lot_id: str
    account: str
    asset: str
    close_date: date
    close_event: str
    open_event: str | None
    open_date: date
    original_quantity: Decimal
    cost_per_unit: Decimal
    original_cost_basis: Decimal
    fee_allocated: Decimal
    tax_allocated: Decimal
    split_ratio: Decimal


@dataclass(frozen=True)
class Shared:
    """A total shared by the units removed (a sale's proceeds)."""

    local: Decimal


@dataclass
class _Effects(TransferEffects):
    disposals: list[tuple[str, LotDisposal]] = field(default_factory=list)
    closures: list[LotClosure] = field(default_factory=list)


@dataclass
class ProjectionBundle:
    keyframes: dict[str, list[Frame]]
    states: dict[str, AccountState]  # each account's state at the end of the range
    disposals: dict[str, list[LotDisposal]]
    closures: list[LotClosure]
    diagnostics: list[Diagnostic]

    def rejected_activities(self) -> set[str]:
        return {d.activity_id for d in self.diagnostics if d.code == Code.ACTIVITY_REJECTED}


class _Savepoint:
    """Everything one activity may change: cash, the account total, and its legs' positions."""

    def __init__(self, account: AccountState, legs: list[EconomicEvent]) -> None:
        self.cash = dict(account.cash)
        self.cost_basis = account.cost_basis
        assets = {asset for leg in legs for asset in _footprint(leg)}
        self.positions = {a: copy.deepcopy(account.positions.get(a)) for a in assets}

    def restore(self, account: AccountState) -> None:
        account.cash = self.cash
        account.cost_basis = self.cost_basis
        for asset, position in self.positions.items():
            if position is None:
                account.positions.pop(asset, None)
            else:
                account.positions[asset] = position


def _footprint(event: EconomicEvent) -> list[str]:
    action = event.action
    return [action.asset] if action is not None else []


class Projector(TransferRules, AdjustmentRules):
    def __init__(self, ledger: CompiledLedger, facts: CanonicalFacts, surfaces: ResolvedSurfaces):
        self.facts = facts
        self.surfaces = surfaces
        self.projected = set(projected_accounts(facts))
        self.event_dates = {e.source: e.date for e in ledger.events}
        # Lots a paired TRANSFER_OUT staged for its incoming leg, by transfer group.
        self.cache: dict[str, list[Lot]] = {}
        self.split_days = {
            (e.account, e.action.asset, e.date)
            for e in ledger.events
            if isinstance(e.action, Split)
        }
        self.transfers_in = {
            e.id
            for e in ledger.events
            if isinstance(e.action, SecurityTransfer) and e.action.direction is Direction.IN
        }
        self.diagnostics: list[Diagnostic] = []
        self.disposals: dict[str, list[LotDisposal]] = {}
        self.closures: list[LotClosure] = []

    # ------------------------------------------------------------------ helpers

    def method(self, account: str) -> CostBasisMethod:
        return self.facts.accounts[account].cost_basis_method or CostBasisMethod.FIFO

    def asset_facts(self, asset: str, currency: str) -> AssetFacts:
        return self.facts.assets.get(asset) or AssetFacts.fallback(asset, currency)

    def diagnose(self, code: str, event: EconomicEvent, message: str) -> None:
        self.diagnostics.append(
            Diagnostic(code, message, activity_id=event.source, account_id=event.account)
        )

    def position_mut(self, state: AccountState, asset: str, info: AssetFacts, event) -> Position:
        position = state.positions.get(asset)
        if position is None:
            # An asset without a quote currency is priced in its opening activity's currency.
            position = Position(
                asset=asset,
                currency=info.quote_currency or event.currency,
                alternative=info.alternative,
                contract_multiplier=info.contract_multiplier,
                inception=event.timestamp,
            )
            state.positions[asset] = position
        return position

    # ------------------------------------------------------------------ the day

    def apply_activities(self, account: AccountState, events: list[EconomicEvent]) -> None:
        """Applies the day's activities in order; an activity's legs apply whole or not at all."""
        groups: list[list[EconomicEvent]] = []
        for event in events:
            if groups and groups[-1][-1].source == event.source:
                groups[-1].append(event)
            else:
                groups.append([event])
        for legs in groups:
            savepoint = _Savepoint(account, legs)
            reported = len(self.diagnostics)
            effects = _Effects()
            try:
                for leg in legs:
                    self.apply(leg, account, effects)
            except Rejection as rejection:
                savepoint.restore(account)
                del self.diagnostics[reported:]
                self.diagnostics.append(
                    Diagnostic(
                        Code.ACTIVITY_REJECTED,
                        str(rejection),
                        activity_id=legs[0].source,
                        account_id=account.account,
                    )
                )
                continue
            for account_id, disposal in effects.disposals:
                self.disposals.setdefault(account_id, []).append(disposal)
            self.closures.extend(effects.closures)
            for group, lots in effects.cache_inserts:
                self.cache[group] = lots
            for group in effects.cache_removals:
                self.cache.pop(group, None)

    def close_day(self, account: AccountState) -> None:
        """The day's book cost: each position's lots, summed over open positions."""
        cost_basis = ZERO
        for position in account.positions.values():
            position.cost_basis_account = (
                sum((lot.cost_basis for lot in position.lots if not lot.quantity.is_zero()), ZERO)
                if position.lots
                else None
            )
            if position.quantity.is_zero() or position.alternative:
                continue
            if position.cost_basis_account is not None:
                cost_basis += position.cost_basis_account
            else:
                cost_basis += position.total_cost_basis
        account.cost_basis = cost_basis

    def apply(self, event: EconomicEvent, state: AccountState, effects: _Effects) -> None:
        if event.rejection:
            raise Rejection(event.rejection)
        action = event.action
        if action is None:
            if event.kind is ActivityKind.ADJUSTMENT:
                for d in event.diagnostics:
                    if d.code == Code.UNKNOWN_ASSET:
                        raise Rejection(d.message)
            self.apply_cash_only(event, state)
        elif isinstance(action, Trade):
            if action.side is Side.BUY:
                self.buy(event, state, action)
            else:
                self.sell(event, state, action, effects)
        elif isinstance(action, Split):
            self.split(event, state, action)
        elif isinstance(action, OptionExpiry):
            raise Rejection("options are not supported in Phase 1")
        elif isinstance(action, SecurityTransfer):
            if action.direction is Direction.IN:
                self.transfer_in(event, state, action, effects)
            else:
                self.transfer_out(event, state, action, effects)
        elif isinstance(action, ReturnOfCapital):
            self.apply_cash_only(
                event, state
            )  # a cash distribution of capital books its cash first
            self.return_of_capital(event, state, action, effects)
        elif isinstance(action, NotionalDistribution):
            self.notional_distribution(event, state, action)

    # ------------------------------------------------------------------ cash

    def apply_cash_only(self, event: EconomicEvent, state: AccountState) -> None:
        cash = event.cash
        if cash is None:
            return
        if cash.amount.is_zero() and event.contribution is Contribution.NONE:
            return  # charges of zero: no cash change
        self.book_cash(state, event, cash.amount)

    def book_cash(self, state: AccountState, event: EconomicEvent, amount: Decimal) -> None:
        state.cash[event.currency] = state.cash.get(event.currency, ZERO) + amount

    # ------------------------------------------------------------------ trades

    def buy(self, event: EconomicEvent, state: AccountState, trade: Trade) -> None:
        info = self.asset_facts(trade.asset, event.currency)
        if info.instrument is InstrumentClass.OPTION:
            raise Rejection("options are not supported in Phase 1")
        if info.allows_negative_lots and trade.intent is Intent.CLOSE:
            raise Rejection(
                f"BUY {event.source} is marked POSITION_CLOSE for {trade.asset}: {SHORTS_REFUSED}"
            )
        position = self.position_mut(state, trade.asset, info, event)
        gross = event.cash.gross if event.cash and event.cash.gross is not None else ZERO
        price = _effective_unit_price(
            trade.quantity, abs(gross), trade.unit_price, info.contract_multiplier
        )
        add_lot(position, event.id, trade.quantity, price, event.charges.fee,
                event.charges.tax, event)  # fmt: skip
        if event.cash is not None:
            amount = proportional(event.cash.amount, trade.quantity, trade.quantity)
            self.book_cash(state, event, amount)

    def sell(self, event: EconomicEvent, state: AccountState, trade: Trade, effects) -> None:
        asset, quantity = trade.asset, trade.quantity
        info = self.asset_facts(asset, event.currency)
        if info.instrument is InstrumentClass.OPTION:
            raise Rejection("options are not supported in Phase 1")
        if info.allows_negative_lots and trade.intent is Intent.OPEN:
            raise Rejection(
                f"SELL {event.source} is marked POSITION_OPEN for {asset}: {SHORTS_REFUSED}"
            )
        if info.allows_negative_lots and trade.intent is Intent.CLOSE:
            held = positive_effective(state.positions[asset]) if asset in state.positions else ZERO
            if held.is_zero():
                raise Rejection(
                    f"SELL {event.source} is marked POSITION_CLOSE for {asset} but no long "
                    "position exists"
                )
            if quantity > held:
                raise Rejection(
                    f"SELL {event.source} is marked POSITION_CLOSE for {quantity} units of {asset} "
                    f"but only {held} are long"
                )
        if event.cash is not None:
            self.book_cash(state, event, event.cash.amount)
        total_proceeds = event.cash.amount if event.cash is not None else ZERO
        position = state.positions.get(asset)
        if position is None:
            self.diagnose(
                Code.NO_POSITION_TO_REDUCE,
                event,
                f"SELL of non-existent position {asset}; cash effect only",
            )
            return
        reduction = self.relieve_lots(state.account, event, position, quantity)
        # The proceeds belong to every unit sold: units beyond the position have no lot, so only
        # their share of the proceeds is realised against the lots that were held.
        proceeds = proportional(total_proceeds, reduction.quantity_reduced, quantity)
        self.record_reduction(state.account, asset, event, reduction, Shared(proceeds), effects)
        self.report_shortfall(event, "SELL", asset, quantity, reduction.quantity_reduced)

    def pool(self, account: str, event, position: Position) -> None:
        """Merges a WAC position's long lots into one pool before a disposal (rules R7.2)."""
        pool_lots(
            position,
            event,
            negative=False,
            split_today=(account, position.asset, event.date) in self.split_days,
            delivered=lambda lot: lot.source_event in self.transfers_in,
        )

    def relieve_lots(self, account: str, event, position: Position, requested: Decimal):
        method = self.method(account)
        assignments = event.lot_assignments
        if assignments and method is not CostBasisMethod.SPECIFIC:
            self.diagnose(
                Code.LOT_ASSIGNMENT_UNMATCHED,
                event,
                f"lot assignments of {event.source} ignored: {account} uses {method}",
            )
            assignments = ()
        if method is CostBasisMethod.WAC:
            self.pool(account, event, position)
        reduction = relieve(position, requested, False, method, assignments)
        if reduction.unmatched:
            self.diagnose(
                Code.LOT_ASSIGNMENT_UNMATCHED,
                event,
                f"lot assignments of {event.source} did not all match open lots; the rest "
                "was relieved first in, first out",
            )
        return reduction

    def split(self, event: EconomicEvent, state: AccountState, split: Split) -> None:
        """Lots acquired before the split's business date take its ratio (rules R1.5): an
        account's lots split only on a split that account records."""
        position = state.positions.get(split.asset)
        if position is None:
            return
        for lot in position.lots:
            if lot.acquisition.astimezone(self.facts.zone).date() < event.date:
                ratio = checked(arith.mul(lot.split_ratio, split.ratio), "split ratio")
                # Keeps Lot.effective_quantity in range for every later read.
                checked(arith.mul(lot.quantity, ratio), "split-adjusted quantity")
                lot.split_ratio = ratio
        recalculate_aggregates(position, any(lot.quantity < 0 for lot in position.lots))

    # ------------------------------------------------------------------ disposals

    def record_reduction(self, account, asset, event, reduction: Reduction, proceeds, effects):
        self.record_disposals(
            account, asset, event, reduction.removed_lots, proceeds,
            reduction.quantity_reduced, effects,
        )  # fmt: skip
        for lot in reduction.fully_consumed:
            effects.closures.append(self.closure(account, asset, lot, event))

    def closure(self, account: str, asset: str, lot: Lot, event: EconomicEvent) -> LotClosure:
        original_quantity = lot.original_quantity
        if original_quantity.is_zero():
            original_quantity = lot.quantity
        fees, taxes = original_fees(lot), original_taxes(lot)
        original_cost = lot.opening_cost_basis
        if original_cost is None:
            original_cost = (
                checked(arith.mul(lot.acquisition_price, original_quantity), "closed lot cost")
                + fees
                + taxes
            )
        return LotClosure(
            lot_id=lot.id,
            account=account,
            asset=asset,
            close_date=event.date,
            close_event=event.id,
            open_event=lot.source_event,
            open_date=lot.acquisition_date,
            original_quantity=original_quantity,
            cost_per_unit=lot.acquisition_price,
            original_cost_basis=original_cost,
            fee_allocated=fees,
            tax_allocated=taxes,
            split_ratio=lot.split_ratio,
        )

    def record_disposals(self, account, asset, event, removed, proceeds, total_quantity, effects):
        if not removed or total_quantity.is_zero():
            return
        for index, lot in enumerate(removed):
            effective = lot.effective_quantity()
            cost_basis = lot.cost_basis
            if proceeds == AT_COST:
                amount = cost_basis
            else:
                amount = checked(
                    arith.proportional(proceeds.local, effective, total_quantity),
                    "disposal proceeds",
                )
            stored_proceeds, stored_cost = round8(amount), round8(cost_basis)
            effects.disposals.append(
                (
                    account,
                    LotDisposal(
                        id=f"{event.id}:{lot.id}:{index}",
                        activity_id=event.id,
                        lot_id=lot.id,
                        asset_id=asset,
                        date=event.date,
                        quantity=effective,
                        proceeds=stored_proceeds,
                        cost_basis=stored_cost,
                        realized_pnl=round8(stored_proceeds - stored_cost),
                    ),
                )
            )

    def report_shortfall(self, event, verb: str, asset: str, requested, reduced) -> None:
        """Reports a reduction that found fewer units than requested (I10)."""
        if reduced.is_zero():
            self.diagnose(
                Code.NO_POSITION_TO_REDUCE,
                event,
                f"{verb} of {asset} with no units held; nothing disposed",
            )
        elif is_significant(requested - reduced):
            self.diagnose(
                Code.INSUFFICIENT_QUANTITY,
                event,
                f"{verb} of {requested} {asset} with only {reduced} held; the "
                f"{requested - reduced} units beyond the position have no lot",
            )


def _effective_unit_price(quantity, gross_abs, unit_price, multiplier) -> Decimal:
    if not quantity.is_zero() and not gross_abs.is_zero():
        return checked(arith.div(gross_abs, quantity), "unit price")
    return checked(arith.mul(unit_price, multiplier), "unit price")


@dataclass(frozen=True)
class FramePosition:
    """A position as a keyframe keeps it: what the results show, plus what valuation reads."""

    quantity: Decimal
    average_cost: Decimal
    total_cost_basis: Decimal
    alternative: bool
    contract_multiplier: Decimal
    cost_basis_account: Decimal | None  # the lots' book cost, when it has lots


@dataclass(frozen=True)
class Frame:
    """An account's state at the end of a day (Wealthfolio's keyframe, without lots)."""

    date: date
    cash: dict[str, Decimal]
    cost_basis: Decimal
    positions: dict[str, FramePosition]
    observed: bool = False
    source: str = "CALCULATED"

    def keyframe(self) -> Keyframe:
        return Keyframe(
            date=self.date,
            source=self.source,
            cash=dict(self.cash),
            cost_basis=self.cost_basis,
            positions={
                asset: PositionView(p.quantity, p.average_cost, p.total_cost_basis)
                for asset, p in self.positions.items()
            },
        )


def frame(day: date, state: AccountState, source: str = "CALCULATED") -> Frame:
    return Frame(
        date=day,
        cash=dict(state.cash),
        cost_basis=state.cost_basis,
        positions={
            asset: FramePosition(
                p.quantity,
                p.average_cost,
                p.total_cost_basis,
                p.alternative,
                p.contract_multiplier,
                p.cost_basis_account,
            )
            for asset, p in sorted(state.positions.items())
        },
        source=source,
    )


def holdings_accounts(facts: CanonicalFacts) -> list[str]:
    """Holdings-tracked accounts: not folded from activities, keyframed from their snapshots."""
    return sorted(
        id
        for id, account in facts.accounts.items()
        if not account.archived and account.tracking is TrackingMode.HOLDINGS
    )


def observed_frames(facts: CanonicalFacts, account: str, end: date) -> list[Frame]:
    """A holdings account's keyframes: its snapshots up to `end`, quantities as of their own
    date (rules R1.2; later splits scale them when valued, R1.5). A later snapshot of one day
    replaces an earlier one."""
    by_date: dict[date, Frame] = {}
    for snapshot in facts.observed_snapshots:
        if snapshot.account != account or snapshot.date > end:
            continue
        positions = {}
        for asset, observed in sorted(snapshot.positions.items()):
            info = facts.assets.get(asset)
            positions[asset] = FramePosition(
                quantity=observed.quantity,
                average_cost=observed.average_cost,
                total_cost_basis=observed.total_cost_basis,
                alternative=info is not None and info.alternative,
                contract_multiplier=info.contract_multiplier if info is not None else Decimal(1),
                cost_basis_account=None,
            )
        by_date[snapshot.date] = Frame(
            date=snapshot.date,
            cash=dict(snapshot.cash),
            cost_basis=snapshot.cost_basis,
            positions=positions,
            observed=True,
            source="OBSERVED",
        )
    return [by_date[day] for day in sorted(by_date)]


def opening_position(facts: CanonicalFacts, state: AccountState, opening) -> None:
    """Seeds `state` with an opening state's cash and lots (Duckets). Each lot keeps its id and
    acquisition date and opens no activity; its cost basis includes its fee, as a buy's does."""
    state.cash = dict(opening.cash)
    for lot in opening.lots:
        info = facts.assets.get(lot.asset) or AssetFacts.fallback(lot.asset, state.currency)
        position = state.positions.get(lot.asset)
        if position is None:
            position = Position(
                asset=lot.asset,
                currency=info.quote_currency or state.currency,
                alternative=info.alternative,
                contract_multiplier=info.contract_multiplier,
            )
            state.positions[lot.asset] = position
        price = checked(arith.div(lot.cost_basis - lot.fee, lot.quantity), "opening lot price")
        position.lots.append(
            Lot(
                id=lot.id,
                # Acquired on a business date: it sorts at local noon, as a dated activity does.
                acquisition=datetime.combine(lot.acquired, time(12), facts.zone).astimezone(UTC),
                acquisition_date=lot.acquired,
                quantity=lot.quantity,
                original_quantity=lot.quantity,
                cost_basis=lot.cost_basis,
                acquisition_price=price,
                fees=lot.fee,
                original_fees=lot.fee,
                taxes=ZERO,
                original_taxes=ZERO,
                source_event=None,
                opening_cost_basis=lot.cost_basis,
            )
        )
    for position in state.positions.values():
        sort_lots(position)
        recalculate_aggregates(position, False)


def projected_accounts(facts: CanonicalFacts) -> list[str]:
    """Transactions-mode accounts the fold computes: those not archived. An account whose
    cost-basis method Phase 1 doesn't compute is folded first in, first out, so its transfer
    partners get their lots (R7.2), but it is not reported."""
    return sorted(
        id
        for id, account in facts.accounts.items()
        if not account.archived and account.tracking is not TrackingMode.HOLDINGS
    )


def reported_accounts(facts: CanonicalFacts) -> list[str]:
    """Projected accounts with results: those with a supported cost-basis method."""
    return [id for id in projected_accounts(facts) if facts.accounts[id].cost_basis_method]


def project(
    ledger: CompiledLedger, facts: CanonicalFacts, surfaces: ResolvedSurfaces, start, end
) -> ProjectionBundle:
    """Folds each projected account's events day by day. On each day the accounts fold in
    transfer order, and one waits at an incoming security transfer whose outgoing leg another
    account folds later that day: lots must leave before they arrive. When every account
    waits, an independent same-timestamp activity is promoted, then a funded outgoing
    transfer; only then does the first waiting account go on regardless."""
    if start > end:
        raise ValueError(f"inverted range {start}..{end}")
    projector = Projector(ledger, facts, surfaces)
    accounts = projected_accounts(facts)
    by_account_day: dict[str, dict[date, list[EconomicEvent]]] = {}
    for event in ledger.events:
        if start <= event.date <= end and event.account in projector.projected:
            by_account_day.setdefault(event.account, {}).setdefault(event.date, []).append(event)
    states = {id: AccountState(id, facts.accounts[id].currency) for id in accounts}
    keyframes: dict[str, list[Frame]] = {id: [] for id in accounts}
    first_day = {id: min(days) for id, days in by_account_day.items()}
    for id in accounts:
        opening = facts.opening_states.get(id)
        if opening is None:
            continue
        if opening.date > end:
            projector.diagnostics.append(
                Diagnostic(
                    Code.OPENING_STATE_AFTER_AS_OF,
                    f"{id}'s opening state of {opening.date} is after as_of {end}; not applied",
                    account_id=id,
                )
            )
            continue
        # The account starts at the end of its opening date; normalize dropped every earlier
        # activity of it.
        opening_position(facts, states[id], opening)
        projector.close_day(states[id])
        keyframes[id].append(frame(opening.date, states[id], source="OPENING"))
        first_day[id] = opening.date
    for day in sorted({day for days in by_account_day.values() for day in days}):
        eligible = [id for id in accounts if id in first_day and first_day[id] <= day]
        events_today = {id: by_account_day.get(id, {}).get(day, []) for id in eligible}
        # [account, events, next, waiting]
        folds = [
            [id, list(events_today[id]), 0, True]
            for id in order_by_transfer_dependencies(eligible, events_today, facts.transfer_pairs)
            if events_today[id]
        ]
        today = {e.source for fold in folds for e in fold[1]}
        applied: set[str] = set()
        force = False
        while any(fold[3] for fold in folds):
            moved = False
            for fold in folds:
                account_id, events, _, waiting = fold
                if not waiting:
                    continue
                state = states[account_id]
                while fold[2] < len(events):
                    first = fold[2]
                    if force:
                        force = False
                        stop = first
                        while stop < len(events) and events[stop].source == events[first].source:
                            stop += 1
                    else:
                        stop = next(
                            (
                                first + offset
                                for offset, e in enumerate(events[first:])
                                if projector.awaits_outgoing_leg(e, today, applied)
                            ),
                            len(events),
                        )
                    if stop == first:
                        break
                    projector.apply_activities(state, events[first:stop])
                    applied.update(e.source for e in events[first:stop])
                    fold[2] = stop
                    moved = True
                if fold[2] < len(events):
                    continue
                moved = True
                projector.close_day(state)
                keyframes[account_id].append(frame(day, state))
                fold[3] = False
            if moved:
                force = False
            elif any(
                fold[3]
                and promote_independent_same_instant(fold[1], fold[2], projector, today, applied)
                for fold in folds
            ):
                force = False
            else:
                promoted = False
                for fold in folds:
                    if fold[3] and promote_funded_same_instant_outgoing_transfer(
                        fold[1], fold[2], states[fold[0]], projector, today, applied
                    ):
                        promoted = True
                force = not promoted
    return ProjectionBundle(
        keyframes=keyframes,
        states=states,
        disposals=projector.disposals,
        closures=projector.closures,
        diagnostics=projector.diagnostics,
    )


def lot_records(bundle: ProjectionBundle, facts: CanonicalFacts) -> dict[str, list[LotRecord]]:
    """Lots in storage shape per account: open lots from the final state plus closed lots, a
    closure replacing the open row with the same id; sorted by open date, then id."""
    activity_ids = {a.id for a in facts.activities}

    def open_activity(event: str | None) -> str | None:
        return event if event in activity_ids else None

    records: dict[tuple[str, str], LotRecord] = {}
    for account_id, state in bundle.states.items():
        for position in state.positions.values():
            for lot in position.lots:
                original_quantity = (
                    lot.quantity if lot.original_quantity.is_zero() else lot.original_quantity
                )
                fees, taxes = original_fees(lot), original_taxes(lot)
                original_cost = lot.opening_cost_basis
                if original_cost is None:
                    original_cost = lot.acquisition_price * original_quantity + fees + taxes
                records[(account_id, lot.id)] = LotRecord(
                    id=lot.id,
                    asset_id=position.asset,
                    open_date=lot.acquisition_date,
                    open_activity_id=open_activity(lot.source_event),
                    original_quantity=original_quantity,
                    remaining_quantity=lot.quantity,
                    original_cost_basis=original_cost,
                    remaining_cost_basis=lot.cost_basis,
                    cost_per_unit=lot.acquisition_price,
                    fee_allocated=fees,
                    tax_allocated=taxes,
                    split_ratio=lot.split_ratio,
                    is_closed=False,
                )
    for c in bundle.closures:
        records[(c.account, c.lot_id)] = LotRecord(
            id=c.lot_id,
            asset_id=c.asset,
            open_date=c.open_date,
            open_activity_id=open_activity(c.open_event),
            original_quantity=c.original_quantity,
            remaining_quantity=ZERO,
            original_cost_basis=c.original_cost_basis,
            remaining_cost_basis=ZERO,
            cost_per_unit=c.cost_per_unit,
            fee_allocated=c.fee_allocated,
            tax_allocated=c.tax_allocated,
            split_ratio=c.split_ratio,
            is_closed=True,
            close_date=c.close_date,
            close_activity_id=c.close_event,
        )
    out: dict[str, list[LotRecord]] = {}
    for (account_id, _), record in sorted(
        records.items(), key=lambda kv: (kv[0][0], kv[1].open_date, kv[1].id)
    ):
        out.setdefault(account_id, []).append(record)
    return out
