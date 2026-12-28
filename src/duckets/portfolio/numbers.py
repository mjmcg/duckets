"""Select displayed holdings and compare engine snapshots with Quicken."""

import json
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, localcontext
from itertools import groupby

from sqlalchemy import and_, delete, func, or_, select
from sqlalchemy.orm import Session

from duckets.models import Account, EngineRun, HoldingSnapshot, Lot, ReconciliationRow

UNITS_TOLERANCE = Decimal("0.000001")
COST_TOLERANCE = Decimal("0.01")


@dataclass(frozen=True)
class ShownHolding:
    account_id: int
    security_id: int | None
    units: Decimal
    units_source: str
    cost_basis: Decimal | None
    cost_source: str | None


def _cash_first(security_id: int | None) -> tuple[bool, int]:
    return security_id is not None, security_id or 0


def _is_zero(quantity: Decimal) -> bool:
    return quantity.copy_abs() <= UNITS_TOLERANCE


def _add_exact(left: Decimal, right: Decimal) -> Decimal:
    # Keep every digit of the stored Decimals, with one extra place for a carry.
    least_place = min(int(left.as_tuple().exponent), int(right.as_tuple().exponent))
    precision = max(left.adjusted(), right.adjusted()) - least_place + 2
    with localcontext(prec=precision):
        return left + right


def _differs(left: Decimal, right: Decimal, tolerance: Decimal) -> bool:
    return _add_exact(left, right.copy_negate()).copy_abs() > tolerance


def _comparison_status(
    quicken: HoldingSnapshot | None, engine: HoldingSnapshot | None
) -> str | None:
    if engine is None or _is_zero(engine.quantity):
        if quicken is None or _is_zero(quicken.quantity):
            return None
        return "only_in_quicken"
    if quicken is None or _is_zero(quicken.quantity):
        return "only_in_engine"
    if _differs(quicken.quantity, engine.quantity, UNITS_TOLERANCE):
        return "units_differ"
    if (
        quicken.security_id is not None
        and quicken.cost_basis is not None
        and engine.cost_basis is not None
        and _differs(quicken.cost_basis, engine.cost_basis, COST_TOLERANCE)
    ):
        return "cost_differ"
    return "match"


def reconcile(session: Session, engine_run: EngineRun) -> list[ReconciliationRow]:
    """Replace the run's comparisons with the latest Quicken data, without committing."""
    session.execute(
        delete(ReconciliationRow).where(ReconciliationRow.engine_run_id == engine_run.id)
    )
    latest_quicken = (
        select(HoldingSnapshot.account_id, func.max(HoldingSnapshot.date).label("latest_date"))
        .join(Account, Account.id == HoldingSnapshot.account_id)
        .where(
            Account.is_included.is_(True),
            Account.tracking_mode == "transactions",
            HoldingSnapshot.origin == "quicken",
        )
        .group_by(HoldingSnapshot.account_id)
        .having(func.max(HoldingSnapshot.date) == engine_run.as_of)
        .subquery()
    )
    snapshots = session.scalars(
        select(HoldingSnapshot)
        .join(latest_quicken, HoldingSnapshot.account_id == latest_quicken.c.account_id)
        .where(
            or_(
                and_(
                    HoldingSnapshot.origin == "quicken",
                    HoldingSnapshot.date == latest_quicken.c.latest_date,
                ),
                and_(HoldingSnapshot.origin == "engine", HoldingSnapshot.date == engine_run.as_of),
            )
        )
        .order_by(HoldingSnapshot.account_id)
    )

    rows = []
    for account_id, account_snapshots in groupby(snapshots, key=lambda row: row.account_id):
        quicken: dict[int | None, HoldingSnapshot] = {}
        engine: dict[int | None, HoldingSnapshot] = {}
        for snapshot in account_snapshots:
            side = quicken if snapshot.origin == "quicken" else engine
            side[snapshot.security_id] = snapshot
        for security_id in sorted(quicken.keys() | engine.keys(), key=_cash_first):
            q, e = quicken.get(security_id), engine.get(security_id)
            status = _comparison_status(q, e)
            if status is None:
                continue
            rows.append(
                ReconciliationRow(
                    engine_run_id=engine_run.id,
                    account_id=account_id,
                    security_id=security_id,
                    quicken_units=q.quantity if q is not None else None,
                    engine_units=e.quantity if e is not None else None,
                    quicken_cost=q.cost_basis if q is not None else None,
                    engine_cost=e.cost_basis if e is not None else None,
                    status=status,
                )
            )
    session.add_all(rows)
    session.flush()
    return rows


