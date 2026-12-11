# Ported from Wealthfolio (https://github.com/afadil/wealthfolio),
# crates/portfolio-engine/src/project.rs (transfer_in, transfer_out, transfer_lot,
# add_transferred_lots, awaits_outgoing_leg, incoming_leg_pending, pair,
# order_by_transfer_dependencies, promote_independent_same_instant,
# promote_funded_same_instant_outgoing_transfer) at commit b756a98, AGPL-3.0. Copyright the
# Wealthfolio contributors. Modified for Duckets: long positions only (a transfer that would
# move, cover or open a short is rejected), USD only.
"""Security transfers: a paired transfer carries the sender's lots, with their acquisition
dates and costs, to the receiver (rules R2.1); an unpaired TRANSFER_IN opens a lot at its own
price (rules R2.4). Lots leave before they arrive: the day's accounts fold in transfer order."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from decimal import Decimal

from duckets.engine import arith
from duckets.engine.arith import is_significant
from duckets.engine.canonical import TransferPair, TransferPairs
from duckets.engine.diagnostics import Code
from duckets.engine.events import Direction, EconomicEvent, SecurityTransfer
from duckets.engine.lots import (
    AT_COST,
    Rejection,
    add_fee,
    checked,
    new_lot,
    proportional,
    recalculate_aggregates,
    sort_lots,
)
from duckets.engine.state import ZERO, AccountState, Lot, Position

SHORT_TRANSFERS_REFUSED = "transfers of short positions are not supported in Phase 1"


@dataclass
class TransferEffects:
    """What a transfer leg does to the staged-lot cache, applied only if its activity is."""

    cache_inserts: list[tuple[str, list[Lot]]] = field(default_factory=list)
    cache_removals: list[str] = field(default_factory=list)


def add_transferred_lots(position: Position, prefix: str, lots: list[Lot]) -> Decimal:
    """Opens the delivered lots in the receiving position, each keeping its acquisition, cost,
    charges and split ratio; returns their cost."""
    total = ZERO
    for i, source in enumerate(lots):
        if source.quantity <= 0:
            continue
        lot = Lot(
            id=prefix if len(lots) == 1 else f"{prefix}_lot{i}",
            acquisition=source.acquisition,
            acquisition_date=source.acquisition_date,
            quantity=source.quantity,
            original_quantity=source.quantity,
            cost_basis=source.cost_basis,
            acquisition_price=source.acquisition_price,
            fees=source.fees,
            original_fees=source.fees,
            taxes=source.taxes,
            original_taxes=source.taxes,
            source_event=prefix,
            split_ratio=source.split_ratio,
            opening_cost_basis=source.cost_basis,
        )
        total += lot.cost_basis
        position.lots.append(lot)
    sort_lots(position)
    recalculate_aggregates(position, False)
    return total


def capitalize_fee(position: Position, event_id: str, fee: Decimal) -> None:
    """Spreads a fee over the lots an event delivered, by effective units, so it is part of
    their basis the way a trade fee is part of its lot's. The last lot takes what rounding left."""
    delivered = [lot for lot in position.lots if lot.source_event == event_id]
    if not delivered:
        return
    total = sum((abs(lot.effective_quantity()) for lot in delivered), ZERO)
    remaining = fee
    for lot in delivered[:-1]:
        share = proportional(fee, abs(lot.effective_quantity()), total)
        add_fee(lot, share)
        remaining -= share
    add_fee(delivered[-1], remaining)
    recalculate_aggregates(position, False)


