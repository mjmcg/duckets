"""Install-wide household list and create routes."""

import logging

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict
from sqlalchemy.exc import SQLAlchemyError

from duckets.api.access import HouseholdLocked, household_read_authority, needs, requires_confirm
from duckets.api.encode import respond
from duckets.households.errors import HouseholdUnavailable, UnknownHousehold
from duckets.models.access import Need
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
    try:
        request.app.state.directory.household_ids(request.state.auth_user.id)
    except Exception as error:
        logger.warning("Could not read the user directory: %s", type(error).__name__)
        raise HouseholdUnavailable("The user directory can't be read.") from error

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
        except Exception as error:
            try:
                request.app.state.directory.household_ids(request.state.auth_user.id)
            except Exception as directory_error:
                logger.warning(
                    "Could not read the user directory: %s",
                    type(directory_error).__name__,
                )
                raise HouseholdUnavailable("The user directory can't be read.") from directory_error
            if not isinstance(error, (HouseholdUnavailable, OSError, SQLAlchemyError)):
                raise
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
    admins = admin_ids_for_new_household(
        request.app.state.households,
        request.app.state.directory,
        principal.user_id,
    )
    household_id = request.app.state.households.create(
        body.name,
        creator=principal.user_id,
        admins=admins,
    )
    return respond({"id": household_id}, status=201)
