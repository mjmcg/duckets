"""Compare a Statement with stored rows without making any writes."""

import json
from collections import Counter, defaultdict
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from typing import Literal

from sqlalchemy import select
from sqlalchemy.orm import Session

from duckets.db.base import Provenance
from duckets.models.household import Account, Institution
from duckets.models.portfolio import (
    Activity,
    Category,
    HoldingSnapshot,
    Lot,
    PositionMethod,
    Price,
    Security,
    SourceTransaction,
)

from .statement import Statement, StatementAccount, StatementSecurity, StatementTransaction

Kind = Literal[
    "account",
    "security",
    "price",
    "transaction",
    "category",
    "lot",
    "position",
    "position_method",
    "exception",
]
Action = Literal["add", "change", "remove"]
ExceptionAnswer = Literal["import", "ignore"]


@dataclass(frozen=True)
class Choices:
    exceptions: Mapping[int, ExceptionAnswer] = field(default_factory=dict)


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
    exceptions: tuple[int, ...] = ()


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
    exceptions: list[int],
) -> Iterator[PlannedChange]:
    # Commit also uses the shared mapping functions above.
    from .commit import _source_changed, _source_records, merge_window_values, source_values

    full = statement.coverage.kind == "full"
    existing = _source_records(session, statement.source)
    for draft in statement.transactions:
        record = existing.pop(draft.ref, None)
        if record is None:
            yield PlannedChange("transaction", draft.ref, "add")
        elif record.state in {"deleted", "held"}:
            exceptions.append(record.id)
            yield PlannedChange("exception", draft.ref, "add")
        elif record.state == "linked":
            before = json.loads(record.values)
            values = source_values(draft)
            if not full:
                values = merge_window_values(before, values)
            if record.account_ref != draft.account_ref or _source_changed(before, values):
                yield PlannedChange("transaction", draft.ref, "change")
    if full:
        for ref, edited in session.execute(
            select(SourceTransaction.source_ref, Activity.edited_fields)
            .join(Activity, SourceTransaction.activity_id == Activity.id)
            .where(SourceTransaction.source == statement.source)
        ):
            if ref in existing and not json.loads(edited):
                yield PlannedChange("transaction", ref, "remove")


def _key(*parts) -> str:
    return json.dumps(parts, default=str)


def resolve(session: Session, statement: Statement, choices: Choices | None = None) -> ImportPlan:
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

    exceptions: list[int] = []
    changes.extend(_transactions(session, statement, exceptions))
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
        choices if choices is not None else Choices(),
        tuple(changes),
        {kind: dict(actions) for kind, actions in counts.items()},
        tuple(exceptions),
    )
