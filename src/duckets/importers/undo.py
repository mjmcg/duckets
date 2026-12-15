"""Replay an import's log without committing or running the engine."""

import json
import logging
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from datetime import date, datetime
from decimal import Decimal
from itertools import batched

from sqlalchemy import (
    Date,
    Integer,
    Table,
    UniqueConstraint,
    and_,
    column,
    func,
    or_,
    select,
    tuple_,
    values,
)
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session, aliased
from sqlalchemy.sql import ColumnElement, visitors
from sqlalchemy.sql.elements import ColumnClause

from duckets.db.base import Base
from duckets.db.types import Money, Quantity, UtcDateTime
from duckets.models.portfolio import Activity, ActivityLine, ImportChange, ImportRun

from .commit import _LOGGED_TABLES

log = logging.getLogger(__name__)


class UndoBlocked(Exception):
    def __init__(self, later_run_id: int) -> None:
        self.later_run_id = later_run_id
        super().__init__(later_run_id)


class NotUndoable(Exception):
    pass


class ImportNotFound(NotUndoable):
    pass


class UndoConflicts(Exception):
    pass


class UndoFailed(Exception):
    pass


def _later_overlapping_run(session: Session, import_run_id: int) -> int | None:
    later = aliased(ImportChange)
    return session.scalar(
        select(later.import_run_id)
        .join(ImportRun, ImportRun.id == later.import_run_id)
        .join(
            ImportChange,
            and_(ImportChange.table == later.table, ImportChange.row_key == later.row_key),
        )
        .where(
            ImportChange.import_run_id == import_run_id,
            later.import_run_id > import_run_id,
            ImportRun.status != "undone",
        )
        .order_by(later.import_run_id.desc())
        .limit(1)
    )


def _added_ids(entries: Iterable[ImportChange]) -> dict[str, list[int]]:
    removed_ids: dict[str, list[int]] = defaultdict(list)
    for entry in entries:
        if entry.action == "add" and entry.table in {"account", "security", "activity"}:
            removed_ids[entry.table].append(json.loads(entry.row_key)["id"])
    return removed_ids


def _derived_filters(removed_ids: dict[str, list[int]]):
    tables = Base.metadata.tables
    filters = {
        tables["account_valuation"]: None,
        tables["engine_diagnostic"]: None,
        tables["lot"]: tables["lot"].c.origin == "engine",
        tables["holding_snapshot"]: tables["holding_snapshot"].c.origin == "engine",
    }
    if removed_ids.get("account") or removed_ids.get("security"):
        table = tables["reconciliation_row"]
        filters[table] = or_(
            table.c.account_id.in_(removed_ids["account"]),
            table.c.security_id.in_(removed_ids["security"]),
        )
    if removed_ids.get("security"):
        table = tables["price"]
        filters[table] = and_(
            table.c.security_id.in_(removed_ids["security"]), table.c.provider != "quicken"
        )
    if removed_ids.get("activity"):
        for name in ("activity_line", "activity_tag"):
            table = tables[name]
            filters[table] = table.c.activity_id.in_(removed_ids["activity"])
    return filters


def _restored_values(table: Table, raw: str) -> dict:
    before = json.loads(raw)
    for col in table.columns:
        value = before[col.name]
        if value is None:
            continue
        if isinstance(col.type, (Money, Quantity)):
            before[col.name] = Decimal(value)
        elif isinstance(col.type, UtcDateTime):
            before[col.name] = datetime.fromisoformat(value)
        elif isinstance(col.type, Date):
            before[col.name] = date.fromisoformat(value)
    return before


def _values(row: Mapping, names: Sequence[str]) -> tuple:
    return tuple(row[name] for name in names)


