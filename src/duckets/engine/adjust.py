# Ported from Wealthfolio (https://github.com/afadil/wealthfolio),
# crates/portfolio-engine/src/project.rs (return_of_capital, notional_distribution, long_units,
# spread_by_units, spread_return_of_capital) at commit b756a98, AGPL-3.0. Copyright the
# Wealthfolio contributors. Modified for Duckets: USD only, so a lot's book cost in the account
# and base currency is its cost and adjustment_amounts, adjustment_in and store_book_cost
# collapse to the amount itself.
"""Cost basis adjustments (rules R7.4): a return of capital lowers the basis as a disposal of
no units would, and a notional distribution raises it as a purchase of no units would."""

from __future__ import annotations

from decimal import Decimal

from duckets.engine.arith import is_significant
from duckets.engine.canonical import CostBasisMethod
from duckets.engine.events import EconomicEvent, NotionalDistribution, ReturnOfCapital
from duckets.engine.lots import (
    Rejection,
    positive_effective,
    proportional,
    recalculate_aggregates,
    round8,
)
from duckets.engine.results import LotDisposal
from duckets.engine.state import ZERO, AccountState


def long_units(state: AccountState, asset: str):
    """The position's long lots (indices), their units after splits, and the units held; None
    when the account holds no units of the asset."""
    position = state.positions.get(asset)
    if position is None:
        return None
    held = positive_effective(position)
    if not is_significant(held):
        return None
    long = [i for i, lot in enumerate(position.lots) if lot.quantity > 0]
    return long, [position.lots[i].effective_quantity() for i in long], held


def spread_by_units(total: Decimal, units: list[Decimal], held: Decimal) -> list[Decimal]:
    """`total` shared over lots holding `units` of `held`; the last takes what rounding left,
    so the shares sum to `total` exactly."""
    shares = []
    remaining = total
    for k, part in enumerate(units):
        share = remaining if k + 1 == len(units) else proportional(total, part, held)
        remaining -= share
        shares.append(share)
    return shares


def spread_return_of_capital(total, costs, units, held) -> list[Decimal]:
    """A WAC return of capital recovers the position's combined basis, even when its lots cannot
    merge. Only the amount beyond that pool realizes; it is allocated by units."""
    basis = sum(costs, ZERO)
    if total < basis:
        return spread_by_units(total, costs, basis)
    excess = spread_by_units(total - basis, units, held)
    return [cost + gain for cost, gain in zip(costs, excess, strict=True)]


class AdjustmentRules:
    """The Projector's cost basis adjustments. Expects the Projector's method and pool."""

    def return_of_capital(self, event: EconomicEvent, state, roc: ReturnOfCapital, effects):
        """Capital paid back reduces the cost basis. Under WAC all long lots form one basis
        pool; otherwise each long lot takes its units' share. Within the basis nothing is
        realized; beyond it the basis goes to zero and the excess is a capital gain, recorded
        as a disposal with no units. With no units left, the whole amount is one, on the lot
        the last disposal closed; an account that never held the asset rejects it."""
        asset, amount = roc.asset, roc.amount
        if amount.is_zero():
            raise Rejection("a return of capital needs an amount")
        account = state.account
        wac = self.method(account) is CostBasisMethod.WAC
        position = state.positions.get(asset)
        if position is None:
            raise Rejection(f"return of capital of {asset} with no units held")
        if wac:
            self.pool(account, event, position)

        def gain(lot_id: str, k: int, proceeds: Decimal, cost: Decimal) -> tuple[str, LotDisposal]:
            stored_proceeds, stored_cost = round8(proceeds), round8(cost)
            return (
                account,
                LotDisposal(
                    id=f"{event.id}:{lot_id}:{k}",
                    activity_id=event.id,
                    lot_id=lot_id,
                    asset_id=asset,
                    date=event.date,
                    quantity=ZERO,
                    proceeds=stored_proceeds,
                    cost_basis=stored_cost,
                    realized_pnl=round8(stored_proceeds - stored_cost),
                ),
            )

        holding = long_units(state, asset)
        if holding is None:
            if position.last_closed_lot is None:
                raise Rejection(f"return of capital of {asset} with no units held")
            effects.disposals.append(gain(position.last_closed_lot, 0, amount, ZERO))
            return
        long, units, held = holding
        if wac:
            costs = [max(position.lots[i].cost_basis, ZERO) for i in long]
            shares = spread_return_of_capital(amount, costs, units, held)
        else:
            shares = spread_by_units(amount, units, held)
        for k, index in enumerate(long):
            lot = position.lots[index]
            share = shares[k]
            relieved = min(share, max(lot.cost_basis, ZERO))
            lot.cost_basis -= relieved
            if round8(share - relieved).is_zero():
                continue
            effects.disposals.append(gain(lot.id, k, share, relieved))
        recalculate_aggregates(position, any(lot.quantity < 0 for lot in position.lots))

    def notional_distribution(self, event, state: AccountState, nd: NotionalDistribution):
        """A taxable distribution reinvested without new units adds to the cost basis as a
        purchase of no units would, without pooling WAC lots: each long lot takes its units'
        share; the purchase's price, charges and acquisition stay."""
        if nd.amount.is_zero():
            raise Rejection("a notional distribution needs an amount")
        holding = long_units(state, nd.asset)
        if holding is None:
            raise Rejection(f"notional distribution of {nd.asset} with no units held")
        long, units, held = holding
        position = state.positions[nd.asset]
        for index, share in zip(long, spread_by_units(nd.amount, units, held), strict=True):
            position.lots[index].cost_basis += share
        recalculate_aggregates(position, any(lot.quantity < 0 for lot in position.lots))
