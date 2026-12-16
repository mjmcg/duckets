"""Duckets API routes."""

from fastapi import APIRouter

from duckets.api import (
    accounts,
    categories,
    details,
    hand_entry,
    imports,
    panel,
    standing,
    transactions,
)


def build_router() -> APIRouter:
    router = APIRouter(prefix="/api")
    router.include_router(accounts.router)
    router.include_router(categories.router)
    router.include_router(details.router)
    router.include_router(hand_entry.router)
    router.include_router(imports.router)
    router.include_router(panel.router)
    router.include_router(standing.router)
    router.include_router(transactions.router)
    return router