class TransferRules:
    """The Projector's transfer legs. Expects: facts, cache, event_dates, projected, and the
    Projector's asset_facts, position_mut, book_cash, relieve_lots, record_reduction,
    report_shortfall and diagnose."""

    def pair(self, event: EconomicEvent) -> TransferPair | None:
        return self.facts.transfer_pairs.pair_for(event.source)

    def awaits_outgoing_leg(self, event: EconomicEvent, today: set[str], applied: set[str]):
        """Whether `event` is an incoming security transfer whose outgoing leg another account
        folds today and has not folded yet."""
        action = event.action
        if not (isinstance(action, SecurityTransfer) and action.direction is Direction.IN):
            return False
        pair = self.pair(event)
        return (
            pair is not None
            and pair.security
            and pair.out_account != event.account
            and pair.transfer_out in today
            and pair.transfer_out not in applied
        )

    def incoming_leg_pending(self, pair: TransferPair, out_date) -> bool:
        """Whether the fold will still apply the pair's incoming leg, so lots staged for it are
        consumed rather than left behind: its account is projected and it is not dated before
        the outgoing leg."""
        in_date = self.event_dates.get(pair.transfer_in)
        return pair.in_account in self.projected and in_date is not None and in_date >= out_date

    def transfer_lot(self, event, info, units, quantity, unit_price, legacy_amount) -> Lot:
        """The lot for units the sender did not stage, at the transfer's own price."""
        basis = checked(
            arith.product([quantity, unit_price, info.contract_multiplier]), "transferred basis"
        )
        if basis.is_zero() and not quantity.is_zero():
            basis = abs(legacy_amount or ZERO)
        price = (
            ZERO
            if quantity.is_zero()
            else checked(arith.div(basis, quantity), "transferred unit price")
        )
        return new_lot(event.id, units, price, ZERO, ZERO, event)

    def transfer_in(self, event, state: AccountState, move: SecurityTransfer, effects) -> None:
        if event.cash is not None and not event.cash.amount.is_zero():
            self.book_cash(state, event, event.cash.amount)
        info = self.asset_facts(move.asset, event.currency)
        position = self.position_mut(state, move.asset, info, event)
        pair = self.pair(event)
        group = pair.group_id if pair is not None else None
        staged = self.cache.get(group) if group is not None else None
        paired = staged is not None
        # The receiver books what its own activity says arrived: the lots the sender staged
        # and, at the transfer's own price, the units the sender did not hold (its history
        # starts after it acquired them) or, with nothing staged, all of them.
        lots = list(staged or [])
        if any(lot.quantity < 0 for lot in lots):
            raise Rejection(f"TRANSFER_IN {event.source}: {SHORT_TRANSFERS_REFUSED}")
        if any(lot.quantity < 0 for lot in position.lots):
            raise Rejection(f"TRANSFER_IN {event.source} would cover a short position")
        staged_abs = sum((abs(lot.effective_quantity()) for lot in lots), ZERO)
        missing = move.quantity - staged_abs
        missing = max(missing, ZERO) if is_significant(missing) else ZERO
        if missing > 0:
            lots.append(
                self.transfer_lot(
                    event, info, missing, move.quantity, move.unit_price, move.legacy_amount
                )
            )
        add_transferred_lots(position, event.id, lots)
        # The leg's whole fee, paid from cash, goes into the lots it opens (rules R2.4).
        fee = event.charges.fee
        if not paired and not fee.is_zero():
            capitalize_fee(position, event.id, fee)
        if paired:
            if not any(lot.source_event == event.id for lot in position.lots):
                raise Rejection(
                    f"TRANSFER_IN booked none of the cached lots for {move.asset}; cache kept"
                )
            effects.cache_removals.append(group)
            if not fee.is_zero():
                capitalize_fee(position, event.id, fee)

    def transfer_out(self, event, state: AccountState, move: SecurityTransfer, effects) -> None:
        if event.cash is not None and not event.cash.amount.is_zero():
            self.book_cash(state, event, event.cash.amount)
        position = state.positions.get(move.asset)
        if position is None:
            self.diagnose(
                Code.NO_POSITION_TO_REDUCE,
                event,
                f"TRANSFER_OUT of non-existent position {move.asset}; fee applied only",
            )
            return
        if position.quantity < 0:
            raise Rejection(f"TRANSFER_OUT {event.source}: {SHORT_TRANSFERS_REFUSED}")
        reduction = self.relieve_lots(state.account, event, position, move.quantity)
        self.record_reduction(state.account, move.asset, event, reduction, AT_COST, effects)
        self.report_shortfall(
            event, "TRANSFER_OUT", move.asset, move.quantity, reduction.quantity_reduced
        )
        pair = self.pair(event)
        if (
            pair is not None
            and reduction.removed_lots
            and self.incoming_leg_pending(pair, event.date)
        ):
            effects.cache_inserts.append((pair.group_id, reduction.removed_lots))


