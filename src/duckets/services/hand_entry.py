"""Read and replace hand-entered records without committing."""

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from sqlalchemy import Select, func, select
from sqlalchemy.orm import Session, selectinload
from sqlalchemy.sql import ColumnElement

from duckets.account_kinds import ADULT_529, KINDS, WRONG_PART
from duckets.db.base import Base, Provenance
from duckets.models import (
    Account,
    AccountOwner,
    AccountSource,
    AwardTranche,
    Bucket,
    DeferredCompPayout,
    DeferredCompPlan,
    Employer,
    EquityAward,
    Household,
    IncomeStream,
    KeyDate,
    Person,
    RealEstate,
    RealEstateImprovement,
    Security,
)
from duckets.models.employer import AWARD_TYPES, TRANCHE_STATUSES
from duckets.models.household import SOURCE_KINDS
from duckets.models.household_extras import DOLLAR_BASES, INCOME_KINDS
from duckets.services.accounts import SourceRow
from duckets.services.rules import _rmd_milestone, age_date


class InUse(Exception):
    """A record can't be deleted because other records refer to it: how many, by kind."""

    def __init__(self, message: str, uses: dict[str, int]) -> None:
        super().__init__(message)
        self.uses = uses


@dataclass(frozen=True)
class ProvenanceInput:
    source_note: str
    as_of: date
    last_checked: date | None


@dataclass(frozen=True)
class _ProvenanceRow:
    source: str
    source_ref: str | None
    source_note: str | None
    as_of: date | None
    last_checked: date | None


@dataclass(frozen=True)
class PersonRow:
    id: int
    household_id: int
    name: str
    birth_date: date
    planned_retirement: date | None
    is_dependent: bool


@dataclass(frozen=True)
class EmployerRow:
    id: int
    name: str
    security_id: int | None
    symbol: str | None


@dataclass(frozen=True)
class TrancheInput:
    vest_date: date
    units: Decimal
    status: str


@dataclass(frozen=True)
class TrancheRow(TrancheInput):
    id: int


@dataclass(frozen=True)
class AwardInput:
    person_id: int
    employer_id: int
    award_type: str
    grant_date: date
    units: Decimal
    strike: Decimal | None
    expires: date | None
    notes: str | None


@dataclass(frozen=True)
class AwardRow(AwardInput, _ProvenanceRow):
    id: int
    tranches: tuple[TrancheRow, ...]


@dataclass(frozen=True)
class PayoutInput:
    year: int
    amount: Decimal


@dataclass(frozen=True)
class DeferredCompInput:
    person_id: int
    employer_id: int
    name: str
    balance: Decimal | None
    account_id: int | None
    payout_trigger: str | None


@dataclass(frozen=True)
class DeferredCompRow(DeferredCompInput, _ProvenanceRow):
    id: int
    payouts: tuple[PayoutInput, ...]


@dataclass(frozen=True)
class IncomeStreamInput:
    person_id: int
    kind: str
    monthly_amount: Decimal
    start_date: date | None
    start_age: Decimal | None
    cola: bool
    survivor_fraction: Decimal
    dollars: str


@dataclass(frozen=True)
class IncomeStreamRow(IncomeStreamInput, _ProvenanceRow):
    id: int


@dataclass(frozen=True)
class ImprovementInput:
    date: date
    description: str
    amount: Decimal


@dataclass(frozen=True)
class ImprovementRow(ImprovementInput):
    id: int


@dataclass(frozen=True)
class RealEstateInput:
    name: str
    account_id: int | None
    value: Decimal | None
    cost_basis: Decimal | None
    mortgage_account_id: int | None


@dataclass(frozen=True)
class RealEstateRow(RealEstateInput, _ProvenanceRow):
    id: int
    improvements: tuple[ImprovementRow, ...]


@dataclass(frozen=True)
class KeyDateRow:
    id: int
    person_id: int | None
    date: date
    label: str
    kind: str


@dataclass(frozen=True)
class SourceInput:
    kind: str
    bucket_key: str
    balance: Decimal | None


def _sqlite_integer(value: int) -> bool:
    return type(value) is int and -(2**63) <= value < 2**63


def _find[T: Base](session: Session, model: type[T], row_id: int) -> T | None:
    return session.get(model, row_id) if _sqlite_integer(row_id) else None


