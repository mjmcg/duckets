"""The household's net worth, account change and data freshness."""

from collections.abc import Iterable
from dataclasses import dataclass, replace
from datetime import date, datetime
from decimal import Decimal, localcontext
from fractions import Fraction

from sqlalchemy import func, select, tuple_, union_all
from sqlalchemy.orm import Session, selectinload

from duckets.models import (
    Account,
    AccountOwner,
    AccountSource,
    AccountValuation,
    Bucket,
    DeferredCompPlan,
    Employer,
    EngineRun,
    EquityAward,
    HoldingSnapshot,
    ImportRun,
    IncomeStream,
    Person,
    Price,
    RealEstate,
)
from duckets.services.common import (
    CHANGE_PARTIAL,
    NO_BUCKET,
    NO_ENGINE_RUN,
    NO_VALUE,
    SHARED_LINK,
    UNCONFIRMED,
    Note,
    money_text,
    whole_money_text,
)
from duckets.services.equity import value_award, value_deferred_comp
from duckets.services.rules import account_access_rule, rmd_age
from duckets.services.valuation import AccountValue, latest_engine_run, source_values, value_account
from duckets.text import mask_numbers

ACCOUNTS_ONLY_NOTE = (
    "Investment and cash accounts at closing prices; hand-entered items not included."
)
_ZERO = Decimal("0")
_ONE = Decimal("1")
_SOURCE_LABELS = {"pre_tax": "Pre-tax", "roth": "Roth", "after_tax": "After-tax", "whole": "Whole"}


@dataclass(frozen=True)
class StandingItem:
    kind: str
    ref_id: int
    account_id: int | None
    label: str
    value: Decimal
    counted: bool
    share: Decimal
    joint: bool
    access_rule: str
    link: str
    linked_account_id: int | None
    notes: tuple[Note, ...]
    detail: str = ""
    split_hand_entered: bool = False


@dataclass(frozen=True)
class BucketGroup:
    key: str
    label: str
    total: Decimal
    fraction: Decimal | None
    note: str
    shown_not_counted: Decimal
    items: tuple[StandingItem, ...]
    unrealized_gain: Decimal | None = None


@dataclass(frozen=True)
class Freshness:
    quicken_read_at: datetime | None
    snapshot_on: date | None
    prices_fetched_at: datetime | None


@dataclass(frozen=True)
class Standing:
    today: date
    person_id: int | None
    net_worth: Decimal
    change: Decimal | None
    change_since: date | None
    change_note: str
    groups: tuple[BucketGroup, ...]
    freshness: Freshness
    hand_entered_count: int
    household_items_hidden: int
    notes: tuple[Note, ...]


@dataclass(frozen=True)
class AccountLinks:
    folded: dict[int, str]
    shared: frozenset[int]


def account_links(session: Session) -> AccountLinks:
    """Distinguish account ids linked once from ids shared by multiple links."""
    folded: dict[int, str] = {}
    shared: set[int] = set()
    for kind, ids in (
        ("deferred_comp", select(DeferredCompPlan.account_id)),
        (
            "real_estate",
            union_all(select(RealEstate.account_id), select(RealEstate.mortgage_account_id)),
        ),
    ):
        for account_id in session.scalars(ids):
            if account_id is None or account_id in shared:
                continue
            if account_id in folded:
                del folded[account_id]
                shared.add(account_id)
            else:
                folded[account_id] = kind
    return AccountLinks(folded, frozenset(shared))


def award_label(employer_name: str, award: EquityAward) -> str:
    return mask_numbers(
        f"{employer_name} {award.award_type.upper()} · granted {award.grant_date:%b %Y}"
    )


def _sum_exact(values: Iterable[Decimal]) -> Decimal:
    amounts = list(values)
    # Preserve every input place and allow carry from all terms.
    least_place = min(0, min((int(amount.as_tuple().exponent) for amount in amounts), default=0))
    most_place = max(0, max((amount.adjusted() for amount in amounts), default=0))
    with localcontext(prec=most_place - least_place + len(str(len(amounts))) + 1):
        return sum(amounts, _ZERO)


def _multiply(amount: Decimal, share: Decimal) -> Decimal:
    with localcontext(prec=len(amount.as_tuple().digits) + len(share.as_tuple().digits)):
        return amount * share


def _share(account: Account, person_id: int | None) -> Decimal | None:
    if person_id is None:
        return _ONE
    return next((owner.share for owner in account.owners if owner.person_id == person_id), None)


def _unique_notes(notes: Iterable[Note]) -> tuple[Note, ...]:
    by_code: dict[str, Note] = {}
    for note in notes:
        by_code.setdefault(note.code, note)
    return tuple(by_code.values())


