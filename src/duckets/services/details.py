"""Read-only detail views and account-backed net worth history."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, localcontext
from fractions import Fraction
from itertools import groupby

from sqlalchemy import case, func, select
from sqlalchemy.orm import Session, selectinload

from duckets.models import (
    Account,
    AccountSource,
    AccountValuation,
    Activity,
    Bucket,
    HoldingSnapshot,
    ImportRun,
    Lot,
    Person,
    Price,
    ReconciliationRow,
    Security,
)
from duckets.models.portfolio import LOT_ORIGINS
from duckets.portfolio.numbers import UNITS_TOLERANCE
from duckets.prices.service import PROVIDER_PRECEDENCE, PricePoint, current_price
from duckets.services.accounts import _sqlite_id
from duckets.services.common import NO_ENGINE_RUN, UNCONFIRMED, Note, Origin
from duckets.services.rules import account_access_rule, age_date
from duckets.services.standing import (
    StandingItem,
    _multiply,
    _share,
    _sum_exact,
    account_links,
    where_you_stand,
)
from duckets.services.valuation import (
    AccountValue,
    HoldingValue,
    latest_engine_run,
    source_values,
    value_account,
)
from duckets.text import mask_numbers

ACTIVITY_LIMIT = 500
IMPORT_RUN_LIMIT = 5
_ZERO = Decimal("0")
_NO_RUN = Note(NO_ENGINE_RUN, "no engine run yet")


@dataclass(frozen=True)
class OwnerRow:
    person_id: int
    name: str
    share: Decimal


@dataclass(frozen=True)
class SourceDetail:
    source_id: int
    kind: str
    bucket_key: str
    balance: Decimal | None
    value: Decimal | None
    access_rule: str
    source: str
    source_note: str | None
    as_of: date | None
    last_checked: date | None
    notes: tuple[Note, ...]


@dataclass(frozen=True)
class HoldingDetail:
    security_id: int
    symbol: str | None
    name: str
    units: Decimal
    price: Decimal | None
    price_origin: Origin | None
    market_value: Decimal
    cost_basis: Decimal | None
    unrealized_gain: Decimal | None
    notes: tuple[Note, ...]


@dataclass(frozen=True)
class LotRow:
    lot_id: int
    security_id: int
    symbol: str | None
    acquired: date
    quantity: Decimal
    open_quantity: Decimal
    cost_basis: Decimal


@dataclass(frozen=True)
class ActivityRow:
    activity_id: int
    day: date
    activity_type: str
    security_id: int | None
    symbol: str | None
    quantity: Decimal | None
    unit_price: Decimal | None
    amount: Decimal | None
    fee: Decimal | None
    memo: str | None
    is_placeholder: bool


@dataclass(frozen=True)
class ReconciliationLine:
    security_id: int | None
    symbol: str | None
    status: str
    quicken_units: Decimal | None
    engine_units: Decimal | None
    quicken_cost: Decimal | None
    engine_cost: Decimal | None


@dataclass(frozen=True)
class ImportRunRow:
    import_run_id: int
    source: str
    started_at: datetime
    finished_at: datetime | None
    file_label: str | None
    status: str
    added: int
    changed: int
    removed: int


@dataclass(frozen=True)
class AccountDetail:
    account_id: int
    name: str
    account_type: str
    tracking_mode: str
    is_included: bool
    is_closed: bool
    mapping_confirmed: bool
    owners: tuple[OwnerRow, ...]
    cash: Decimal | None
    total: Decimal | None
    value_origin: Origin | None
    holdings: tuple[HoldingDetail, ...]
    sources: tuple[SourceDetail, ...]
    lots: dict[str, tuple[LotRow, ...]]
    activities: tuple[ActivityRow, ...]
    activity_count: int
    reconciliation: tuple[ReconciliationLine, ...]
    import_runs: tuple[ImportRunRow, ...]
    notes: tuple[Note, ...]


@dataclass(frozen=True)
class BucketHolding:
    security_id: int
    symbol: str | None
    name: str
    units: Decimal
    market_value: Decimal
    cost_basis: Decimal | None
    unrealized_gain: Decimal | None
    account_ids: tuple[int, ...]


@dataclass(frozen=True)
class BucketDetail:
    key: str
    label: str
    total: Decimal
    fraction: Decimal | None
    note: str
    shown_not_counted: Decimal
    items: tuple[StandingItem, ...]
    holdings: tuple[BucketHolding, ...]
    cash: Decimal
    unrealized_gain: Decimal | None


@dataclass(frozen=True)
class SecurityHolding:
    account_id: int
    account_name: str
    units: Decimal
    market_value: Decimal
    cost_basis: Decimal | None
    units_origin: str


@dataclass(frozen=True)
class Close:
    day: date
    close: Decimal
    provider: str


@dataclass(frozen=True)
class SecurityDetail:
    security_id: int
    symbol: str | None
    name: str
    security_type: str
    price: PricePoint | None
    holdings: tuple[SecurityHolding, ...]
    units: Decimal
    market_value: Decimal
    closes: tuple[Close, ...]
    notes: tuple[Note, ...]


@dataclass(frozen=True)
class HistoryPoint:
    day: date
    total: Decimal
    by_bucket: dict[str, Decimal]


def _gain(market_value: Decimal, cost_basis: Decimal | None, priced: bool) -> Decimal | None:
    if cost_basis is None or not priced:
        return None
    return _sum_exact((market_value, cost_basis.copy_negate()))


def _account_holdings(session: Session, value: AccountValue) -> tuple[HoldingDetail, ...]:
    holdings = []
    for holding in value.holdings:
        security = session.get_one(Security, holding.security_id)
        holdings.append(
            HoldingDetail(
                security.id,
                security.symbol,
                mask_numbers(security.name),
                holding.units,
                holding.price,
                holding.price_origin,
                holding.market_value,
                holding.cost_basis,
                _gain(holding.market_value, holding.cost_basis, holding.price is not None),
                holding.notes,
            )
        )
    return tuple(holdings)


def _account_sources(
    account: Account, value: AccountValue | None, today: date
) -> tuple[SourceDetail, ...]:
    allocations = (
        {row.source_id: row for row in source_values(account, value, today)}
        if value is not None
        else {}
    )
    sources = []
    for source in sorted(account.sources, key=lambda row: row.id):
        allocation = allocations.get(source.id)
        key = source.bucket.key
        sources.append(
            SourceDetail(
                source.id,
                source.kind,
                key,
                source.balance,
                allocation.value if allocation else None,
                account_access_rule(account, key, source.kind),
                source.source,
                source.source_note,
                source.as_of,
                source.last_checked,
                allocation.notes if allocation else (),
            )
        )
    return tuple(sources)


def _account_lots(session: Session, account_id: int) -> dict[str, tuple[LotRow, ...]]:
    by_origin: dict[str, list[LotRow]] = {origin: [] for origin in LOT_ORIGINS}
    rows = session.execute(
        select(Lot, Security.symbol)
        .join(Security, Security.id == Lot.security_id)
        .where(Lot.account_id == account_id)
        .order_by(Lot.security_id, Lot.acquired, Lot.id)
    )
    for lot, symbol in rows:
        # Quantities are stored as text; compare the decoded Decimals.
        if lot.open_quantity > UNITS_TOLERANCE:
            by_origin[lot.origin].append(
                LotRow(
                    lot.id,
                    lot.security_id,
                    symbol,
                    lot.acquired,
                    lot.quantity,
                    lot.open_quantity,
                    lot.cost_basis,
                )
            )
    return {origin: tuple(lots) for origin, lots in by_origin.items()}


def _account_activities(session: Session, account_id: int) -> tuple[ActivityRow, ...]:
    rows = session.execute(
        select(Activity, Security.symbol)
        .outerjoin(Security, Security.id == Activity.security_id)
        .where(Activity.account_id == account_id)
        .order_by(Activity.date.desc(), Activity.id.desc())
        .limit(ACTIVITY_LIMIT)
    )
    return tuple(
        ActivityRow(
            row.id,
            row.date,
            row.activity_type,
            row.security_id,
            symbol,
            row.quantity,
            row.unit_price,
            row.amount,
            row.fee,
            mask_numbers(row.memo) if row.memo is not None else None,
            row.is_placeholder,
        )
        for row, symbol in rows
    )


def _account_reconciliation(
    session: Session, account_id: int, run_id: int
) -> tuple[ReconciliationLine, ...]:
    row = ReconciliationRow
    rows = session.execute(
        select(row, Security.symbol)
        .outerjoin(Security, Security.id == row.security_id)
        .where(row.account_id == account_id, row.engine_run_id == run_id)
        .order_by(row.security_id.nulls_first(), row.id)
    )
    return tuple(
        ReconciliationLine(
            line.security_id,
            symbol,
            line.status,
            line.quicken_units,
            line.engine_units,
            line.quicken_cost,
            line.engine_cost,
        )
        for line, symbol in rows
    )


def _account_imports(session: Session, account: Account) -> tuple[ImportRunRow, ...]:
    sources = ["quicken"] if account.source == "quicken" else []
    has_snapshot = session.scalar(
        select(
            select(HoldingSnapshot.id)
            .where(HoldingSnapshot.account_id == account.id, HoldingSnapshot.origin == "snapshot")
            .exists()
        )
    )
    if has_snapshot:
        sources.append("snapshot")
    if not sources:
        return ()
    rows = session.scalars(
        select(ImportRun)
        .where(ImportRun.source.in_(sources))
        .order_by(ImportRun.started_at.desc(), ImportRun.id.desc())
        .limit(IMPORT_RUN_LIMIT)
    )
    return tuple(
        ImportRunRow(
            row.id,
            row.source,
            row.started_at,
            row.finished_at,
            mask_numbers(row.file_label) if row.file_label is not None else None,
            row.status,
            row.added,
            row.changed,
            row.removed,
        )
        for row in rows
    )


def account_detail(session: Session, account_id: int, today: date) -> AccountDetail:
    account = session.get(Account, account_id) if _sqlite_id(account_id) else None
    if account is None:
        raise LookupError("Account not found.")

    run = latest_engine_run(session)
    value = value_account(session, account_id, run, today) if run is not None else None
    notes = value.notes if value is not None else (_NO_RUN,)
    if not account.mapping_confirmed:
        notes += (Note(UNCONFIRMED, "Account mapping isn't confirmed yet."),)

    return AccountDetail(
        account_id=account.id,
        name=mask_numbers(account.name),
        account_type=account.account_type,
        tracking_mode=account.tracking_mode,
        is_included=account.is_included,
        is_closed=account.is_closed,
        mapping_confirmed=account.mapping_confirmed,
        owners=tuple(
            OwnerRow(owner.person_id, mask_numbers(owner.person.name), owner.share)
            for owner in sorted(account.owners, key=lambda row: row.person_id)
        ),
        cash=value.cash if value is not None else None,
        total=value.total if value is not None else None,
        value_origin=Origin(value.units_origin, run.as_of)
        if value is not None and run is not None
        else None,
        holdings=_account_holdings(session, value) if value is not None else (),
        sources=_account_sources(account, value, today),
        lots=_account_lots(session, account_id),
        activities=_account_activities(session, account_id),
        activity_count=session.execute(
            select(func.count()).select_from(Activity).where(Activity.account_id == account_id)
        ).scalar_one(),
        reconciliation=_account_reconciliation(session, account_id, run.id)
        if run is not None
        else (),
        import_runs=_account_imports(session, account),
        notes=notes,
    )


def _scale(amount: Decimal, factor: Fraction, places: int = 2) -> Decimal:
    if factor == 1:
        return amount
    # Round the exact rational product half-even, including at ties.
    scaled = Decimal(round(Fraction(amount) * factor * 10**places))
    with localcontext(prec=len(scaled.as_tuple().digits)):
        return scaled.scaleb(-places)


def _bucket_holding(
    security: Security, parts: list[tuple[HoldingValue, Fraction, int]]
) -> BucketHolding:
    units = _sum_exact(_scale(row.units, factor, 6) for row, factor, _ in parts)
    value = _sum_exact(_scale(row.market_value, factor) for row, factor, _ in parts)
    costs = [
        _scale(row.cost_basis, factor) for row, factor, _ in parts if row.cost_basis is not None
    ]
    cost = _sum_exact(costs) if len(costs) == len(parts) else None
    return BucketHolding(
        security.id,
        security.symbol,
        mask_numbers(security.name),
        units,
        value,
        cost,
        _gain(value, cost, all(row.price is not None for row, _, _ in parts)),
        tuple(sorted({account_id for _, _, account_id in parts})),
    )


def bucket_detail(
    session: Session, bucket_key: str, today: date, person_id: int | None = None
) -> BucketDetail:
    standing = where_you_stand(session, today, person_id)
    group = next((group for group in standing.groups if group.key == bucket_key), None)
    if group is None:
        raise LookupError("Bucket not found.")

    parts: dict[int, list[tuple[HoldingValue, Fraction, int]]] = defaultdict(list)
    cash = []
    run = latest_engine_run(session)
    if run is not None:
        values: dict[int, AccountValue] = {}
        for item in group.items:
            account_id = item.account_id
            if item.kind != "account_source" or account_id is None:
                continue
            if account_id not in values:
                values[account_id] = value_account(session, account_id, run, today)
            value = values[account_id]
            if value.total == 0 or item.value == 0:
                continue
            factor = Fraction(item.value) / Fraction(value.total)
            cash.append(_scale(value.cash, factor))
            for holding in value.holdings:
                parts[holding.security_id].append((holding, factor, account_id))

    holdings = sorted(
        (_bucket_holding(session.get_one(Security, key), rows) for key, rows in parts.items()),
        key=lambda row: (row.market_value.copy_negate(), row.security_id),
    )
    gains = [row.unrealized_gain for row in holdings if row.unrealized_gain is not None]
    return BucketDetail(
        group.key,
        group.label,
        group.total,
        group.fraction,
        group.note,
        group.shown_not_counted,
        group.items,
        tuple(holdings),
        _sum_exact(cash),
        _sum_exact(gains) if gains else None,
    )


def _closes(session: Session, security_id: int, today: date) -> tuple[Close, ...]:
    precedence = case(
        {provider: rank for rank, provider in enumerate(PROVIDER_PRECEDENCE)},
        value=Price.provider,
        else_=len(PROVIDER_PRECEDENCE),
    )
    rows = session.scalars(
        select(Price)
        .where(Price.security_id == security_id, Price.date.between(age_date(today, -5), today))
        .order_by(Price.date, precedence, Price.provider)
    )
    closes: dict[date, Close] = {}
    for row in rows:
        if row.date not in closes:
            closes[row.date] = Close(row.date, row.close, row.provider)
    return tuple(closes.values())


def security_detail(session: Session, security_id: int, today: date) -> SecurityDetail:
    security = session.get(Security, security_id) if _sqlite_id(security_id) else None
    if security is None:
        raise LookupError("Security not found.")

    run = latest_engine_run(session)
    holdings = []
    if run is not None:
        accounts = select(Account).where(Account.is_included.is_(True)).order_by(Account.id)
        for account in session.scalars(accounts):
            value = value_account(session, account.id, run, today)
            holding = next((row for row in value.holdings if row.security_id == security_id), None)
            if holding is not None:
                holdings.append(
                    SecurityHolding(
                        account.id,
                        mask_numbers(account.name),
                        holding.units,
                        holding.market_value,
                        holding.cost_basis,
                        value.units_origin,
                    )
                )

    return SecurityDetail(
        security.id,
        security.symbol,
        mask_numbers(security.name),
        security.security_type,
        current_price(session, security_id, today),
        tuple(holdings),
        _sum_exact(row.units for row in holdings),
        _sum_exact(row.market_value for row in holdings),
        _closes(session, security_id, today),
        (_NO_RUN,) if run is None else (),
    )


def net_worth_history(
    session: Session, today: date, person_id: int | None = None
) -> list[HistoryPoint]:
    if person_id is not None and (
        not _sqlite_id(person_id) or session.get(Person, person_id) is None
    ):
        raise LookupError("Person not found.")
    run = latest_engine_run(session)
    if run is None:
        return []

    links = account_links(session)
    accounts = {}
    query = (
        select(Account)
        .where(Account.is_included.is_(True))
        .options(
            selectinload(Account.owners),
            selectinload(Account.sources).joinedload(AccountSource.bucket),
        )
    )
    for account in session.scalars(query):
        share = _share(account, person_id)
        if share is not None and links.folded.get(account.id) != "real_estate":
            accounts[account.id] = (account, share)

    bucket_keys = tuple(session.scalars(select(Bucket.key)))
    rows = session.scalars(
        select(AccountValuation)
        .where(AccountValuation.engine_run_id == run.id, AccountValuation.date <= today)
        .order_by(AccountValuation.date)
    )
    latest: dict[int, tuple[tuple[str, Decimal], ...]] = {}
    points = []
    for day, updates in groupby(rows, key=lambda row: row.date):
        for row in updates:
            if row.account_id not in accounts:
                continue
            account, share = accounts[row.account_id]
            total = _sum_exact((row.cash, row.market_value))
            if links.folded.get(account.id) == "deferred_comp":
                latest[account.id] = (("employer", _multiply(total, share)),)
            else:
                # Split the stored total once so person shares add up to each household bucket.
                value = AccountValue(account.id, row.cash, (), total, "none", ())
                latest[account.id] = tuple(
                    (source.bucket_key, _multiply(source.value, share))
                    for source in source_values(account, value, today)
                )
        amounts: dict[str, list[Decimal]] = {key: [] for key in bucket_keys}
        for parts in latest.values():
            for key, amount in parts:
                amounts[key].append(amount)
        by_bucket = {key: _sum_exact(parts) for key, parts in amounts.items()}
        points.append(HistoryPoint(day, _sum_exact(by_bucket.values()), by_bucket))
    return points