def _get[T: Base](session: Session, model: type[T], row_id: int, thing: str) -> T:
    row = _find(session, model, row_id)
    if row is None:
        raise LookupError(f"{thing} not found.")
    return row


def _require[T: Base](session: Session, model: type[T], row_id: int, thing: str) -> T:
    row = _find(session, model, row_id)
    if row is None:
        raise ValueError(f"{thing} not found.")
    return row


def _not_blank(value: str, label: str) -> None:
    if not value.strip():
        raise ValueError(f"{label} cannot be blank.")


def _nonnegative(value: Decimal | None, label: str) -> None:
    if value is not None and (not value.is_finite() or value < 0):
        raise ValueError(f"{label} must be non-negative.")


def _positive(value: Decimal, label: str) -> None:
    if not value.is_finite() or value <= 0:
        raise ValueError(f"{label} must be positive.")


def _validate_start_age(birth: date, age: Decimal) -> None:
    _positive(age, "Start age")
    message = "Start age and birth date must form a valid calendar date."
    if age >= date.max.year - birth.year + 1:
        raise ValueError(message)
    years = int(age)
    # Match the calendar's whole-month truncation, including rollover into the next year.
    months = int((age - years) * 12)
    try:
        age_date(birth, years, months)
    except ValueError as error:
        raise ValueError(message) from error


def _set_provenance(row: Provenance, data: ProvenanceInput, today: date, *, creating: bool) -> None:
    _not_blank(data.source_note, "Source note")
    if creating:
        row.source = "manual"
        row.source_ref = None
    row.source_note = data.source_note
    row.as_of = data.as_of
    row.last_checked = data.last_checked if data.last_checked is not None else today


def _save[T: Base](session: Session, row: T, apply: Callable[[T], None], *, creating: bool) -> None:
    with session.begin_nested(), session.no_autoflush:
        apply(row)
        if creating:
            session.add(row)
        session.flush()


def _delete(
    session: Session,
    row: Person | Employer | EquityAward | DeferredCompPlan | IncomeStream | RealEstate | KeyDate,
) -> int:
    row_id = row.id
    with session.begin_nested(), session.no_autoflush:
        session.delete(row)
        session.flush()
    return row_id


def _used(session: Session, queries: Iterable[Select[tuple[bool]]]) -> bool:
    return any(session.scalar(query) for query in queries)


def _exists(query: Select) -> Select[tuple[bool]]:
    return select(query.exists())


def _require_unused(
    session: Session, message: str, references: Mapping[str, ColumnElement[bool]]
) -> None:
    counts = {
        kind: session.scalar(select(func.count()).where(refers))
        for kind, refers in references.items()
    }
    # The counts decide, so a refusal always says what stops it.
    if uses := {kind: count for kind, count in counts.items() if count}:
        raise InUse(message, uses)


def _person_row(row: Person) -> PersonRow:
    return PersonRow(
        row.id,
        row.household_id,
        row.name,
        row.birth_date,
        row.planned_retirement,
        row.is_dependent,
    )


def list_people(session: Session) -> list[PersonRow]:
    return [_person_row(row) for row in session.scalars(select(Person).order_by(Person.id))]


def get_person(session: Session, person_id: int) -> PersonRow:
    return _person_row(_get(session, Person, person_id, "Person"))


def _can_be_dependent(session: Session, person_id: int) -> None:
    if _used(
        session,
        (
            _exists(select(IncomeStream.id).where(IncomeStream.person_id == person_id)),
            _exists(select(EquityAward.id).where(EquityAward.person_id == person_id)),
            _exists(select(DeferredCompPlan.id).where(DeferredCompPlan.person_id == person_id)),
        ),
    ):
        raise ValueError(
            "This person has income streams, grants or deferred comp, so they can't be a dependent."
        )
    owned = select(AccountOwner.person_id).join(AccountOwner.account)
    if _used(
        session,
        [
            _exists(
                owned.where(AccountOwner.person_id == person_id, Account.kind == "education_529")
            )
        ],
    ):
        raise ValueError(ADULT_529)


def _require_adult(session: Session, person_id: int) -> Person:
    person = _require(session, Person, person_id, "Person")
    if person.is_dependent:
        raise ValueError("A dependent can't have income streams, grants or deferred comp.")
    return person


