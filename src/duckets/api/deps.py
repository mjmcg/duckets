"""Shared dependencies for API routes."""

from collections.abc import Iterator
from datetime import date

from fastapi import Request
from sqlalchemy.orm import Session

from duckets.households.settings import household_today
from duckets.settings import Settings


def get_settings(request: Request) -> Settings:
    return request.app.state.settings


def get_session(request: Request) -> Iterator[Session]:
    with request.app.state.session_factory() as session:
        yield session


def today(session: Session) -> date:
    with Session(session.get_bind()) as settings_session:
        return household_today(settings_session)
