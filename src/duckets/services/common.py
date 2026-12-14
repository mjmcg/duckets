"""Shared provenance and notes returned by household services."""

from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_EVEN, Decimal, localcontext

MISSING_QUOTE = "MISSING_QUOTE"
STALE_PRICE = "STALE_PRICE"
NO_ENGINE_RUN = "NO_ENGINE_RUN"
SPLIT_MISSING = "SPLIT_MISSING"
STALE_SPLIT = "STALE_SPLIT"
NO_EMPLOYER_PRICE = "NO_EMPLOYER_PRICE"
EXPIRED_AWARD = "EXPIRED_AWARD"
UNSCHEDULED_UNITS = "UNSCHEDULED_UNITS"
UNCONFIRMED = "UNCONFIRMED"
NO_BUCKET = "NO_BUCKET"
CHANGE_PARTIAL = "CHANGE_PARTIAL"
SHARED_LINK = "SHARED_LINK"
NO_VALUE = "NO_VALUE"
NO_GAIN = "NO_GAIN"

SPLIT_STALE_DAYS = 90


@dataclass(frozen=True)
class Note:
    code: str
    message: str


@dataclass(frozen=True)
class Origin:
    source: str
    as_of: date | None


def money_text(amount: Decimal) -> str:
    """Format dollars to half-even cents, without limiting the whole-dollar precision."""
    with localcontext(rounding=ROUND_HALF_EVEN):
        text = format(amount, ",.2f")
    if text == "-0.00":
        return "$0.00"
    return f"-${text[1:]}" if text.startswith("-") else f"${text}"


def whole_money_text(amount: Decimal) -> str:
    from decimal import ROUND_HALF_UP

    amount = Decimal(amount)
    with localcontext(rounding=ROUND_HALF_UP):
        text = format(amount.copy_abs(), ",.0f")
    return f"-${text}" if amount.is_signed() and text != "0" else f"${text}"
