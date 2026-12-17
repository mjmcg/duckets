"""Replay an import's log without committing or running the engine."""

import json
import logging
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from datetime import date, datetime
from decimal import Decimal
from itertools import batched, chain

from sqlalchemy import (
    Date,
    Integer,
    String,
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
from duckets.models.portfolio import Activity, ImportChange, ImportRun, SourceTransaction

from .commit import _LOGGED_TABLES, _row_dict, _source_draft
from .resolve import _transaction_values

log = logging.getLogger(__name__)

_FETCHED_PROVIDERS = ("yahoo", "finnhub")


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
            table.c.security_id.in_(removed_ids["security"]),
            table.c.provider.in_(_FETCHED_PROVIDERS),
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


def _unique_key_values(table: Table, row: Mapping) -> dict:
    return {
        element.name: row[element.name]
        for expressions, _ in _unique_keys(table)
        for expression in expressions
        for element in visitors.iterate(expression)
        if isinstance(element, ColumnClause) and element.name in table.c
    }


def _taxonomy_columns(table: str, action: str) -> tuple[str, ...]:
    if action in {"add", "change"}:
        if table == "source_category":
            return ("source", "source_ref", "category_id", "category_set_by_user")
        if table == "source_tag":
            return ("source", "name", "tag_id")
    if action == "add":
        if table == "category":
            return ("name", "parent_id")
        if table == "tag":
            return ("name",)
    return ()


def _logged_key(table: Table, row: Mapping, action: str) -> str:
    columns = _taxonomy_columns(table.name, action)
    return _row_dict(
        {name: row[name] for name in columns} if columns else _unique_key_values(table, row)
    )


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


def _entry_rows(session: Session, entries: Iterable[ImportChange]) -> dict:
    keys: dict[Table, list[tuple]] = defaultdict(list)
    for entry in entries:
        if entry.table not in _LOGGED_TABLES:
            raise RuntimeError("Unexpected import change table")
        table = Base.metadata.tables[entry.table]
        keys[table].append(_values(json.loads(entry.row_key), table.primary_key.columns.keys()))
    return {
        _log_key(table, row): row
        for table, table_keys in keys.items()
        for row in _matching_rows(session, table, table.primary_key.columns.keys(), table_keys)
    }


def _is_reused_add(entry: ImportChange, row: Mapping | None) -> bool:
    if (
        entry.action != "add"
        or row is None
        or entry.added_key is None
        or _taxonomy_columns(entry.table, entry.action)
    ):
        return False
    return _logged_key(Base.metadata.tables[entry.table], row, entry.action) != entry.added_key


def _projected_rows(session: Session, projected, table: Table, names: Sequence[str], keys: set):
    changes = projected.get(table, {})
    pk = table.primary_key.columns.keys()
    for row in _matching_rows(session, table, names, keys):
        if _values(row, pk) not in changes:
            yield row
    for row in changes.values():
        if row is not None and _values(row, names) in keys:
            yield row


def _projected_tag_ids(session: Session, projected, keys: set[tuple[str, str]]) -> dict:
    table = Base.metadata.tables["source_tag"]
    changes = projected.get(table, {})
    restored = [
        (row["source"], row["name"], row["tag_id"]) for row in changes.values() if row is not None
    ]
    result = {}
    for batch in batched(keys, 200):
        names = values(column("source", String), column("name", String)).data(list(batch)).cte()
        current = select(names.c.source, names.c.name, table.c.id, table.c.tag_id).join(
            table, (names.c.source == table.c.source) & (table.c.name == names.c.name)
        )
        for source, name, id_, tag_id in session.execute(current):
            if (id_,) not in changes:
                result[source, name] = tag_id
        for old in batched(restored, 100):
            links = (
                values(column("source", String), column("name", String), column("tag_id", Integer))
                .data(list(old))
                .cte()
            )
            query = select(names.c.source, names.c.name, links.c.tag_id).join(
                links,
                (names.c.source == links.c.source)
                & (links.c.name.collate("NOCASE") == names.c.name),
            )
            for source, name, tag_id in session.execute(query):
                result[source, name] = tag_id
    return result


def _cycle_members[K](parents: Mapping[K, K | None], restored: Iterable[K]) -> set[K]:
    checked: set[K] = set()
    members: set[K] = set()
    for start in restored:
        node: K | None = start
        path: dict[K, int] = {}
        while node is not None and node not in checked:
            if node in path:
                members.update(list(path)[path[node] :])
                break
            path[node] = len(path)
            node = parents.get(node)
        checked.update(path)
    return members


def _category_cycles(session: Session, projected) -> set[tuple[str, str]]:
    conflicts = set()
    for name, scope, ref, parent in (
        ("category", (), "id", "parent_id"),
        ("source_category", ("source",), "source_ref", "parent_ref"),
    ):
        table = Base.metadata.tables[name]
        changes = projected.get(table, {})
        restored = [row for row in changes.values() if row is not None]
        if not restored:
            continue
        columns = tuple(dict.fromkeys(("id", *scope, ref, parent)))
        query = select(*(table.c[col] for col in columns))
        if scope:
            query = query.where(table.c.source.in_(sorted({row["source"] for row in restored})))
        rows = (row for row in session.execute(query).mappings() if (row["id"],) not in changes)
        key_columns = (*scope, ref)
        keys = {}
        parents = {}
        for row in chain(rows, restored):
            key = _values(row, key_columns)
            keys[key] = row["id"]
            parents[key] = _values(row, (*scope, parent)) if row[parent] is not None else None
        conflicts.update(
            _log_key(table, {"id": keys[key]})
            for key in _cycle_members(parents, (_values(row, key_columns) for row in restored))
        )
    return conflicts


def _taxonomy_dependents(session: Session, projected, current_rows) -> dict[int, set[str]]:
    dependents: dict[int, set[str]] = defaultdict(set)
    for table_name, field, ref, target in (
        ("source_category", "lines", "source_ref", "category_id"),
        ("source_tag", "tags", "name", "tag_id"),
    ):
        table = Base.metadata.tables[table_name]
        changed = set()
        for (id_,), before in projected.get(table, {}).items():
            current = current_rows.get(_log_key(table, {"id": id_}))
            old_key = _values(before, ("source", ref, target)) if before is not None else None
            new_key = _values(current, ("source", ref, target)) if current is not None else None
            if old_key != new_key:
                changed.update(key[:2] for key in (old_key, new_key) if key is not None)
        for batch in batched(changed, 200):
            refs = values(column("source", String), column("ref", String)).data(list(batch)).cte()
            items = func.json_each(SourceTransaction.values, f"$.{field}").table_valued("value")
            value = (
                func.json_extract(items.c.value, "$.category_ref")
                if field == "lines"
                else items.c.value.collate("NOCASE")
            )
            matching = (
                select(1)
                .select_from(items.join(refs, value == refs.c.ref))
                .where(refs.c.source == SourceTransaction.source)
                .exists()
            )
            for id_ in session.scalars(
                select(SourceTransaction.activity_id).where(
                    SourceTransaction.state == "linked", matching
                )
            ):
                dependents[id_].add(field)
    return dependents


def _source_conflicts(session: Session, projected, current_rows) -> set[tuple[str, str]]:
    from duckets.services.transactions import EDITABLE_FIELDS

    tables = Base.metadata.tables

    def rows(name: str, columns: tuple, keys: set):
        return _projected_rows(session, projected, tables[name], columns, keys)

    keys = {key for key, row in projected.get(tables["activity"], {}).items() if row is not None}
    keys.update(
        (row["activity_id"],)
        for row in projected.get(tables["source_transaction"], {}).values()
        if row is not None and row["state"] == "linked"
    )
    direct_ids = {id_ for (id_,) in keys}
    dependents = _taxonomy_dependents(session, projected, current_rows)
    keys.update((id_,) for id_ in dependents)
    if not keys:
        return set()
    records = [
        SourceTransaction(**row)
        for row in rows("source_transaction", ("activity_id",), keys)
        if row["state"] == "linked"
    ]
    if not records:
        return set()
    drafts = [(record, _source_draft(record)) for record in records]
    keys = {(record.activity_id,) for record in records}
    activities = {row["id"]: row for row in rows("activity", ("id",), keys)}
    securities = {
        (row["source"], row["source_ref"]): row["id"]
        for row in rows(
            "security",
            ("source", "source_ref"),
            {
                (record.source, draft.security_ref)
                for record, draft in drafts
                if draft.security_ref is not None
            },
        )
    }
    categories = {
        (row["source"], row["source_ref"]): row["category_id"]
        for row in rows(
            "source_category",
            ("source", "source_ref"),
            {
                (record.source, line.category_ref)
                for record, draft in drafts
                for line in draft.lines
                if line.category_ref is not None
            },
        )
    }
    lines: dict[int, dict] = defaultdict(dict)
    for row in rows("activity_line", ("activity_id",), keys):
        lines[row["activity_id"]][row["sequence"]] = _values(
            row, ("category_id", "amount", "is_transfer")
        )
    tags: dict[int, set[int]] = defaultdict(set)
    for link in rows("activity_tag", ("activity_id",), keys):
        tags[link["activity_id"]].add(link["tag_id"])
    tag_ids = _projected_tag_ids(
        session, projected, {(record.source, tag) for record, draft in drafts for tag in draft.tags}
    )

    conflicts = set()
    for record, draft in drafts:
        activity_id, source = record.activity_id, record.source
        key = _log_key(tables["activity"], {"id": activity_id})
        row = activities.get(activity_id)
        if row is None or (row["source"], row["source_ref"]) != (source, record.source_ref):
            conflicts.add(key)
            continue
        edited = set(json.loads(row["edited_fields"]))
        complete = activity_id in direct_ids
        fields = dependents.get(activity_id, set())
        security_id = securities.get((source, draft.security_ref))
        if (
            complete
            and draft.security_ref is not None
            and security_id is None
            and "security_id" not in edited
        ):
            conflicts.add(key)
            continue
        expected = _transaction_values(
            draft, {draft.account_ref: row["account_id"]}, {draft.security_ref: security_id}
        )
        if (
            complete
            and any(
                row[name] != value
                for name, value in expected.items()
                if name != "memo" and name in EDITABLE_FIELDS and name not in edited
            )
            or (
                (complete or "lines" in fields)
                and "lines" not in edited
                and lines.get(activity_id, {})
                != {
                    line.sequence: (
                        categories.get((source, line.category_ref)),
                        line.amount,
                        line.is_transfer,
                    )
                    for line in draft.lines
                }
            )
            or (
                (complete or "tags" in fields)
                and "tags" not in edited
                and (
                    any((source, tag) not in tag_ids for tag in draft.tags)
                    or tags.get(activity_id, set())
                    != {
                        tag_id
                        for tag in draft.tags
                        if (tag_id := tag_ids.get((source, tag))) is not None
                    }
                )
            )
        ):
            conflicts.add(key)
            if fields:
                conflicts.add(_log_key(tables["source_transaction"], {"id": record.id}))
    return conflicts


def _undo_steps(session: Session, run: ImportRun):
    if run.status != "ok" or not run.undoable:
        raise NotUndoable()
    entries = _entries(session, run)
    current_rows = _entry_rows(session, entries)
    entries = [
        entry
        for entry in entries
        if not _is_reused_add(entry, current_rows.get((entry.table, entry.row_key)))
    ]
    removed_ids = _added_ids(entries)
    derived = _derived_filters(removed_ids)
    flags = {
        id_: set(json.loads(fields))
        for id_, fields in session.execute(
            select(Activity.id, Activity.edited_fields).where(Activity.edited_fields != "[]")
        )
    }
    deleted_activities = set(removed_ids.get("activity", ()))
    projected: dict[Table, dict[tuple, dict | None]] = defaultdict(dict)
    steps: list[_Step] = []
    changed_rows = set()
    for entry in entries:
        if entry.table not in _LOGGED_TABLES:
            raise RuntimeError("Unexpected import change table")
        table = Base.metadata.tables[entry.table]
        key_values = json.loads(entry.row_key)
        key = _values(key_values, table.primary_key.columns.keys())
        before = None if entry.before is None else _restored_values(table, entry.before)
        log_key = (entry.table, entry.row_key)
        current = current_rows.get(log_key)
        if _taxonomy_columns(entry.table, entry.action) and (
            current is None or _logged_key(table, current, entry.action) != entry.added_key
        ):
            changed_rows.add(log_key)
        if entry.table in {"activity_line", "activity_tag"}:
            if entry.table == "activity_tag":
                edited_field, activity_id = "tags", key_values["activity_id"]
            else:
                edited_field = "lines"
                line = before if before is not None else current
                activity_id = line["activity_id"] if line is not None else None
            if activity_id not in deleted_activities and edited_field in flags.get(activity_id, ()):
                continue
        if (
            entry.table == "source_transaction"
            and entry.action in {"add", "change"}
            and current is not None
            and current["state"] == "deleted"
            and (before is None or before["state"] != "deleted")
        ):
            changed_rows.add(log_key)
        if entry.action == "change" and current is not None:
            if entry.table == "category":
                # This row keeps its key, so do not project it as vacating it during replay.
                if current["name_set_by_user"]:
                    continue
            elif _unique_key_values(table, before) != _unique_key_values(table, current):
                changed_rows.add(log_key)
            if entry.table == "activity":
                for name in flags.get(key[0], set()).intersection(table.c.keys()) | {
                    "edited_fields"
                }:
                    before[name] = current[name]
        steps.append((entry.action, table, key, before))
        projected[table][key] = before
    broken = _broken_references(session, projected, derived)
    broken.update(_row_conflicts(session, steps, derived))
    broken.update(_category_cycles(session, projected))
    broken.update(changed_rows)
    broken.update(_source_conflicts(session, projected, current_rows))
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
    entries = [
        entry
        for entry in _entries(session, run)
        if entry.table == "activity" and entry.action == "add"
    ]
    rows = _entry_rows(session, entries)
    return sum(
        row is not None and row["edited_fields"] != "[]" and not _is_reused_add(entry, row)
        for entry in entries
        for row in (rows.get((entry.table, entry.row_key)),)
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
                    if table.name == "activity":
                        before = {
                            name: value for name, value in before.items() if name != "edited_fields"
                        }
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
