"""Household Watch insights for Where You Stand."""

from collections import Counter, defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date
from decimal import ROUND_HALF_EVEN, Decimal, localcontext
from fractions import Fraction
from functools import cached_property

from sqlalchemy import and_, func, select
from sqlalchemy.orm import Session

from duckets.models import (
    Account,
    AccountSource,
    Activity,
    DeferredCompPlan,
    Employer,
    EngineRun,
    EquityAward,
    HoldingSnapshot,
    IncomeStream,
    Person,
    RealEstate,
)
from duckets.portfolio.numbers import differences, reconciliation_unavailable
from duckets.services.accounts import concentration_threshold
from duckets.services.common import STALE_PRICE, whole_money_text
from duckets.services.standing import Standing, _sum_exact, award_label
from duckets.services.valuation import HoldingValue, latest_engine_run, value_account
from duckets.text import mask_numbers

QUICKEN_STALE_DAYS = 7
RECHECK_DAYS = {"account_source": 90, "default": 365}
_INCOME_LABELS = {
    "social_security": "Social Security",
    "pension": "pension",
    "other": "other income",
}


@dataclass(frozen=True)
class Insight:
    kind: str
    key: str
    severity: str
    title: str
    detail: str
    link: str | None
    amount: Decimal | None
    fraction: Decimal | None


@dataclass(frozen=True)
class InsightContext:
    session: Session
    today: date
    standing: Standing

    @cached_property
    def run(self) -> EngineRun | None:
        return latest_engine_run(self.session)

    @cached_property
    def holdings(self) -> tuple[HoldingValue, ...]:
        run = self.run
        if run is None:
            return ()
        accounts = {
            item.account_id
            for group in self.standing.groups
            for item in group.items
            if item.kind == "account_source" and item.account_id is not None
        }
        return tuple(
            holding
            for account_id in sorted(accounts)
            for holding in value_account(self.session, account_id, run, self.today).holdings
        )


Rule = Callable[[InsightContext], list[Insight]]


def percent_text(fraction: Decimal) -> str:
    with localcontext(rounding=ROUND_HALF_EVEN):
        text = format(fraction, ".1%")
    return text.removesuffix(".0%") + "%" if text.endswith(".0%") else text


def _concentration(context: InsightContext) -> list[Insight]:
    net_worth = context.standing.net_worth
    if net_worth <= 0:
        return []
    session = context.session
    threshold = concentration_threshold(session)
    minimum = Fraction(threshold) * Fraction(net_worth)

    held: dict[int, list[Decimal]] = defaultdict(list)
    for holding in context.holdings:
        held[holding.security_id].append(holding.market_value)
    award_employers = {
        award_id: employer_id
        for award_id, employer_id in session.execute(
            select(EquityAward.id, EquityAward.employer_id)
        )
    }
    plan_employers = {
        plan_id: employer_id
        for plan_id, employer_id in session.execute(
            select(DeferredCompPlan.id, DeferredCompPlan.employer_id)
        )
    }
    awards: dict[int, list[Decimal]] = defaultdict(list)
    plans: dict[int, list[Decimal]] = defaultdict(list)
    for group in context.standing.groups:
        for item in group.items:
            if item.kind == "award" and item.counted:
                awards[award_employers[item.ref_id]].append(item.value)
            elif item.kind == "deferred_comp":
                plans[plan_employers[item.ref_id]].append(item.value)

    result: list[Insight] = []
    for employer in session.scalars(select(Employer)):
        security_id = employer.security_id
        parts = {
            "shares": (
                _sum_exact(held.get(security_id, [])) if security_id is not None else Decimal(0)
            ),
            "awards": _sum_exact(awards.get(employer.id, [])),
            "deferred comp": _sum_exact(plans.get(employer.id, [])),
        }
        exposure = _sum_exact(parts.values())
        if Fraction(exposure) < minimum:
            continue
        # Round the exact ratio once, half-even, at four decimal places.
        fraction = Decimal(f"{round(Fraction(exposure) * 10000 / Fraction(net_worth))}e-4")
        name = mask_numbers(employer.name)
        labels = [label for label, amount in parts.items() if amount != 0]
        part_text = f"{', '.join(labels[:-1])} and {labels[-1]}" if len(labels) > 1 else labels[0]
        result.append(
            Insight(
                "concentration",
                f"concentration:employer:{employer.id}",
                "warn",
                f"{name} is {percent_text(fraction)} of net worth",
                f"{whole_money_text(exposure)} across {name} {part_text}. "
                f"Your threshold is {percent_text(threshold)}.",
                f"/securities/{security_id}" if security_id is not None else None,
                exposure,
                fraction,
            )
        )
    return result


