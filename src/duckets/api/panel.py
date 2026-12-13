"""Read-only API for the Where You Stand panel."""

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from duckets.api.deps import get_session, get_settings, today
from duckets.api.encode import respond
from duckets.services.panel import where_you_stand_panel
from duckets.settings import Settings

router = APIRouter()
DbSession = Annotated[Session, Depends(get_session)]
AppSettings = Annotated[Settings, Depends(get_settings)]


@router.get("/panel/where-you-stand")
def get_panel(session: DbSession, settings: AppSettings, person: int | None = None) -> JSONResponse:
    try:
        result = where_you_stand_panel(session, today(settings), person)
    except LookupError as error:
        raise HTTPException(404, str(error)) from error
    return respond(result)
