"""Duckets API routes."""

from fastapi import APIRouter


def build_router() -> APIRouter:
    return APIRouter(prefix="/api")