def _write_person(
    session: Session,
    row: Person,
    name: str,
    birth_date: date,
    planned_retirement: date | None,
    is_dependent: bool,
    *,
    creating: bool,
) -> PersonRow:
    def apply(person: Person) -> None:
        _not_blank(name, "Name")
        if len(name.strip()) > 25:
            raise ValueError("Names are 1 to 25 characters.")
        if planned_retirement is not None and planned_retirement <= birth_date:
            raise ValueError("Planned retirement must be after the birth date.")
        if is_dependent:
            if planned_retirement is not None:
                raise ValueError("A dependent can't have a retirement date.")
            if not creating:
                _can_be_dependent(session, person.id)
        # Two people who already match can still be saved with their names unchanged.
        if name != person.name:
            wanted = name.strip().casefold()
            if any(
                row.id != person.id and row.name.strip().casefold() == wanted
                for row in session.execute(select(Person.id, Person.name))
            ):
                raise ValueError("Someone in this household already has that name.")
        try:
            _rmd_milestone(birth_date)  # The latest of the required age milestones.
        except ValueError as error:
            raise ValueError("Birth date leaves no room for required age milestones.") from error
        if creating:
            person.household_id = session.scalars(select(Household.id)).one()
        else:
            streams = select(IncomeStream).where(IncomeStream.person_id == person.id)
            for stream in session.scalars(streams):
                if stream.start_age is not None:
                    _validate_start_age(birth_date, stream.start_age)
        person.name = name
        person.birth_date = birth_date
        person.planned_retirement = planned_retirement
        person.is_dependent = is_dependent

    _save(session, row, apply, creating=creating)
    return _person_row(row)


def create_person(
    session: Session,
    name: str,
    birth_date: date,
    planned_retirement: date | None,
    is_dependent: bool,
) -> PersonRow:
    return _write_person(
        session, Person(), name, birth_date, planned_retirement, is_dependent, creating=True
    )


def update_person(
    session: Session,
    person_id: int,
    name: str,
    birth_date: date,
    planned_retirement: date | None,
    is_dependent: bool,
) -> PersonRow:
    row = _get(session, Person, person_id, "Person")
    return _write_person(
        session, row, name, birth_date, planned_retirement, is_dependent, creating=False
    )


def delete_person(session: Session, person_id: int) -> int:
    row = _get(session, Person, person_id, "Person")
    _require_unused(
        session,
        "This person is used by other records.",
        {
            "accounts": AccountOwner.person_id == person_id,
            "beneficiary_accounts": Account.beneficiary_id == person_id,
            "grants": EquityAward.person_id == person_id,
            "deferred_comp": DeferredCompPlan.person_id == person_id,
            "income_streams": IncomeStream.person_id == person_id,
            "key_dates": KeyDate.person_id == person_id,
        },
    )
    return _delete(session, row)


def _employer_rows(session: Session, *where: ColumnElement[bool]) -> list[EmployerRow]:
    query = (
        select(Employer.id, Employer.name, Employer.security_id, Security.symbol)
        .outerjoin(Security, Employer.security_id == Security.id)
        .where(*where)
        .order_by(Employer.id)
    )
    return [EmployerRow(*row) for row in session.execute(query)]


def list_employers(session: Session) -> list[EmployerRow]:
    return _employer_rows(session)


def get_employer(session: Session, employer_id: int) -> EmployerRow:
    rows = (
        _employer_rows(session, Employer.id == employer_id) if _sqlite_integer(employer_id) else []
    )
    if not rows:
        raise LookupError("Employer not found.")
    return rows[0]


def _write_employer(
    session: Session, row: Employer, name: str, symbol: str | None, today: date, *, creating: bool
) -> EmployerRow:
    with session.begin_nested(), session.no_autoflush:
        _not_blank(name, "Name")
        row.name = name
        normalized = symbol.strip().upper() if symbol is not None else ""
        if normalized:
            security = session.scalar(
                select(Security).where(Security.symbol == normalized).order_by(Security.id).limit(1)
            )
            if security is None:
                security = Security(
                    symbol=normalized,
                    name=name,
                    security_type="stock",
                    currency="USD",
                    source="manual",
                    source_ref=None,
                    source_note="entered with an employer",
                    as_of=today,
                )
                session.add(security)
                session.flush()
            row.security_id = security.id
        else:
            row.security_id = None
        if creating:
            session.add(row)
        session.flush()
    return EmployerRow(row.id, row.name, row.security_id, normalized or None)


