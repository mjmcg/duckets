"""Read-only API for Where You Stand."""

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from duckets.api.deps import get_session, get_settings, today
from duckets.api.encode import respond
from duckets.api.inputs import DateText
from duckets.services.standing import where_you_stand
from duckets.settings import Settings

router = APIRouter()
DbSession = Annotated[Session, Depends(get_session)]
AppSettings = Annotated[Settings, Depends(get_settings)]


@router.get("/standing")
def get_standing(
    request: Request,
    session: DbSession,
    settings: AppSettings,
    person: int | None = None,
    since: DateText | None = None,
) -> JSONResponse:
    if since is not None and request.query_params.get("since") != since.isoformat():
        raise ValueError("The change date must be in YYYY-MM-DD format.")
    try:
        result = where_you_stand(session, today(settings), person, since)
    except LookupError as error:
        raise HTTPException(404, str(error)) from error
    return respond(result)
