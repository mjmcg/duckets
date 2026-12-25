"""Store a Quicken read without taking ownership of the caller's transaction."""

import json
from collections import defaultdict
from dataclasses import asdict, dataclass, field, replace
from datetime import date, datetime
from decimal import MAX_EMAX, MIN_EMIN, Context, Decimal
from itertools import batched
from pathlib import Path

from sqlalchemy import delete, or_, select, update
from sqlalchemy.orm import Session

from duckets.db.base import Provenance, utcnow
from duckets.importers.denylist import add_account_numbers
from duckets.models.household import Account, AccountSource, Bucket, Institution
from duckets.models.portfolio import (
    Activity,
    ActivityLine,
    ActivityTag,
    Category,
    HoldingSnapshot,
    ImportRun,
    Lot,
    LotAssignment,
    PositionMethod,
    Price,
    Security,
    Tag,
)

from . import mapping
from .reader import QuickenData

_SOURCE = "quicken"
_NON_CASH_TYPES = {2, 13, 14, 15, 16, 17, 23}
_ZERO = Decimal(0)
_BATCH_SIZE = 400
EXISTING_ACCOUNT_CURRENCY_MESSAGE = (
    "An account already in Duckets isn't in US dollars in this file; "
    "the read stopped and nothing changed."
)


class ExistingAccountCurrencyChanged(ValueError):
    """A Quicken account previously stored in Duckets is no longer in US dollars."""

    def __init__(self) -> None:
        super().__init__(EXISTING_ACCOUNT_CURRENCY_MESSAGE)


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


def _filter_non_usd_accounts(session: Session, data: QuickenData) -> tuple[QuickenData, int]:
    kept_accounts = [account for account in data.accounts if _is_usd_currency(account.currency)]
    omitted_accounts = [account for account in data.accounts if account not in kept_accounts]
    if not omitted_accounts:
        return data, 0

    omitted_refs = {account.guid for account in omitted_accounts}
    with session.no_autoflush:
        existing_refs = set(
            session.scalars(
                select(Account.source_ref).where(
                    Account.source == _SOURCE,
                    Account.source_ref.in_(omitted_refs),
                )
            )
        )
    existing_refs.update(
        row.source_ref for row in session.new if isinstance(row, Account) and row.source == _SOURCE
    )
    if existing_refs & omitted_refs:
        raise ExistingAccountCurrencyChanged

    kept_account_pks = {account.pk for account in kept_accounts}
    positions = tuple(
        position for position in data.positions if position.account_pk in kept_account_pks
    )
    kept_position_pks = {position.pk for position in positions}
    transactions = tuple(
        transaction
        for transaction in data.transactions
        if transaction.account_pk in kept_account_pks
    )
    kept_transaction_pks = {transaction.pk for transaction in transactions}
    return (
        replace(
            data,
            accounts=tuple(kept_accounts),
            positions=positions,
            transactions=transactions,
            lots=tuple(lot for lot in data.lots if lot.position_pk in kept_position_pks),
            lot_assignments=tuple(
                assignment
                for assignment in data.lot_assignments
                if assignment.source_txn_pk in kept_transaction_pks
                and assignment.dest_txn_pk in kept_transaction_pks
            ),
            entries=tuple(entry for entry in data.entries if entry.txn_pk in kept_transaction_pks),
        ),
        len(omitted_accounts),
    )


def _is_usd_currency(value: object) -> bool:
    return value is None or isinstance(value, str) and value.strip().upper() in {"", "USD"}


def _by_ref[T: Provenance](session: Session, model: type[T]) -> dict[str | None, T]:
    return {
        row.source_ref: row for row in session.scalars(select(model).where(model.source == _SOURCE))
    }


def _refresh(row: object, **values: object) -> bool:
    changed = False
    for name, value in values.items():
        if getattr(row, name) != value:
            setattr(row, name, value)
            changed = True
    return changed


