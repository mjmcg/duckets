"""Duckets API routes."""

from fastapi import APIRouter

from duckets.api import accounts, hand_entry, imports


def build_router() -> APIRouter:
    router = APIRouter(prefix="/api")
    router.include_router(accounts.router)
    router.include_router(hand_entry.router)
    router.include_router(imports.router)
    return router
