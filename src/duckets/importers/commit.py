"""Apply a Statement in a savepoint and record the changes for Undo."""

import json
from collections import defaultdict
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime
from decimal import Decimal
from itertools import batched
from pathlib import Path

from sqlalchemy import Table, event, inspect, or_, select
from sqlalchemy.orm import Session

from duckets.db.base import utcnow
from duckets.importers.denylist import add_account_numbers
from duckets.models.household import Account, AccountSource, Bucket, Institution
from duckets.models.portfolio import (
    Activity,
    ActivityLine,
    ActivityTag,
    Category,
    HoldingSnapshot,
    ImportChange,
    ImportRun,
    Lot,
    LotAssignment,
    PositionMethod,
    Price,
    Security,
    Tag,
)

from .quicken.statement import _add_exact
from .resolve import (
    ImportPlan,
    _account_values,
    _security_values,
    _source_rows,
    _transaction_values,
)
from .statement import Statement, StatementTransaction

_ZERO = Decimal(0)
_BATCH_SIZE = 400
_LOGGED_TABLES = frozenset({
    "institution", "account", "account_source", "security", "position_method", "price",
    "category", "tag", "activity", "activity_line", "activity_tag", "lot_assignment", "lot",
    "holding_snapshot",
})  # fmt: skip


@dataclass
class _Upserts:
    added: int = 0
    changed: int = 0


@dataclass
class _Removals(_Upserts):
    removed: int = 0


@dataclass
class _Lots(_Removals):
    skipped: int = 0


@dataclass
class _Summary:
    accounts: _Upserts = field(default_factory=_Upserts)
    securities: _Upserts = field(default_factory=_Upserts)
    prices: _Upserts = field(default_factory=_Upserts)
    activities: _Removals = field(default_factory=_Removals)
    lots: _Lots = field(default_factory=_Lots)
    lot_assignments_dropped: int = 0
    snapshots: int = 0
    denylist_added: int = 0
    warnings: list[str] = field(default_factory=list)


def _row_dict(row: dict) -> str:
    return json.dumps(row, sort_keys=True, default=str)


def _row_key(table: Table, identity: tuple) -> tuple[str, str]:
    return table.name, _row_dict(dict(zip(table.primary_key.columns.keys(), identity, strict=True)))


class _ChangeLog:
    def __init__(self) -> None:
        self._rows: dict[tuple[str, str], tuple[str | None, bool]] = {}
        self._pending: list[object] = []

    @contextmanager
    def capture(self, session: Session):
        event.listen(session, "before_flush", self._before_flush)
        event.listen(session, "after_flush_postexec", self._after_flush)
        try:
            yield
        finally:
            event.remove(session, "before_flush", self._before_flush)
            event.remove(session, "after_flush_postexec", self._after_flush)

    def _record(self, table: Table, identity: tuple, before: str | None, exists: bool) -> None:
        key = _row_key(table, identity)
        if key in self._rows:
            before, _ = self._rows[key]
        self._rows[key] = before, exists

    def _before_flush(self, session: Session, _context, _instances) -> None:
        self._pending = [
            row for row in session.new if inspect(row).mapper.local_table.name in _LOGGED_TABLES
        ]
        for row in (*session.dirty, *session.deleted):
            state = inspect(row)
            table = state.mapper.local_table
            deleted = row in session.deleted
            if table.name not in _LOGGED_TABLES or not (
                deleted or session.is_modified(row, include_collections=False)
            ):
                continue
            identity = state.identity
            assert identity is not None
            key = _row_key(table, identity)
            if key in self._rows:
                before, _ = self._rows[key]
            else:
                columns_and_values = zip(table.primary_key, identity, strict=True)
                query = select(table).where(
                    *(column == value for column, value in columns_and_values)
                )
                record = session.connection().execute(query).mappings().one()
                before = _row_dict(dict(record))
            self._record(table, identity, before, not deleted)

    def _after_flush(self, _session: Session, _context) -> None:
        for row in self._pending:
            state = inspect(row)
            identity = state.identity
            assert identity is not None
            self._record(state.mapper.local_table, identity, None, True)
        self._pending.clear()

    def entries(self, run_id: int):
        for (table, key), (before, exists) in self._rows.items():
            if before is None and not exists:
                continue
            action = ("add" if before is None else "change") if exists else "remove"
            yield ImportChange(
                import_run_id=run_id, table=table, row_key=key, action=action, before=before
            )


