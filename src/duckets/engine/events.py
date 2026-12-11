# Ported from Wealthfolio (https://github.com/afadil/wealthfolio),
# crates/portfolio-engine/src/model/event.rs at commit b756a98, AGPL-3.0. Copyright the Wealthfolio
# contributors. Modified for Duckets: no FX booking, contribution, flow or attribution (Phase 2);
# conversions not ported; lot assignments carried.
"""EconomicEvent: what an activity MEANS (signed cash, charges, the position action), decided
once in compile. Every later stage reads events; nobody re-interprets raw activities."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum

from duckets.engine.canonical import ActivityKind
from duckets.engine.diagnostics import Diagnostic
from duckets.engine.facts import RawLotAssignment


class Side(StrEnum):
    BUY = "BUY"
    SELL = "SELL"


class Intent(StrEnum):
    OPEN = "OPEN"
    CLOSE = "CLOSE"


class Contribution(StrEnum):
    """How the event moves net contribution. Phase 1 computes no net contribution, but a
    zero-cash row with a contribution still opens its cash bucket (as Wealthfolio's fold does)."""

    NONE = "NONE"
    CASH_GROSS = "CASH_GROSS"
    SECURITY_IN = "SECURITY_IN"
    SECURITY_OUT = "SECURITY_OUT"


class Direction(StrEnum):
    IN = "IN"
    OUT = "OUT"


@dataclass(frozen=True)
class Trade:
    asset: str
    side: Side
    quantity: Decimal
    # Reported unit price; the effective book price derives from the gross cash when available.
    unit_price: Decimal
    intent: Intent | None = None


@dataclass(frozen=True)
class SecurityTransfer:
    asset: str
    direction: Direction
    quantity: Decimal
    unit_price: Decimal
    legacy_amount: Decimal | None  # legacy transfers carried the book basis in `amount`
    group: str | None  # pairing key (present even when unpaired; the pair table decides)


@dataclass(frozen=True)
class Split:
    asset: str
    ratio: Decimal


@dataclass(frozen=True)
class OptionExpiry:
    asset: str
    quantity: Decimal


@dataclass(frozen=True)
class ReturnOfCapital:
    """Recovers `amount` of the position's cost; cost beyond the lots is a gain (R7.4)."""

    asset: str
    amount: Decimal


@dataclass(frozen=True)
class NotionalDistribution:
    """Adds `amount` to the position's cost: a distribution reinvested without units (R7.4)."""

    asset: str
    amount: Decimal


Action = Trade | SecurityTransfer | Split | OptionExpiry | ReturnOfCapital | NotionalDistribution


@dataclass(frozen=True)
class CashEffect:
    amount: Decimal  # signed final cash (USD)
    gross: Decimal | None  # signed pre-charge economics, when derivable


@dataclass(frozen=True)
class Charges:
    fee: Decimal = Decimal(0)
    tax: Decimal = Decimal(0)


@dataclass
class EconomicEvent:
    id: str  # composite legs keep traceable ids (`{activity}:dividend`, `{activity}:buy`)
    source: str  # the activity it derives from
    kind: ActivityKind
    account: str
    date: date
    timestamp: datetime
    sequence: int
    currency: str
    cash: CashEffect | None
    charges: Charges
    action: Action | None
    contribution: Contribution = Contribution.NONE
    external_transfer: bool | None = None
    # Set when compile already knows the projection must reject the activity (conversions).
    rejection: str | None = None
    diagnostics: list[Diagnostic] = field(default_factory=list)
    lot_assignments: tuple[RawLotAssignment, ...] = ()
