"""Install-wide household list and create routes."""

import logging

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict
from sqlalchemy.exc import SQLAlchemyError

from duckets.api.access import (
    DirectoryUnavailable,
    HouseholdLocked,
    household_read_authority,
    needs,
    requires_confirm,
)
from duckets.api.encode import respond
from duckets.households.errors import HouseholdUnavailable, UnknownHousehold
from duckets.models.access import Need, NotAllowed
from duckets.services import people_access
from duckets.services.people_access import admin_ids_for_new_household
from duckets.text import mask_numbers

router = APIRouter()
logger = logging.getLogger("duckets")


class _Input(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class _CreateHousehold(_Input):
    name: str


@router.get("/households", dependencies=[needs(Need.SIGNED_IN)])
def list_households(request: Request) -> JSONResponse:
    households = []
    for household in request.app.state.households.households():
        try:
            household_read_authority(
                request.app.state.households,
                request.app.state.directory,
                household.id,
                request.state.auth_user,
            )
        except HouseholdLocked:
            households.append(household)
        except UnknownHousehold:
            continue
        except DirectoryUnavailable:
            raise
        except (HouseholdUnavailable, OSError, SQLAlchemyError) as error:
            logger.warning("Skipped unreadable household while listing: %s", type(error).__name__)
            continue
        else:
            households.append(household)
    return respond(
        {
            "households": [
                {"id": household.id, "name": mask_numbers(household.name)}
                for household in households
            ]
        }
    )


@router.post(
    "/households",
    dependencies=[needs(Need.ADMIN), requires_confirm()],
)
def create_household(request: Request, body: _CreateHousehold) -> JSONResponse:
    principal = request.state.principal
    registry = request.app.state.households
    with registry.changing_admins(people_access.ADMIN_CHANGE_WAIT_SECONDS):
        try:
            creator = request.app.state.directory.get(principal.user_id)
        except Exception as error:
            raise DirectoryUnavailable() from error
        if creator is None or not creator.is_admin:
            raise NotAllowed()
        admins = admin_ids_for_new_household(
            registry,
            request.app.state.directory,
            principal.user_id,
        )
        household_id = registry.create(
            body.name,
            creator=principal.user_id,
            admins=admins,
        )
    return respond({"id": household_id}, status=201)
