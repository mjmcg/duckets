# Ported from Wealthfolio (https://github.com/afadil/wealthfolio),
# crates/portfolio-engine/src/model/canonical.rs and model/policy.rs at commit b756a98, AGPL-3.0.
# Copyright the Wealthfolio contributors. Modified for Duckets: USD only (no FX, minor units or
# conversions), SPECIFIC cost basis, lot assignments, opening states.
"""Canonical facts: what normalize validated and ordered, the only input later stages read."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum
from zoneinfo import ZoneInfo

from duckets.engine.facts import Policy, RawLotAssignment


class CostBasisMethod(StrEnum):
    """How an account's disposals choose the lots they relieve (rules §7)."""

    FIFO = "FIFO"  # oldest lots first
    WAC = "WAC"  # one pool at the moving average cost
    SPECIFIC = "SPECIFIC"  # Duckets: the lots the sale names, then FIFO

    @classmethod
    def parse(cls, code: str) -> CostBasisMethod | None:
        wanted = code.strip().upper()
        return next((m for m in cls if m.value == wanted), None)


class AccountKind(StrEnum):
    SECURITIES = "SECURITIES"
    CASH = "CASH"
    CREDIT_CARD = "CREDIT_CARD"
    CRYPTOCURRENCY = "CRYPTOCURRENCY"
    OTHER = "OTHER"


class TrackingMode(StrEnum):
    TRANSACTIONS = "TRANSACTIONS"
    HOLDINGS = "HOLDINGS"
    NOT_SET = "NOT_SET"


class InstrumentClass(StrEnum):
    OPTION = "OPTION"
    NOT_OPTION = "NOT_OPTION"
    UNTYPED = "UNTYPED"


class ActivityKind(StrEnum):
    BUY = "BUY"
    SELL = "SELL"
    DIVIDEND = "DIVIDEND"
    INTEREST = "INTEREST"
    DEPOSIT = "DEPOSIT"
    WITHDRAWAL = "WITHDRAWAL"
    TRANSFER_IN = "TRANSFER_IN"
    TRANSFER_OUT = "TRANSFER_OUT"
    FEE = "FEE"
    TAX = "TAX"
    SPLIT = "SPLIT"
    CREDIT = "CREDIT"
    ADJUSTMENT = "ADJUSTMENT"
    UNKNOWN = "UNKNOWN"

    @classmethod
    def parse(cls, raw: str) -> ActivityKind | None:
        return cls.__members__.get(raw.strip())

    @property
    def is_transfer(self) -> bool:
        return self in (ActivityKind.TRANSFER_IN, ActivityKind.TRANSFER_OUT)


class Subtype(StrEnum):
    DRIP = "DRIP"
    STAKING_REWARD = "STAKING_REWARD"
    DIVIDEND_IN_KIND = "DIVIDEND_IN_KIND"
    BONUS = "BONUS"
    REBATE = "REBATE"
    REFUND = "REFUND"
    REIMBURSEMENT = "REIMBURSEMENT"
    OPTION_EXPIRY = "OPTION_EXPIRY"
    POSITION_OPEN = "POSITION_OPEN"
    POSITION_CLOSE = "POSITION_CLOSE"
    RETURN_OF_CAPITAL = "RETURN_OF_CAPITAL"
    NOTIONAL_DISTRIBUTION = "NOTIONAL_DISTRIBUTION"
    CONVERSION_OUT = "CONVERSION_OUT"
    CONVERSION_IN = "CONVERSION_IN"


@dataclass(frozen=True)
class AccountFacts:
    id: str
    currency: str
    kind: AccountKind
    tracking: TrackingMode
    archived: bool
    # None: the account's stored method is not one the engine computes; it is refused.
    cost_basis_method: CostBasisMethod | None


@dataclass(frozen=True)
class AssetFacts:
    id: str
    quote_currency: str | None
    alternative: bool
    contract_multiplier: Decimal
    allows_negative_lots: bool
    requires_explicit_short_intent: bool
    instrument: InstrumentClass = InstrumentClass.UNTYPED

    @classmethod
    def fallback(cls, id: str, currency: str) -> AssetFacts:
        """Facts assumed for an asset the request did not include."""
        return cls(id, currency, False, Decimal(1), False, False, InstrumentClass.UNTYPED)


@dataclass(frozen=True)
class Activity:
    id: str
    account: str
    asset: str | None
    kind: ActivityKind  # effective kind (a non-blank override wins)
    subtype: Subtype | None
    date: date  # the household-local business date, computed once
    timestamp: datetime  # UTC
    created_at: datetime
    quantity: Decimal  # magnitudes: direction comes from the kind
    unit_price: Decimal
    amount: Decimal | None  # stored final cash magnitude; None books zero cash
    fee: Decimal
    tax: Decimal
    currency: str
    fx_rate: Decimal | None
    source_group_id: str | None
    external_transfer: bool | None
    is_security_transfer: bool
    source_system: str | None
    is_user_modified: bool
    updated_at: datetime
    lot_assignments: tuple[RawLotAssignment, ...] = ()


@dataclass(frozen=True)
class TransferPair:
    group_id: str
    transfer_out: str
    transfer_in: str
    out_account: str
    in_account: str
    security: bool
    contribution_neutral: bool = False

    def counterparty(self, activity: str) -> str | None:
        if activity == self.transfer_in:
            return self.out_account
        if activity == self.transfer_out:
            return self.in_account
        return None


@dataclass
class TransferPairs:
    by_group: dict[str, TransferPair] = field(default_factory=dict)
    group_by_activity: dict[str, str] = field(default_factory=dict)

    def insert(self, pair: TransferPair) -> None:
        self.group_by_activity[pair.transfer_in] = pair.group_id
        self.group_by_activity[pair.transfer_out] = pair.group_id
        self.by_group[pair.group_id] = pair

    def remove(self, group_id: str) -> None:
        pair = self.by_group.pop(group_id, None)
        if pair:
            self.group_by_activity.pop(pair.transfer_in, None)
            self.group_by_activity.pop(pair.transfer_out, None)

    def pair_for(self, activity: str) -> TransferPair | None:
        group = self.group_by_activity.get(activity)
        return None if group is None else self.by_group.get(group)

    def __iter__(self):
        return iter(sorted(self.by_group.values(), key=lambda p: p.group_id))


@dataclass(frozen=True)
class QuoteObservation:
    asset: str
    day: date
    close: Decimal
    currency: str
    source: str


@dataclass(frozen=True)
class ObservedPosition:
    currency: str | None
    quantity: Decimal
    average_cost: Decimal
    total_cost_basis: Decimal


@dataclass(frozen=True)
class ObservedSnapshot:
    account: str
    date: date
    positions: dict[str, ObservedPosition]
    cash: dict[str, Decimal]
    cost_basis: Decimal
    cash_total_account_currency: Decimal


@dataclass(frozen=True)
class OpeningLot:
    id: str
    asset: str
    acquired: date
    quantity: Decimal
    cost_basis: Decimal
    fee: Decimal


@dataclass(frozen=True)
class OpeningState:
    account: str
    date: date
    cash: dict[str, Decimal]
    lots: tuple[OpeningLot, ...]


@dataclass
class CanonicalFacts:
    policy: Policy
    zone: ZoneInfo
    accounts: dict[str, AccountFacts]
    assets: dict[str, AssetFacts]
    # Posted activities in the total order (local date, timestamp, rank, created_at, id).
    activities: list[Activity]
    transfer_pairs: TransferPairs
    quotes: list[QuoteObservation]
    observed_snapshots: list[ObservedSnapshot]
    opening_states: dict[str, OpeningState]
