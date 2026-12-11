"""Diagnostics: what the engine noticed but could still compute around."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Diagnostic:
    """One finding. Codes are Wealthfolio's DiagnosticCode names in UPPER_SNAKE, plus Duckets'
    UNSUPPORTED_COST_BASIS, OPENING_STATE_SUPERSEDES and LOT_ASSIGNMENT_UNMATCHED."""

    code: str
    message: str
    activity_id: str | None = None
    account_id: str | None = None
