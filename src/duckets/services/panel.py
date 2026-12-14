"""Coming up, Income to come, and Watch beside Where You Stand."""

from collections.abc import Iterator
from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from duckets.models import (
    DeferredCompPayout,
    DeferredCompPlan,
    Employer,
    EquityAward,
    IncomeStream,
    Person,
)
from duckets.services.dates import KeyDateItem, key_dates
from duckets.services.equity import value_award
from duckets.services.insights import Insight, insights
from duckets.services.rules import age_date
from duckets.services.standing import award_label, where_you_stand
from duckets.text import mask_numbers

_INCOME_LABELS = {
    "social_security": "Social Security",
    "pension": "Pension",
    "other": "Other income",
}
_LATE_VEST_NOTE = "Vests after planned retirement; employer rules decide (later)"


@dataclass(frozen=True)
class IncomeItem:
    label: str
    person_id: int | None
    starts: date | None
    year: int | None
    monthly: Decimal | None
    amount: Decimal | None
    link: str | None
    note: str


@dataclass(frozen=True)
class Panel:
    coming_up: tuple[KeyDateItem, ...]
    income_to_come: tuple[IncomeItem, ...]
    watch: tuple[Insight, ...]


def _income_items(session: Session, today: date, person_id: int | None) -> Iterator[IncomeItem]:
    streams = select(IncomeStream, Person).join(Person, IncomeStream.person_id == Person.id)
    payouts = (
        select(DeferredCompPlan, DeferredCompPayout)
        .join(DeferredCompPlan.payouts)
        .where(DeferredCompPayout.year >= today.year)
    )
    awards = (
        select(EquityAward, Employer.name, Person.planned_retirement)
        .join(Employer, EquityAward.employer_id == Employer.id)
        .join(Person, EquityAward.person_id == Person.id)
        .where(Person.planned_retirement.is_not(None))
        .options(selectinload(EquityAward.tranches))
    )
    if person_id is not None:
        streams = streams.where(IncomeStream.person_id == person_id)
        payouts = payouts.where(DeferredCompPlan.person_id == person_id)
        awards = awards.where(EquityAward.person_id == person_id)

    for stream, person in session.execute(streams):
        start = stream.start_date
        if start is None:
            age = stream.start_age
            if age is None:
                raise ValueError(f"income stream {stream.id} has no start date or start age")
            years = int(age)
            start = age_date(person.birth_date, years, int((age - years) * 12))
        if start >= today:
            yield IncomeItem(
                f"{mask_numbers(person.name)} · {_INCOME_LABELS[stream.kind]}",
                person.id,
                start,
                None,
                stream.monthly_amount,
                None,
                "/income",
                "",
            )

    for plan, payout in session.execute(payouts):
        yield IncomeItem(
            f"{mask_numbers(plan.name)} payout",
            plan.person_id,
            None,
            payout.year,
            None,
            payout.amount,
            f"/deferred-comp/{plan.id}",
            "",
        )

    for award, employer, retirement in session.execute(awards):
        assert retirement is not None
        tranches = [
            tranche
            for tranche in award.tranches
            if tranche.status == "unvested" and tranche.vest_date > retirement
        ]
        if not tranches:
            continue
        values = {row.tranche_id: row.value for row in value_award(session, award, today).tranches}
        label = award_label(employer, award)
        for tranche in tranches:
            units = format(tranche.units.normalize(), "f")
            yield IncomeItem(
                f"{label} vest: {units} units",
                award.person_id,
                tranche.vest_date,
                None,
                None,
                values[tranche.id],
                f"/awards/{award.id}",
                _LATE_VEST_NOTE,
            )


def _income_order(item: IncomeItem) -> tuple[date, str]:
    if item.starts is not None:
        return item.starts, item.label
    assert item.year is not None
    return date(item.year, 1, 1), item.label


def _mask_date_label(item: KeyDateItem) -> KeyDateItem:
    if item.kind == "derived" and item.link is not None and item.link.startswith("/awards/"):
        prefix, separator, units = item.label.rpartition(" vest: ")
        if separator:
            return replace(item, label=f"{mask_numbers(prefix)}{separator}{units}")
    return replace(item, label=mask_numbers(item.label))


def where_you_stand_panel(session: Session, today: date, person_id: int | None = None) -> Panel:
    if person_id is not None and (
        type(person_id) is not int
        or not -(2**63) <= person_id < 2**63
        or session.get(Person, person_id) is None
    ):
        raise LookupError("Person not found.")

    dates = key_dates(session, today)
    if person_id is not None:
        dates = [item for item in dates if item.person_id in (None, person_id)]
    return Panel(
        coming_up=tuple(_mask_date_label(item) for item in dates[:8]),
        income_to_come=tuple(sorted(_income_items(session, today, person_id), key=_income_order)),
        watch=tuple(insights(session, today, where_you_stand(session, today))),
    )
