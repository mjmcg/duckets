"""Compare a Statement with stored rows without making any writes."""

import json
from collections import Counter, defaultdict, deque
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Literal

from sqlalchemy import func, select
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
    SourceCategory,
)
from duckets.services.categories import linked_tag_ids, nocase_name_keys

from .statement import (
    Statement,
    StatementAccount,
    StatementCategory,
    StatementSecurity,
    StatementTransaction,
)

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
    if record.last_four is not None:
        values["last_four"] = record.last_four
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


@dataclass(frozen=True)
class _CategoryStep:
    record: StatementCategory
    category_id: int | None
    parent_id: int | None
    write: Literal["add", "change"] | None


def _category_links(session: Session, source: str) -> dict[str, SourceCategory]:
    return {
        row.source_ref: row
        for row in session.scalars(select(SourceCategory).filter_by(source=source))
    }


def _category_steps(
    session: Session, statement: Statement, links: Mapping[str, SourceCategory]
) -> Iterator[_CategoryStep]:
    """Project category operations in commit order without writing rows."""
    incoming = {record.ref: record for record in statement.categories}
    old_records = {
        ref: StatementCategory(ref, link.name, link.parent_ref) for ref, link in links.items()
    }

    def unchanged(record: StatementCategory) -> bool:
        return old_records.get(record.ref) == record

    if all(map(unchanged, incoming.values())):
        return
    children: dict[str, list[StatementCategory]] = defaultdict(list)
    for record in old_records.values():
        if record.ref not in incoming and record.parent_ref is not None:
            children[record.parent_ref].append(record)
    remaining = deque(incoming)
    while remaining:
        for child in children[remaining.popleft()]:
            incoming[child.ref] = child
            remaining.append(child.ref)
    rows = session.execute(
        select(Category.id, Category.name, Category.parent_id, Category.name_set_by_user)
    ).all()
    names = {name for _, name, _, _ in rows}
    names.update(link.name for link in links.values())
    names.update(record.name for record in incoming.values())
    name_keys = nocase_name_keys(session, names)
    nodes = {id_: (parent_id, name_keys[name]) for id_, name, parent_id, _ in rows}
    original_nodes = nodes.copy()
    paths = {path: id_ for id_, path in nodes.items()}
    user_named = {id_ for id_, _, _, edited in rows if edited}
    shares = Counter(
        dict(
            session.execute(
                select(SourceCategory.category_id, func.count())
                .where(SourceCategory.category_id.is_not(None))
                .group_by(SourceCategory.category_id)
            ).all()
        )
    )
    original_ids = {ref: row.category_id for ref, row in links.items()}
    ids = original_ids.copy()
    temporary_id = min(0, min(nodes, default=0)) - 1

    def old_ancestors_match(ref: str | None) -> bool:
        seen: set[int] = set()
        while ref is not None and (id_ := original_ids.get(ref)) is not None:
            # A stable ancestor link is already the source path's anchor.
            if ids.get(ref) == id_:
                break
            old = old_records[ref]
            if (
                id_ in seen
                or id_ in user_named
                or original_nodes.get(id_)
                != (original_ids.get(old.parent_ref), name_keys[old.name])
            ):
                return False
            seen.add(id_)
            ref = old.parent_ref
        return True

    def would_cycle(id_: int, parent_id: int | None) -> bool:
        seen = {id_}
        while parent_id is not None:
            if parent_id in seen or parent_id not in nodes:
                return True
            seen.add(parent_id)
            parent_id = nodes[parent_id][0]
        return False

    while incoming:
        record = next((row for row in incoming.values() if row.parent_ref not in incoming), None)
        if record is None:
            raise ValueError("Invalid source category hierarchy.")
        del incoming[record.ref]
        link = links.get(record.ref)
        old = old_records.get(record.ref)
        prior = ids.get(record.ref)
        target = prior
        parent_id = ids.get(record.parent_ref)
        same_source_path = unchanged(record)
        if (
            link is not None
            and same_source_path
            and (
                parent_id == original_ids.get(record.parent_ref)
                or prior is None
                or link.category_set_by_user
                or prior in user_named
            )
        ):
            continue
        write: Literal["add", "change"] | None = None
        if link is None or (prior is not None and not link.category_set_by_user):
            path = (parent_id, name_keys[record.name])
            target = paths.get(path)
            if (
                old is not None
                and prior is not None
                and target in (None, prior)
                and prior not in user_named
                and shares[prior] == 1
                and nodes[prior] == (original_ids.get(old.parent_ref), name_keys[old.name])
                and old_ancestors_match(old.parent_ref)
                and not would_cycle(prior, parent_id)
            ):
                target, write = prior, "change"
                del paths[nodes[prior]]
            elif target is None:
                target, write = temporary_id, "add"
                temporary_id -= 1
            if write is not None:
                nodes[target], paths[path] = path, target
        if same_source_path and target == prior and write is None:
            continue
        if target != prior:
            if prior is not None:
                shares[prior] -= 1
            if target is not None:
                shares[target] += 1
        ids[record.ref] = target
        yield _CategoryStep(record, target, parent_id, write)


