"""Compare a Statement with stored rows without making any writes."""

import json
from collections import Counter, defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Literal

from sqlalchemy import select
from sqlalchemy.orm import Session

from duckets.db.base import Provenance
from duckets.models.household import Account, Institution
from duckets.models.portfolio import (
    Activity,
    ActivityLine,
    ActivityTag,
    Category,
    HoldingSnapshot,
    Lot,
    LotAssignment,
    PositionMethod,
    Price,
    Security,
    Tag,
)

from .quicken.statement import _add_exact
from .statement import Statement, StatementAccount, StatementSecurity, StatementTransaction

Kind = Literal[
    "account", "security", "price", "transaction", "category", "lot", "position", "position_method"
]
Action = Literal["add", "change", "remove"]


@dataclass(frozen=True)
class Choices:
    pass


@dataclass(frozen=True)
class PlannedChange:
    kind: Kind
    ref: str
    action: Action


@dataclass(frozen=True)
class ImportPlan:
    statement: Statement
    choices: Choices
    changes: tuple[PlannedChange, ...]
    counts: Mapping[str, Mapping[str, int]]


def _source_rows[T: Provenance](
    session: Session, model: type[T], source: str
) -> dict[str | None, T]:
    return {
        row.source_ref: row for row in session.scalars(select(model).where(model.source == source))
    }


def _account_values(record: StatementAccount, row: Account | None, institution_id: int | None):
    values = {
        "imported_name": record.name,
        "account_type": record.account_type,
        "cost_basis_method": record.cost_basis_method,
        "is_closed": record.closed,
    }
    if row is None or not row.name_set_by_user:
        values["name"] = record.name
    if row is None or row.institution_id is None:
        values["institution_id"] = institution_id
    return values


def _security_values(record: StatementSecurity, row: Security | None):
    values = {
        "symbol": record.symbol,
        "quote_symbol": record.quote_symbol,
        "cusip": record.cusip,
        "imported_name": record.name,
        "security_type": record.security_type,
        "currency": record.currency,
    }
    if row is None or not row.name_set_by_user:
        values["name"] = record.name
    return values


def _transaction_values(
    draft: StatementTransaction, account_ids: Mapping[str, int], security_ids: Mapping[str, int]
):
    return {
        "account_id": account_ids[draft.account_ref],
        "security_id": security_ids[draft.security_ref] if draft.security_ref is not None else None,
        "date": draft.date,
        "activity_type": draft.activity_type,
        "subtype": draft.subtype,
        "quantity": draft.quantity,
        "unit_price": draft.unit_price,
        "amount": draft.amount,
        "fee": draft.fee,
        "acquired": draft.acquired,
        "is_placeholder": draft.is_placeholder,
        "memo": None,
        "payee": draft.payee,
    }


def _different(row: object, values: Mapping[str, object]) -> bool:
    return any(getattr(row, name) != expected for name, expected in values.items())


def _transactions(
    session: Session,
    statement: Statement,
    account_ids: Mapping[str, int],
    security_ids: Mapping[str, int],
    category_ids: Mapping[str, int],
):
    source = statement.source
    full = statement.coverage.kind == "full"
    existing = _source_rows(session, Activity, source)
    incoming = {item.ref for item in statement.transactions}
    lines, tags, assignments = defaultdict(dict), defaultdict(set), defaultdict(dict)
    for row in session.scalars(
        select(ActivityLine).join(Activity).where(Activity.source == source)
    ):
        lines[row.activity_id][row.sequence] = (row.category_id, row.amount, row.is_transfer)
    for activity_id, name in session.execute(
        select(ActivityTag.activity_id, Tag.name)
        .join(Activity, ActivityTag.activity_id == Activity.id)
        .join(Tag, ActivityTag.tag_id == Tag.id)
        .where(Activity.source == source, ActivityTag.origin == source)
    ):
        tags[activity_id].add(name.casefold())
    for row in session.scalars(
        select(LotAssignment)
        .join(Activity, LotAssignment.activity_id == Activity.id)
        .where(Activity.source == source)
    ):
        assignments[row.activity_id][row.lot_activity_id] = row.quantity

    def target(ref: str | None) -> int | None:
        if ref is None or (full and ref not in incoming):
            return None
        row = existing.get(ref)
        return row.id if row is not None else (0 if ref in incoming else None)

    for draft in statement.transactions:
        row = existing.get(draft.ref)
        if row is None:
            yield PlannedChange("transaction", draft.ref, "add")
            continue
        desired = _transaction_values(
            draft, defaultdict(int, account_ids), defaultdict(int, security_ids)
        )
        partner = target(draft.transfer_ref)
        if partner is not None or full:
            desired["transfer_pair_id"] = partner
        new_lines = {
            ln.sequence: (
                category_ids.get(ln.category_ref, 0) if ln.category_ref else None,
                ln.amount,
                ln.is_transfer,
            )
            for ln in draft.lines
        }
        new_tags = {tag.casefold() for tag in draft.tags}
        new_assignments: dict[int | str, Decimal] = {}
        for ref, units in draft.lot_assignments:
            if (purchase := target(ref)) is not None:
                key = purchase or ref
                new_assignments[key] = _add_exact(new_assignments.get(key, Decimal(0)), units)
        if (
            _different(row, desired)
            or new_lines
            != (
                lines[row.id]
                if full
                else {k: v for k, v in lines[row.id].items() if k in new_lines}
            )
            or (new_tags != tags[row.id] if full else not new_tags <= tags[row.id])
            or new_assignments
            != (
                assignments[row.id]
                if full
                else {k: v for k, v in assignments[row.id].items() if k in new_assignments}
            )
        ):
            yield PlannedChange("transaction", draft.ref, "change")
    if full:
        for ref, row in existing.items():
            if ref not in incoming:
                yield PlannedChange("transaction", ref or str(row.id), "remove")


