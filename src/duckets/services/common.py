"""Shared provenance and notes returned by household services."""

from dataclasses import dataclass
from datetime import date

MISSING_QUOTE = "MISSING_QUOTE"
STALE_PRICE = "STALE_PRICE"
NO_ENGINE_RUN = "NO_ENGINE_RUN"
SPLIT_MISSING = "SPLIT_MISSING"
STALE_SPLIT = "STALE_SPLIT"
NO_EMPLOYER_PRICE = "NO_EMPLOYER_PRICE"
EXPIRED_AWARD = "EXPIRED_AWARD"
UNSCHEDULED_UNITS = "UNSCHEDULED_UNITS"
UNCONFIRMED = "UNCONFIRMED"

SPLIT_STALE_DAYS = 90


@dataclass(frozen=True)
class Note:
    code: str
    message: str


@dataclass(frozen=True)
class Origin:
    source: str
    as_of: date | None