def _refresh(row: object, **values: object) -> bool:
    changed = False
    for name, value in values.items():
        if getattr(row, name) != value:
            setattr(row, name, value)
            changed = True
    return changed


def _institutions(session: Session, statement: Statement) -> dict[str, Institution]:
    existing = _source_rows(session, Institution, statement.source)
    institutions = {}
    for name in dict.fromkeys(account.institution for account in statement.accounts):
        if not name:
            continue
        ref = f"name:{name}"
        institution = existing.get(ref)
        if institution is None:
            institution = Institution(source=statement.source, source_ref=ref, name=name)
            session.add(institution)
        else:
            institution.name = name
        institutions[name] = institution
    session.flush()
    return institutions


def _accounts(
    session: Session,
    statement: Statement,
    counts: _Upserts,
) -> dict[str, Account]:
    institutions = _institutions(session, statement)
    existing = _source_rows(session, Account, statement.source)
    buckets = {bucket.key: bucket.id for bucket in session.scalars(select(Bucket))}
    accounts = (
        {ref: row for ref, row in existing.items() if ref is not None}
        if statement.coverage.kind == "window"
        else {}
    )
    for record in statement.accounts:
        institution = institutions.get(record.institution) if record.institution else None
        institution_id = institution.id if institution is not None else None
        account = existing.get(record.ref)
        values = _account_values(record, account, institution_id)
        if account is None:
            account = Account(
                source=statement.source,
                source_ref=record.ref,
                is_included=record.is_included,
                tracking_mode=record.tracking_mode,
                opening_mode="full_history",
                mapping_confirmed=False,
                **values,
            )
            account.sources.append(
                AccountSource(
                    source=statement.source,
                    source_ref=record.ref,
                    bucket_id=buckets[record.bucket_key],
                    kind=record.source_kind,
                )
            )
            session.add(account)
            counts.added += 1
        else:
            counts.changed += _refresh(account, **values)
        accounts[record.ref] = account
    session.flush()
    return accounts


def _securities(
    session: Session,
    statement: Statement,
    counts: _Upserts,
) -> dict[str, Security]:
    existing = _source_rows(session, Security, statement.source)
    securities = (
        {ref: row for ref, row in existing.items() if ref is not None}
        if statement.coverage.kind == "window"
        else {}
    )
    for record in statement.securities:
        row = existing.get(record.ref)
        values = _security_values(record, row)
        if row is None:
            row = Security(source=statement.source, source_ref=record.ref, **values)
            session.add(row)
            counts.added += 1
        else:
            counts.changed += _refresh(row, **values)
        securities[record.ref] = row
    session.flush()
    return securities


def _position_methods(
    session: Session,
    statement: Statement,
    account_ids: dict[str, int],
    security_ids: dict[str, int],
) -> None:
    ids = set(account_ids.values())
    existing = {
        (row.account_id, row.security_id): row
        for row in session.scalars(
            select(PositionMethod).join(Account).where(Account.source == statement.source)
        )
        if row.account_id in ids
    }
    for method in statement.position_methods:
        account_id = account_ids[method.account_ref]
        security_id = security_ids[method.security_ref]
        row = existing.pop((account_id, security_id), None)
        if row is None:
            session.add(
                PositionMethod(account_id=account_id, security_id=security_id, method=method.method)
            )
        else:
            row.method = method.method
    if statement.coverage.kind == "full":
        for row in existing.values():
            session.delete(row)


