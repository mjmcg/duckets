"""Install-wide household list and create routes."""

import logging
from typing import Annotated

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from duckets.api.access import (
    DirectoryUnavailable,
    _DirectoryRead,
    check_again,
    household_read_authority,
    needs,
)
from duckets.api.deps import get_session
from duckets.api.encode import respond
from duckets.api.security_log import actor
from duckets.auth.directory import SignedOut, _require_session
from duckets.households.errors import HouseholdBusy, HouseholdUnavailable, UnknownHousehold
from duckets.models import Household
from duckets.models.access import Need, NotAllowed
from duckets.services import people_access
from duckets.services.security_log import record_household
from duckets.text import mask_numbers

router = APIRouter()
logger = logging.getLogger("duckets")


class _Input(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class _CreateHousehold(_Input):
    name: str


class _RenameHousehold(_Input):
    name: str


@router.get("/households", dependencies=[needs(Need.SIGNED_IN)])
def list_households(request: Request) -> JSONResponse:
    directory = _DirectoryRead(request.app.state.directory)

    now = request.state.auth_user.is_admin, directory.household_ids(request.state.auth_user.id)
    while True:
        before = now
        is_admin, linked = before
        households = []
        answer = {"households": households}
        for household in request.app.state.households.households():
            # One added since, and removed again before the end, would leave no sign of either.
            if not is_admin and household.id not in linked:
                continue
            try:
                authority = household_read_authority(
                    request.app.state.households,
                    request.app.state.directory,
                    household.id,
                    request.state.auth_user,
                )
            except UnknownHousehold:
                continue
            except DirectoryUnavailable:
                raise
            except (HouseholdUnavailable, OSError, SQLAlchemyError) as error:
                logger.warning(
                    "Skipped unreadable household while listing: %s", type(error).__name__
                )
                if not is_admin:
                    # Who belongs to it can't be read, so a link alone earns no name and no number.
                    answer["unavailable"] = True
                    continue
                role = "admin"
                marks = {} if _is_busy(request, household.id) else {"unavailable": True}
            else:
                # The person's own. An Admin is one everywhere, whatever their membership says.
                role = "admin" if authority.is_admin else authority.role
                marks = {}
            households.append(
                {
                    "id": household.id,
                    "name": mask_numbers(household.name),
                    "role": role,
                    **marks,
                }
            )
        # Opening a household can wait, and access can change meanwhile. If it did, start again.
        # The check comes last: reading the links can wait too.
        linked = directory.household_ids(request.state.auth_user.id)
        check_again(request)
        now = request.state.auth_user.is_admin, linked
        if now == before:
            return respond(answer)


def _is_busy(request: Request, household_id: str) -> bool:
    """Whether someone is writing there: a big import can keep a sound household from opening."""
    try:
        with request.app.state.households.holding(household_id, timeout=0):
            return False
    except HouseholdBusy:
        return True


@router.post("/households", dependencies=[needs(Need.ADMIN)])
def create_household(request: Request, body: _CreateHousehold) -> JSONResponse:
    principal = request.state.principal
    registry = request.app.state.households
    directory = request.app.state.directory
    with registry.changing_admins(people_access.ADMIN_CHANGE_WAIT_SECONDS):
        try:
            creator = directory.get(principal.user_id)
            if creator is None or not creator.is_admin:
                raise NotAllowed()
            with directory.read() as connection:
                _require_session(connection, principal.user_id, principal.session_id)
        except (NotAllowed, SignedOut):
            raise
        except Exception as error:
            raise DirectoryUnavailable() from error
        household_id = registry.create(
            body.name,
            lambda session: record_household(session, actor(request), "household_created"),
        )
    return respond({"id": household_id}, status=201)


@router.patch("/households/{household_id}", dependencies=[needs(Need.ADMIN)])
def rename_household(
    request: Request,
    household_id: str,
    body: _RenameHousehold,
    session: Annotated[Session, Depends(get_session)],
) -> JSONResponse:
    registry = request.app.state.households
    household = session.get_one(Household, 1)
    name = body.name.strip()
    listed = {entry.id: entry.name for entry in registry.households()}

    def save(new_name: str) -> None:
        household.name = new_name
        record_household(session, actor(request), "household_renamed")
        session.flush()

    # If an earlier commit failed, only the list has the name: sending it again then saves it.
    if not listed.get(household_id) == household.name == name:
        name = registry.rename(household_id, name, save)
        session.commit()
    return respond({"id": household_id, "name": mask_numbers(name)})
