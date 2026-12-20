"""Declared access levels for API routes."""

import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import cast

from fastapi import Depends, Request
from fastapi.params import Depends as DependsParam
from sqlalchemy import text

from duckets.auth.directory import SignedOut, User
from duckets.auth.sessions import SessionRecord
from duckets.households.errors import UnknownHousehold
from duckets.households.settings import household_today
from duckets.households.store import valid_id
from duckets.models.access import Need, NotAllowed, Principal, Role

logger = logging.getLogger("duckets")
_ignored_directory_entries: set[tuple[str, str]] = set()


class ConfirmRequired(Exception):
    code = "confirm_required"


class HouseholdLocked(Exception):
    code = "household_locked"


class _ConfirmRequirement:
    def __call__(self, request: Request) -> None:
        record = getattr(request.state, "auth_record", None)
        if record is None or not request.app.state.sessions.confirmed(record, datetime.now(UTC)):
            raise ConfirmRequired()


@dataclass(frozen=True)
class _AccessRequirement:
    duckets_need: Need

    def __call__(self, request: Request) -> Principal | None:
        if self.duckets_need is Need.PUBLIC:
            return None

        current = signed_in(request)
        if current is None:
            raise SignedOut()
        _token, record, user = current
        principal = Principal(
            user_id=user.id,
            session_id=record.id,
            is_admin=user.is_admin,
            role=None,
        )
        request.state.auth_record = record

        if self.duckets_need is Need.SIGNED_IN:
            request.state.principal = principal
            return principal
        if self.duckets_need is Need.ADMIN:
            if not user.is_admin:
                raise NotAllowed()
            request.state.principal = principal
            return principal

        household_id = cast(str | None, request.path_params.get("household_id"))
        if household_id is None or not valid_id(household_id):
            raise UnknownHousehold("Unknown household.")
        if not user.is_admin:
            if household_id not in request.app.state.directory.household_ids(user.id):
                raise UnknownHousehold("Unknown household.")
        if not request.app.state.households.is_unlocked(household_id):
            raise HouseholdLocked()

        household = request.app.state.households.open(household_id)
        with household.factory() as session:
            membership = (
                session.execute(
                    text(
                        """
                        SELECT role, viewer_until
                        FROM membership
                        WHERE user_id = :user_id
                        """
                    ),
                    {"user_id": user.id},
                )
                .mappings()
                .first()
            )
            trusted_admin = session.execute(
                text(
                    """
                    SELECT 1
                    FROM install_admin
                    WHERE user_id = :user_id
                    """
                ),
                {"user_id": user.id},
            ).first()

            if user.is_admin:
                if trusted_admin is None:
                    raise UnknownHousehold("Unknown household.")
                role = Role(membership["role"]) if membership is not None else None
            else:
                if membership is None:
                    key = (user.id, household_id)
                    if key not in _ignored_directory_entries:
                        logger.warning("Ignored a directory entry with no membership.")
                        _ignored_directory_entries.add(key)
                    raise UnknownHousehold("Unknown household.")
                role = Role(membership["role"])
                if role is Role.VIEW_ONLY and membership["viewer_until"] is not None:
                    viewer_until = membership["viewer_until"]
                    if isinstance(viewer_until, str):
                        viewer_until = datetime.fromisoformat(viewer_until).date()
                    if viewer_until < household_today(session):
                        raise UnknownHousehold("Unknown household.")

        principal = Principal(
            user_id=user.id,
            session_id=record.id,
            is_admin=user.is_admin,
            role=role,
        )
        if not user.is_admin and not _permits(role, self.duckets_need):
            raise NotAllowed()
        request.state.principal = principal
        return principal


def needs(level: Need) -> DependsParam:
    return Depends(_AccessRequirement(level))


def requires_confirm() -> DependsParam:
    return Depends(_ConfirmRequirement())


def signed_in(request: Request) -> tuple[str, SessionRecord, User] | None:
    token = request.cookies.get("duckets_session")
    if token is None:
        return None
    record = request.app.state.sessions.lookup(token, datetime.now(UTC))
    if record is None:
        return None
    user = request.app.state.directory.get(record.user_id)
    if user is None:
        request.app.state.sessions.end(record.id)
        return None
    return token, record, user


def _permits(role: Role, level: Need) -> bool:
    return (
        level is Need.READ
        or (level is Need.WRITE and role in {Role.OWNER, Role.MEMBER})
        or (level is Need.OWNER and role is Role.OWNER)
    )
