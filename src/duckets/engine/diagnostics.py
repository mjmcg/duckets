# Ported from Wealthfolio (https://github.com/afadil/wealthfolio),
# crates/portfolio-engine/src/diagnostics.rs at commit b756a98, AGPL-3.0. Copyright the Wealthfolio
# contributors. Modified for Duckets: Duckets' codes added; no severity or structured reasons.
"""Diagnostics: what the engine noticed but could still compute around.

Diagnostics from every stage come back with the result. As in Wealthfolio, a rejected activity
gets a single ACTIVITY_REJECTED in place of any diagnostics it raised before rejection.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum


class Code(StrEnum):
    """Stable machine-readable codes. Add members; never rename them."""

    MISSING_CURRENCY = "MISSING_CURRENCY"
    UNKNOWN_ACTIVITY_TYPE = "UNKNOWN_ACTIVITY_TYPE"
    UNKNOWN_SUBTYPE = "UNKNOWN_SUBTYPE"
    MISSING_FINAL_CASH = "MISSING_FINAL_CASH"
    INVALID_TRANSFER_GROUP = "INVALID_TRANSFER_GROUP"
    UNKNOWN_TRANSFER_BOUNDARY = "UNKNOWN_TRANSFER_BOUNDARY"
    UNKNOWN_ACCOUNT = "UNKNOWN_ACCOUNT"
    UNKNOWN_ASSET = "UNKNOWN_ASSET"
    INVALID_SPLIT_RATIO = "INVALID_SPLIT_RATIO"
    ACTIVITY_REJECTED = "ACTIVITY_REJECTED"
    INVALID_CONVERSION = "INVALID_CONVERSION"
    NO_POSITION_TO_REDUCE = "NO_POSITION_TO_REDUCE"
    NEGATIVE_CASH = "NEGATIVE_CASH"
    CARRIED_QUOTE = "CARRIED_QUOTE"
    MISSING_QUOTE = "MISSING_QUOTE"
    INVALID_QUOTE = "INVALID_QUOTE"
    VALUE_OUT_OF_RANGE = "VALUE_OUT_OF_RANGE"
    INSUFFICIENT_QUANTITY = "INSUFFICIENT_QUANTITY"
    # Duckets
    MIXED_DATE_KINDS = "MIXED_DATE_KINDS"
    UNSUPPORTED_COST_BASIS = "UNSUPPORTED_COST_BASIS"
    OPENING_STATE_SUPERSEDES = "OPENING_STATE_SUPERSEDES"
    OPENING_STATE_AFTER_AS_OF = "OPENING_STATE_AFTER_AS_OF"
    TRANSFER_PARTNER_SUPERSEDED = "TRANSFER_PARTNER_SUPERSEDED"
    LOT_ASSIGNMENT_UNMATCHED = "LOT_ASSIGNMENT_UNMATCHED"


@dataclass(frozen=True)
class Diagnostic:
    """One finding. `code` is a Code value; `activity_id` names the activity it concerns."""

    code: str
    message: str
    activity_id: str | None = None
    account_id: str | None = None
