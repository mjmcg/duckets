"""Read-only routes for account, bucket, security and history detail."""

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from duckets.api.deps import get_session, get_settings, today
from duckets.api.encode import respond
from duckets.services.details import (
    account_detail,
    bucket_detail,
    net_worth_history,
    security_detail,
)
from duckets.services.standing import ACCOUNTS_ONLY_NOTE
from duckets.settings import Settings

router = APIRouter()
DbSession = Annotated[Session, Depends(get_session)]
AppSettings = Annotated[Settings, Depends(get_settings)]


@router.get("/accounts/{account_id}/detail")
def get_account_detail(account_id: int, session: DbSession, settings: AppSettings) -> JSONResponse:
    try:
        return respond(account_detail(session, account_id, today(settings)))
    except LookupError as error:
        raise HTTPException(404, str(error)) from error


@router.get("/buckets/{key}")
def get_bucket_detail(
    key: str, session: DbSession, settings: AppSettings, person: int | None = None
) -> JSONResponse:
    try:
        return respond(bucket_detail(session, key, today(settings), person))
    except LookupError as error:
        raise HTTPException(404, str(error)) from error


@router.get("/securities/{security_id}")
def get_security_detail(
    security_id: int, session: DbSession, settings: AppSettings
) -> JSONResponse:
    try:
        return respond(security_detail(session, security_id, today(settings)))
    except LookupError as error:
        raise HTTPException(404, str(error)) from error


@router.get("/history")
def get_history(
    session: DbSession, settings: AppSettings, person: int | None = None
) -> JSONResponse:
    try:
        points = net_worth_history(session, today(settings), person)
    except LookupError as error:
        raise HTTPException(404, str(error)) from error
    return respond({"note": ACCOUNTS_ONLY_NOTE, "points": points})