def create_employer(session: Session, name: str, symbol: str | None, today: date) -> EmployerRow:
    return _write_employer(session, Employer(), name, symbol, today, creating=True)


def update_employer(
    session: Session, employer_id: int, name: str, symbol: str | None, today: date
) -> EmployerRow:
    row = _get(session, Employer, employer_id, "Employer")
    return _write_employer(session, row, name, symbol, today, creating=False)


def rename_employer(session: Session, employer_id: int, name: str) -> EmployerRow:
    row = _get(session, Employer, employer_id, "Employer")
    _not_blank(name, "Name")
    row.name = name
    session.flush()
    return get_employer(session, employer_id)


def delete_employer(session: Session, employer_id: int) -> int:
    row = _get(session, Employer, employer_id, "Employer")
    _require_unused(
        session,
        "This employer is used by other records.",
        {
            "accounts": Account.employer_id == employer_id,
            "grants": EquityAward.employer_id == employer_id,
            "deferred_comp": DeferredCompPlan.employer_id == employer_id,
        },
    )
    return _delete(session, row)


def _award_row(row: EquityAward) -> AwardRow:
    return AwardRow(
        row.source,
        row.source_ref,
        row.source_note,
        row.as_of,
        row.last_checked,
        row.person_id,
        row.employer_id,
        row.award_type,
        row.grant_date,
        row.units,
        row.strike,
        row.expires,
        row.notes,
        row.id,
        tuple(
            TrancheRow(t.vest_date, t.units, t.status, t.id)
            for t in sorted(row.tranches, key=lambda t: (t.vest_date, t.id))
        ),
    )


def list_awards(session: Session) -> list[AwardRow]:
    query = select(EquityAward).options(selectinload(EquityAward.tranches)).order_by(EquityAward.id)
    return [_award_row(row) for row in session.scalars(query)]


def get_award(session: Session, award_id: int) -> AwardRow:
    return _award_row(_get(session, EquityAward, award_id, "Award"))


def _write_award(
    session: Session,
    row: EquityAward,
    data: AwardInput,
    tranches: Sequence[TrancheInput],
    provenance: ProvenanceInput,
    today: date,
    *,
    creating: bool,
) -> AwardRow:
    def apply(award: EquityAward) -> None:
        _require_adult(session, data.person_id)
        _require(session, Employer, data.employer_id, "Employer")
        if data.award_type not in AWARD_TYPES:
            raise ValueError("Unknown award type.")
        _positive(data.units, "Award units")
        if data.strike is not None:
            _positive(data.strike, "Strike price")
        replacement = []
        for tranche in tranches:
            _positive(tranche.units, "Tranche units")
            if tranche.status not in TRANCHE_STATUSES:
                raise ValueError("Unknown tranche status.")
            replacement.append(
                AwardTranche(
                    vest_date=tranche.vest_date, units=tranche.units, status=tranche.status
                )
            )
        _set_provenance(award, provenance, today, creating=creating)
        award.person_id = data.person_id
        award.employer_id = data.employer_id
        award.award_type = data.award_type
        award.grant_date = data.grant_date
        award.units = data.units
        award.strike = data.strike
        award.expires = data.expires
        award.notes = data.notes
        for old in award.tranches:
            # The before-flush award check would otherwise reattach removed tranches.
            session.delete(old)
        award.tranches = replacement

    _save(session, row, apply, creating=creating)
    return _award_row(row)


def create_award(
    session: Session,
    data: AwardInput,
    tranches: Sequence[TrancheInput],
    provenance: ProvenanceInput,
    today: date,
) -> AwardRow:
    return _write_award(session, EquityAward(), data, tranches, provenance, today, creating=True)


def update_award(
    session: Session,
    award_id: int,
    data: AwardInput,
    tranches: Sequence[TrancheInput],
    provenance: ProvenanceInput,
    today: date,
) -> AwardRow:
    row = _get(session, EquityAward, award_id, "Award")
    return _write_award(session, row, data, tranches, provenance, today, creating=False)