def _add_exact(left: Decimal, right: Decimal) -> Decimal:
    if not left:
        return right
    if not right:
        return left
    left_exp, right_exp = left.as_tuple().exponent, right.as_tuple().exponent
    assert isinstance(left_exp, int) and isinstance(right_exp, int)
    # Align both finite operands to the finer scale and leave one digit for a carry.
    precision = max(left.adjusted(), right.adjusted()) - min(left_exp, right_exp) + 2
    return Context(prec=precision, Emin=MIN_EMIN, Emax=MAX_EMAX).add(left, right)


def _institutions(session: Session, data: QuickenData) -> dict[str, Institution]:
    existing = _by_ref(session, Institution)
    institutions = {}
    for name in dict.fromkeys(account.institution for account in data.accounts):
        if not name:
            continue
        ref = f"name:{name}"
        institution = existing.get(ref)
        if institution is None:
            institution = Institution(source=_SOURCE, source_ref=ref, name=name)
            session.add(institution)
        else:
            institution.name = name
        institutions[name] = institution
    session.flush()
    return institutions


def _accounts(
    session: Session,
    data: QuickenData,
    counts: _Upserts,
) -> tuple[dict[int, Account], dict[int, mapping.AccountProposal]]:
    institutions = _institutions(session, data)
    existing = _by_ref(session, Account)
    buckets = {bucket.key: bucket.id for bucket in session.scalars(select(Bucket))}
    accounts = {}
    proposals = {}
    for record in data.accounts:
        proposal = mapping.propose_account(record, data)
        proposals[record.pk] = proposal
        institution = institutions.get(record.institution) if record.institution else None
        institution_id = institution.id if institution is not None else None
        account = existing.get(record.guid)
        values = {
            "imported_name": proposal.name,
            "account_type": proposal.account_type,
            "cost_basis_method": proposal.cost_basis_method.lower(),
            "is_closed": record.closed,
        }
        if account is None or not account.name_set_by_user:
            values["name"] = proposal.name
        if account is None:
            account = Account(
                source=_SOURCE,
                source_ref=record.guid,
                institution_id=institution_id,
                kind=proposal.kind,
                plan_type=proposal.plan_type,
                is_included=proposal.is_included,
                tracking_mode=proposal.tracking_mode,
                opening_mode="full_history",
                mapping_confirmed=False,
                **values,
            )
            account.sources.append(
                AccountSource(
                    source=_SOURCE,
                    source_ref=record.guid,
                    bucket_id=buckets[proposal.bucket_key],
                    kind=proposal.source_kind,
                )
            )
            session.add(account)
            counts.added += 1
        else:
            if account.institution_id is None:
                values["institution_id"] = institution_id
            counts.changed += _refresh(account, **values)
        accounts[record.pk] = account
    session.flush()
    return accounts, proposals


def _securities(
    session: Session,
    data: QuickenData,
    accounts: dict[int, Account],
    counts: _Upserts,
) -> dict[int, Security]:
    txn_positions = {txn.position_pk for txn in data.transactions}
    eligible = {
        position.security_pk
        for position in data.positions
        if position.account_pk in accounts or position.pk in txn_positions
    }
    existing = _by_ref(session, Security)
    securities = {}
    for record in data.securities:
        if record.pk not in eligible:
            continue
        row = existing.get(record.guid)
        values = {
            "symbol": record.ticker,
            "quote_symbol": record.quote_symbol or record.ticker,
            "cusip": record.cusip,
            "imported_name": record.name,
            "security_type": mapping.SECURITY_TYPES.get(record.type_code, "other"),
            "currency": "USD",
        }
        if row is None or not row.name_set_by_user:
            values["name"] = record.name
        if row is None:
            row = Security(source=_SOURCE, source_ref=record.guid, **values)
            session.add(row)
            counts.added += 1
        else:
            counts.changed += _refresh(row, **values)
        securities[record.pk] = row
    session.flush()
    return securities


