"""Install-wide household list and create routes."""

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict

from duckets.api.encode import respond
from duckets.text import mask_numbers

router = APIRouter()


class _Input(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class _CreateHousehold(_Input):
    name: str


@router.get("/households")
def list_households(request: Request) -> JSONResponse:
    households = request.app.state.households.households()
    return respond(
        {
            "households": [
                {"id": household.id, "name": mask_numbers(household.name)}
                for household in households
            ]
        }
    )


@router.post("/households")
def create_household(request: Request, body: _CreateHousehold) -> JSONResponse:
    household_id = request.app.state.households.create(body.name)
    return respond({"id": household_id}, status=201)