# ------------------------------------------------------------------ the day's order


def order_by_transfer_dependencies(
    eligible: list[str], events_today: dict[str, list[EconomicEvent]], pairs: TransferPairs
) -> list[str]:
    """Kahn topological order: transfer sources before their paired destinations on the same
    day (edges from the pair table, so cash transfers count); otherwise account id order."""
    if len(eligible) <= 1:
        return list(eligible)
    index = {account: i for i, account in enumerate(eligible)}
    successors: list[list[int]] = [[] for _ in eligible]
    in_degree = [0] * len(eligible)
    seen_groups: set[str] = set()
    has_edges = False
    for account in eligible:
        for event in events_today.get(account, []):
            pair = pairs.pair_for(event.source)
            if pair is None or pair.group_id in seen_groups:
                continue
            seen_groups.add(pair.group_id)
            out_idx, in_idx = index.get(pair.out_account), index.get(pair.in_account)
            if out_idx is None or in_idx is None or out_idx == in_idx:
                continue
            successors[out_idx].append(in_idx)
            in_degree[in_idx] += 1
            has_edges = True
    if not has_edges:
        return list(eligible)
    queue = deque(i for i in range(len(eligible)) if in_degree[i] == 0)
    order: list[str] = []
    seen = [False] * len(eligible)
    while queue:
        i = queue.popleft()
        order.append(eligible[i])
        seen[i] = True
        for successor in successors[i]:
            in_degree[successor] -= 1
            if in_degree[successor] == 0:
                queue.append(successor)
    order.extend(account for i, account in enumerate(eligible) if not seen[i])
    return order


def _groups(events: list[EconomicEvent], start: int):
    """(offset from start, length) of each same-source group at the head's timestamp."""
    if start >= len(events):
        return
    head = events[start].timestamp
    i = start
    while i < len(events) and events[i].timestamp == head:
        n = 1
        while i + n < len(events) and events[i + n].source == events[i].source:
            n += 1
        yield i, n
        i += n


def _to_front(events: list[EconomicEvent], start: int, i: int, n: int) -> None:
    """Moves the group events[i:i+n] ahead of events[start:i]."""
    events[start : i + n] = events[i : i + n] + events[start:i]


def _footprint(event: EconomicEvent) -> list[str]:
    return [event.action.asset] if event.action is not None else []


def promote_independent_same_instant(events, start, rules, today, applied) -> bool:
    """When every account waits at a blocked incoming security transfer, promotes the first
    unblocked same-timestamp activity whose assets do not overlap an earlier pending event at
    that timestamp. This breaks two-way same-timestamp transfer cycles without reordering
    events on the same asset."""
    blocked_assets: set[str] = set()
    for i, n in _groups(events, start):
        group = events[i : i + n]
        if i > start:
            blocked = any(rules.awaits_outgoing_leg(e, today, applied) for e in group)
            overlaps = any(a in blocked_assets for e in group for a in _footprint(e))
            if not blocked and not overlaps:
                _to_front(events, start, i, n)
                return True
        blocked_assets.update(a for e in group for a in _footprint(e))
    return False


def promote_funded_same_instant_outgoing_transfer(
    events, start, account: AccountState, rules, today, applied
) -> bool:
    """Breaks reciprocal same-security transfer deadlocks (A -> B and B -> A of one asset at one
    timestamp): promotes an unblocked same-timestamp outgoing transfer the account can already
    fund from the lots it holds."""
    for i, n in _groups(events, start):
        if i == start or n != 1:
            continue
        event = events[i]
        move = event.action
        if rules.awaits_outgoing_leg(event, today, applied):
            continue
        if not (isinstance(move, SecurityTransfer) and move.direction is Direction.OUT):
            continue
        held = account.positions.get(move.asset)
        if not move.quantity.is_zero() and held is not None and abs(held.quantity) >= move.quantity:
            _to_front(events, start, i, n)
            return True
    return False
