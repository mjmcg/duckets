"""Read-only detail views and account-backed net worth history."""

from collections import defaultdict
from collections.abc import Iterable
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
    DeferredCompPlan,
    Employer,
    EquityAward,
    HoldingSnapshot,
    ImportRun,
    Lot,
    Person,
    Price,
    RealEstate,
    ReconciliationRow,
    Security,
)
from duckets.models.portfolio import LOT_ORIGINS
from duckets.portfolio.numbers import UNITS_TOLERANCE, reconciliation_unavailable
from duckets.prices.service import PROVIDER_PRECEDENCE, PricePoint, current_price
from duckets.services.accounts import _sqlite_id
from duckets.services.common import NO_ENGINE_RUN, NO_GAIN, UNCONFIRMED, Note, Origin
from duckets.services.equity import AwardValue, DeferredCompValue, value_award, value_deferred_comp
from duckets.services.rules import account_access_rule, age_date
from duckets.services.standing import (
    StandingItem,
    _multiply,
    _share,
    _sum_exact,
    account_links,
    award_label,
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
    holdings_value: Decimal | None = None
    cost_basis: Decimal | None = None
    unrealized_gain: Decimal | None = None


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
    holdings_value: Decimal | None = None
    cost_basis: Decimal | None = None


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
class EmployerExposure:
    employer_id: int
    name: str
    shares: Decimal
    items: tuple[StandingItem, ...]
    total: Decimal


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
    cost_basis: Decimal | None = None
    unrealized_gain: Decimal | None = None
    employer: EmployerExposure | None = None


@dataclass(frozen=True)
class AwardDetail:
    award_id: int
    label: str
    person_id: int
    employer_id: int
    employer_name: str
    award_type: str
    grant_date: date
    units: Decimal
    strike: Decimal | None
    expires: date | None
    value: AwardValue
    item: StandingItem | None
    unvested_item: StandingItem | None


@dataclass(frozen=True)
class DeferredCompDetail:
    plan_id: int
    name: str
    person_id: int
    employer_id: int
    employer_name: str
    payout_trigger: str | None
    account_id: int | None
    value: DeferredCompValue
    item: StandingItem | None


@dataclass(frozen=True)
class Improvement:
    improvement_id: int
    day: date
    description: str
    amount: Decimal


@dataclass(frozen=True)
class RealEstateDetail:
    real_estate_id: int
    name: str
    value: Decimal | None
    cost_basis: Decimal | None
    account_id: int | None
    account_value: Decimal | None
    mortgage_account_id: int | None
    mortgage_name: str | None
    mortgage_balance: Decimal | None
    improvements: tuple[Improvement, ...]
    improvements_total: Decimal
    item: StandingItem | None


@dataclass(frozen=True)
class HistoryPoint:
    day: date
    total: Decimal
    by_bucket: dict[str, Decimal]


@dataclass(frozen=True)
class LeftOut:
    key: str
    label: str
    value: Decimal


@dataclass(frozen=True)
class HistorySummary:
    points: list[HistoryPoint]
    net_worth: Decimal
    covered: Decimal
    change: Decimal | None
    left_out: tuple[LeftOut, ...]


def _total_cost(costs: Iterable[Decimal | None]) -> Decimal | None:
    amounts = []
    for cost in costs:
        if cost is None:
            return None
        amounts.append(cost)
    return _sum_exact(amounts)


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
    holdings = _account_holdings(session, value) if value is not None else ()
    holdings_value = cost_basis = unrealized_gain = None
    if value is not None:
        holdings_value = _sum_exact(row.market_value for row in holdings)
        cost_basis = _total_cost(row.cost_basis for row in holdings)
        missing = sum(row.price is None or row.cost_basis is None for row in holdings)
        unrealized_gain = _gain(holdings_value, cost_basis, missing == 0)
        if missing:
            subject = "1 holding has" if missing == 1 else f"{missing} holdings have"
            notes += (Note(NO_GAIN, f"Total gain not shown: {subject} no price or cost."),)
    if (
        run is not None
        and reconciliation_unavailable(run)
        and account.is_included
        and account.tracking_mode == "transactions"
    ):
        notes += (
            Note(
                "RECONCILIATION_UNAVAILABLE",
                "Reconciliation is unavailable until the next Quicken read.",
            ),
        )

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
        holdings=holdings,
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
        holdings_value=holdings_value,
        cost_basis=cost_basis,
        unrealized_gain=unrealized_gain,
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
    cost = _total_cost(
        _scale(row.cost_basis, factor) if row.cost_basis is not None else None
        for row, factor, _ in parts
    )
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
    holdings_value = _sum_exact(row.market_value for row in holdings)
    cost_basis = _total_cost(row.cost_basis for row in holdings)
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
        _gain(
            holdings_value,
            cost_basis,
            bool(holdings) and all(row.unrealized_gain is not None for row in holdings),
        ),
        holdings_value,
        cost_basis,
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


def _household_items(session: Session, today: date) -> Iterable[StandingItem]:
    for group in where_you_stand(session, today).groups:
        yield from group.items


def _employer_exposure(
    session: Session, security_id: int, holdings: list[SecurityHolding], today: date
) -> EmployerExposure | None:
    employer = session.scalar(
        select(Employer).where(Employer.security_id == security_id).order_by(Employer.id).limit(1)
    )
    if employer is None:
        return None

    links = account_links(session)
    shares = _sum_exact(row.market_value for row in holdings if row.account_id not in links.folded)
    refs = {
        "award": set(
            session.scalars(select(EquityAward.id).where(EquityAward.employer_id == employer.id))
        ),
        "deferred_comp": set(
            session.scalars(
                select(DeferredCompPlan.id).where(DeferredCompPlan.employer_id == employer.id)
            )
        ),
    }
    items = tuple(
        item
        for item in _household_items(session, today)
        if item.counted and item.kind in refs and item.ref_id in refs[item.kind]
    )
    return EmployerExposure(
        employer.id,
        mask_numbers(employer.name),
        shares,
        items,
        _sum_exact((shares, *(item.value for item in items))),
    )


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

    price = current_price(session, security_id, today)
    market_value = _sum_exact(row.market_value for row in holdings)
    cost_basis = _total_cost(row.cost_basis for row in holdings) if holdings else None
    return SecurityDetail(
        security.id,
        security.symbol,
        mask_numbers(security.name),
        security.security_type,
        price,
        tuple(holdings),
        _sum_exact(row.units for row in holdings),
        market_value,
        _closes(session, security_id, today),
        (_NO_RUN,) if run is None else (),
        cost_basis,
        _gain(market_value, cost_basis, price is not None),
        _employer_exposure(session, security_id, holdings, today),
    )


def award_detail(session: Session, award_id: int, today: date) -> AwardDetail:
    award = session.get(EquityAward, award_id) if _sqlite_id(award_id) else None
    if award is None:
        raise LookupError("Award not found.")

    employer = session.get_one(Employer, award.employer_id)
    items = {
        item.counted: item
        for item in _household_items(session, today)
        if item.kind == "award" and item.ref_id == award.id
    }
    return AwardDetail(
        award.id,
        award_label(employer.name, award),
        award.person_id,
        award.employer_id,
        mask_numbers(employer.name),
        award.award_type,
        award.grant_date,
        award.units,
        award.strike,
        award.expires,
        value_award(session, award, today),
        items.get(True),
        items.get(False),
    )


def _counted_item(session: Session, today: date, kind: str, ref_id: int) -> StandingItem | None:
    return next(
        (
            item
            for item in _household_items(session, today)
            if item.kind == kind and item.ref_id == ref_id and item.counted
        ),
        None,
    )


def deferred_comp_detail(session: Session, plan_id: int, today: date) -> DeferredCompDetail:
    plan = session.get(DeferredCompPlan, plan_id) if _sqlite_id(plan_id) else None
    if plan is None:
        raise LookupError("Deferred comp plan not found.")

    employer = session.get_one(Employer, plan.employer_id)
    return DeferredCompDetail(
        plan.id,
        mask_numbers(plan.name),
        plan.person_id,
        plan.employer_id,
        mask_numbers(employer.name),
        plan.payout_trigger,
        plan.account_id,
        value_deferred_comp(session, plan, latest_engine_run(session), today),
        _counted_item(session, today, "deferred_comp", plan.id),
    )


def real_estate_detail(session: Session, real_estate_id: int, today: date) -> RealEstateDetail:
    row = session.get(RealEstate, real_estate_id) if _sqlite_id(real_estate_id) else None
    if row is None:
        raise LookupError("Property not found.")

    run = latest_engine_run(session)
    shared = account_links(session).shared

    def linked_value(account_id: int | None) -> Decimal | None:
        if run is None or account_id is None or account_id in shared:
            return None
        return value_account(session, account_id, run, today).total

    mortgage_id = row.mortgage_account_id
    mortgage = session.get_one(Account, mortgage_id) if mortgage_id is not None else None
    improvements = tuple(
        Improvement(item.id, item.date, mask_numbers(item.description), item.amount)
        for item in sorted(row.improvements, key=lambda item: (item.date, item.id))
    )
    return RealEstateDetail(
        row.id,
        mask_numbers(row.name),
        row.value,
        row.cost_basis,
        row.account_id,
        linked_value(row.account_id),
        mortgage_id,
        mask_numbers(mortgage.name) if mortgage is not None else None,
        linked_value(mortgage_id),
        improvements,
        _sum_exact(item.amount for item in improvements),
        _counted_item(session, today, "real_estate", row.id),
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


def history_summary(session: Session, today: date, person_id: int | None = None) -> HistorySummary:
    points = net_worth_history(session, today, person_id)
    standing = where_you_stand(session, today, person_id)
    last = points[-1] if points else None
    covered = last.total if last is not None else _ZERO
    change = _sum_exact((covered, points[0].total.copy_negate())) if points else None
    left_out = []
    for group in standing.groups:
        history_value = last.by_bucket[group.key] if last is not None else _ZERO
        remainder = _sum_exact((group.total, history_value.copy_negate()))
        if remainder != _ZERO:
            left_out.append(LeftOut(group.key, group.label, remainder))
    return HistorySummary(points, standing.net_worth, covered, change, tuple(left_out))
