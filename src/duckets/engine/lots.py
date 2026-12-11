# Ported from Wealthfolio (https://github.com/afadil/wealthfolio),
# crates/portfolio-engine/src/project.rs (lot algebra: relieve, units_taken, relief_order,
# pool_lots, new_lot, add_lot, recalculate_aggregates) at commit b756a98, AGPL-3.0. Copyright the
# Wealthfolio contributors. Modified for Duckets: no shorts, no LIFO/HIFO; one currency.
"""Lot algebra: opening lots, relieving them under a cost basis method, and position totals."""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import ROUND_HALF_EVEN, Decimal, localcontext

from duckets.engine import arith
from duckets.engine.arith import is_significant
from duckets.engine.canonical import CostBasisMethod
from duckets.engine.state import ONE, ZERO, Lot, Position


class Rejection(Exception):
    """The fold rejects the activity: it changes nothing, and is reported."""


def checked(value: Decimal | None, what: str) -> Decimal:
    if value is None:
        raise Rejection(f"{what} is outside the kernel range")
    return value


STORED = Decimal("1e-8")


def round8(value: Decimal) -> Decimal:
    """Rust round_dp(8): banker's rounding, exact for values up to the kernel's 1e20 range."""
    with localcontext() as wide:
        wide.prec = 60
        return value.quantize(STORED, rounding=ROUND_HALF_EVEN)


def proportional(amount: Decimal, part: Decimal, total: Decimal) -> Decimal:
    if amount.is_zero() or part.is_zero() or total.is_zero():
        return ZERO
    return checked(arith.proportional(amount, part, total), "pro-rated amount")


AT_COST = "AT_COST"  # each lot its own cost: a transfer leg realizes nothing (rules R2.4)


@dataclass
class Reduction:
    quantity_reduced: Decimal = ZERO
    removed_lots: list[Lot] = field(default_factory=list)
    fully_consumed: list[Lot] = field(default_factory=list)
    # SPECIFIC: an assignment named a lot not open on this side, or got fewer units than it
    # named (the lot held fewer, or the disposal ran out first).
    unmatched: bool = False


def sort_lots(position: Position) -> None:
    position.lots.sort(key=lambda lot: lot.acquisition)  # stable, as Rust's sort_by_key


def original_fees(lot: Lot) -> Decimal:
    return lot.fees if lot.original_fees.is_zero() and not lot.fees.is_zero() else lot.original_fees


def original_taxes(lot: Lot) -> Decimal:
    if lot.original_taxes.is_zero() and not lot.taxes.is_zero():
        return lot.taxes
    return lot.original_taxes


def add_fee(lot: Lot, fee: Decimal) -> None:
    """Adds a transfer fee to a delivered lot's basis, its opening cost included."""
    if fee.is_zero():
        return
    if lot.opening_cost_basis is not None:
        lot.opening_cost_basis += fee
    lot.cost_basis += fee
    lot.fees += fee
    lot.original_fees += fee


def positive_effective(position: Position) -> Decimal:
    return sum((lot.effective_quantity() for lot in position.lots if lot.quantity > 0), ZERO)


def recalculate_aggregates(position: Position, allows_negative: bool) -> None:
    quantity = sum((lot.effective_quantity() for lot in position.lots), ZERO)
    cost_basis = sum((lot.cost_basis for lot in position.lots), ZERO)
    position.quantity = quantity
    position.total_cost_basis = cost_basis
    if allows_negative and quantity < 0:
        if is_significant(quantity):
            average = arith.div(abs(cost_basis), abs(quantity))
            position.average_cost = checked(average, "average cost")
        else:
            position.quantity = ZERO
            position.average_cost = ZERO
    elif quantity >= 0 and is_significant(quantity):
        position.average_cost = checked(arith.div(cost_basis, quantity), "average cost")
    else:
        position.quantity = ZERO
        position.total_cost_basis = ZERO
        position.average_cost = ZERO
    if position.lots:
        position.inception = min(lot.acquisition for lot in position.lots)


def new_lot(id: str, quantity: Decimal, price: Decimal, fee: Decimal, tax: Decimal, event) -> Lot:
    return Lot(
        id=id,
        acquisition=event.timestamp,
        acquisition_date=event.date,
        quantity=quantity,
        original_quantity=quantity,
        cost_basis=checked(arith.mul(quantity, price), "lot cost") + fee + tax,
        acquisition_price=price,
        fees=fee,
        original_fees=fee,
        taxes=tax,
        original_taxes=tax,
        source_event=event.id,
    )


