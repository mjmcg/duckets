"""Edit register transactions without changing their source records."""

import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import TypedDict, cast

from sqlalchemy import and_, select
from sqlalchemy.orm import Session

from duckets.engine.arith import MAX_MAGNITUDE
from duckets.importers.commit import (
    _remove_activities,
    _source_draft,
    _tags,
    _write_lines,
    _write_tags,
    commit,
)
from duckets.importers.resolve import (
    Choices,
    ExceptionAnswer,
    _transaction_values,
    resolve,
)
from duckets.importers.statement import Coverage, Statement
from duckets.models.household import Account
from duckets.models.portfolio import (
    Activity,
    ActivityLine,
    ActivityTag,
    Category,
    ImportRun,
    Security,
    SourceTransaction,
    Tag,
)
from duckets.services.accounts import _sqlite_id

EDITABLE_FIELDS = (
    "date", "activity_type", "subtype", "amount", "fee", "payee", "memo", "quantity",
    "unit_price", "acquired", "security_id", "lines", "tags",
)  # fmt: skip


class TransactionNotFound(Exception):
    pass


class UnknownField(Exception):
    def __init__(self, name: str):
        self.name = name
        super().__init__(name)


class InvalidReference(Exception):
    pass


class InvalidValue(Exception):
    def __init__(self, field: str):
        self.field = field
        super().__init__(field)


class NoSourceRecord(Exception):
    pass


class AccountNotFound(Exception):
    pass


class ExceptionNotFound(Exception):
    pass


class ExceptionNotOpen(Exception):
    pass


@dataclass(frozen=True)
class LineRow:
    sequence: int
    category_id: int | None
    amount: Decimal | None
    is_transfer: bool


@dataclass(frozen=True)
class TransactionRow:
    id: int
    account_id: int
    date: date
    activity_type: str
    amount: Decimal | None
    fee: Decimal | None
    payee: str | None
    memo: str | None
    edited_fields: tuple[str, ...]
    source: str | None
    lines: tuple[LineRow, ...]
    tags: tuple[str, ...]


@dataclass(frozen=True)
class _ExceptionRow:
    id: int
    source: str
    account_id: int
    date: date
    amount: Decimal | None
    payee: str | None


class _LineEdit(TypedDict):
    category_id: int | None
    amount: Decimal | None
    is_transfer: bool


def _activity(session: Session, activity_id: int) -> Activity:
    row = session.get(Activity, activity_id) if _sqlite_id(activity_id) else None
    if row is None:
        raise TransactionNotFound()
    return row


def _linked_record(session: Session, activity_id: int) -> SourceTransaction | None:
    return session.scalars(
        select(SourceTransaction).filter_by(activity_id=activity_id, state="linked")
    ).one_or_none()


def _lines(session: Session, activity_id: int) -> dict[int, ActivityLine]:
    return {
        row.sequence: row
        for row in session.scalars(
            select(ActivityLine).filter_by(activity_id=activity_id).order_by(ActivityLine.sequence)
        )
    }


def _row(session: Session, row: Activity, record: SourceTransaction | None) -> TransactionRow:
    tag_names = session.scalars(
        select(Tag.name)
        .join(ActivityTag)
        .where(ActivityTag.activity_id == row.id)
        .distinct()
        .order_by(Tag.name, Tag.id)
    )
    return TransactionRow(
        row.id,
        row.account_id,
        row.date,
        row.activity_type,
        row.amount,
        row.fee,
        row.payee,
        row.memo,
        tuple(json.loads(row.edited_fields)),
        record.source if record else None,
        tuple(
            LineRow(ln.sequence, ln.category_id, ln.amount, ln.is_transfer)
            for ln in _lines(session, row.id).values()
        ),
        tuple(tag_names),
    )


def _replace_tags(session: Session, activity_id: int, origin: str, desired: set[int]) -> None:
    existing = {}
    for row in session.scalars(select(ActivityTag).filter_by(activity_id=activity_id)):
        if row.origin == origin:
            existing[row.tag_id] = row
        else:
            session.delete(row)
    _write_tags(session, activity_id, origin, existing, desired, full=True)


