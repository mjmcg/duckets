"""Duckets API routes."""

from fastapi import APIRouter

from duckets.api import (
    accounts,
    admin,
    auth,
    backups,
    details,
    hand_entry,
    households,
    imports,
    panel,
    people_access,
    security_log,
    standing,
)


def build_router() -> APIRouter:
    router = APIRouter(prefix="/api")
    router.include_router(auth.router)
    router.include_router(admin.router)
    router.include_router(security_log.admin_router)
    router.include_router(backups.router)
    router.include_router(households.router)

    household_router = APIRouter(prefix="/households/{household_id}")
    household_router.include_router(accounts.router)
    household_router.include_router(details.router)
    household_router.include_router(hand_entry.router)
    household_router.include_router(imports.router)
    household_router.include_router(panel.router)
    household_router.include_router(people_access.router)
    household_router.include_router(security_log.router)
    household_router.include_router(standing.router)
    router.include_router(household_router)
    return router