def delete_award(session: Session, award_id: int) -> int:
    return _delete(session, _get(session, EquityAward, award_id, "Award"))


def _deferred_comp_row(row: DeferredCompPlan) -> DeferredCompRow:
    return DeferredCompRow(
        row.source,
        row.source_ref,
        row.source_note,
        row.as_of,
        row.last_checked,
        row.person_id,
        row.employer_id,
        row.name,
        row.balance,
        row.account_id,
        row.payout_trigger,
        row.id,
        tuple(PayoutInput(p.year, p.amount) for p in sorted(row.payouts, key=lambda p: p.year)),
    )


def list_deferred_comp(session: Session) -> list[DeferredCompRow]:
    query = (
        select(DeferredCompPlan)
        .options(selectinload(DeferredCompPlan.payouts))
        .order_by(DeferredCompPlan.id)
    )
    return [_deferred_comp_row(row) for row in session.scalars(query)]


def get_deferred_comp(session: Session, plan_id: int) -> DeferredCompRow:
    return _deferred_comp_row(_get(session, DeferredCompPlan, plan_id, "Deferred comp plan"))


def _write_deferred_comp(
    session: Session,
    row: DeferredCompPlan,
    data: DeferredCompInput,
    payouts: Sequence[PayoutInput],
    provenance: ProvenanceInput,
    today: date,
    *,
    creating: bool,
) -> DeferredCompRow:
    def apply(plan: DeferredCompPlan) -> None:
        _require_adult(session, data.person_id)
        _require(session, Employer, data.employer_id, "Employer")
        if data.account_id is not None:
            _require(session, Account, data.account_id, "Account")
        _not_blank(data.name, "Name")
        _nonnegative(data.balance, "Balance")
        years = set()
        replacement = []
        for payout in payouts:
            if not date.min.year <= payout.year <= date.max.year:
                raise ValueError("Payout year is out of range.")
            if payout.year in years:
                raise ValueError("Each payout year can be listed only once.")
            years.add(payout.year)
            _positive(payout.amount, "Payout amount")
            replacement.append(DeferredCompPayout(year=payout.year, amount=payout.amount))
        if not creating:
            # Remove old unique (plan, year) keys before inserting their replacements.
            plan.payouts.clear()
            session.flush()
        _set_provenance(plan, provenance, today, creating=creating)
        plan.person_id = data.person_id
        plan.employer_id = data.employer_id
        plan.name = data.name
        plan.balance = data.balance
        plan.account_id = data.account_id
        plan.payout_trigger = data.payout_trigger
        plan.payouts = replacement

    _save(session, row, apply, creating=creating)
    return _deferred_comp_row(row)


def create_deferred_comp(
    session: Session,
    data: DeferredCompInput,
    payouts: Sequence[PayoutInput],
    provenance: ProvenanceInput,
    today: date,
) -> DeferredCompRow:
    return _write_deferred_comp(
        session, DeferredCompPlan(), data, payouts, provenance, today, creating=True
    )


def update_deferred_comp(
    session: Session,
    plan_id: int,
    data: DeferredCompInput,
    payouts: Sequence[PayoutInput],
    provenance: ProvenanceInput,
    today: date,
) -> DeferredCompRow:
    row = _get(session, DeferredCompPlan, plan_id, "Deferred comp plan")
    return _write_deferred_comp(session, row, data, payouts, provenance, today, creating=False)


def delete_deferred_comp(session: Session, plan_id: int) -> int:
    return _delete(session, _get(session, DeferredCompPlan, plan_id, "Deferred comp plan"))


def _income_stream_row(row: IncomeStream) -> IncomeStreamRow:
    return IncomeStreamRow(
        row.source,
        row.source_ref,
        row.source_note,
        row.as_of,
        row.last_checked,
        row.person_id,
        row.kind,
        row.monthly_amount,
        row.start_date,
        row.start_age,
        row.cola,
        row.survivor_fraction,
        row.dollars,
        row.id,
    )


def list_income_streams(session: Session) -> list[IncomeStreamRow]:
    query = select(IncomeStream).order_by(IncomeStream.id)
    return [_income_stream_row(row) for row in session.scalars(query)]