def update_transaction(
    session: Session, activity_id: int, changes: Mapping[str, object]
) -> TransactionRow:
    row = _activity(session, activity_id)
    for name in changes:
        if name not in EDITABLE_FIELDS:
            raise UnknownField(name)

    normalized = dict(changes)
    for field in ("amount", "fee", "quantity", "unit_price"):
        value = changes.get(field)
        if value is None:
            continue
        if isinstance(value, int) and not isinstance(value, bool):
            value = Decimal(value)
        if (
            not isinstance(value, Decimal)
            or not value.is_finite()
            or value.copy_abs() > MAX_MAGNITUDE
        ):
            raise InvalidValue(field)
        normalized[field] = value

    lines = cast(list[_LineEdit], changes["lines"]) if "lines" in changes else None
    tags = set(cast(list[int], changes["tags"])) if "tags" in changes else None
    security_id = cast(int | None, changes.get("security_id"))
    if security_id is not None and (
        not _sqlite_id(security_id) or session.get(Security, security_id) is None
    ):
        raise InvalidReference()
    if lines is not None:
        category_ids = {line["category_id"] for line in lines} - {None}
        if any(
            not _sqlite_id(category_id) or session.get(Category, category_id) is None
            for category_id in category_ids
        ):
            raise InvalidReference()
    if tags is not None and any(
        not _sqlite_id(tag_id) or session.get(Tag, tag_id) is None for tag_id in tags
    ):
        raise InvalidReference()

    for name in changes.keys() - {"lines", "tags"}:
        setattr(row, name, normalized[name])
    if lines is not None:
        _write_lines(
            session,
            row.id,
            _lines(session, row.id),
            [
                (seq, ln["category_id"], ln["amount"], ln["is_transfer"])
                for seq, ln in enumerate(lines)
            ],
            full=True,
        )
    if tags is not None:
        _replace_tags(session, row.id, "duckets", tags)
    row.edited_fields = json.dumps(sorted(set(json.loads(row.edited_fields)) | changes.keys()))
    session.flush()
    return _row(session, row, _linked_record(session, row.id))


def revert_transaction(session: Session, activity_id: int) -> TransactionRow:
    row = _activity(session, activity_id)
    record = _linked_record(session, row.id)
    if record is None:
        raise NoSourceRecord()
    draft = _source_draft(record)
    security_ids = {}
    if draft.security_ref is not None:
        security_id = session.scalar(
            select(Security.id).filter_by(source=record.source, source_ref=draft.security_ref)
        )
        if security_id is None:
            raise InvalidReference()
        security_ids[draft.security_ref] = security_id
    category_ids = {
        ref: category_id
        for ref, category_id in session.execute(
            select(Category.source_ref, Category.id).where(
                Category.source == record.source,
                Category.source_ref.in_([ln.category_ref for ln in draft.lines if ln.category_ref]),
            )
        )
    }
    for name, value in _transaction_values(
        draft, {draft.account_ref: row.account_id}, security_ids
    ).items():
        if name in EDITABLE_FIELDS:
            setattr(row, name, value)
    _write_lines(
        session,
        row.id,
        _lines(session, row.id),
        [
            (ln.sequence, category_ids.get(ln.category_ref), ln.amount, ln.is_transfer)
            for ln in draft.lines
        ],
        full=True,
    )
    tags = _tags(session, (draft,))
    _replace_tags(session, row.id, record.source, {tags[name.casefold()].id for name in draft.tags})
    row.edited_fields = "[]"
    session.flush()
    return _row(session, row, record)


def delete_transaction(session: Session, activity_id: int) -> None:
    row = _activity(session, activity_id)
    record = _linked_record(session, row.id)
    if record is not None:
        record.state = "deleted"
        record.activity_id = None
        session.flush()
    _remove_activities(session, [row])
    session.flush()


def clear_ignored(session: Session, account_id: int) -> int:
    account = session.get(Account, account_id) if _sqlite_id(account_id) else None
    if account is None:
        raise AccountNotFound()
    records = session.scalars(
        select(SourceTransaction).filter_by(
            source=account.source, account_ref=account.source_ref, state="ignored"
        )
    ).all()
    for record in records:
        record.state = "deleted"
    session.flush()
    return len(records)


def list_exceptions(session: Session) -> list[_ExceptionRow]:
    rows = []
    for record, account_id in session.execute(
        select(SourceTransaction, Account.id)
        .join(
            Account,
            and_(
                Account.source == SourceTransaction.source,
                Account.source_ref == SourceTransaction.account_ref,
            ),
        )
        .where(SourceTransaction.state == "held")
    ):
        draft = _source_draft(record)
        rows.append(
            _ExceptionRow(
                record.id, record.source, account_id, draft.date, draft.amount, draft.payee
            )
        )
    return sorted(rows, key=lambda row: (row.date, row.id))


def answer_exception(
    session: Session, source_record_id: int, answer: ExceptionAnswer, *, started_at: datetime
) -> ImportRun:
    record = (
        session.get(SourceTransaction, source_record_id) if _sqlite_id(source_record_id) else None
    )
    if record is None:
        raise ExceptionNotFound()
    if record.state != "held":
        raise ExceptionNotOpen()
    statement = Statement(record.source, Coverage("window"), transactions=(_source_draft(record),))
    plan = resolve(session, statement, Choices(exceptions={record.id: answer}))
    return commit(session, plan, file_label="Import exception", started_at=started_at)