def _matching_rows(
    session: Session, table: Table, names: Sequence[str], keys: Iterable[tuple], skip=None
):
    columns = [table.c[name] for name in names]
    for batch in batched(keys, max(1, 400 // len(columns))):
        condition = (
            columns[0].in_([key[0] for key in batch])
            if len(columns) == 1
            else tuple_(*columns).in_(batch)
        )
        query = select(table).where(condition)
        if skip is not None:
            query = query.where(~skip)
        yield from session.execute(query).mappings()


def _log_key(table: Table, row: Mapping) -> tuple[str, str]:
    return table.name, json.dumps({c.name: row[c.name] for c in table.primary_key}, sort_keys=True)


def _key_for_reference(table: Table, names: Sequence[str], key: tuple) -> tuple[str, str] | None:
    if set(names) == set(table.primary_key.columns.keys()):
        return _log_key(table, dict(zip(names, key, strict=True)))
    return None


def _broken_references(session: Session, projected, derived) -> set[tuple[str, str] | None]:
    """Check current and restored references against the projected state after Undo."""
    broken: set[tuple[str, str] | None] = set()
    for child in Base.metadata.tables.values():
        if child in derived and derived[child] is None:
            continue
        child_pk = child.primary_key.columns.keys()
        child_changes = projected.get(child, {})
        for constraint in child.foreign_key_constraints:
            parent = constraint.referred_table
            parent_changes = projected.get(parent, {})
            if not child_changes and not parent_changes:
                continue
            local = [fk.parent.name for fk in constraint.elements]
            remote = [fk.column.name for fk in constraint.elements]
            parent_pk = parent.primary_key.columns.keys()
            restored_keys = {
                _values(row, remote) for row in parent_changes.values() if row is not None
            }
            if parent_changes:
                deleted_keys = {
                    _values(row, remote)
                    for row in _matching_rows(
                        session,
                        parent,
                        parent_pk,
                        (key for key, row in parent_changes.items() if row is None),
                    )
                } - restored_keys
                for existing in _matching_rows(
                    session, child, local, deleted_keys, derived.get(child)
                ):
                    final = child_changes.get(_values(existing, child_pk), existing)
                    if final is not None and _values(final, local) in deleted_keys:
                        broken.add(_log_key(child, existing))
            needed = {
                _values(row, local) for row in child_changes.values() if row is not None
            } - restored_keys
            needed = {key for key in needed if None not in key}
            surviving = {
                _values(row, remote)
                for row in _matching_rows(session, parent, remote, needed, derived.get(parent))
                if _values(row, parent_pk) not in parent_changes
            }
            broken.update(_key_for_reference(parent, remote, key) for key in needed - surviving)
    return broken


type _Step = tuple[str, Table, tuple, dict | None]


def _unique_keys(table: Table):
    for constraint in table.constraints:
        if isinstance(constraint, UniqueConstraint):
            yield tuple(constraint.columns), None
    for index in table.indexes:
        if index.unique:
            yield tuple(index.expressions), index.dialect_options["sqlite"].get("where")


def _key_collisions(session: Session, table: Table, steps: list[_Step], criteria):
    pk = tuple(table.primary_key)
    pk_names = table.primary_key.columns.keys()
    order = {key: i for i, (_, _, key, _) in enumerate(steps)}

    def refers_to_column(element):
        return (
            isinstance(element, ColumnClause)
            and element.name in table.c
            and (element.table is table or element.is_literal)
        )

    for expressions, where in _unique_keys(table):
        names = {
            element.name
            for expr in (*expressions, where)
            if expr is not None
            for element in visitors.iterate(expr)
            if refers_to_column(element)
        }
        inputs = [col for col in table.c if col.name in names]
        restored = (
            (i, *(before[col.name] for col in inputs))
            for i, (_, _, _, before) in enumerate(steps)
            if before is not None
        )
        for batch in batched(restored, 400 // (1 + len(inputs))):
            candidates = (
                values(
                    column("replay_step", Integer), *(column(col.name, col.type) for col in inputs)
                )
                .data(list(batch))
                .cte("restore_candidates")
            )

            def bind_columns(expr: ColumnElement, columns) -> ColumnElement:
                return visitors.replacement_traverse(
                    expr, {}, lambda node: columns[node.name] if refers_to_column(node) else None
                )

            # SQL compares the keys using the index expressions, collation, and NULL semantics.
            on = and_(
                *(
                    bind_columns(expr, table.c) == bind_columns(expr, candidates.c)
                    for expr in expressions
                )
            )
            query = select(candidates.c.replay_step, *pk).select_from(table.join(candidates, on))
            if where is not None:
                query = query.where(bind_columns(where, table.c), bind_columns(where, candidates.c))
            if criteria is not None:
                query = query.where(~criteria)
            for i, *owner in session.execute(query):
                owner_key = tuple(owner)
                # An earlier replay step has already vacated that key. The before-images
                # themselves came from the same valid pre-import state.
                if owner_key != steps[i][2] and order.get(owner_key, len(steps)) > i:
                    yield _log_key(table, dict(zip(pk_names, owner_key, strict=True)))


def _row_conflicts(session: Session, steps: list[_Step], derived) -> set[tuple[str, str]]:
    by_table: dict[Table, list[_Step]] = defaultdict(list)
    for step in steps:
        by_table[step[1]].append(step)
    conflicts = set()
    for table, table_steps in by_table.items():
        pk_names = table.primary_key.columns.keys()
        restores = [(action, key) for action, _, key, before in table_steps if before is not None]
        if not restores or (table in derived and derived[table] is None):
            continue
        criteria = derived.get(table)
        occupied = {
            _values(row, pk_names)
            for row in _matching_rows(
                session, table, pk_names, (key for _, key in restores), criteria
            )
        }
        conflicts.update(
            _log_key(table, dict(zip(pk_names, key, strict=True)))
            for action, key in restores
            if (action == "remove" and key in occupied)
            or (action == "change" and key not in occupied)
        )
        conflicts.update(_key_collisions(session, table, table_steps, criteria))
    return conflicts


def _newest_related_run(session: Session, run_id: int, keys: set[tuple[str, str] | None]) -> int:
    newest = 0
    for batch in batched((key for key in keys if key is not None), 200):
        match = session.scalar(
            select(func.max(ImportChange.import_run_id))
            .join(ImportRun, ImportRun.id == ImportChange.import_run_id)
            .where(
                ImportChange.import_run_id > run_id,
                ImportRun.status != "undone",
                tuple_(ImportChange.table, ImportChange.row_key).in_(batch),
            )
        )
        newest = max(newest, match or 0)
    return newest


def _entries(session: Session, run: ImportRun):
    return session.scalars(
        select(ImportChange)
        .where(ImportChange.import_run_id == run.id)
        .order_by(ImportChange.id.desc())
    ).all()


def _undo_steps(session: Session, run: ImportRun):
    if run.status != "ok" or not run.undoable:
        raise NotUndoable()
    entries = _entries(session, run)
    removed_ids = _added_ids(entries)
    derived = _derived_filters(removed_ids)
    activity_table = Activity.__table__
    edited = {
        row["id"]: row
        for row in session.execute(
            select(activity_table).where(activity_table.c.edited_fields != "[]")
        ).mappings()
    }
    flags = {id_: set(json.loads(row["edited_fields"])) for id_, row in edited.items()}
    line_ids = (
        {
            id_: activity_id
            for id_, activity_id in session.execute(
                select(ActivityLine.id, ActivityLine.activity_id)
                .join(Activity)
                .where(Activity.edited_fields != "[]")
            )
        }
        if any("lines" in fields for fields in flags.values())
        else {}
    )
    deleted_activities = set(removed_ids.get("activity", ()))
    projected: dict[Table, dict[tuple, dict | None]] = defaultdict(dict)
    steps: list[_Step] = []
    for entry in entries:
        if entry.table not in _LOGGED_TABLES:
            raise RuntimeError("Unexpected import change table")
        table = Base.metadata.tables[entry.table]
        key_values = json.loads(entry.row_key)
        key = _values(key_values, table.primary_key.columns.keys())
        before = None if entry.before is None else _restored_values(table, entry.before)
        if entry.table == "activity" and entry.action == "change" and key[0] in edited:
            current = edited[key[0]]
            for name in flags[key[0]].intersection(table.c.keys()) | {"edited_fields"}:
                before[name] = current[name]
        elif entry.table in {"activity_line", "activity_tag"}:
            if entry.table == "activity_tag":
                edited_field, activity_id = "tags", key_values["activity_id"]
            else:
                edited_field = "lines"
                activity_id = before["activity_id"] if before is not None else line_ids.get(key[0])
            if activity_id not in deleted_activities and edited_field in flags.get(activity_id, ()):
                continue
        steps.append((entry.action, table, key, before))
        projected[table][key] = before
    broken = _broken_references(session, projected, derived)
    broken.update(_row_conflicts(session, steps, derived))
    later_run = max(
        _later_overlapping_run(session, run.id) or 0, _newest_related_run(session, run.id, broken)
    )
    if later_run:
        raise UndoBlocked(later_run)
    if broken:
        raise UndoConflicts()
    return steps, derived


def can_undo(session: Session, run: ImportRun) -> bool:
    try:
        _undo_steps(session, run)
    except (NotUndoable, UndoBlocked, UndoConflicts):
        return False
    return True


def edited_lost(session: Session, run: ImportRun) -> int:
    ids = _added_ids(_entries(session, run)).get("activity", ())
    return sum(
        session.scalar(
            select(func.count())
            .select_from(Activity)
            .where(Activity.id.in_(batch), Activity.edited_fields != "[]")
        )
        or 0
        for batch in batched(ids, 400)
    )


def undo_import(session: Session, import_run_id: int) -> ImportRun:
    """Undo an eligible import atomically in the caller's transaction."""
    run = session.get(ImportRun, import_run_id)
    if run is None:
        raise ImportNotFound()
    steps, derived = _undo_steps(session, run)
    connection = session.connection()
    deferred = connection.exec_driver_sql("PRAGMA defer_foreign_keys").scalar_one()
    try:
        with session.begin_nested():
            for table, criterion in derived.items():
                statement = table.delete()
                session.execute(statement.where(criterion) if criterion is not None else statement)
            # Reciprocal transfer links may be temporarily dangling during reverse replay.
            connection.exec_driver_sql("PRAGMA defer_foreign_keys=ON")
            for action, table, key, before in steps:
                predicate = [
                    column == value for column, value in zip(table.primary_key, key, strict=True)
                ]
                if action == "add":
                    session.execute(table.delete().where(*predicate))
                elif action == "remove":
                    session.execute(table.insert().values(before))
                else:
                    session.execute(table.update().where(*predicate).values(before))
            if connection.exec_driver_sql("PRAGMA foreign_key_check").first() is not None:
                raise UndoFailed()
            session.expire_all()
            run.status = "undone"
            session.flush()
    except (DBAPIError, UndoFailed) as error:
        log.warning("Undo replay failed: %s", type(error).__name__)
        raise UndoFailed() from None
    finally:
        if not deferred:
            connection.exec_driver_sql("PRAGMA defer_foreign_keys=OFF")
    return run