def _key(*parts) -> str:
    return json.dumps(parts, default=str)


def resolve(session: Session, statement: Statement, choices: Choices = Choices()) -> ImportPlan:
    """Describe the changes the current Statement would make."""
    source = statement.source
    full = statement.coverage.kind == "full"
    changes: list[PlannedChange] = []

    def compare(kind: Kind, ref: str, row: object | None, values: Mapping[str, object]) -> None:
        if row is None:
            changes.append(PlannedChange(kind, ref, "add"))
        elif _different(row, values):
            changes.append(PlannedChange(kind, ref, "change"))

    accounts = _source_rows(session, Account, source)
    securities = _source_rows(session, Security, source)
    categories = _source_rows(session, Category, source)
    account_ids = {ref: row.id for ref, row in accounts.items() if ref is not None}
    security_ids = {ref: row.id for ref, row in securities.items() if ref is not None}
    category_ids = {ref: row.id for ref, row in categories.items() if ref is not None}
    institutions = _source_rows(session, Institution, source)
    for record in statement.accounts:
        row = accounts.get(record.ref)
        institution = institutions.get(f"name:{record.institution}") if record.institution else None
        institution_id = institution.id if institution else (0 if record.institution else None)
        compare("account", record.ref, row, _account_values(record, row, institution_id))
    for record in statement.securities:
        row = securities.get(record.ref)
        compare("security", record.ref, row, _security_values(record, row))
    for category in statement.categories:
        compare(
            "category",
            category.ref,
            categories.get(category.ref),
            {
                "name": category.name,
                "parent_id": category_ids.get(category.parent_ref, 0)
                if category.parent_ref
                else None,
            },
        )

    prices = {
        (row.security_id, row.date): row
        for row in session.scalars(select(Price).where(Price.provider == source))
    }
    for price in statement.prices:
        row = prices.get((security_ids.get(price.security_ref), price.date))
        compare("price", _key(price.security_ref, price.date), row, {"close": price.close})

    changes.extend(_transactions(session, statement, account_ids, security_ids, category_ids))
    lots = _source_rows(session, Lot, source)
    for lot in statement.lots:
        row = lots.pop(lot.ref, None)
        compare(
            "lot",
            lot.ref,
            row,
            {
                "account_id": account_ids.get(lot.account_ref),
                "security_id": security_ids.get(lot.security_ref),
                "acquired": lot.acquired,
                "quantity": lot.quantity,
                "open_quantity": lot.open_quantity,
                "cost_basis": lot.cost_basis,
                "origin": source,
            },
        )
    if full:
        changes.extend(
            PlannedChange("lot", ref or str(row.id), "remove") for ref, row in lots.items()
        )

    imported_accounts = {record.ref for record in statement.accounts}
    account_refs = {
        id_: ref for ref, id_ in account_ids.items() if not full or ref in imported_accounts
    }
    security_refs = {id_: ref for ref, id_ in security_ids.items()}
    methods = {
        (row.account_id, row.security_id): row
        for row in session.scalars(select(PositionMethod))
        if row.account_id in account_refs
    }
    for method in statement.position_methods:
        row = methods.pop(
            (account_ids.get(method.account_ref), security_ids.get(method.security_ref)), None
        )
        compare(
            "position_method",
            _key(method.account_ref, method.security_ref),
            row,
            {
                "method": method.method,
            },
        )
    if full:
        changes.extend(
            PlannedChange(
                "position_method",
                _key(account_refs[account], security_refs.get(security)),
                "remove",
            )
            for account, security in methods
        )

    days = {(account_ids.get(pos.account_ref), pos.date) for pos in statement.positions}
    positions = {
        (row.account_id, row.security_id, row.date): row
        for row in session.scalars(select(HoldingSnapshot).where(HoldingSnapshot.origin == source))
        if (row.account_id, row.date) in days
    }
    for pos in statement.positions:
        security_id = (
            security_ids.get(pos.security_ref, 0) if pos.security_ref is not None else None
        )
        row = positions.pop((account_ids.get(pos.account_ref), security_id, pos.date), None)
        compare(
            "position",
            _key(pos.account_ref, pos.security_ref, pos.date),
            row,
            {
                "quantity": pos.units,
                "cost_basis": pos.cost_basis,
                "market_value": None,
            },
        )
    if full:
        changes.extend(
            PlannedChange(
                "position",
                _key(account_refs.get(account), security_refs.get(security), day),
                "remove",
            )
            for account, security, day in positions
        )

    counts: dict[str, Counter[str]] = defaultdict(Counter)
    for change in changes:
        counts[change.kind][change.action] += 1
    return ImportPlan(
        statement,
        choices,
        tuple(changes),
        {kind: dict(actions) for kind, actions in counts.items()},
    )
