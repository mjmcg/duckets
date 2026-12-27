"""Shared dependencies for API routes."""

import threading
from collections.abc import Iterator
from datetime import date
from typing import Annotated

from fastapi import Depends, Request
from sqlalchemy.orm import Session

from duckets.api.access import check_again
from duckets.households.errors import HouseholdBusy
from duckets.households.registry import OpenHousehold
from duckets.households.settings import household_today
from duckets.models.access import Need
from duckets.settings import Settings

WRITE_WAIT_SECONDS = 30
MAX_WAITING_WRITES = 8


class WriteAdmission:
    def __init__(self, semaphore: threading.BoundedSemaphore) -> None:
        self._semaphore = semaphore
        self._release_lock = threading.Lock()
        self._released = False

    def release(self) -> None:
        with self._release_lock:
            if self._released:
                return
            self._released = True
            self._semaphore.release()


def get_settings(request: Request) -> Settings:
    return request.app.state.settings


def get_household(request: Request, household_id: str) -> OpenHousehold:
    return request.app.state.households.open(household_id)


def acquire_write_admission(request: Request, household: OpenHousehold) -> WriteAdmission:
    state = request.app.state
    with state.write_admission_lock:
        admission = state.write_admissions.setdefault(
            household.id,
            threading.BoundedSemaphore(MAX_WAITING_WRITES),
        )
    if not admission.acquire(blocking=False):
        raise HouseholdBusy("Household is busy.")
    return WriteAdmission(admission)


def get_session(
    request: Request,
    household: Annotated[OpenHousehold, Depends(get_household)],
) -> Iterator[Session]:
    if request.method not in {"POST", "PUT", "PATCH", "DELETE"}:
        requirement = getattr(request.state, "access_requirement", None)
        if requirement is not None and requirement.duckets_need is Need.ADMIN:
            # Opening a household can wait, and an Admin may stop being one meanwhile.
            check_again(request)
        with household.factory() as session:
            yield session
        return

    admission = acquire_write_admission(request, household)

    admitted = False
    try:
        with household.writing(timeout=WRITE_WAIT_SECONDS):
            admission.release()
            admitted = True
            check_again(request)
            with household.factory() as session:
                yield session
    finally:
        if not admitted:
            admission.release()


def today(session: Session) -> date:
    with Session(session.get_bind()) as settings_session:
        return household_today(settings_session)
