"""Shared dependencies for API routes."""

from collections.abc import Iterator
from datetime import date
from typing import Annotated

from fastapi import Depends, Request
from sqlalchemy.orm import Session

from duckets.households.registry import OpenHousehold
from duckets.households.settings import household_today
from duckets.settings import Settings

WRITE_WAIT_SECONDS = 30


def get_settings(request: Request) -> Settings:
    return request.app.state.settings


def get_household(request: Request, household_id: str) -> OpenHousehold:
    return request.app.state.households.open(household_id)


def get_session(
    request: Request,
    household: Annotated[OpenHousehold, Depends(get_household)],
) -> Iterator[Session]:
    gate = (
        household.writing(timeout=WRITE_WAIT_SECONDS)
        if request.method in {"POST", "PUT", "PATCH", "DELETE"}
        else None
    )
    if gate is None:
        with household.factory() as session:
            yield session
        return
    with gate, household.factory() as session:
        yield session


def today(session: Session) -> date:
    with Session(session.get_bind()) as settings_session:
        return household_today(settings_session)