def _account_items(
    account: Account, value: AccountValue, today: date, share: Decimal
) -> Iterable[tuple[str, StandingItem]]:
    split = len(account.sources) > 1
    sources = {source.id: source for source in account.sources}
    name = mask_numbers(account.name)
    mapping_notes = (
        ()
        if account.mapping_confirmed
        else (Note(UNCONFIRMED, "Account mapping isn't confirmed yet."),)
    )
    for source in source_values(account, value, today):
        row = sources[source.source_id]
        access_rule = account_access_rule(account, source.bucket_key, source.kind)
        yield (
            source.bucket_key,
            StandingItem(
                kind="account_source",
                ref_id=source.source_id,
                account_id=account.id,
                label=f"{name} · {_SOURCE_LABELS[source.kind]}" if split else name,
                value=_multiply(source.value, share),
                counted=True,
                share=share,
                joint=len(account.owners) > 1,
                access_rule=access_rule,
                link=f"/accounts/{account.id}",
                linked_account_id=account.id if split else None,
                notes=_unique_notes((*value.notes, *source.notes, *mapping_notes)),
                detail=access_rule,
                split_hand_entered=split and row.source == "manual" and row.balance is not None,
            ),
        )


def _date_text(day: date) -> str:
    return f"{day:%b} {day.day}, {day.year}"


def _payout_detail(plan: DeferredCompPlan) -> str:
    years = [str(year) for year in sorted({payout.year for payout in plan.payouts})]
    if not years:
        return ""
    if len(years) == 1:
        return f"Paid out {years[0]}"
    return f"Paid out {', '.join(years[:-1])} and {years[-1]}"


def _employer_items(
    session: Session,
    run: EngineRun | None,
    today: date,
    person_id: int | None,
    links: AccountLinks,
) -> Iterable[StandingItem]:
    awards = select(EquityAward, Employer.name).join(
        Employer, EquityAward.employer_id == Employer.id
    )
    plans = select(DeferredCompPlan)
    if person_id is not None:
        awards = awards.where(EquityAward.person_id == person_id)
        plans = plans.where(DeferredCompPlan.person_id == person_id)
    for award, employer_name in session.execute(awards):
        value = value_award(session, award, today)
        if not any(tranche.status in ("vested", "unvested") for tranche in value.tranches):
            continue
        terms = []
        if award.strike is not None:
            terms.append(f"Strike {money_text(award.strike)}")
        if award.expires is not None:
            terms.append(f"expire {_date_text(award.expires)}")
        item = StandingItem(
            "award",
            award.id,
            None,
            award_label(employer_name, award),
            value.counted_value,
            True,
            _ONE,
            False,
            "",
            f"/awards/{award.id}",
            None,
            value.notes,
            detail=" · ".join(terms),
        )
        yield item
        if value.unvested_value != _ZERO:
            vest_dates = sorted(
                {
                    tranche.vest_date
                    for tranche in value.tranches
                    if tranche.status == "unvested" and tranche.vest_date is not None
                }
            )
            vest_prefix = "Vest from" if len(vest_dates) > 1 else "Vest"
            yield replace(
                item,
                label=f"{item.label} · unvested",
                value=value.unvested_value,
                counted=False,
                detail=f"{vest_prefix} {_date_text(vest_dates[0])}" if vest_dates else "",
            )
    for plan in session.scalars(plans):
        if plan.account_id is not None and plan.account_id in links.shared:
            amount, notes = _ZERO, (_shared_note(session.get_one(Account, plan.account_id)),)
        else:
            plan_value = value_deferred_comp(session, plan, run, today)
            amount = plan_value.value if plan_value.value is not None else _ZERO
            notes = plan_value.notes
        yield StandingItem(
            "deferred_comp",
            plan.id,
            plan.account_id,
            mask_numbers(plan.name),
            amount,
            True,
            _ONE,
            False,
            "",
            f"/deferred-comp/{plan.id}",
            None,
            notes,
            detail=_payout_detail(plan),
        )


def _shared_note(account: Account) -> Note:
    name = mask_numbers(account.name)
    ending = (
        "is listed once as its own account."
        if account.is_included
        else "is left out of the totals."
    )
    return Note(SHARED_LINK, f"{name} is linked to more than one item and {ending}")