def add_lot(position, id, quantity, price, fee, tax, event) -> Decimal:
    """Opens a long lot; returns its cost basis (nothing for a non-positive quantity)."""
    if quantity <= 0:
        return ZERO
    lot = new_lot(id, quantity, price, fee, tax, event)
    position.lots.append(lot)
    sort_lots(position)
    recalculate_aggregates(position, False)
    return lot.cost_basis


def relief_order(lots: list[Lot], method: CostBasisMethod) -> list[int]:
    """FIFO (and SPECIFIC's remainder, and WAC) keep the order given: acquisition order."""
    return list(range(len(lots)))


def specific_takes(lots, eligible, units: Decimal, assignments):
    """SPECIFIC (Duckets): the units each lot gives, the order they were taken in, and whether
    every assignment matched. Assignments go first, in order, each taking min(assigned, what the
    named open lot still has, units still to relieve); the rest goes first in, first out.
    Assignments match if they cover the disposal to within the dust: Quicken keeps quantities as
    doubles, so a remainder below the dust comes from the last assigned lot instead."""
    held = [abs(lot.effective_quantity()) if eligible(lot) else ZERO for lot in lots]
    index = {lot.id: i for i, lot in enumerate(lots) if held[i] > 0}
    takes = [ZERO] * len(lots)
    order: list[int] = []
    remaining = units
    unmatched = False
    last = None
    for assignment in assignments:
        i = index.get(assignment.lot_id)
        take = (
            ZERO
            if i is None
            else max(min(assignment.quantity, held[i] - takes[i], remaining), ZERO)
        )
        if is_significant(assignment.quantity - take):
            unmatched = True
        if take > 0:
            takes[i] += take
            remaining -= take
            last = i
            if i not in order:
                order.append(i)
    if last is not None and not is_significant(remaining):
        dust = max(min(held[last] - takes[last], remaining), ZERO)
        takes[last] += dust
        remaining -= dust
    if assignments and is_significant(remaining):
        unmatched = True
    for i in range(len(lots)):
        take = max(min(held[i] - takes[i], remaining), ZERO)
        if take > 0:
            takes[i] += take
            remaining -= take
            if i not in order:
                order.append(i)
    return takes, order, unmatched


def units_taken(lots, eligible, units: Decimal, method: CostBasisMethod) -> list[Decimal]:
    """The effective units each lot gives to a disposal of `units` (rules R7.1)."""

    def held(lot: Lot) -> Decimal:
        return abs(lot.effective_quantity()) if eligible(lot) else ZERO

    if method is CostBasisMethod.WAC:
        total = sum((held(lot) for lot in lots), ZERO)
        if units >= total:
            return [held(lot) for lot in lots]
        last = max((i for i, lot in enumerate(lots) if held(lot) > 0), default=None)
        taken = ZERO
        takes = []
        for index, lot in enumerate(lots):
            lot_units = held(lot)
            if lot_units.is_zero():
                take = ZERO
            elif index == last:
                take = min(max(units - taken, ZERO), lot_units)
            else:
                take = proportional(lot_units, units, total)
            taken += take
            takes.append(take)
        return takes
    takes = [ZERO] * len(lots)
    remaining = units
    for index in relief_order(lots, method):
        take = max(min(held(lots[index]), remaining), ZERO)
        remaining -= take
        takes[index] = take
    return takes