def get_income_stream(session: Session, stream_id: int) -> IncomeStreamRow:
    return _income_stream_row(_get(session, IncomeStream, stream_id, "Income stream"))


def _write_income_stream(
    session: Session,
    row: IncomeStream,
    data: IncomeStreamInput,
    provenance: ProvenanceInput,
    today: date,
    *,
    creating: bool,
) -> IncomeStreamRow:
    def apply(stream: IncomeStream) -> None:
        person = _require_adult(session, data.person_id)
        if data.kind not in INCOME_KINDS:
            raise ValueError("Unknown income kind.")
        if data.dollars not in DOLLAR_BASES:
            raise ValueError("Unknown dollar basis.")
        _nonnegative(data.monthly_amount, "Monthly amount")
        if data.start_age is not None:
            _validate_start_age(person.birth_date, data.start_age)
        if not data.survivor_fraction.is_finite() or not 0 <= data.survivor_fraction <= 1:
            raise ValueError("Survivor fraction must be between zero and one.")
        _set_provenance(stream, provenance, today, creating=creating)
        stream.person_id = data.person_id
        stream.kind = data.kind
        stream.monthly_amount = data.monthly_amount
        stream.start_date = data.start_date
        stream.start_age = data.start_age
        stream.cola = data.cola
        stream.survivor_fraction = data.survivor_fraction
        stream.dollars = data.dollars

    _save(session, row, apply, creating=creating)
    return _income_stream_row(row)


def create_income_stream(
    session: Session, data: IncomeStreamInput, provenance: ProvenanceInput, today: date
) -> IncomeStreamRow:
    return _write_income_stream(session, IncomeStream(), data, provenance, today, creating=True)


def update_income_stream(
    session: Session,
    stream_id: int,
    data: IncomeStreamInput,
    provenance: ProvenanceInput,
    today: date,
) -> IncomeStreamRow:
    row = _get(session, IncomeStream, stream_id, "Income stream")
    return _write_income_stream(session, row, data, provenance, today, creating=False)


def delete_income_stream(session: Session, stream_id: int) -> int:
    return _delete(session, _get(session, IncomeStream, stream_id, "Income stream"))


def _real_estate_row(row: RealEstate) -> RealEstateRow:
    return RealEstateRow(
        row.source,
        row.source_ref,
        row.source_note,
        row.as_of,
        row.last_checked,
        row.name,
        row.account_id,
        row.value,
        row.cost_basis,
        row.mortgage_account_id,
        row.id,
        tuple(
            ImprovementRow(i.date, i.description, i.amount, i.id)
            for i in sorted(row.improvements, key=lambda i: i.id)
        ),
    )


def list_real_estate(session: Session) -> list[RealEstateRow]:
    query = (
        select(RealEstate).options(selectinload(RealEstate.improvements)).order_by(RealEstate.id)
    )
    return [_real_estate_row(row) for row in session.scalars(query)]


def get_real_estate(session: Session, real_estate_id: int) -> RealEstateRow:
    return _real_estate_row(_get(session, RealEstate, real_estate_id, "Real estate"))


def _write_real_estate(
    session: Session,
    row: RealEstate,
    data: RealEstateInput,
    improvements: Sequence[ImprovementInput],
    provenance: ProvenanceInput,
    today: date,
    *,
    creating: bool,
) -> RealEstateRow:
    def apply(real_estate: RealEstate) -> None:
        _not_blank(data.name, "Name")
        for account_id in (data.account_id, data.mortgage_account_id):
            if account_id is not None:
                _require(session, Account, account_id, "Account")
        _nonnegative(data.value, "Value")
        _nonnegative(data.cost_basis, "Cost basis")
        replacement = []
        for improvement in improvements:
            _not_blank(improvement.description, "Improvement description")
            _positive(improvement.amount, "Improvement amount")
            replacement.append(
                RealEstateImprovement(
                    date=improvement.date,
                    description=improvement.description,
                    amount=improvement.amount,
                )
            )
        _set_provenance(real_estate, provenance, today, creating=creating)
        real_estate.name = data.name
        real_estate.account_id = data.account_id
        real_estate.value = data.value
        real_estate.cost_basis = data.cost_basis
        real_estate.mortgage_account_id = data.mortgage_account_id
        real_estate.improvements = replacement

    _save(session, row, apply, creating=creating)
    return _real_estate_row(row)


