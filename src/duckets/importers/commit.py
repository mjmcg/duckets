"""Apply a Statement in a savepoint and record the changes for Undo."""

import json
from collections import defaultdict
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, replace
from datetime import date, datetime
from decimal import Decimal
from itertools import batched, chain
from pathlib import Path

from sqlalchemy import Table, event, func, inspect, or_, select
from sqlalchemy.orm import Session

from duckets.db.base import Base, utcnow
from duckets.importers.denylist import add_account_numbers
from duckets.models.household import Account, AccountSource, Bucket, Institution, SourceBalance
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
    SourceCategory,
    SourceTransaction,
)
from duckets.services.categories import linked_tag_ids, nocase_name_keys

from .quicken.statement import _add_exact
from .resolve import (
    Choices,
    ImportPlan,
    _account_values,
    _category_links,
    _category_steps,
    _security_values,
    _source_rows,
    _transaction_values,
)
from .statement import Statement, StatementLine, StatementTransaction

_ZERO = Decimal(0)
_BATCH_SIZE = 400
_LOGGED_TABLES = frozenset({
    "institution", "account", "account_source", "security", "position_method", "price",
    "category", "tag", "activity", "activity_line", "activity_tag", "lot_assignment", "lot",
    "holding_snapshot", "source_transaction", "source_category", "source_tag", "source_balance",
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
class _Records:
    kept_edited: int = 0
    held: int = 0
    ignored: int = 0
    imported_again: int = 0


@dataclass
class _Summary:
    accounts: _Upserts = field(default_factory=_Upserts)
    securities: _Upserts = field(default_factory=_Upserts)
    prices: _Upserts = field(default_factory=_Upserts)
    activities: _Removals = field(default_factory=_Removals)
    records: _Records = field(default_factory=_Records)
    lots: _Lots = field(default_factory=_Lots)
    lot_assignments_dropped: int = 0
    snapshots: int = 0
    denylist_added: int = 0
    warnings: list[str] = field(default_factory=list)


def _row_dict(row: dict) -> str:
    return json.dumps(row, sort_keys=True, default=str)


def source_values(draft: StatementTransaction) -> dict:
    """Serialize a statement transaction without losing decimal scale or source references."""
    values = asdict(draft)
    del values["ref"], values["account_ref"]
    values["lines"] = sorted(values["lines"], key=lambda line: line["sequence"])
    return json.loads(_row_dict(values))


_DECIMAL_FIELDS = ("amount", "fee", "quantity", "unit_price")


def _decimal(value: str | None) -> Decimal | None:
    return None if value is None else Decimal(value)


def _lot_units_by_ref(assignments: Sequence[Sequence[str]]) -> dict[str, Decimal]:
    quantities: dict[str, Decimal] = {}
    for ref, units in assignments:
        quantities[ref] = _add_exact(quantities.get(ref, _ZERO), Decimal(units))
    return quantities


def _source_draft(record: SourceTransaction) -> StatementTransaction:
    values = json.loads(record.values)
    for key in _DECIMAL_FIELDS:
        values[key] = _decimal(values[key])
    for key in ("date", "acquired"):
        if values[key] is not None:
            values[key] = date.fromisoformat(values[key])
    values["lot_assignments"] = tuple(
        (ref, Decimal(units)) for ref, units in values["lot_assignments"]
    )
    values["lines"] = tuple(
        StatementLine(**(line | {"amount": _decimal(line["amount"])})) for line in values["lines"]
    )
    values["tags"] = tuple(values["tags"])
    return StatementTransaction(ref=record.source_ref, account_ref=record.account_ref, **values)


def merge_window_values(stored: dict, incoming: dict, *, session: Session | None = None) -> dict:
    lines = {line["sequence"]: line for line in (*stored["lines"], *incoming["lines"])}
    spellings = (*stored["tags"], *incoming["tags"])
    tags = {}
    if spellings:
        if session is None:
            raise TypeError("A database session is required to merge source tags.")
        name_keys = nocase_name_keys(session, spellings)
        tags = {name_keys[tag]: tag for tag in spellings}
    incoming_lots: dict[str, list] = defaultdict(list)
    for pair in incoming["lot_assignments"]:
        incoming_lots[pair[0]].append(pair)
    lots = []
    replaced = set()
    for pair in stored["lot_assignments"]:
        ref = pair[0]
        if ref not in incoming_lots:
            lots.append(pair)
        elif ref not in replaced:
            lots.extend(incoming_lots[ref])
            replaced.add(ref)
    lots.extend(pair for pair in incoming["lot_assignments"] if pair[0] not in replaced)
    return incoming | {
        "lines": [lines[seq] for seq in sorted(lines)],
        "tags": [tags[name] for name in sorted(tags)],
        "transfer_ref": (
            stored["transfer_ref"] if incoming["transfer_ref"] is None else incoming["transfer_ref"]
        ),
        "lot_assignments": lots,
    }


def _source_changed(session: Session, before: dict, values: dict) -> bool:
    for key in values.keys() - {"tags", "lines", "lot_assignments"}:
        if key in _DECIMAL_FIELDS:
            if _decimal(before[key]) != _decimal(values[key]):
                return True
        elif before[key] != values[key]:
            return True

    def lines(raw):
        return {
            ln["sequence"]: (ln["category_ref"], _decimal(ln["amount"]), ln["is_transfer"])
            for ln in raw
        }

    if lines(before["lines"]) != lines(values["lines"]):
        return True
    old_tags, new_tags = set(before["tags"]), set(values["tags"])
    if old_tags == new_tags:
        return False
    name_keys = nocase_name_keys(session, old_tags | new_tags)
    return {name_keys[tag] for tag in old_tags} != {name_keys[tag] for tag in new_tags}


def _source_records(session: Session, source: str) -> dict[str, SourceTransaction]:
    return {
        row.source_ref: row
        for row in session.scalars(
            select(SourceTransaction).where(SourceTransaction.source == source)
        )
    }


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
        deleted_rows = session.deleted
        for row in (*session.dirty, *deleted_rows):
            state = inspect(row)
            table = state.mapper.local_table
            deleted = row in deleted_rows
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

    def entries(self, session: Session, run_id: int):
        from .undo import _logged_key, _matching_rows, _taxonomy_columns

        logged_ids: dict[str, dict[tuple, str]] = defaultdict(dict)
        for (table, key), (before, exists) in self._rows.items():
            action = "add" if before is None else "change"
            if (
                exists
                and (action == "add" or _taxonomy_columns(table, action))
                and Base.metadata.tables[table].primary_key.columns.keys() == ["id"]
            ):
                logged_ids[table][(json.loads(key)["id"],)] = action
        logged_keys = {}
        for name, ids in logged_ids.items():
            table = Base.metadata.tables[name]
            for row in _matching_rows(session, table, ("id",), ids):
                identity = (row["id"],)
                logged_keys[_row_key(table, identity)] = _logged_key(table, row, ids[identity])
        for (table, key), (before, exists) in self._rows.items():
            if before is None and not exists:
                continue
            action = ("add" if before is None else "change") if exists else "remove"
            yield ImportChange(
                import_run_id=run_id,
                table=table,
                row_key=key,
                action=action,
                before=before,
                added_key=logged_keys.get((table, key)),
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


def _source_balances(session: Session, statement: Statement, accounts: dict[str, Account]) -> None:
    for record in statement.accounts:
        if record.balance is None or record.balance_date is None:
            continue
        key = {
            "account_id": accounts[record.ref].id,
            "source": statement.source,
            "date": record.balance_date,
        }
        row = session.scalar(select(SourceBalance).filter_by(**key))
        if row is None:
            session.add(SourceBalance(**key, balance=record.balance))
        else:
            row.balance = record.balance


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


def _categories(
    session: Session, statement: Statement
) -> tuple[dict[str, int | None], dict[str, int | None]]:
    links = _category_links(session, statement.source)
    original_ids = {ref: row.category_id for ref, row in links.items()}
    ids = original_ids.copy()
    inserted: dict[int | None, int] = {}
    for step in _category_steps(session, statement, links):
        record = step.record
        link = links.get(record.ref)
        parent_id = inserted.get(step.parent_id, step.parent_id)
        if step.write == "add":
            category = Category(name=record.name, parent_id=parent_id)
            session.add(category)
            session.flush()
            inserted[step.category_id] = category.id
        elif step.write == "change":
            category = session.get(Category, inserted.get(step.category_id, step.category_id))
            if category is None:
                raise RuntimeError("Projected category is missing.")
            category.name, category.parent_id = record.name, parent_id
        ids[record.ref] = inserted.get(step.category_id, step.category_id)
        if link is None:
            session.add(
                SourceCategory(
                    source=statement.source,
                    source_ref=record.ref,
                    name=record.name,
                    parent_ref=record.parent_ref,
                    category_id=ids[record.ref],
                )
            )
        else:
            link.name, link.parent_ref, link.category_id = (
                record.name,
                record.parent_ref,
                ids[record.ref],
            )
        session.flush()
    return ids, {ref: id_ for ref, id_ in ids.items() if original_ids.get(ref) != id_}


def _metadata_rows(session: Session, source: str):
    lines_by_activity: dict[int, dict[int, ActivityLine]] = defaultdict(dict)
    for line in session.scalars(
        select(ActivityLine).join(Activity).where(Activity.source == source)
    ):
        lines_by_activity[line.activity_id][line.sequence] = line
    tags_by_activity: dict[int, dict[int, ActivityTag]] = defaultdict(dict)
    for link in session.scalars(
        select(ActivityTag).join(Activity).where(Activity.source == source)
    ):
        tags_by_activity[link.activity_id][link.tag_id] = link
    return lines_by_activity, tags_by_activity


def _activity_metadata(
    session: Session,
    source: str,
    drafts: tuple[StatementTransaction, ...],
    activities: dict[str, Activity],
    category_ids: dict[str, int | None],
) -> set[str]:
    edited = {draft.ref: set(json.loads(activities[draft.ref].edited_fields)) for draft in drafts}
    tags = linked_tag_ids(
        session,
        source,
        (name for draft in drafts if "tags" not in edited[draft.ref] for name in draft.tags),
        create=True,
    )
    lines_by_activity, tags_by_activity = _metadata_rows(session, source)
    changed = set()
    for draft in drafts:
        activity_id = activities[draft.ref].id
        if "lines" not in edited[draft.ref]:
            values = [
                (ln.sequence, category_ids.get(ln.category_ref), ln.amount, ln.is_transfer)
                for ln in draft.lines
            ]
            if [
                _line_fields(ln) for _, ln in sorted(lines_by_activity[activity_id].items())
            ] != sorted(values):
                changed.add(draft.ref)
            _write_lines(
                session,
                activity_id,
                lines_by_activity[activity_id],
                values,
                full=True,
            )
        if "tags" not in edited[draft.ref]:
            desired = {id_ for name in draft.tags if (id_ := tags[name]) is not None}
            if tags_by_activity[activity_id].keys() != desired:
                changed.add(draft.ref)
            _write_tags(
                session,
                activity_id,
                tags_by_activity[activity_id],
                desired,
            )
    return changed


def _line_fields(line: ActivityLine) -> tuple[int, int | None, Decimal | None, bool]:
    return line.sequence, line.category_id, line.amount, line.is_transfer


def _relinked_lines(
    record: SourceTransaction,
    lines: Mapping[int, ActivityLine],
    recategorized: Mapping[str, int | None],
) -> Iterator[tuple[ActivityLine, int | None]]:
    for source_line in json.loads(record.values)["lines"]:
        ref = source_line["category_ref"]
        row = lines.get(source_line["sequence"])
        if ref in recategorized and row is not None and row.category_id != recategorized[ref]:
            yield row, recategorized[ref]


def _recategorize_absent_lines(
    session: Session,
    records: Sequence[SourceTransaction],
    recategorized: Mapping[str, int | None],
) -> int:
    lines: dict[int, dict[int, ActivityLine]] = defaultdict(dict)
    for ids in batched((record.activity_id for record in records), _BATCH_SIZE):
        for row in session.scalars(select(ActivityLine).where(ActivityLine.activity_id.in_(ids))):
            lines[row.activity_id][row.sequence] = row
    changed = 0
    for record in records:
        updates = list(_relinked_lines(record, lines[record.activity_id], recategorized))
        for row, category_id in updates:
            row.category_id = category_id
        changed += bool(updates)
    return changed


def _write_lines(
    session: Session,
    activity_id: int,
    existing: dict[int, ActivityLine],
    values: Sequence[tuple[int, int | None, Decimal | None, bool]],
    *,
    full: bool,
) -> None:
    for sequence, category_id, amount, is_transfer in values:
        fields = {"category_id": category_id, "amount": amount, "is_transfer": is_transfer}
        row = existing.pop(sequence, None)
        if row is None:
            session.add(ActivityLine(activity_id=activity_id, sequence=sequence, **fields))
        else:
            _refresh(row, **fields)
    if full:
        for row in existing.values():
            session.delete(row)


def _write_tags(
    session: Session,
    activity_id: int,
    existing: Mapping[int, ActivityTag],
    desired: set[int],
) -> None:
    for tag_id in sorted(desired - existing.keys()):
        session.add(ActivityTag(activity_id=activity_id, tag_id=tag_id))
    for tag_id in existing.keys() - desired:
        session.delete(existing[tag_id])


def _activities(
    session: Session,
    statement: Statement,
    account_ids: dict[str, int],
    security_ids: dict[str, int],
    category_ids: dict[str, int | None],
    recategorized: dict[str, int | None],
    counts: _Removals,
    choices: Choices,
    record_counts: _Records,
) -> tuple[int, list[Activity]]:
    full = statement.coverage.kind == "full"
    existing = _source_records(session, statement.source)
    linked = {
        ref: row
        for ref, row in session.execute(
            select(SourceTransaction.source_ref, Activity)
            .join(Activity, SourceTransaction.activity_id == Activity.id)
            .where(SourceTransaction.source == statement.source)
        )
    }
    activities: dict[str, Activity] = {}
    new_links: list[tuple[SourceTransaction, Activity]] = []
    imported_again: dict[str, Activity] = {}
    restored_drafts: dict[str, StatementTransaction] = {}
    window_records: list[tuple[SourceTransaction, StatementTransaction]] = []
    lot_records: dict[str, dict[str, Decimal]] = {}
    refreshed_lots: set[str] = set()
    metadata_records: dict[str, SourceTransaction] = {}
    source_changes: set[str] = set()
    added: set[str] = set()
    for draft in statement.transactions:
        previous = existing.pop(draft.ref, None)
        values = source_values(draft)
        if previous is None:
            lot_records[draft.ref] = _lot_units_by_ref(values["lot_assignments"])
            record = SourceTransaction(
                source=statement.source,
                source_ref=draft.ref,
                account_ref=draft.account_ref,
                values=_row_dict(values),
                state="linked",
            )
        else:
            record = previous
            before = json.loads(record.values)
            if not full:
                values = merge_window_values(before, values, session=session)
            lot_units = lot_records[draft.ref] = _lot_units_by_ref(values["lot_assignments"])
            changed = record.account_ref != draft.account_ref or _source_changed(
                session, before, values
            )
            if changed:
                record.account_ref = draft.account_ref
            lots_changed = list(_lot_units_by_ref(before["lot_assignments"]).items()) != list(
                lot_units.items()
            )
            if changed or lots_changed:
                record.values = _row_dict(values)
                if before["lot_assignments"] != values["lot_assignments"]:
                    refreshed_lots.add(draft.ref)
            if record.state == "ignored":
                continue
            if record.state == "linked":
                row = linked[draft.ref]
                edited = set(json.loads(row.edited_fields))
                fields = _transaction_values(draft, account_ids, security_ids)
                _refresh(row, **{key: value for key, value in fields.items() if key not in edited})
                if changed:
                    source_changes.add(draft.ref)
                activities[draft.ref] = row
                metadata_records[draft.ref] = record
                if not full and (
                    values["lot_assignments"]
                    or (draft.transfer_ref is None and values["transfer_ref"] is not None)
                ):
                    window_records.append((record, draft))
                continue
            answer = choices.exceptions.get(record.id)
            if answer != "import":
                if answer == "ignore":
                    record.state = "ignored"
                    record_counts.ignored += 1
                else:
                    record.state = "held"
                    record_counts.held += 1
                continue
            record_counts.imported_again += 1

        if previous is not None:
            draft = _source_draft(record)
            restored_drafts[draft.ref] = draft
        row = Activity(
            source=statement.source,
            source_ref=draft.ref,
            **_transaction_values(draft, account_ids, security_ids),
        )
        session.add(row)
        new_links.append((record, row))
        activities[draft.ref] = row
        metadata_records[draft.ref] = record
        added.add(draft.ref)
        counts.added += 1
        if previous is not None:
            imported_again[draft.ref] = row

    session.flush()
    for record, row in new_links:
        record.state = "linked"
        record.activity_id = row.id
        session.add(record)
    if restored_drafts:
        statement = replace(
            statement,
            transactions=tuple(restored_drafts.get(d.ref, d) for d in statement.transactions),
        )
    metadata_drafts = tuple(
        draft if full else _source_draft(metadata_records[draft.ref])
        for draft in statement.transactions
        if draft.ref in activities
    )
    metadata_changes = _activity_metadata(
        session, statement.source, metadata_drafts, activities, category_ids
    )
    counts.changed += len((source_changes | metadata_changes) - added)
    removed = []
    if full:
        for ref, record in existing.items():
            if record.state == "linked":
                row = linked[ref]
                if json.loads(row.edited_fields):
                    record_counts.kept_edited += 1
                    activities[ref] = row
                else:
                    session.delete(record)
                    removed.append(row)
    else:
        activities = linked | activities

    if recategorized:
        counts.changed += _recategorize_absent_lines(
            session,
            [
                record
                for ref, record in existing.items()
                if record.state == "linked"
                and ref in activities
                and "lines" not in json.loads(activities[ref].edited_fields)
            ],
            recategorized,
        )

    backlinks: dict[str, Activity] = {}
    restored_lots: dict[str, dict[int, Decimal]] = defaultdict(dict)
    if imported_again or removed:
        absent = ((record, None) for record in existing.values())
        for record, draft in chain(absent, window_records):
            ref = record.source_ref
            if record.state != "linked" or ref not in activities:
                continue
            values = json.loads(record.values)
            if draft is None or draft.transfer_ref is None:
                partner_ref = values["transfer_ref"]
                partner = imported_again.get(partner_ref)
                if partner is not None and restored_drafts[partner_ref].transfer_ref == ref:
                    backlinks[ref] = partner
            if draft is None:
                lot_records[ref] = _lot_units_by_ref(values["lot_assignments"])
            draft_lots = {ref for ref, _ in draft.lot_assignments} if draft is not None else set()
            for purchase_ref, units in lot_records[ref].items():
                if purchase_ref in draft_lots:
                    continue
                purchase = imported_again.get(purchase_ref)
                if purchase is not None:
                    restored_lots[ref][purchase.id] = units
    _activity_links(session, statement, activities, backlinks)
    dropped = _lot_assignments(
        session, statement, activities, lot_records, refreshed_lots, restored_lots
    )
    return dropped, removed


def _activity_links(
    session: Session,
    statement: Statement,
    activities: dict[str, Activity],
    backlinks: dict[str, Activity],
) -> None:
    full = statement.coverage.kind == "full"
    unlinked = (
        set()
        if full
        else set(
            session.scalars(
                select(SourceTransaction.source_ref).where(
                    SourceTransaction.source == statement.source,
                    SourceTransaction.activity_id.is_(None),
                )
            )
        )
    )
    transfers = {
        activities[ref].id: (activities[ref], partner.id) for ref, partner in backlinks.items()
    }
    for draft in statement.transactions:
        row = activities.get(draft.ref)
        if row is None:
            continue
        partner = activities.get(draft.transfer_ref) if draft.transfer_ref is not None else None
        if partner is not None or full or draft.transfer_ref in unlinked:
            transfers[row.id] = (row, partner.id if partner is not None else None)
    by_id = {row.id: row for row in activities.values()}
    for row, partner_id in transfers.values():
        old_id = row.transfer_pair_id
        if old_id != partner_id and old_id not in transfers:
            old = by_id.get(old_id)
            if old is not None and old.transfer_pair_id == row.id:
                old.transfer_pair_id = None
        row.transfer_pair_id = partner_id


def _lot_assignments(
    session: Session,
    statement: Statement,
    activities: dict[str, Activity],
    lot_records: dict[str, dict[str, Decimal]],
    refreshed_lots: set[str],
    restored_lots: dict[str, dict[int, Decimal]],
) -> int:
    assignments: dict[int, dict[int, LotAssignment]] = defaultdict(dict)
    for assignment in session.scalars(
        select(LotAssignment)
        .join(Activity, Activity.id == LotAssignment.activity_id)
        .where(Activity.source == statement.source)
        .order_by(LotAssignment.id)
    ):
        assignments[assignment.activity_id][assignment.lot_activity_id] = assignment
    activity_ids = {row.id for row in activities.values()}
    drafts = {draft.ref: draft for draft in statement.transactions}
    dropped = 0
    additions = []
    reordered = False
    for ref, lot_units in lot_records.items():
        sale = activities.get(ref)
        if sale is None:
            continue
        existing = assignments.get(sale.id, {})
        draft = drafts.get(ref)
        quantities = (
            {}
            if draft is not None and statement.coverage.kind == "full"
            else {
                purchase_id: row.quantity
                for purchase_id, row in existing.items()
                if purchase_id in activity_ids
            }
        )
        quantities.update(restored_lots.get(ref, {}))
        if draft is not None:
            incoming: dict[int, Decimal] = {}
            for purchase_ref, units in draft.lot_assignments:
                purchase = activities.get(purchase_ref)
                if purchase is None:
                    dropped += 1
                else:
                    incoming[purchase.id] = _add_exact(incoming.get(purchase.id, _ZERO), units)
            quantities.update(incoming)
        if ref not in refreshed_lots and quantities == {
            purchase_id: row.quantity for purchase_id, row in existing.items()
        }:
            continue
        ordered_ids = [
            purchase.id
            for purchase_ref in lot_units
            if (purchase := activities.get(purchase_ref)) is not None and purchase.id in quantities
        ]
        named_ids = set(ordered_ids)
        ordered_ids.extend(
            purchase_id for purchase_id in quantities if purchase_id not in named_ids
        )
        append_order = [purchase_id for purchase_id in existing if purchase_id in quantities] + [
            purchase_id for purchase_id in ordered_ids if purchase_id not in existing
        ]
        if append_order != ordered_ids:
            reordered = True
            for row in existing.values():
                session.delete(row)
            existing = {}
        for purchase_id, row in existing.items():
            if purchase_id in quantities:
                _refresh(row, quantity=quantities[purchase_id])
            else:
                session.delete(row)
        additions.extend(
            LotAssignment(activity_id=sale.id, lot_activity_id=pid, quantity=quantities[pid])
            for pid in ordered_ids
            if pid not in existing
        )
    if reordered:
        # A reinsert must not reuse a deleted id: Undo logs by primary key.
        max_id = session.connection().scalar(select(func.max(LotAssignment.id))) or 0
        session.flush()
        for id_, assignment in enumerate(additions, start=max_id + 1):
            assignment.id = id_
    session.add_all(additions)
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


def _store(session: Session, plan: ImportPlan, read_at: datetime, summary: _Summary) -> None:
    statement = plan.statement
    accounts = _accounts(session, statement, summary.accounts)
    _source_balances(session, statement, accounts)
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
    category_ids, recategorized = _categories(session, statement)
    summary.lot_assignments_dropped, removed_activities = _activities(
        session,
        statement,
        account_ids,
        security_ids,
        category_ids,
        recategorized,
        summary.activities,
        plan.choices,
        summary.records,
    )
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
                    plan,
                    fetched_at if fetched_at is not None else started_at,
                    summary,
                )
                session.flush()
            session.add_all(log.entries(session, run.id))
            run.status = "ok"
            run.finished_at = utcnow()
            run.added = summary.activities.added + summary.lots.added
            run.changed = summary.activities.changed + summary.lots.changed
            run.removed = summary.activities.removed + summary.lots.removed
            summary_values = asdict(summary)
            if not any(summary_values["records"].values()):
                del summary_values["records"]
            run.summary = json.dumps(summary_values)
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
