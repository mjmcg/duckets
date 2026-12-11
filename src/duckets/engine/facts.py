"""The engine's input: raw facts, as a host (Duckets' database adapter, or a test) supplies them.

Field names follow Wealthfolio's model/facts.rs. Duckets' additions: SPECIFIC cost basis,
business-date timestamps, lot assignments on an activity, and opening states.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal


@dataclass(frozen=True)
class Policy:
    as_of: date
    base_currency: str = "USD"
    timezone: str = "UTC"


@dataclass(frozen=True)
class RawAccount:
    id: str
    currency: str = "USD"
    account_type: str = "SECURITIES"
    tracking_mode: str = "TRANSACTIONS"
    is_archived: bool = False
    # FIFO (default), WAC or SPECIFIC; any other code is refused.
    cost_basis_method: str | None = None


@dataclass(frozen=True)
class RawAsset:
    id: str
    quote_currency: str = "USD"
    kind: str = "INVESTMENT"
    instrument_type: str | None = "EQUITY"
    contract_multiplier: Decimal | None = None
    alternative: bool = False


@dataclass(frozen=True)
class RawLotAssignment:
    """A sale's instruction to relieve `quantity` units from the lot `lot_id` (SPECIFIC)."""

    lot_id: str
    quantity: Decimal


@dataclass(frozen=True)
class RawActivity:
    id: str
    account_id: str
    activity_type: str
    # A datetime is an instant (converted to the household's zone); a date is a business date,
    # taken as given (Quicken records dates, not instants).
    timestamp: datetime | date
    asset_id: str | None = None
    activity_type_override: str | None = None
    subtype: str | None = None
    status: str = "POSTED"
    created_at: datetime | None = None
    quantity: Decimal | None = None
    unit_price: Decimal | None = None
    amount: Decimal | None = None
    fee: Decimal | None = None
    tax: Decimal | None = None
    currency: str = ""
    fx_rate: Decimal | None = None
    source_group_id: str | None = None
    external_transfer: bool | None = None
    source_system: str | None = None
    is_user_modified: bool = False
    updated_at: datetime | None = None
    lot_assignments: tuple[RawLotAssignment, ...] = ()


@dataclass(frozen=True)
class RawQuote:
    asset_id: str
    day: date
    close: Decimal
    currency: str = ""
    source: str = "MANUAL"


@dataclass(frozen=True)
class RawObservedPosition:
    asset_id: str
    quantity: Decimal
    average_cost: Decimal = Decimal(0)
    total_cost_basis: Decimal = Decimal(0)
    currency: str = ""


@dataclass(frozen=True)
class RawObservedSnapshot:
    account_id: str
    date: date
    positions: tuple[RawObservedPosition, ...] = ()
    cash: dict[str, Decimal] = field(default_factory=dict)
    source: str = "MANUAL_ENTRY"


@dataclass(frozen=True)
class RawOpeningLot:
    id: str
    asset_id: str
    acquired: date
    quantity: Decimal
    cost_basis: Decimal
    fee: Decimal = Decimal(0)


@dataclass(frozen=True)
class RawOpeningState:
    """An account's cash and lots at the end of `date`, as the source already knows them."""

    account_id: str
    date: date
    cash: dict[str, Decimal] = field(default_factory=dict)
    lots: tuple[RawOpeningLot, ...] = ()


@dataclass(frozen=True)
class RawFacts:
    policy: Policy
    accounts: tuple[RawAccount, ...] = ()
    assets: tuple[RawAsset, ...] = ()
    activities: tuple[RawActivity, ...] = ()
    quotes: tuple[RawQuote, ...] = ()
    observed_snapshots: tuple[RawObservedSnapshot, ...] = ()
    opening_states: tuple[RawOpeningState, ...] = ()
