"""Read-only API for the Where You Stand panel."""

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from duckets.api.access import needs
from duckets.api.deps import get_session, today
from duckets.api.encode import respond
from duckets.models.access import Need
from duckets.services.panel import where_you_stand_panel

router = APIRouter()
DbSession = Annotated[Session, Depends(get_session)]


@router.get("/panel/where-you-stand", dependencies=[needs(Need.READ)])
def get_panel(session: DbSession, person: int | None = None) -> JSONResponse:
    try:
        result = where_you_stand_panel(session, today(session), person)
    except LookupError as error:
        raise HTTPException(404, str(error)) from error
    return respond(result)
