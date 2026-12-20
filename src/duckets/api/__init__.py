"""Duckets API routes."""

from fastapi import APIRouter, Depends

from duckets.api import (
    accounts,
    auth,
    details,
    hand_entry,
    households,
    imports,
    panel,
    standing,
)
from duckets.api.deps import get_household


def build_router() -> APIRouter:
    router = APIRouter(prefix="/api")
    router.include_router(auth.router)
    router.include_router(households.router)

    household_router = APIRouter(
        prefix="/households/{household_id}",
        dependencies=[Depends(get_household)],
    )
    household_router.include_router(accounts.router)
    household_router.include_router(details.router)
    household_router.include_router(hand_entry.router)
    household_router.include_router(imports.router)
    household_router.include_router(panel.router)
    household_router.include_router(standing.router)
    router.include_router(household_router)
    return router
