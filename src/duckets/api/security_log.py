"""Read the two security logs, and say who is behind a household change."""

from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse
from sqlalchemy import Connection, text
from sqlalchemy.orm import Session

from duckets.api.access import check_again, needs
from duckets.api.deps import get_session
from duckets.api.encode import respond
from duckets.models.access import Need
from duckets.services.security_log import Actor

_PAGE = 100
_LAST_ID = 2**63 - 1

router = APIRouter()
admin_router = APIRouter(prefix="/admin")
Before = Annotated[int, Query(ge=1, le=_LAST_ID)]


def actor(request: Request) -> Actor:
    """The signed-in person, as the access check found them."""
    user, record = request.state.auth_user, request.state.auth_record
    return Actor(user.id, user.display_name, record.id, record.device)


def _page(database: Session | Connection, before: int) -> JSONResponse:
    """The newest events before that one. Both logs name their table and its ID alike."""
    rows = database.execute(
        text("SELECT * FROM security_event WHERE id < :before ORDER BY id DESC LIMIT :limit"),
        {"before": before, "limit": _PAGE + 1},
    ).mappings()
    events = [dict(row) for row in rows]
    more = len(events) > _PAGE
    events = events[:_PAGE]
    return respond({"events": events, "next": events[-1]["id"] if more else None})


@router.get("/security-log", dependencies=[needs(Need.ADMIN)])
def household_log(
    request: Request, session: Annotated[Session, Depends(get_session)], before: Before = _LAST_ID
) -> JSONResponse:
    answer = _page(session, before)
    check_again(request)  # Access can be lost during the read.
    return answer


@admin_router.get("/security-log", dependencies=[needs(Need.ADMIN)])
def install_log(request: Request, before: Before = _LAST_ID) -> JSONResponse:
    with request.app.state.directory.read() as connection:
        answer = _page(connection, before)
    check_again(request)  # Access can be lost during the read.
    return answer
