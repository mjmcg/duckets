"""Build the household's calendar from entered dates and current records."""

from dataclasses import dataclass
from datetime import date

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from duckets.models.employer import DeferredCompPayout, DeferredCompPlan, Employer, EquityAward
from duckets.models.household import Account, AccountOwner, AccountSource, Person
from duckets.models.household_extras import IncomeStream, KeyDate
from duckets.services.rules import _rmd_milestone, age_date
from duckets.text import mask_numbers

_INCOME_LABELS = {
    "social_security": "Social Security starts",
    "pension": "Pension starts",
    "other": "Income starts",
}


@dataclass(frozen=True)
class KeyDateItem:
    day: date
    label: str
    person_id: int | None
    kind: str
    link: str | None
    detail: str = ""


def _penalty_free_detail(session: Session, person_id: int) -> str:
    accounts = (
        select(Account)
        .join(Account.owners)
        .where(
            AccountOwner.person_id == person_id,
            Account.is_included.is_(True),
            Account.is_closed.is_(False),
        )
        .options(selectinload(Account.sources).joinedload(AccountSource.bucket))
        .order_by(Account.id)
    )
    parts = []
    for account in session.scalars(accounts):
        if account.plan_type == "409a":
            continue  # Paid on its own schedule: 59½ changes nothing.
        name = mask_numbers(account.name)
        if any(source.bucket.key == "tax_deferred" for source in account.sources):
            parts.append(name)
        elif any(
            source.bucket.key == "tax_free" and source.kind == "roth" for source in account.sources
        ):
            parts.append(f"{name} earnings")
    return f"Penalty-free: {', '.join(parts)}" if parts else ""


def key_dates(session: Session, today: date) -> list[KeyDateItem]:
    items: list[KeyDateItem] = []
    people = {person.id: person for person in session.scalars(select(Person))}
    for person in people.values():
        if person.is_dependent:
            continue  # No retirement ages, and a dependent can't have a retirement date.
        birth = person.birth_date
        rmd, rmd_day = _rmd_milestone(birth)
        items.extend(
            [
                KeyDateItem(age_date(birth, 55), "Turns 55", person.id, "derived", None),
                KeyDateItem(
                    age_date(birth, 59, 6),
                    "Turns 59½",
                    person.id,
                    "derived",
                    None,
                    detail=_penalty_free_detail(session, person.id),
                ),
                KeyDateItem(age_date(birth, 65), "Turns 65", person.id, "derived", None),
                KeyDateItem(rmd_day, f"RMDs begin (age {rmd})", person.id, "derived", None),
            ]
        )
        retirement = getattr(person, "planned_retirement", None)
        if retirement is not None:
            items.append(KeyDateItem(retirement, "Planned retirement", person.id, "entered", None))

    awards = (
        select(EquityAward, Employer.name)
        .join(Employer, EquityAward.employer_id == Employer.id)
        .options(selectinload(EquityAward.tranches))
    )
    for award, employer_name in session.execute(awards):
        label = f"{employer_name} {award.award_type.upper()}"
        link = f"/awards/{award.id}"
        for tranche in award.tranches:
            if tranche.status == "unvested":
                units = format(tranche.units.normalize(), "f")
                items.append(
                    KeyDateItem(
                        tranche.vest_date,
                        f"{label} vest: {units} units",
                        award.person_id,
                        "derived",
                        link,
                    )
                )
        if award.expires is not None:
            items.append(
                KeyDateItem(award.expires, f"{label} expires", award.person_id, "derived", link)
            )

    payouts = select(DeferredCompPlan.id, DeferredCompPlan.person_id, DeferredCompPayout.year).join(
        DeferredCompPlan.payouts
    )
    for plan_id, person_id, year in session.execute(payouts):
        items.append(
            KeyDateItem(
                date(year, 1, 1),
                f"Deferred comp payout {year}",
                person_id,
                "derived",
                f"/deferred-comp/{plan_id}",
            )
        )

    for stream in session.scalars(select(IncomeStream)):
        day = stream.start_date
        if day is None:
            age = stream.start_age
            if age is None:
                raise ValueError(f"income stream {stream.id} has no start date or start age")
            years = int(age)
            day = age_date(people[stream.person_id].birth_date, years, int((age - years) * 12))
        items.append(
            KeyDateItem(day, _INCOME_LABELS[stream.kind], stream.person_id, "derived", None)
        )

    for entry in session.scalars(select(KeyDate).where(KeyDate.kind == "entered")):
        items.append(KeyDateItem(entry.date, entry.label, entry.person_id, "entered", None))

    return sorted(
        (item for item in items if item.day >= today), key=lambda item: (item.day, item.label)
    )
