"""Install-wide household list and create routes."""

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict

from duckets.api.access import needs, requires_confirm
from duckets.api.encode import respond
from duckets.models.access import Need
from duckets.services.people_access import admin_ids_for_new_household
from duckets.text import mask_numbers

router = APIRouter()


class _Input(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class _CreateHousehold(_Input):
    name: str


@router.get("/households", dependencies=[needs(Need.SIGNED_IN)])
def list_households(request: Request) -> JSONResponse:
    principal = request.state.principal
    households = request.app.state.households.households()
    if not principal.is_admin:
        visible = set(request.app.state.directory.household_ids(principal.user_id))
        households = [household for household in households if household.id in visible]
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