def _prices(
    session: Session,
    statement: Statement,
    security_ids: dict[str, int],
    read_at: datetime,
    counts: _Upserts,
) -> None:
    existing = {
        (row.security_id, row.date): row
        for row in session.scalars(
            select(Price)
            .join(Security)
            .where(Price.provider == statement.source, Security.source == statement.source)
        )
    }
    for price in statement.prices:
        security_id, day, close = security_ids[price.security_ref], price.date, price.close
        row = existing.get((security_id, day))
        if row is None:
            session.add(
                Price(
                    security_id=security_id,
                    date=day,
                    provider=statement.source,
                    close=close,
                    fetched_at=read_at,
                )
            )
            counts.added += 1
        elif row.close != close:
            row.close = close
            row.fetched_at = read_at
            counts.changed += 1
    session.flush()


def _categories(session: Session, statement: Statement) -> dict[str, int]:
    existing = _source_rows(session, Category, statement.source)
    categories = (
        {ref: row for ref, row in existing.items() if ref is not None}
        if statement.coverage.kind == "window"
        else {}
    )
    for record in statement.categories:
        row = existing.get(record.ref)
        if row is None:
            row = Category(source=statement.source, source_ref=record.ref, name=record.name)
            session.add(row)
        else:
            row.name = record.name
        categories[record.ref] = row
    session.flush()
    for record in statement.categories:
        parent = categories.get(record.parent_ref) if record.parent_ref is not None else None
        categories[record.ref].parent_id = parent.id if parent is not None else None
    return {ref: row.id for ref, row in categories.items()}


def _tags(session: Session, drafts: tuple[StatementTransaction, ...]) -> dict[str, Tag]:
    names: dict[str, str] = {}
    for draft in drafts:
        for name in draft.tags:
            names.setdefault(name.casefold(), name)
    if not names:
        return {}
    tags: dict[str, Tag] = {}
    for row in session.scalars(select(Tag).order_by(Tag.id)):
        tags.setdefault(row.name.casefold(), row)
    for key, name in names.items():
        if key not in tags:
            row = tags[key] = Tag(name=name)
            session.add(row)
    session.flush()
    return tags


def _activity_metadata(
    session: Session,
    statement: Statement,
    activities: dict[str, Activity],
    category_ids: dict[str, int],
) -> set[str]:
    tags = _tags(session, statement.transactions)
    lines_by_activity: dict[int, dict[int, ActivityLine]] = defaultdict(dict)
    for line in session.scalars(
        select(ActivityLine).join(Activity).where(Activity.source == statement.source)
    ):
        lines_by_activity[line.activity_id][line.sequence] = line
    tags_by_activity: dict[int, dict[int, ActivityTag]] = defaultdict(dict)
    for link in session.scalars(
        select(ActivityTag)
        .join(Activity)
        .where(Activity.source == statement.source, ActivityTag.origin == statement.source)
    ):
        tags_by_activity[link.activity_id][link.tag_id] = link

    changed: set[str] = set()
    for draft in statement.transactions:
        activity_id = activities[draft.ref].id
        existing_lines = lines_by_activity.get(activity_id, {})
        for line in draft.lines:
            values = {
                "category_id": category_ids[line.category_ref] if line.category_ref else None,
                "amount": line.amount,
                "is_transfer": line.is_transfer,
            }
            row = existing_lines.pop(line.sequence, None)
            if row is None:
                session.add(ActivityLine(activity_id=activity_id, sequence=line.sequence, **values))
                changed.add(draft.ref)
            elif _refresh(row, **values):
                changed.add(draft.ref)
        if statement.coverage.kind == "full":
            for row in existing_lines.values():
                session.delete(row)
                changed.add(draft.ref)

        existing_tags = tags_by_activity.get(activity_id, {})
        tag_ids = {tags[name.casefold()].id for name in draft.tags}
        for tag_id in sorted(tag_ids - existing_tags.keys()):
            session.add(
                ActivityTag(activity_id=activity_id, tag_id=tag_id, origin=statement.source)
            )
            changed.add(draft.ref)
        if statement.coverage.kind == "full":
            for tag_id in existing_tags.keys() - tag_ids:
                session.delete(existing_tags[tag_id])
                changed.add(draft.ref)
    return changed