def _property_item(
    session: Session,
    property_row: RealEstate,
    run: EngineRun | None,
    today: date,
    links: AccountLinks,
) -> StandingItem:
    amounts: list[Decimal] = []
    notes: list[Note] = []
    shared_notes: dict[int, Note] = {}
    account_id = property_row.account_id
    if account_id is None or (run is None and account_id not in links.shared):
        if property_row.value is not None:
            amounts.append(property_row.value)
        elif account_id is None:
            notes.append(Note(NO_VALUE, "no value entered"))
    for linked_id in (account_id, property_row.mortgage_account_id):
        if linked_id is None:
            continue
        if linked_id in links.shared:
            if linked_id not in shared_notes:
                shared_notes[linked_id] = _shared_note(session.get_one(Account, linked_id))
        elif run is None:
            notes.append(Note(NO_ENGINE_RUN, "no engine run yet"))
        else:
            value = value_account(session, linked_id, run, today)
            amounts.append(value.total)
            notes.extend(value.notes)
    return StandingItem(
        "real_estate",
        property_row.id,
        account_id,
        mask_numbers(property_row.name),
        _sum_exact(amounts),
        True,
        _ONE,
        False,
        "",
        f"/real-estate/{property_row.id}",
        property_row.mortgage_account_id,
        (*_unique_notes(notes), *shared_notes.values()),
    )


def _taxable_gain(
    items: tuple[StandingItem, ...], values: dict[int, AccountValue]
) -> Decimal | None:
    gains: list[Decimal] = []
    for item in items:
        if item.account_id is None or item.linked_account_id is not None:
            continue
        for holding in values[item.account_id].holdings:
            if holding.price is not None and holding.cost_basis is not None:
                gain = _sum_exact([holding.market_value, holding.cost_basis.copy_negate()])
                gains.append(_multiply(gain, item.share))
    return _sum_exact(gains) if gains else None


def _group_note(
    key: str,
    items: tuple[StandingItem, ...],
    shown_not_counted: Decimal,
    person_id: int | None,
    accounts: dict[int, Account],
    unrealized_gain: Decimal | None,
) -> str:
    if key == "taxable":
        if unrealized_gain is None:
            return ""
        if unrealized_gain < _ZERO:
            return f"Unrealized loss {whole_money_text(unrealized_gain.copy_abs())}"
        return f"Unrealized gain {whole_money_text(unrealized_gain)}"
    if key == "tax_deferred":
        held = [accounts[item.account_id] for item in items if item.account_id is not None]
        # A 409A has no 59½ rule and no required withdrawals.
        ruled = [account for account in held if account.plan_type != "409a"]
        if held and not ruled:
            return ""
        ages = {
            rmd_age(owner.person.birth_date)
            for account in ruled
            for owner in account.owners
            if person_id is None or owner.person_id == person_id
        }
        if len(ages) == 1:
            (age,) = ages
            retirement_age = "70½" if age == Decimal("70.5") else str(int(age))
            return f"Penalty-free after 59½ · RMDs from {retirement_age}"
        return "Penalty-free after 59½ · RMDs by birth year"
    if key == "tax_free":
        roth_ids = {
            source.id
            for account in accounts.values()
            for source in account.sources
            if source.kind == "roth"
        }
        return "No RMDs on Roth accounts" if any(item.ref_id in roth_ids for item in items) else ""
    if key == "employer" and shown_not_counted != _ZERO:
        return f"{whole_money_text(shown_not_counted)} unvested shown, not counted"
    return {
        "real_estate": "Net of mortgages",
        "liabilities": "Subtracted from net worth",
    }.get(key, "")


def _fraction(total: Decimal, assets: Decimal) -> Decimal:
    # Round the exact ratio so intermediate precision cannot move a half-even tie.
    units = round(Fraction(total) / Fraction(assets) * 10000)
    with localcontext(prec=5):
        return Decimal(units).scaleb(-4)


def _latest_valuations(
    session: Session, run_id: int, day: date, account_ids: Iterable[int]
) -> dict[int, AccountValuation]:
    row = AccountValuation
    latest_days = (
        select(row.account_id, func.max(row.date))
        .where(row.engine_run_id == run_id, row.date <= day, row.account_id.in_(account_ids))
        .group_by(row.account_id)
    )
    rows = select(row).where(
        row.engine_run_id == run_id, tuple_(row.account_id, row.date).in_(latest_days)
    )
    return {value.account_id: value for value in session.scalars(rows)}


def _change_since(
    session: Session, run: EngineRun, today: date, since: date, shares: dict[int, Decimal]
) -> tuple[Decimal | None, Note | None]:
    then = _latest_valuations(session, run.id, since, shares)
    if not then:
        return None, None
    now = _latest_valuations(session, run.id, today, then)
    changes = []
    for account_id, previous in then.items():
        current = now[account_id]
        delta = _sum_exact(
            [
                current.cash,
                current.market_value,
                previous.cash.copy_negate(),
                previous.market_value.copy_negate(),
            ]
        )
        changes.append(_multiply(delta, shares[account_id]))
    missing = len(shares) - len(then)
    note = None
    if missing:
        subject = "1 account has" if missing == 1 else f"{missing} accounts have"
        verb = "is" if missing == 1 else "are"
        note = Note(
            CHANGE_PARTIAL, f"{subject} no value on {since} and {verb} left out of the change."
        )
    return _sum_exact(changes), note