def relieve(
    position: Position, requested: Decimal, negative: bool, method, assignments=()
) -> Reduction:
    if requested <= 0:
        raise Rejection("quantity to reduce must be positive")

    def side_ok(lot: Lot) -> bool:
        return lot.quantity < 0 if negative else lot.quantity > 0

    available = sum((abs(lot.effective_quantity()) for lot in position.lots if side_ok(lot)), ZERO)
    if not is_significant(available) or available <= 0:
        return Reduction(unmatched=bool(assignments))
    sort_lots(position)
    to_reduce = min(requested, available)
    if method is CostBasisMethod.SPECIFIC:
        taken, order, unmatched = specific_takes(position.lots, side_ok, to_reduce, assignments)
    else:
        taken = units_taken(position.lots, side_ok, to_reduce, method)
        order, unmatched = list(range(len(position.lots))), False
    # A lot left with less than the dust closes. Under WAC every lot keeps a share, so dust is
    # the side's: its lots close only when what the side keeps is dust.
    lot_dust_closes = method is not CostBasisMethod.WAC or not is_significant(available - to_reduce)
    reduction = Reduction(unmatched=unmatched)
    removed: dict[int, Lot] = {}
    keep: list[Lot] = []
    for index, (lot, consume) in enumerate(zip(position.lots, taken, strict=True)):
        if consume <= 0:
            keep.append(lot)
            continue
        ratio = lot.split_ratio
        acquired_abs = (
            consume if ratio.is_zero() else checked(arith.div(consume, ratio), "reduced quantity")
        )
        share = checked(arith.div(acquired_abs, abs(lot.quantity)), "reduced share")
        basis_removed = lot.cost_basis * share
        fees_removed = lot.fees * share
        taxes_removed = lot.taxes * share
        removed_signed = -acquired_abs if negative else acquired_abs
        if not acquired_abs.is_zero():
            removed[index] = Lot(
                id=lot.id,
                acquisition=lot.acquisition,
                acquisition_date=lot.acquisition_date,
                quantity=removed_signed,
                original_quantity=removed_signed,
                cost_basis=basis_removed,
                acquisition_price=lot.acquisition_price,
                fees=fees_removed,
                original_fees=fees_removed,
                taxes=taxes_removed,
                original_taxes=taxes_removed,
                source_event=lot.source_event,
                split_ratio=ratio,
            )
        reduction.quantity_reduced += consume
        remaining = lot.quantity - removed_signed
        consumed = (remaining >= 0 if negative else remaining <= 0) or (
            lot_dust_closes and not is_significant(remaining)
        )
        if consumed:
            reduction.fully_consumed.append(lot)
        else:
            lot.quantity = remaining
            lot.cost_basis -= basis_removed
            lot.fees -= fees_removed
            lot.taxes -= taxes_removed
            keep.append(lot)
    # Disposals number their slices in relief order.
    reduction.removed_lots = [removed[i] for i in order if i in removed]
    if reduction.fully_consumed:
        position.last_closed_lot = reduction.fully_consumed[-1].id
    position.lots = keep
    allows_negative = negative or any(lot.quantity < 0 for lot in position.lots)
    recalculate_aggregates(position, allows_negative)
    return reduction


def pool_lots(position: Position, event, negative: bool, split_today: bool, delivered) -> None:
    """A WAC position's lots on one side are one pool (rules R7.2). Before a disposal, the lots
    no disposal has relieved merge into the one a disposal has (the pool), or into the earliest
    when none has; the pool keeps that lot's id. A lot bought on the day of a split the account
    records, or one a transfer delivered, stays apart, as does a second relieved lot."""
    sort_lots(position)
    members: list[int] = []
    anchor = None
    for index, lot in enumerate(position.lots):
        on_side = lot.quantity < 0 if negative else lot.quantity > 0
        if not on_side or delivered(lot) or (split_today and lot.acquisition_date == event.date):
            continue
        if lot.quantity != lot.original_quantity:
            if anchor is not None:
                continue
            anchor = index
        members.append(index)
    if len(members) < 2:
        return
    anchor = members[0] if anchor is None else anchor
    kept = position.lots[anchor]
    quantity = cost_basis = fees = taxes = ZERO
    acquisition, acquisition_date = kept.acquisition, kept.acquisition_date
    for index in members:
        lot = position.lots[index]
        quantity += checked(arith.mul(lot.quantity, lot.split_ratio), "pooled units")
        cost_basis += lot.cost_basis
        fees += lot.fees
        taxes += lot.taxes
        acquisition = min(acquisition, lot.acquisition)
        acquisition_date = min(acquisition_date, lot.acquisition_date)
    price = (
        kept.acquisition_price
        if quantity.is_zero()
        else checked(arith.div(cost_basis - fees - taxes, quantity), "pooled price")
    )
    pool = Lot(
        id=kept.id,
        acquisition=acquisition,
        acquisition_date=acquisition_date,
        quantity=quantity,
        original_quantity=quantity,
        cost_basis=cost_basis,
        acquisition_price=price,
        fees=fees,
        original_fees=fees,
        taxes=taxes,
        original_taxes=taxes,
        source_event=None,
        split_ratio=ONE,
    )
    pooled = set(members)
    position.lots = [
        pool if i == anchor else lot
        for i, lot in enumerate(position.lots)
        if i == anchor or i not in pooled
    ]
    sort_lots(position)