def _stale_quicken(context: InsightContext) -> list[Insight]:
    finished = context.standing.freshness.quicken_read_at
    if (
        finished is None
        or context.session.scalar(
            select(Account.id)
            .where(Account.is_included.is_(True), Account.source == "quicken")
            .limit(1)
        )
        is None
    ):
        return []
    days = (context.today - finished.astimezone(UTC).date()).days
    if days <= QUICKEN_STALE_DAYS:
        return []
    return [
        Insight(
            "stale",
            "stale:quicken",
            "warn",
            f"Quicken last read {days} days ago",
            "Read Quicken again to bring in recent transactions.",
            "/accounts",
            None,
            None,
        )
    ]


def _missing_snapshots(context: InsightContext) -> list[Insight]:
    today = context.today
    quarter_start = date(today.year, 3 * ((today.month - 1) // 3) + 1, 1)
    snapshots = (
        select(Account.id, Account.name, func.max(HoldingSnapshot.date))
        .outerjoin(
            HoldingSnapshot,
            and_(HoldingSnapshot.account_id == Account.id, HoldingSnapshot.origin == "snapshot"),
        )
        .where(
            Account.is_included.is_(True),
            Account.is_closed.is_(False),
            Account.tracking_mode == "holdings",
        )
        .group_by(Account.id, Account.name)
    )
    return [
        Insight(
            "stale",
            f"stale:snapshot:{account_id}",
            "info",
            f"No snapshot this quarter for {mask_numbers(name)}",
            f"Last snapshot {latest.isoformat()}." if latest is not None else "No snapshot yet.",
            f"/accounts/{account_id}",
            None,
            None,
        )
        for account_id, name, latest in context.session.execute(snapshots)
        if latest is None or latest < quarter_start
    ]


def _stale_prices(context: InsightContext) -> list[Insight]:
    securities = {
        holding.security_id
        for holding in context.holdings
        if holding.price is None or any(note.code == STALE_PRICE for note in holding.notes)
    }
    count = len(securities)
    if count == 0:
        return []
    title = (
        "1 security has a stale or missing price"
        if count == 1
        else f"{count} securities have stale or missing prices"
    )
    return [
        Insight(
            "stale",
            "stale:prices",
            "info",
            title,
            "Refresh prices to update them.",
            "/accounts",
            None,
            None,
        )
    ]


def _rechecks(context: InsightContext) -> list[Insight]:
    session = context.session
    result: list[Insight] = []

    def add(kind: str, ref_id: int, title: str, link: str, checked: date | None) -> None:
        days = RECHECK_DAYS.get(kind, RECHECK_DAYS["default"])
        if checked is not None and (context.today - checked).days <= days:
            return
        detail = (
            "Never checked."
            if checked is None
            else f"Last checked {checked.isoformat()}, more than {days} days ago."
        )
        result.append(
            Insight("stale", f"recheck:{kind}:{ref_id}", "info", title, detail, link, None, None)
        )

    awards = (
        select(EquityAward, Employer.name)
        .join(Employer, EquityAward.employer_id == Employer.id)
        .where(EquityAward.source == "manual")
    )
    for award, name in session.execute(awards):
        add(
            "award",
            award.id,
            f"Re-check {award_label(name, award)}",
            f"/awards/{award.id}",
            award.last_checked or award.as_of,
        )
    plans = select(DeferredCompPlan).where(
        DeferredCompPlan.source == "manual", DeferredCompPlan.balance.is_not(None)
    )
    for plan in session.scalars(plans):
        add(
            "deferred_comp",
            plan.id,
            f"Re-check {mask_numbers(plan.name)}",
            f"/deferred-comp/{plan.id}",
            plan.last_checked or plan.as_of,
        )
    streams = (
        select(IncomeStream, Person.name)
        .join(Person, IncomeStream.person_id == Person.id)
        .where(IncomeStream.source == "manual")
    )
    for stream, name in session.execute(streams):
        add(
            "income_stream",
            stream.id,
            f"Re-check {mask_numbers(name)}'s {_INCOME_LABELS[stream.kind]}",
            "/income",
            stream.last_checked or stream.as_of,
        )
    properties = select(RealEstate).where(
        RealEstate.source == "manual", RealEstate.value.is_not(None)
    )
    for property_ in session.scalars(properties):
        add(
            "real_estate",
            property_.id,
            f"Re-check {mask_numbers(property_.name)}",
            f"/real-estate/{property_.id}",
            property_.last_checked or property_.as_of,
        )
    sources = (
        select(AccountSource, Account.name)
        .join(Account, AccountSource.account_id == Account.id)
        .where(AccountSource.source == "manual", AccountSource.balance.is_not(None))
    )
    checked_dates: dict[tuple[int, str], list[date | None]] = defaultdict(list)
    for source, name in session.execute(sources):
        checked_dates[source.account_id, name].append(source.last_checked or source.as_of)
    for (account_id, name), dates in checked_dates.items():
        checked = None if None in dates else min(day for day in dates if day is not None)
        add(
            "account_source",
            account_id,
            f"Re-check the source balances for {mask_numbers(name)}",
            f"/accounts/{account_id}/sources",
            checked,
        )
    return result


def _reconciliation(context: InsightContext) -> list[Insight]:
    run = context.run
    if run is None:
        return []
    if reconciliation_unavailable(run):
        return [
            Insight(
                "reconciliation",
                "reconcile:unavailable",
                "warn",
                "Reconciliation is unavailable until the next Quicken read.",
                "",
                None,
                None,
                None,
            )
        ]
    counts = Counter(row.account_id for row in differences(context.session, run))
    if not counts:
        return []
    accounts = select(Account.id, Account.name).where(Account.id.in_(counts))
    return [
        Insight(
            "reconciliation",
            f"reconciliation:{account_id}",
            "warn",
            "1 holding differs from Quicken"
            if counts[account_id] == 1
            else f"{counts[account_id]} holdings differ from Quicken",
            mask_numbers(name),
            f"/accounts/{account_id}",
            None,
            None,
        )
        for account_id, name in context.session.execute(accounts)
    ]


def _placeholders(context: InsightContext) -> list[Insight]:
    rows = (
        select(Account.id, Account.name, Activity.quantity)
        .join(Activity, Activity.account_id == Account.id)
        .where(Account.is_included.is_(True), Activity.is_placeholder.is_(True))
    )
    accounts = {
        account_id: name
        for account_id, name, quantity in context.session.execute(rows)
        if quantity is not None and quantity != 0
    }
    return [
        Insight(
            "reconciliation",
            f"placeholder:{account_id}",
            "warn",
            "Quicken added placeholder shares; the history doesn't add up to the broker's count",
            mask_numbers(name),
            f"/accounts/{account_id}",
            None,
            None,
        )
        for account_id, name in accounts.items()
    ]


RULES: tuple[Rule, ...] = (
    _concentration,
    _stale_quicken,
    _missing_snapshots,
    _stale_prices,
    _rechecks,
    _reconciliation,
    _placeholders,
)


def insights(session: Session, today: date, standing: Standing) -> list[Insight]:
    if standing.person_id is not None:
        raise ValueError("Insights need the household view.")
    context = InsightContext(session, today, standing)
    return sorted(
        (item for rule in RULES for item in rule(context)),
        key=lambda item: (item.severity != "warn", item.key),
    )
