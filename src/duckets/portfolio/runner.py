"""Run the portfolio engine and replace the stored view of its results."""

import json
import logging
from datetime import date
from decimal import Decimal

from sqlalchemy import and_, delete, func, select
from sqlalchemy.orm import Session

from duckets import engine
from duckets.db.types import utcnow
from duckets.engine.errors import EngineError
from duckets.engine.results import DailyValuation
from duckets.models import (
    Account,
    AccountValuation,
    Activity,
    EngineDiagnostic,
    EngineRun,
    HoldingSnapshot,
    ImportRun,
    Lot,
)
from duckets.portfolio.facts import build_facts

log = logging.getLogger(__name__)
_ZERO = Decimal(0)


def _closed_accounts(session: Session, as_of: date) -> dict[int, date | None]:
    """Each closed account's last transaction day up to `as_of`; None when it has none."""
    rows = session.execute(
        select(Account.id, func.max(Activity.date))
        .outerjoin(Activity, and_(Activity.account_id == Account.id, Activity.date <= as_of))
        .where(Account.is_closed.is_(True))
        .group_by(Account.id)
    )
    return {account_id: last for account_id, last in rows}


def _closed_valuations(rows: list[DailyValuation], last: date | None) -> list[DailyValuation]:
    """A closed account counts up to its last transaction, and for nothing from that day on."""
    if last is None:
        return []
    past = [row for row in rows if row.date < last]
    # With no past to end, a zero would start the chart at $0 and show a gain nobody made.
    return [*past, DailyValuation(last, _ZERO, _ZERO, _ZERO, _ZERO, "complete")] if past else []


def run_engine(
    session: Session, as_of: date, timezone: str, import_run: ImportRun | None = None
) -> EngineRun:
    """Store the engine's results; the caller owns the transaction."""
    if import_run is not None and import_run.id is None:
        if import_run not in session:
            raise ValueError("import_run must be added to the session before running the engine")
        session.flush()
    current = EngineRun(
        started_at=utcnow(),
        as_of=as_of,
        status="running",
        import_run_id=import_run.id if import_run is not None else None,
    )
    session.add(current)
    session.flush()

    try:
        facts = build_facts(session, as_of, timezone)
        result = engine.run(facts)
    except Exception as error:
        error_type = type(error).__name__
        if isinstance(error, EngineError):
            detail = str(error)
        else:
            detail = error_type
        log.warning("Engine run %s failed (%s).", current.id, error_type)
        current.status = "failed"
        current.finished_at = utcnow()
        current.summary = json.dumps({"error": detail})
        session.flush()
        return current

    session.execute(delete(AccountValuation).where(AccountValuation.engine_run_id != current.id))
    session.execute(delete(EngineDiagnostic).where(EngineDiagnostic.engine_run_id != current.id))
    session.execute(delete(Lot).where(Lot.origin == "engine"))
    session.execute(delete(HoldingSnapshot).where(HoldingSnapshot.origin == "engine"))

    valuations = []
    lots = []
    holdings = []
    closed = _closed_accounts(session, as_of)
    for engine_id, account in result.accounts.items():
        account_id = int(engine_id.removeprefix("acct"))
        rows = account.valuations
        if account_id in closed:
            rows = _closed_valuations(rows, closed[account_id])
        valuations.extend(
            AccountValuation(
                engine_run_id=current.id,
                account_id=account_id,
                date=row.date,
                cash=row.cash_balance,
                market_value=row.investment_market_value,
                cost_basis=row.cost_basis,
                status=row.value_status,
            )
            for row in rows
        )
        lots.extend(
            Lot(
                account_id=account_id,
                security_id=int(lot.asset_id.removeprefix("sec")),
                origin="engine",
                source="engine",
                source_ref=f"{engine_id}/{lot.id}",
                acquired=lot.open_date,
                quantity=lot.original_quantity,
                cost_basis=lot.remaining_cost_basis,
                open_quantity=lot.remaining_quantity,
            )
            for lot in account.lots
            if not lot.is_closed
        )

        latest = max(
            (frame for frame in account.keyframes if frame.date <= as_of),
            key=lambda frame: frame.date,
            default=None,
        )
        if latest is None:
            continue
        holdings.extend(
            HoldingSnapshot(
                account_id=account_id,
                security_id=int(asset_id.removeprefix("sec")),
                date=as_of,
                origin="engine",
                quantity=position.quantity,
                cost_basis=position.total_cost_basis,
                market_value=None,
            )
            for asset_id, position in latest.positions.items()
            if position.quantity != 0
        )
        holdings.append(
            HoldingSnapshot(
                account_id=account_id,
                date=as_of,
                origin="engine",
                quantity=latest.cash.get("USD", Decimal(0)),
            )
        )
    diagnostics = [
        EngineDiagnostic(
            engine_run_id=current.id,
            code=row.code,
            account_id=None if row.account_id is None else int(row.account_id.removeprefix("acct")),
            subject=row.activity_id,
            message=row.message,
        )
        for row in result.diagnostics
    ]
    session.add_all(valuations)
    session.add_all(lots)
    session.add_all(holdings)
    session.add_all(diagnostics)
    current.status = "ok"
    current.finished_at = utcnow()
    current.summary = json.dumps(
        {
            "accounts": len(result.accounts),
            "activities": len(facts.activities),
            "lots": len(lots),
            "holdings": len(holdings),
            "valuations": len(valuations),
            "diagnostics": len(diagnostics),
        }
    )
    session.flush()
    return current
