"""The engine's output, per account. Field names follow Wealthfolio's golden captures."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal

from duckets.engine.diagnostics import Diagnostic


@dataclass(frozen=True)
class PositionView:
    quantity: Decimal
    average_cost: Decimal
    total_cost_basis: Decimal


@dataclass(frozen=True)
class Keyframe:
    """An account's state at the end of a day on which something changed.

    source: CALCULATED (folded from activities), OBSERVED (a holdings snapshot) or OPENING."""

    date: date
    source: str
    cash: dict[str, Decimal]
    cost_basis: Decimal
    positions: dict[str, PositionView]


@dataclass(frozen=True)
class LotRecord:
    id: str
    asset_id: str
    open_date: date
    open_activity_id: str | None
    original_quantity: Decimal
    remaining_quantity: Decimal
    original_cost_basis: Decimal
    remaining_cost_basis: Decimal
    cost_per_unit: Decimal
    fee_allocated: Decimal
    tax_allocated: Decimal
    split_ratio: Decimal
    is_closed: bool
    close_date: date | None = None
    close_activity_id: str | None = None


@dataclass(frozen=True)
class LotDisposal:
    id: str
    activity_id: str
    lot_id: str
    asset_id: str
    date: date
    quantity: Decimal
    proceeds: Decimal
    cost_basis: Decimal
    realized_pnl: Decimal


@dataclass(frozen=True)
class DailyValuation:
    date: date
    cash_balance: Decimal
    investment_market_value: Decimal
    total_value: Decimal
    cost_basis: Decimal
    value_status: str  # "complete" | "partialUnpriced" | "unavailable"


@dataclass(frozen=True)
class AccountResult:
    account_id: str
    tracking_mode: str
    keyframes: list[Keyframe] = field(default_factory=list)
    lots: list[LotRecord] = field(default_factory=list)
    disposals: list[LotDisposal] = field(default_factory=list)
    valuations: list[DailyValuation] = field(default_factory=list)


@dataclass(frozen=True)
class EngineResult:
    as_of: date
    accounts: dict[str, AccountResult] = field(default_factory=dict)
    diagnostics: list[Diagnostic] = field(default_factory=list)