def create_real_estate(
    session: Session,
    data: RealEstateInput,
    improvements: Sequence[ImprovementInput],
    provenance: ProvenanceInput,
    today: date,
) -> RealEstateRow:
    return _write_real_estate(
        session, RealEstate(), data, improvements, provenance, today, creating=True
    )


def update_real_estate(
    session: Session,
    real_estate_id: int,
    data: RealEstateInput,
    improvements: Sequence[ImprovementInput],
    provenance: ProvenanceInput,
    today: date,
) -> RealEstateRow:
    row = _get(session, RealEstate, real_estate_id, "Real estate")
    return _write_real_estate(session, row, data, improvements, provenance, today, creating=False)


def delete_real_estate(session: Session, real_estate_id: int) -> int:
    return _delete(session, _get(session, RealEstate, real_estate_id, "Real estate"))


def _key_date_row(row: KeyDate) -> KeyDateRow:
    return KeyDateRow(row.id, row.person_id, row.date, row.label, row.kind)


def _entered_key_dates() -> Select[tuple[KeyDate]]:
    return select(KeyDate).where(KeyDate.kind == "entered")


def _get_entered_key_date(session: Session, key_date_id: int) -> KeyDate:
    row = (
        session.scalar(_entered_key_dates().where(KeyDate.id == key_date_id))
        if _sqlite_integer(key_date_id)
        else None
    )
    if row is None:
        raise LookupError("Key date not found.")
    return row


def list_key_dates(session: Session) -> list[KeyDateRow]:
    return [
        _key_date_row(row) for row in session.scalars(_entered_key_dates().order_by(KeyDate.id))
    ]


def get_key_date(session: Session, key_date_id: int) -> KeyDateRow:
    return _key_date_row(_get_entered_key_date(session, key_date_id))


def _write_key_date(
    session: Session, row: KeyDate, person_id: int | None, when: date, label: str, *, creating: bool
) -> KeyDateRow:
    def apply(key_date: KeyDate) -> None:
        if person_id is not None:
            _require(session, Person, person_id, "Person")
        _not_blank(label, "Label")
        key_date.person_id = person_id
        key_date.date = when
        key_date.label = label
        key_date.kind = "entered"

    _save(session, row, apply, creating=creating)
    return _key_date_row(row)


def create_key_date(session: Session, person_id: int | None, when: date, label: str) -> KeyDateRow:
    return _write_key_date(session, KeyDate(), person_id, when, label, creating=True)


def update_key_date(
    session: Session, key_date_id: int, person_id: int | None, when: date, label: str
) -> KeyDateRow:
    row = _get_entered_key_date(session, key_date_id)
    return _write_key_date(session, row, person_id, when, label, creating=False)


def delete_key_date(session: Session, key_date_id: int) -> int:
    return _delete(session, _get_entered_key_date(session, key_date_id))


def replace_sources(
    session: Session,
    account_id: int,
    sources: Sequence[SourceInput],
    provenance: ProvenanceInput,
    today: date,
) -> list[SourceRow]:
    account = _get(session, Account, account_id, "Account")
    with session.begin_nested(), session.no_autoflush:
        if not sources:
            raise ValueError("At least one source is required.")
        kinds = set()
        replacement = []
        for source in sources:
            if source.kind not in SOURCE_KINDS:
                raise ValueError("Unknown source kind.")
            if source.kind in kinds:
                raise ValueError("Each source kind can be listed only once.")
            kinds.add(source.kind)
            _nonnegative(source.balance, "Source balance")
            bucket = session.scalar(select(Bucket).where(Bucket.key == source.bucket_key))
            if bucket is None:
                raise ValueError("Unknown bucket.")
            if (
                account.kind is not None
                and (source.bucket_key, source.kind)
                not in KINDS[account.kind].parts[account.plan_type]
            ):
                raise ValueError(WRONG_PART)
            row = AccountSource(kind=source.kind, bucket=bucket, balance=source.balance)
            _set_provenance(row, provenance, today, creating=True)
            replacement.append(row)
        account.sources = replacement
        session.flush()
    return [
        SourceRow(row.id, row.kind, row.bucket.key, row.balance)
        for row in sorted(account.sources, key=lambda row: row.id)
    ]