def _activities(
    session: Session,
    statement: Statement,
    account_ids: dict[str, int],
    security_ids: dict[str, int],
    category_ids: dict[str, int],
    counts: _Removals,
) -> tuple[dict[str, Activity], list[Activity]]:
    existing = _source_rows(session, Activity, statement.source)
    activities = {}
    added: set[str] = set()
    changed: set[str] = set()
    for draft in statement.transactions:
        values = _transaction_values(draft, account_ids, security_ids)
        row = existing.pop(draft.ref, None)
        if row is None:
            row = Activity(source=statement.source, source_ref=draft.ref, **values)
            session.add(row)
            added.add(draft.ref)
        elif _refresh(row, **values):
            changed.add(draft.ref)
        activities[draft.ref] = row
    session.flush()
    changed.update(_activity_metadata(session, statement, activities, category_ids))
    counts.added += len(added)
    counts.changed += len(changed - added)
    if statement.coverage.kind == "full":
        return activities, list(existing.values())
    return {ref: row for ref, row in existing.items() if ref is not None} | activities, []


def _activity_links(
    session: Session,
    statement: Statement,
    activities: dict[str, Activity],
) -> int:
    assignments: dict[int, dict[int, LotAssignment]] = defaultdict(dict)
    for row in session.scalars(
        select(LotAssignment)
        .join(Activity, Activity.id == LotAssignment.activity_id)
        .where(Activity.source == statement.source)
    ):
        assignments[row.activity_id][row.lot_activity_id] = row
    dropped = 0
    for draft in statement.transactions:
        row = activities[draft.ref]
        partner = activities.get(draft.transfer_ref) if draft.transfer_ref is not None else None
        if partner is not None or statement.coverage.kind == "full":
            row.transfer_pair_id = partner.id if partner is not None else None
        existing = assignments.get(row.id, {})
        quantities: dict[int, Decimal] = defaultdict(lambda: _ZERO)
        for guid, units in draft.lot_assignments:
            purchase = activities.get(guid)
            if purchase is None:
                dropped += 1
            else:
                quantities[purchase.id] = _add_exact(quantities[purchase.id], units)
        for purchase_id, units in quantities.items():
            assignment = existing.pop(purchase_id, None)
            if assignment is None:
                session.add(
                    LotAssignment(activity_id=row.id, lot_activity_id=purchase_id, quantity=units)
                )
            else:
                assignment.quantity = units
        if statement.coverage.kind == "full":
            for assignment in existing.values():
                session.delete(assignment)
    return dropped


def _lots(
    session: Session,
    statement: Statement,
    account_ids: dict[str, int],
    security_ids: dict[str, int],
    counts: _Lots,
) -> list[Lot]:
    existing = _source_rows(session, Lot, statement.source)
    for record in statement.lots:
        values = {
            "account_id": account_ids[record.account_ref],
            "security_id": security_ids[record.security_ref],
            "acquired": record.acquired,
            "quantity": record.quantity,
            "cost_basis": record.cost_basis,
            "open_quantity": record.open_quantity,
            "origin": statement.source,
        }
        row = existing.pop(record.ref, None)
        if row is None:
            session.add(Lot(source=statement.source, source_ref=record.ref, **values))
            counts.added += 1
        else:
            counts.changed += _refresh(row, **values)
    return list(existing.values()) if statement.coverage.kind == "full" else []


def _remove_activities(session: Session, activities: list[Activity]) -> None:
    for ids in batched((row.id for row in activities), _BATCH_SIZE):
        dependents = (
            select(ActivityLine).where(ActivityLine.activity_id.in_(ids)),
            select(ActivityTag).where(ActivityTag.activity_id.in_(ids)),
            select(LotAssignment).where(
                or_(LotAssignment.activity_id.in_(ids), LotAssignment.lot_activity_id.in_(ids))
            ),
        )
        for query in dependents:
            for row in session.scalars(query):
                session.delete(row)
        partners = select(Activity).where(Activity.transfer_pair_id.in_(ids))
        for partner in session.scalars(partners):
            partner.transfer_pair_id = None
    session.flush()
    for row in activities:
        session.delete(row)