def _transactions(
    session: Session,
    statement: Statement,
    exceptions: list[int],
    categories: Mapping[str, int | None],
    recategorized: Mapping[str, int | None],
) -> Iterator[PlannedChange]:
    # Commit also uses the shared mapping functions above.
    from .commit import (
        _metadata_rows,
        _relinked_lines,
        _source_changed,
        _source_records,
        merge_window_values,
        source_values,
    )

    full = statement.coverage.kind == "full"
    existing = _source_records(session, statement.source)
    lines, tags = _metadata_rows(session, statement.source)
    edited = {
        id_: fields
        for id_, fields in session.execute(
            select(Activity.id, Activity.edited_fields).where(Activity.source == statement.source)
        )
    }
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
                values = merge_window_values(before, values, session=session)
            if record.account_ref != draft.account_ref or _source_changed(session, before, values):
                yield PlannedChange("transaction", draft.ref, "change")
                continue
            flags = json.loads(edited[record.activity_id])
            if "lines" not in flags:
                current = {
                    seq: (line.category_id, line.amount, line.is_transfer)
                    for seq, line in lines[record.activity_id].items()
                }
                desired = {
                    line["sequence"]: (
                        categories.get(line["category_ref"]),
                        Decimal(line["amount"]) if line["amount"] is not None else None,
                        line["is_transfer"],
                    )
                    for line in values["lines"]
                }
                if current != desired:
                    yield PlannedChange("transaction", draft.ref, "change")
                    continue
            if "tags" not in flags:
                linked = linked_tag_ids(session, statement.source, values["tags"])
                if any(name not in linked for name in values["tags"]) or (
                    tags[record.activity_id].keys()
                    != {id_ for id_ in linked.values() if id_ is not None}
                ):
                    yield PlannedChange("transaction", draft.ref, "change")
    if full or recategorized:
        for ref, record in existing.items():
            if record.state != "linked":
                continue
            flags = json.loads(edited[record.activity_id])
            if full and not flags:
                yield PlannedChange("transaction", ref, "remove")
            elif (
                recategorized
                and "lines" not in flags
                and next(_relinked_lines(record, lines[record.activity_id], recategorized), None)
                is not None
            ):
                yield PlannedChange("transaction", ref, "change")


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
    categories = _category_links(session, source)
    account_ids = {ref: row.id for ref, row in accounts.items() if ref is not None}
    security_ids = {ref: row.id for ref, row in securities.items() if ref is not None}
    institutions = _source_rows(session, Institution, source)
    for record in statement.accounts:
        row = accounts.get(record.ref)
        institution = institutions.get(f"name:{record.institution}") if record.institution else None
        institution_id = institution.id if institution else (0 if record.institution else None)
        compare("account", record.ref, row, _account_values(record, row, institution_id))
    for record in statement.securities:
        row = securities.get(record.ref)
        compare("security", record.ref, row, _security_values(record, row))
    category_steps = tuple(_category_steps(session, statement, categories))
    for step in category_steps:
        ref = step.record.ref
        changes.append(PlannedChange("category", ref, "change" if ref in categories else "add"))

    prices = {
        (row.security_id, row.date): row
        for row in session.scalars(select(Price).where(Price.provider == source))
    }
    for price in statement.prices:
        row = prices.get((security_ids.get(price.security_ref), price.date))
        compare("price", _key(price.security_ref, price.date), row, {"close": price.close})

    exceptions: list[int] = []
    original_ids = {ref: row.category_id for ref, row in categories.items()}
    category_ids = original_ids.copy()
    category_ids.update((step.record.ref, step.category_id) for step in category_steps)
    recategorized = {ref: id_ for ref, id_ in category_ids.items() if original_ids.get(ref) != id_}
    changes.extend(_transactions(session, statement, exceptions, category_ids, recategorized))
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
