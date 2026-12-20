"""Read-only routes for portfolio details and history."""

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from duckets.api.access import needs
from duckets.api.deps import get_session, today
from duckets.api.encode import respond
from duckets.models.access import Need
from duckets.services.details import (
    account_detail,
    award_detail,
    bucket_detail,
    deferred_comp_detail,
    history_summary,
    real_estate_detail,
    security_detail,
)
from duckets.services.standing import ACCOUNTS_ONLY_NOTE

router = APIRouter()
DbSession = Annotated[Session, Depends(get_session)]


@router.get("/accounts/{account_id}/detail", dependencies=[needs(Need.READ)])
def get_account_detail(account_id: int, session: DbSession) -> JSONResponse:
    try:
        return respond(account_detail(session, account_id, today(session)))
    except LookupError as error:
        raise HTTPException(404, str(error)) from error


@router.get("/buckets/{key}", dependencies=[needs(Need.READ)])
def get_bucket_detail(key: str, session: DbSession, person: int | None = None) -> JSONResponse:
    try:
        return respond(bucket_detail(session, key, today(session), person))
    except LookupError as error:
        raise HTTPException(404, str(error)) from error


@router.get("/securities/{security_id}", dependencies=[needs(Need.READ)])
def get_security_detail(security_id: int, session: DbSession) -> JSONResponse:
    try:
        return respond(security_detail(session, security_id, today(session)))
    except LookupError as error:
        raise HTTPException(404, str(error)) from error


@router.get("/history", dependencies=[needs(Need.READ)])
def get_history(session: DbSession, person: int | None = None) -> JSONResponse:
    try:
        summary = history_summary(session, today(session), person)
    except LookupError as error:
        raise HTTPException(404, str(error)) from error
    return respond(
        {
            "note": ACCOUNTS_ONLY_NOTE,
            "points": summary.points,
            "net_worth": summary.net_worth,
            "covered": summary.covered,
            "change": summary.change,
            "left_out": summary.left_out,
        }
    )


@router.get("/awards/{award_id}/detail", dependencies=[needs(Need.READ)])
def get_award_detail(award_id: int, session: DbSession) -> JSONResponse:
    try:
        return respond(award_detail(session, award_id, today(session)))
    except LookupError as error:
        raise HTTPException(404, str(error)) from error


@router.get("/deferred-comp/{plan_id}/detail", dependencies=[needs(Need.READ)])
def get_deferred_comp_detail(plan_id: int, session: DbSession) -> JSONResponse:
    try:
        return respond(deferred_comp_detail(session, plan_id, today(session)))
    except LookupError as error:
        raise HTTPException(404, str(error)) from error


@router.get("/real-estate/{real_estate_id}/detail", dependencies=[needs(Need.READ)])
def get_real_estate_detail(real_estate_id: int, session: DbSession) -> JSONResponse:
    try:
        return respond(real_estate_detail(session, real_estate_id, today(session)))
    except LookupError as error:
        raise HTTPException(404, str(error)) from error