def _snapshots(
    session: Session,
    statement: Statement,
    account_ids: dict[str, int],
    security_ids: dict[str, int],
) -> int:
    days = {(account_ids[p.account_ref], p.date) for p in statement.positions}
    existing = {
        (row.account_id, row.security_id, row.date): row
        for row in session.scalars(
            select(HoldingSnapshot).where(HoldingSnapshot.origin == statement.source)
        )
        if (row.account_id, row.date) in days
    }
    for position in statement.positions:
        account_id = account_ids[position.account_ref]
        security_id = security_ids[position.security_ref] if position.security_ref else None
        row = existing.pop((account_id, security_id, position.date), None)
        if row is None:
            session.add(
                HoldingSnapshot(
                    account_id=account_id,
                    security_id=security_id,
                    date=position.date,
                    quantity=position.units,
                    cost_basis=position.cost_basis,
                    origin=statement.source,
                )
            )
        else:
            _refresh(
                row, quantity=position.units, cost_basis=position.cost_basis, market_value=None
            )
    if statement.coverage.kind == "full":
        for row in existing.values():
            session.delete(row)
    return len(statement.positions)


def _store(session: Session, statement: Statement, read_at: datetime, summary: _Summary) -> None:
    accounts = _accounts(session, statement, summary.accounts)
    securities = _securities(session, statement, summary.securities)
    account_ids = {ref: row.id for ref, row in accounts.items()}
    security_ids = {ref: row.id for ref, row in securities.items()}
    _position_methods(session, statement, account_ids, security_ids)
    _prices(session, statement, security_ids, read_at, summary.prices)

    for problem in statement.problems:
        if problem.code == "lots missing a date, units or cost":
            summary.lots.skipped += problem.count
        else:
            summary.warnings.append(f"{problem.code} ({problem.count})")
    category_ids = _categories(session, statement)
    activities, removed_activities = _activities(
        session, statement, account_ids, security_ids, category_ids, summary.activities
    )
    summary.lot_assignments_dropped = _activity_links(session, statement, activities)
    removed_lots = _lots(session, statement, account_ids, security_ids, summary.lots)
    session.flush()
    _remove_activities(session, removed_activities)
    for lot in removed_lots:
        session.delete(lot)
    summary.activities.removed = len(removed_activities)
    summary.lots.removed = len(removed_lots)
    summary.snapshots = _snapshots(session, statement, account_ids, security_ids)


def record_failed_run(
    session: Session,
    *,
    source: str,
    file_label: str,
    started_at: datetime,
    error: Exception,
) -> ImportRun:
    run = ImportRun(
        source=source,
        file_label=file_label,
        started_at=started_at,
        finished_at=utcnow(),
        status="failed",
        added=0,
        changed=0,
        removed=0,
        summary=json.dumps({"error": type(error).__name__}),
    )
    session.add(run)
    session.flush()
    return run


def add_statement_numbers(statement: Statement, denylist: Path | None) -> int:
    if denylist is None:
        return 0
    return add_account_numbers(denylist, [account.account_number for account in statement.accounts])


def commit(
    session: Session,
    plan: ImportPlan,
    *,
    file_label: str,
    started_at: datetime,
    fetched_at: datetime | None = None,
    denylist_added: int = 0,
) -> ImportRun:
    """Apply the Statement without taking ownership of the caller's transaction."""
    statement = plan.statement
    summary = _Summary(denylist_added=denylist_added)
    try:
        with session.begin_nested():
            run = ImportRun(
                source=statement.source,
                file_label=file_label,
                started_at=started_at,
                status="running",
            )
            session.add(run)
            session.flush()
            log = _ChangeLog()
            with log.capture(session):
                _store(
                    session,
                    statement,
                    fetched_at if fetched_at is not None else started_at,
                    summary,
                )
                session.flush()
            session.add_all(log.entries(run.id))
            run.status = "ok"
            run.finished_at = utcnow()
            run.added = summary.activities.added + summary.lots.added
            run.changed = summary.activities.changed + summary.lots.changed
            run.removed = summary.activities.removed + summary.lots.removed
            run.summary = json.dumps(asdict(summary))
            run.undoable = True
            session.flush()
    except Exception as error:
        return record_failed_run(
            session,
            source=statement.source,
            file_label=file_label,
            started_at=started_at,
            error=error,
        )
    return run