def _freshness(session: Session) -> Freshness:
    return Freshness(
        session.scalar(
            select(func.max(ImportRun.finished_at)).where(
                ImportRun.source == "quicken", ImportRun.status == "ok"
            )
        ),
        session.scalar(
            select(func.max(HoldingSnapshot.date)).where(HoldingSnapshot.origin == "snapshot")
        ),
        session.scalar(select(func.max(Price.fetched_at))),
    )


def _hand_entered_count(session: Session) -> int:
    return (
        sum(
            session.execute(
                select(func.count()).select_from(model).where(model.source == "manual")
            ).scalar_one()
            for model in (EquityAward, DeferredCompPlan, IncomeStream, RealEstate)
        )
        + session.execute(
            select(func.count(AccountSource.balance)).where(AccountSource.source == "manual")
        ).scalar_one()
    )


def where_you_stand(
    session: Session, today: date, person_id: int | None = None, since: date | None = None
) -> Standing:
    if since is not None and since > today:
        raise ValueError("The change date must be on or before today.")
    if person_id is not None and (
        type(person_id) is not int
        or not -(2**63) <= person_id < 2**63
        or session.get(Person, person_id) is None
    ):
        raise LookupError("Person not found.")

    run = latest_engine_run(session)
    links = account_links(session)
    buckets = session.scalars(select(Bucket).order_by(Bucket.is_liability, Bucket.sort_order)).all()
    items_by_bucket: dict[str, list[StandingItem]] = {bucket.key: [] for bucket in buckets}
    values: dict[int, AccountValue] = {}
    accounts: dict[int, Account] = {}
    shares: dict[int, Decimal] = {}
    notes: list[Note] = []
    hidden = no_bucket = 0
    if run is None:
        notes.append(Note(NO_ENGINE_RUN, "Read Quicken or import a snapshot to see your accounts."))
    else:
        query = (
            select(Account)
            .where(Account.is_included.is_(True))
            .options(
                selectinload(Account.owners).joinedload(AccountOwner.person),
                selectinload(Account.sources).joinedload(AccountSource.bucket),
            )
        )
        for account in session.scalars(query):
            share = _share(account, person_id)
            if share is not None and links.folded.get(account.id) != "real_estate":
                shares[account.id] = share
            if account.id in links.folded or (share is None and account.owners):
                continue
            value = value_account(session, account.id, run, today)
            if account.is_closed and value.total == _ZERO:
                continue
            if share is None:
                hidden += len(account.sources)
                continue
            if not account.sources:
                no_bucket += 1
                continue
            accounts[account.id], values[account.id] = account, value
            for key, item in _account_items(account, value, today, share):
                items_by_bucket[key].append(item)

    items_by_bucket["employer"].extend(_employer_items(session, run, today, person_id, links))
    properties = session.scalars(select(RealEstate)).all()
    if person_id is None:
        items_by_bucket["real_estate"].extend(
            _property_item(session, row, run, today, links) for row in properties
        )
    else:
        hidden += len(properties)

    totals = {
        key: _sum_exact(item.value for item in items if item.counted)
        for key, items in items_by_bucket.items()
    }
    assets = _sum_exact(
        totals[bucket.key]
        for bucket in buckets
        if not bucket.is_liability and totals[bucket.key] > _ZERO
    )
    groups = []
    for bucket in buckets:
        key = bucket.key
        items = tuple(
            sorted(
                items_by_bucket[key],
                key=lambda item: (item.kind, item.label.casefold(), item.ref_id, not item.counted),
            )
        )
        total = totals[key]
        fraction = _fraction(total, assets) if not bucket.is_liability and total > _ZERO else None
        not_counted = _sum_exact(item.value for item in items if not item.counted)
        unrealized_gain = _taxable_gain(items, values) if key == "taxable" else None
        groups.append(
            BucketGroup(
                key,
                bucket.label,
                total,
                fraction,
                _group_note(key, items, not_counted, person_id, accounts, unrealized_gain),
                not_counted,
                items,
                unrealized_gain,
            )
        )

    if no_bucket == 1:
        notes.append(Note(NO_BUCKET, "1 account has no bucket yet; map it in Accounts & Imports."))
    elif no_bucket > 1:
        notes.append(
            Note(
                NO_BUCKET,
                f"{no_bucket} accounts have no bucket yet; map them in Accounts & Imports.",
            )
        )
    change, change_note = None, ""
    if since is not None and run is not None:
        change, partial = _change_since(session, run, today, since, shares)
        if change is not None:
            change_note = ACCOUNTS_ONLY_NOTE
        if partial is not None:
            notes.append(partial)

    return Standing(
        today,
        person_id,
        _sum_exact(totals.values()),
        change,
        since,
        change_note,
        tuple(groups),
        _freshness(session),
        _hand_entered_count(session),
        hidden,
        tuple(notes),
    )
