# Ported from Wealthfolio (https://github.com/afadil/wealthfolio),
# crates/portfolio-engine/src/model/state.rs at commit b756a98, AGPL-3.0. Copyright the Wealthfolio
# contributors. Modified for Duckets: one currency, so no FX rates or book costs per currency.
"""Projection state: positions, lots and cash per account."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal

ZERO = Decimal(0)
ONE = Decimal(1)


@dataclass
class Lot:
    id: str
    acquisition: datetime  # the instant that orders lots
    acquisition_date: date
    quantity: Decimal  # signed, as-acquired units
    original_quantity: Decimal
    cost_basis: Decimal  # total paid, charges included
    acquisition_price: Decimal
    fees: Decimal  # remaining fee allocation (reduced on partial disposals)
    original_fees: Decimal
    taxes: Decimal
    original_taxes: Decimal
    source_event: str | None  # the event that opened the lot
    split_ratio: Decimal = ONE  # cumulative post-acquisition split ratio
    # Book cost when a transferred lot opened, its own fee included; disposals and adjustments
    # change the current cost, not this.
    opening_cost_basis: Decimal | None = None

    def effective_quantity(self) -> Decimal:
        return self.quantity * self.split_ratio


@dataclass
class Position:
    asset: str
    currency: str
    quantity: Decimal = ZERO  # effective (post-split) units
    average_cost: Decimal = ZERO
    total_cost_basis: Decimal = ZERO
    lots: list[Lot] = field(default_factory=list)  # sorted by acquisition instant
    alternative: bool = False
    contract_multiplier: Decimal = ONE
    inception: datetime | None = None
    cost_basis_account: Decimal | None = None  # the lots' book cost, when it has lots
    last_closed_lot: str | None = None  # the lot a disposal closed last (rules R7.4)


@dataclass
class AccountState:
    account: str
    currency: str
    positions: dict[str, Position] = field(default_factory=dict)
    cash: dict[str, Decimal] = field(default_factory=dict)
    cost_basis: Decimal = ZERO  # book cost of all positions