def _position_methods(
    session: Session,
    accounts: dict[int, Account],
    proposals: dict[int, mapping.AccountProposal],
    security_ids: dict[str | None, int],
) -> None:
    account_ids = {account.id for account in accounts.values()}
    existing = {
        (row.account_id, row.security_id): row
        for row in session.scalars(
            select(PositionMethod).join(Account).where(Account.source == _SOURCE)
        )
        if row.account_id in account_ids
    }
    for pk, account in accounts.items():
        for guid, method in proposals[pk].position_methods.items():
            security_id = security_ids[guid]
            row = existing.pop((account.id, security_id), None)
            if row is None:
                session.add(
                    PositionMethod(
                        account_id=account.id, security_id=security_id, method=method.lower()
                    )
                )
            else:
                row.method = method.lower()
    for row in existing.values():
        session.delete(row)


def _prices(
    session: Session,
    data: QuickenData,
    securities: dict[int, Security],
    read_at: datetime,
    counts: _Upserts,
) -> None:
    # Compare the last valid close in reader order, not intermediate prices for the same day.
    closes: dict[tuple[int, date], Decimal] = {}
    for quote in data.quotes:
        security = securities.get(quote.security_pk)
        if security is not None and quote.day is not None and quote.close is not None:
            closes[security.id, quote.day] = quote.close

    existing = {
        (row.security_id, row.date): row
        for row in session.scalars(
            select(Price)
            .join(Security)
            .where(Price.provider == _SOURCE, Security.source == _SOURCE)
        )
    }
    for (security_id, day), close in closes.items():
        row = existing.get((security_id, day))
        if row is None:
            session.add(
                Price(
                    security_id=security_id,
                    date=day,
                    provider=_SOURCE,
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


def _categories(session: Session, data: QuickenData, unfiltered: QuickenData) -> dict[str, int]:
    existing = _by_ref(session, Category)
    kept_category_pks = {
        entry.category_pk for entry in data.entries if entry.category_pk is not None
    }
    all_used_category_pks = {
        entry.category_pk for entry in unfiltered.entries if entry.category_pk is not None
    }
    left_out_only_pks = all_used_category_pks - kept_category_pks
    records = {record.pk: record for record in data.categories}
    selected_pks = {
        pk
        for pk in left_out_only_pks
        if (record := records.get(pk)) is not None and record.guid in existing
    }
    complete_pks: set[int] = set()
    for seed_pk in kept_category_pks:
        pk: int | None = seed_pk
        path: set[int] = set()
        while pk is not None and pk not in complete_pks and pk not in path:
            record = records.get(pk)
            if record is None:
                break
            path.add(pk)
            pk = record.parent_pk
        selected_pks.update(path)
        complete_pks.update(path)
    for seed_pk in selected_pks.copy():
        pk = seed_pk
        path = set()
        while pk is not None and pk not in complete_pks and pk not in path:
            record = records.get(pk)
            if record is None or record.guid not in existing:
                break
            path.add(pk)
            pk = record.parent_pk
        selected_pks.update(path)
        complete_pks.update(path)

    categories: dict[int, Category] = {}
    for record in data.categories:
        if record.pk not in selected_pks:
            continue
        row = existing.get(record.guid)
        if row is None:
            row = Category(source=_SOURCE, source_ref=record.guid, name=record.name)
            session.add(row)
        else:
            row.name = record.name
        categories[record.pk] = row
    session.flush()
    for record in data.categories:
        if record.pk not in selected_pks:
            continue
        parent = categories.get(record.parent_pk) if record.parent_pk is not None else None
        categories[record.pk].parent_id = parent.id if parent is not None else None
    return {
        record.guid: categories[record.pk].id
        for record in data.categories
        if record.pk in categories
    }


def _tags(session: Session, drafts: list[mapping.ActivityDraft]) -> dict[str, Tag]:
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
    drafts: list[mapping.ActivityDraft],
    activities: dict[str, Activity],
    category_ids: dict[str, int],
) -> set[str]:
    tags = _tags(session, drafts)
    lines_by_activity: dict[int, dict[int, ActivityLine]] = defaultdict(dict)
    for line in session.scalars(
        select(ActivityLine).join(Activity).where(Activity.source == _SOURCE)
    ):
        lines_by_activity[line.activity_id][line.sequence] = line
    tags_by_activity: dict[int, dict[int, ActivityTag]] = defaultdict(dict)
    for link in session.scalars(
        select(ActivityTag)
        .join(Activity)
        .where(Activity.source == _SOURCE, ActivityTag.origin == _SOURCE)
    ):
        tags_by_activity[link.activity_id][link.tag_id] = link

    changed: set[str] = set()
    for draft in drafts:
        activity_id = activities[draft.guid].id
        existing_lines = lines_by_activity.get(activity_id, {})
        for line in draft.lines:
            values = {
                "category_id": category_ids[line.category_guid] if line.category_guid else None,
                "amount": line.amount,
                "is_transfer": line.is_transfer,
            }
            row = existing_lines.pop(line.sequence, None)
            if row is None:
                session.add(ActivityLine(activity_id=activity_id, sequence=line.sequence, **values))
                changed.add(draft.guid)
            elif _refresh(row, **values):
                changed.add(draft.guid)
        for row in existing_lines.values():
            session.delete(row)
            changed.add(draft.guid)

        existing_tags = tags_by_activity.get(activity_id, {})
        tag_ids = {tags[name.casefold()].id for name in draft.tags}
        for tag_id in sorted(tag_ids - existing_tags.keys()):
            session.add(ActivityTag(activity_id=activity_id, tag_id=tag_id, origin=_SOURCE))
            changed.add(draft.guid)
        for tag_id in existing_tags.keys() - tag_ids:
            session.delete(existing_tags[tag_id])
            changed.add(draft.guid)
    return changed


def _activities(
    session: Session,
    drafts: list[mapping.ActivityDraft],
    account_ids: dict[str | None, int],
    security_ids: dict[str | None, int],
    category_ids: dict[str, int],
) -> tuple[dict[str, Activity], list[Activity], set[str], set[str]]:
    existing = _by_ref(session, Activity)
    activities = {}
    added: set[str] = set()
    changed: set[str] = set()
    for draft in drafts:
        values = {
            "account_id": account_ids[draft.account_guid],
            "security_id": (
                security_ids[draft.security_guid] if draft.security_guid is not None else None
            ),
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
        row = existing.pop(draft.guid, None)
        if row is None:
            row = Activity(source=_SOURCE, source_ref=draft.guid, **values)
            session.add(row)
            added.add(draft.guid)
        elif _refresh(row, **values):
            changed.add(draft.guid)
        activities[draft.guid] = row
    session.flush()
    changed.update(_activity_metadata(session, drafts, activities, category_ids))
    return activities, list(existing.values()), added, changed


def _activity_links(
    session: Session,
    drafts: list[mapping.ActivityDraft],
    activities: dict[str, Activity],
) -> tuple[set[str], int]:
    assignments: dict[int, list[LotAssignment]] = defaultdict(list)
    for row in session.scalars(
        select(LotAssignment)
        .join(Activity, Activity.id == LotAssignment.activity_id)
        .where(Activity.source == _SOURCE)
        .order_by(LotAssignment.id)
    ):
        assignments[row.activity_id].append(row)
    changed: set[str] = set()
    dropped = 0
    for draft in drafts:
        row = activities[draft.guid]
        partner = (
            activities.get(draft.transfer_partner) if draft.transfer_partner is not None else None
        )
        pair_id = partner.id if partner is not None else None
        if row.transfer_pair_id != pair_id:
            row.transfer_pair_id = pair_id
            changed.add(draft.guid)
        existing = assignments.get(row.id, [])
        quantities: dict[int, Decimal] = defaultdict(lambda: _ZERO)
        for guid, units in draft.lot_assignments:
            purchase = activities.get(guid)
            if purchase is None:
                dropped += 1
            else:
                quantities[purchase.id] = _add_exact(quantities[purchase.id], units)
        ordered = list(quantities.items())
        stored = [(assignment.lot_activity_id, assignment.quantity) for assignment in existing]
        if stored != ordered:
            if existing:
                session.execute(delete(LotAssignment).where(LotAssignment.activity_id == row.id))
            session.add_all(
                LotAssignment(activity_id=row.id, lot_activity_id=purchase_id, quantity=units)
                for purchase_id, units in ordered
            )
            changed.add(draft.guid)
    return changed, dropped


def _lots(
    session: Session,
    data: QuickenData,
    positions: dict[int, tuple[int, int]],
    counts: _Lots,
) -> tuple[dict[tuple[int, int], tuple[Decimal, Decimal]], list[Lot]]:
    existing = _by_ref(session, Lot)
    holdings: dict[tuple[int, int], tuple[Decimal, Decimal]] = {}
    for record in data.lots:
        key = positions.get(record.position_pk)
        if key is None:
            continue
        acquired, initial, units, cost = (
            record.acquired,
            record.initial_units,
            record.latest_units,
            record.latest_cost,
        )
        if acquired is None or initial is None or units is None or cost is None:
            counts.skipped += 1
            continue
        account_id, security_id = key
        values = {
            "account_id": account_id,
            "security_id": security_id,
            "acquired": acquired,
            "quantity": initial,
            "cost_basis": cost,
            "open_quantity": units,
            "origin": _SOURCE,
        }
        row = existing.pop(record.guid, None)
        if row is None:
            session.add(Lot(source=_SOURCE, source_ref=record.guid, **values))
            counts.added += 1
        else:
            counts.changed += _refresh(row, **values)
        previous_units, previous_cost = holdings.get(key, (_ZERO, _ZERO))
        holdings[key] = (_add_exact(previous_units, units), _add_exact(previous_cost, cost))
    return holdings, list(existing.values())


def _remove_activities(session: Session, activities: list[Activity]) -> None:
    for ids in batched((row.id for row in activities), _BATCH_SIZE):
        session.execute(delete(ActivityLine).where(ActivityLine.activity_id.in_(ids)))
        session.execute(delete(ActivityTag).where(ActivityTag.activity_id.in_(ids)))
        session.execute(
            delete(LotAssignment).where(
                or_(LotAssignment.activity_id.in_(ids), LotAssignment.lot_activity_id.in_(ids))
            )
        )
        session.execute(
            update(Activity).where(Activity.transfer_pair_id.in_(ids)).values(transfer_pair_id=None)
        )
    for row in activities:
        session.delete(row)


def _snapshots(
    session: Session,
    data: QuickenData,
    accounts: dict[int, Account],
    holdings: dict[tuple[int, int], tuple[Decimal, Decimal]],
    day: date,
) -> int:
    for ids in batched((account.id for account in accounts.values()), _BATCH_SIZE):
        session.execute(
            delete(HoldingSnapshot).where(
                HoldingSnapshot.account_id.in_(ids),
                HoldingSnapshot.origin == _SOURCE,
                HoldingSnapshot.date >= day,
            )
        )
    position_pks = {position.pk for position in data.positions}
    cash: dict[int, Decimal] = defaultdict(lambda: _ZERO)
    for txn in data.transactions:
        if (
            txn.day is not None
            and (
                txn.day <= day
                or (txn.position_pk in position_pks and txn.units is not None and txn.units != 0)
            )
            and txn.amount is not None
            and txn.ztype not in _NON_CASH_TYPES
        ):
            cash[txn.account_pk] = _add_exact(cash[txn.account_pk], txn.amount)
    rows = [
        HoldingSnapshot(
            account_id=account_id,
            security_id=security_id,
            date=day,
            quantity=units,
            cost_basis=cost,
            origin=_SOURCE,
        )
        for (account_id, security_id), (units, cost) in holdings.items()
        if units
    ]
    rows.extend(
        HoldingSnapshot(account_id=account.id, date=day, quantity=cash[pk], origin=_SOURCE)
        for pk, account in accounts.items()
    )
    session.add_all(rows)
    return len(rows)


def _store(
    session: Session,
    data: QuickenData,
    unfiltered: QuickenData,
    read_at: datetime,
    today: date,
    summary: _Summary,
) -> None:
    accounts, proposals = _accounts(session, data, summary.accounts)
    securities = _securities(session, data, accounts, summary.securities)
    account_ids = {row.source_ref: row.id for row in accounts.values()}
    security_ids = {row.source_ref: row.id for row in securities.values()}
    _position_methods(session, accounts, proposals, security_ids)
    _prices(session, data, securities, read_at, summary.prices)

    drafts, summary.warnings = mapping.map_transactions(data)
    category_ids = _categories(session, data, unfiltered)
    activities, removed_activities, added_activities, changed_activities = _activities(
        session, drafts, account_ids, security_ids, category_ids
    )
    link_changes, summary.lot_assignments_dropped = _activity_links(session, drafts, activities)
    summary.activities.added += len(added_activities)
    summary.activities.changed += len((changed_activities | link_changes) - added_activities)
    positions = {
        position.pk: (accounts[position.account_pk].id, securities[position.security_pk].id)
        for position in data.positions
        if position.account_pk in accounts
    }
    holdings, removed_lots = _lots(session, data, positions, summary.lots)
    session.flush()
    _remove_activities(session, removed_activities)
    for lot in removed_lots:
        session.delete(lot)
    summary.activities.removed = len(removed_activities)
    summary.lots.removed = len(removed_lots)
    summary.snapshots = _snapshots(session, data, accounts, holdings, today)


def import_quicken(
    session: Session,
    data: QuickenData,
    *,
    file_label: str,
    read_at: datetime,
    denylist: Path | None,
    today: date,
) -> ImportRun:
    """Import within a savepoint and leave commit or rollback to the caller.

    Callers must use SQLAlchemy-managed transaction and savepoint APIs. Raw SQLite SAVEPOINT or
    RELEASE statements, including through another helper or the driver, cannot be reliably detected
    and are unsupported.

    If flushing the caller's own pending changes fails, the session is already unusable.
    Recording the failed run can then raise PendingRollbackError.
    """
    started_at = utcnow()
    summary = _Summary()
    denylist_error: Exception | None = None
    try:
        if denylist is not None:
            summary.denylist_added = add_account_numbers(
                denylist, [account.account_number for account in data.accounts]
            )
    except Exception as exc:
        denylist_error = exc

    try:
        if denylist_error is not None:
            raise denylist_error
        unfiltered = data
        data, omitted_accounts = _filter_non_usd_accounts(session, data)
        with session.begin_nested():
            _store(session, data, unfiltered, read_at, today, summary)
            if omitted_accounts:
                noun = "account" if omitted_accounts == 1 else "accounts"
                verb = "was" if omitted_accounts == 1 else "were"
                summary.warnings.append(
                    f"{omitted_accounts} {noun} in another currency {verb} left out; "
                    "Duckets supports US dollars only for now."
                )
            run = ImportRun(
                source=_SOURCE,
                file_label=file_label,
                started_at=started_at,
                finished_at=utcnow(),
                status="ok",
                added=summary.activities.added + summary.lots.added,
                changed=summary.activities.changed + summary.lots.changed,
                removed=summary.activities.removed + summary.lots.removed,
                summary=json.dumps(asdict(summary)),
            )
            session.add(run)
            session.flush()
    except Exception as exc:
        error = denylist_error if denylist_error is not None else exc
        error_text = (
            str(error)
            if isinstance(error, ExistingAccountCurrencyChanged)
            else type(error).__name__
        )
        run = ImportRun(
            source=_SOURCE,
            file_label=file_label,
            started_at=started_at,
            finished_at=utcnow(),
            status="failed",
            added=0,
            changed=0,
            removed=0,
            summary=json.dumps({"error": error_text}),
        )
        session.add(run)
        session.flush()
    return run
