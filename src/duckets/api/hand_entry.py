"""API for household records entered by hand."""

from collections.abc import Callable
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict
from sqlalchemy.orm import Session

from duckets.api.access import needs
from duckets.api.deps import get_session, today
from duckets.api.encode import respond
from duckets.api.errors import error_response
from duckets.api.inputs import DateText, DecimalText
from duckets.models.access import Need
from duckets.services import hand_entry as service

router = APIRouter()
DbSession = Annotated[Session, Depends(get_session)]


class _Input(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class _Provenance(_Input):
    source_note: str
    as_of: DateText
    last_checked: DateText | None = None

    def provenance(self) -> service.ProvenanceInput:
        return service.ProvenanceInput(self.source_note, self.as_of, self.last_checked)


class _Person(_Input):
    name: str
    birth_date: DateText
    planned_retirement: DateText | None
    is_dependent: bool


class _Employer(_Input):
    name: str
    symbol: str | None


class _EmployerEdit(_Input):
    name: str
    symbol: str | None = None


class _Tranche(_Input):
    vest_date: DateText
    units: DecimalText
    status: str


class _Award(_Provenance):
    person_id: int
    employer_id: int
    award_type: str
    grant_date: DateText
    units: DecimalText
    strike: DecimalText | None
    expires: DateText | None
    notes: str | None
    tranches: list[_Tranche]

    def values(self) -> tuple[service.AwardInput, list[service.TrancheInput]]:
        return (
            service.AwardInput(
                self.person_id,
                self.employer_id,
                self.award_type,
                self.grant_date,
                self.units,
                self.strike,
                self.expires,
                self.notes,
            ),
            [service.TrancheInput(t.vest_date, t.units, t.status) for t in self.tranches],
        )


class _Payout(_Input):
    year: int
    amount: DecimalText


class _DeferredComp(_Provenance):
    person_id: int
    employer_id: int
    name: str
    balance: DecimalText | None
    account_id: int | None
    payout_trigger: str | None
    payouts: list[_Payout]

    def values(self) -> tuple[service.DeferredCompInput, list[service.PayoutInput]]:
        return (
            service.DeferredCompInput(
                self.person_id,
                self.employer_id,
                self.name,
                self.balance,
                self.account_id,
                self.payout_trigger,
            ),
            [service.PayoutInput(p.year, p.amount) for p in self.payouts],
        )


class _IncomeStream(_Provenance):
    person_id: int
    kind: str
    monthly_amount: DecimalText
    start_date: DateText | None
    start_age: DecimalText | None
    cola: bool
    survivor_fraction: DecimalText
    dollars: str

    def values(self) -> service.IncomeStreamInput:
        return service.IncomeStreamInput(
            self.person_id,
            self.kind,
            self.monthly_amount,
            self.start_date,
            self.start_age,
            self.cola,
            self.survivor_fraction,
            self.dollars,
        )


class _Improvement(_Input):
    date: DateText
    description: str
    amount: DecimalText


class _RealEstate(_Provenance):
    name: str
    account_id: int | None
    value: DecimalText | None
    cost_basis: DecimalText | None
    mortgage_account_id: int | None
    improvements: list[_Improvement]

    def values(self) -> tuple[service.RealEstateInput, list[service.ImprovementInput]]:
        return (
            service.RealEstateInput(
                self.name, self.account_id, self.value, self.cost_basis, self.mortgage_account_id
            ),
            [service.ImprovementInput(i.date, i.description, i.amount) for i in self.improvements],
        )


class _KeyDate(_Input):
    person_id: int | None
    date: DateText
    label: str


class _Source(_Input):
    kind: str
    bucket_key: str
    balance: DecimalText | None


class _Sources(_Provenance):
    sources: list[_Source]


def _lookup[T](call: Callable[[], T]) -> T:
    try:
        return call()
    except LookupError as error:
        raise HTTPException(404, str(error)) from error


def _write(session: Session, call: Callable[[], object], *, status: int = 200) -> JSONResponse:
    result = _lookup(call)
    session.commit()
    return respond(result, status)


def _delete(session: Session, call: Callable[[], int]) -> JSONResponse:
    try:
        return _write(session, lambda: {"deleted": call()})
    except service.InUse as error:
        return error_response(409, "in_use", str(error), details={"uses": error.uses})


@router.get("/people", dependencies=[needs(Need.READ)])
def list_people(session: DbSession) -> JSONResponse:
    return respond({"people": service.list_people(session)})


@router.get("/people/{person_id}", dependencies=[needs(Need.READ)])
def get_person(person_id: int, session: DbSession) -> JSONResponse:
    return respond(_lookup(lambda: service.get_person(session, person_id)))


@router.post("/people", status_code=201, dependencies=[needs(Need.WRITE)])
def create_person(body: _Person, session: DbSession) -> JSONResponse:
    return _write(
        session,
        lambda: service.create_person(
            session,
            body.name,
            body.birth_date,
            body.planned_retirement,
            body.is_dependent,
        ),
        status=201,
    )


@router.put("/people/{person_id}", dependencies=[needs(Need.WRITE)])
def update_person(person_id: int, body: _Person, session: DbSession) -> JSONResponse:
    return _write(
        session,
        lambda: service.update_person(
            session,
            person_id,
            body.name,
            body.birth_date,
            body.planned_retirement,
            body.is_dependent,
        ),
    )


@router.delete("/people/{person_id}", dependencies=[needs(Need.WRITE)])
def delete_person(person_id: int, session: DbSession) -> JSONResponse:
    return _delete(session, lambda: service.delete_person(session, person_id))


@router.get("/employers", dependencies=[needs(Need.READ)])
def list_employers(session: DbSession) -> JSONResponse:
    return respond({"employers": service.list_employers(session)})


@router.get("/employers/{employer_id}", dependencies=[needs(Need.READ)])
def get_employer(employer_id: int, session: DbSession) -> JSONResponse:
    return respond(_lookup(lambda: service.get_employer(session, employer_id)))


@router.post("/employers", status_code=201, dependencies=[needs(Need.WRITE)])
def create_employer(body: _Employer, session: DbSession) -> JSONResponse:
    return _write(
        session,
        lambda: service.create_employer(
            session,
            body.name,
            body.symbol,
            today(session),
        ),
        status=201,
    )


@router.put("/employers/{employer_id}", dependencies=[needs(Need.WRITE)])
def update_employer(employer_id: int, body: _EmployerEdit, session: DbSession) -> JSONResponse:
    # Not sent, the link to its stock stays. Sent as null, the link goes.
    if "symbol" not in body.model_fields_set:
        return _write(session, lambda: service.rename_employer(session, employer_id, body.name))
    return _write(
        session,
        lambda: service.update_employer(
            session,
            employer_id,
            body.name,
            body.symbol,
            today(session),
        ),
    )


@router.delete("/employers/{employer_id}", dependencies=[needs(Need.WRITE)])
def delete_employer(employer_id: int, session: DbSession) -> JSONResponse:
    return _delete(session, lambda: service.delete_employer(session, employer_id))


@router.get("/awards", dependencies=[needs(Need.READ)])
def list_awards(session: DbSession) -> JSONResponse:
    return respond({"awards": service.list_awards(session)})


@router.get("/awards/{award_id}", dependencies=[needs(Need.READ)])
def get_award(award_id: int, session: DbSession) -> JSONResponse:
    return respond(_lookup(lambda: service.get_award(session, award_id)))


@router.post("/awards", status_code=201, dependencies=[needs(Need.WRITE)])
def create_award(body: _Award, session: DbSession) -> JSONResponse:
    return _write(
        session,
        lambda: service.create_award(
            session,
            *body.values(),
            body.provenance(),
            today(session),
        ),
        status=201,
    )


@router.put("/awards/{award_id}", dependencies=[needs(Need.WRITE)])
def update_award(award_id: int, body: _Award, session: DbSession) -> JSONResponse:
    return _write(
        session,
        lambda: service.update_award(
            session,
            award_id,
            *body.values(),
            body.provenance(),
            today(session),
        ),
    )


@router.delete("/awards/{award_id}", dependencies=[needs(Need.WRITE)])
def delete_award(award_id: int, session: DbSession) -> JSONResponse:
    return _delete(session, lambda: service.delete_award(session, award_id))


@router.get("/deferred-comp", dependencies=[needs(Need.READ)])
def list_deferred_comp(session: DbSession) -> JSONResponse:
    return respond({"deferred_comp": service.list_deferred_comp(session)})


@router.get("/deferred-comp/{plan_id}", dependencies=[needs(Need.READ)])
def get_deferred_comp(plan_id: int, session: DbSession) -> JSONResponse:
    return respond(_lookup(lambda: service.get_deferred_comp(session, plan_id)))


@router.post("/deferred-comp", status_code=201, dependencies=[needs(Need.WRITE)])
def create_deferred_comp(body: _DeferredComp, session: DbSession) -> JSONResponse:
    return _write(
        session,
        lambda: service.create_deferred_comp(
            session,
            *body.values(),
            body.provenance(),
            today(session),
        ),
        status=201,
    )


@router.put("/deferred-comp/{plan_id}", dependencies=[needs(Need.WRITE)])
def update_deferred_comp(plan_id: int, body: _DeferredComp, session: DbSession) -> JSONResponse:
    return _write(
        session,
        lambda: service.update_deferred_comp(
            session,
            plan_id,
            *body.values(),
            body.provenance(),
            today(session),
        ),
    )


@router.delete("/deferred-comp/{plan_id}", dependencies=[needs(Need.WRITE)])
def delete_deferred_comp(plan_id: int, session: DbSession) -> JSONResponse:
    return _delete(session, lambda: service.delete_deferred_comp(session, plan_id))


@router.get("/income-streams", dependencies=[needs(Need.READ)])
def list_income_streams(session: DbSession) -> JSONResponse:
    return respond({"income_streams": service.list_income_streams(session)})


@router.get("/income-streams/{stream_id}", dependencies=[needs(Need.READ)])
def get_income_stream(stream_id: int, session: DbSession) -> JSONResponse:
    return respond(_lookup(lambda: service.get_income_stream(session, stream_id)))


@router.post("/income-streams", status_code=201, dependencies=[needs(Need.WRITE)])
def create_income_stream(body: _IncomeStream, session: DbSession) -> JSONResponse:
    return _write(
        session,
        lambda: service.create_income_stream(
            session,
            body.values(),
            body.provenance(),
            today(session),
        ),
        status=201,
    )


@router.put("/income-streams/{stream_id}", dependencies=[needs(Need.WRITE)])
def update_income_stream(stream_id: int, body: _IncomeStream, session: DbSession) -> JSONResponse:
    return _write(
        session,
        lambda: service.update_income_stream(
            session,
            stream_id,
            body.values(),
            body.provenance(),
            today(session),
        ),
    )


@router.delete("/income-streams/{stream_id}", dependencies=[needs(Need.WRITE)])
def delete_income_stream(stream_id: int, session: DbSession) -> JSONResponse:
    return _delete(session, lambda: service.delete_income_stream(session, stream_id))


@router.get("/real-estate", dependencies=[needs(Need.READ)])
def list_real_estate(session: DbSession) -> JSONResponse:
    return respond({"real_estate": service.list_real_estate(session)})


@router.get("/real-estate/{real_estate_id}", dependencies=[needs(Need.READ)])
def get_real_estate(real_estate_id: int, session: DbSession) -> JSONResponse:
    return respond(_lookup(lambda: service.get_real_estate(session, real_estate_id)))


@router.post("/real-estate", status_code=201, dependencies=[needs(Need.WRITE)])
def create_real_estate(body: _RealEstate, session: DbSession) -> JSONResponse:
    return _write(
        session,
        lambda: service.create_real_estate(
            session,
            *body.values(),
            body.provenance(),
            today(session),
        ),
        status=201,
    )


@router.put("/real-estate/{real_estate_id}", dependencies=[needs(Need.WRITE)])
def update_real_estate(real_estate_id: int, body: _RealEstate, session: DbSession) -> JSONResponse:
    return _write(
        session,
        lambda: service.update_real_estate(
            session,
            real_estate_id,
            *body.values(),
            body.provenance(),
            today(session),
        ),
    )


@router.delete("/real-estate/{real_estate_id}", dependencies=[needs(Need.WRITE)])
def delete_real_estate(real_estate_id: int, session: DbSession) -> JSONResponse:
    return _delete(session, lambda: service.delete_real_estate(session, real_estate_id))


@router.get("/key-dates", dependencies=[needs(Need.READ)])
def list_key_dates(session: DbSession) -> JSONResponse:
    return respond({"key_dates": service.list_key_dates(session)})


@router.get("/key-dates/{key_date_id}", dependencies=[needs(Need.READ)])
def get_key_date(key_date_id: int, session: DbSession) -> JSONResponse:
    return respond(_lookup(lambda: service.get_key_date(session, key_date_id)))


@router.post("/key-dates", status_code=201, dependencies=[needs(Need.WRITE)])
def create_key_date(body: _KeyDate, session: DbSession) -> JSONResponse:
    return _write(
        session,
        lambda: service.create_key_date(
            session,
            body.person_id,
            body.date,
            body.label,
        ),
        status=201,
    )


@router.put("/key-dates/{key_date_id}", dependencies=[needs(Need.WRITE)])
def update_key_date(key_date_id: int, body: _KeyDate, session: DbSession) -> JSONResponse:
    return _write(
        session,
        lambda: service.update_key_date(
            session,
            key_date_id,
            body.person_id,
            body.date,
            body.label,
        ),
    )


@router.delete("/key-dates/{key_date_id}", dependencies=[needs(Need.WRITE)])
def delete_key_date(key_date_id: int, session: DbSession) -> JSONResponse:
    return _delete(session, lambda: service.delete_key_date(session, key_date_id))


@router.put("/accounts/{account_id}/sources", dependencies=[needs(Need.WRITE)])
def replace_sources(account_id: int, body: _Sources, session: DbSession) -> JSONResponse:
    return _write(
        session,
        lambda: {
            "sources": service.replace_sources(
                session,
                account_id,
                [service.SourceInput(s.kind, s.bucket_key, s.balance) for s in body.sources],
                body.provenance(),
                today(session),
            )
        },
    )