def reconciliation_unavailable(engine_run: EngineRun) -> bool:
    summary = json.loads(engine_run.summary or "{}")
    return isinstance(summary, dict) and summary.get("reconcile") == "unavailable"


def differences(session: Session, engine_run: EngineRun) -> list[ReconciliationRow]:
    """Return the run's stored non-matching comparisons."""
    return list(
        session.scalars(
            select(ReconciliationRow)
            .where(
                ReconciliationRow.engine_run_id == engine_run.id,
                ReconciliationRow.status != "match",
            )
            .order_by(ReconciliationRow.account_id, ReconciliationRow.security_id.nulls_first())
        )
    )


def _date_snapshots(
    session: Session, account_id: int, origin: str, day: date | None = None
) -> list[HoldingSnapshot]:
    filters = (HoldingSnapshot.account_id == account_id, HoldingSnapshot.origin == origin)
    snapshot_date = (
        day
        if day is not None
        else select(func.max(HoldingSnapshot.date)).where(*filters).scalar_subquery()
    )
    return list(
        session.scalars(
            select(HoldingSnapshot).where(*filters, HoldingSnapshot.date == snapshot_date)
        )
    )


def _costs(
    session: Session, account_id: int, security_ids: set[int], as_of: date
) -> dict[int, tuple[Decimal, str]]:
    quicken_costs: dict[int, Decimal] = {}
    for lot in session.scalars(
        select(Lot).where(
            Lot.account_id == account_id, Lot.origin == "quicken", Lot.security_id.in_(security_ids)
        )
    ):
        # Scanning the lots in Python keeps comparisons numeric; quantities are stored as text.
        if lot.open_quantity > UNITS_TOLERANCE:
            quicken_costs[lot.security_id] = _add_exact(
                quicken_costs.get(lot.security_id, Decimal(0)), lot.cost_basis
            )
    costs = {security_id: (cost, "quicken") for security_id, cost in quicken_costs.items()}
    missing = security_ids - costs.keys()
    if not missing:
        return costs

    seen: set[int] = set()
    for snapshot in session.scalars(
        select(HoldingSnapshot)
        .where(
            HoldingSnapshot.account_id == account_id,
            HoldingSnapshot.origin == "snapshot",
            HoldingSnapshot.security_id.in_(missing),
        )
        .order_by(HoldingSnapshot.date.desc())
    ):
        security_id = snapshot.security_id
        if security_id is None or security_id in seen:
            continue
        seen.add(security_id)
        if snapshot.cost_basis is not None:
            costs[security_id] = snapshot.cost_basis, "snapshot"

    missing = security_ids - costs.keys()
    if missing:
        for snapshot in session.scalars(
            select(HoldingSnapshot).where(
                HoldingSnapshot.account_id == account_id,
                HoldingSnapshot.origin == "engine",
                HoldingSnapshot.date == as_of,
                HoldingSnapshot.security_id.in_(missing),
            )
        ):
            if snapshot.security_id is not None and snapshot.cost_basis is not None:
                costs[snapshot.security_id] = snapshot.cost_basis, "engine"
    return costs


def shown_holdings(session: Session, account_id: int, engine_run: EngineRun) -> list[ShownHolding]:
    """Return displayed units and independently selected cost basis, with provenance."""
    origin = "quicken"
    snapshots = _date_snapshots(session, account_id, origin)
    if not snapshots:
        account = session.get_one(Account, account_id)
        if account.tracking_mode == "holdings":
            origin = "snapshot"
            snapshots = _date_snapshots(session, account_id, origin)
        else:
            origin = "engine"
            snapshots = _date_snapshots(session, account_id, origin, engine_run.as_of)
    snapshots = [row for row in snapshots if not _is_zero(row.quantity)]
    security_ids = {row.security_id for row in snapshots if row.security_id is not None}
    costs = _costs(session, account_id, security_ids, engine_run.as_of) if security_ids else {}
    shown = []
    for row in sorted(snapshots, key=lambda row: _cash_first(row.security_id)):
        security_id = row.security_id
        cost, source = (
            costs.get(security_id, (None, None)) if security_id is not None else (None, None)
        )
        shown.append(ShownHolding(account_id, security_id, row.quantity, origin, cost, source))
    return shown
