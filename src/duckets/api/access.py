"""Declared access levels for API routes."""

import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import cast

from fastapi import Depends, Request
from fastapi.params import Depends as DependsParam

from duckets.auth.directory import SignedOut, User, UserDirectory
from duckets.auth.sessions import SessionRecord
from duckets.households.errors import UnknownHousehold
from duckets.households.registry import HouseholdRegistry
from duckets.households.settings import household_today
from duckets.households.store import valid_id
from duckets.models.access import Need, NotAllowed, Principal, Role
from duckets.services.people_access import (
    HouseholdAuthority,
    effective_household_authority,
)

logger = logging.getLogger("duckets")
_ignored_directory_entries: set[tuple[str, str]] = set()


class ConfirmRequired(Exception):
    code = "confirm_required"


class PersonChanged(Exception):
    code = "person_changed"


class DirectoryUnavailable(Exception):
    code = "busy_try_again"


class _DirectoryRead:
    def __init__(self, directory: UserDirectory) -> None:
        self.directory = directory

    def household_ids(self, user_id: str) -> list[str]:
        try:
            return self.directory.household_ids(user_id)
        except Exception as error:
            raise DirectoryUnavailable() from error


class _ConfirmRequirement:
    def __call__(self, request: Request) -> None:
        record = getattr(request.state, "auth_record", None)
        if record is None or not confirmed(request, record):
            raise ConfirmRequired()


@dataclass(frozen=True)
class _AccessRequirement:
    duckets_need: Need
    touch: bool = True

    # FastAPI would make any other parameter here a public one on every route.
    def __call__(self, request: Request) -> Principal | None:
        request.state.access_requirement = self
        return self.check(request, touch=self.touch)

    def check(self, request: Request, *, touch: bool) -> Principal | None:
        if self.duckets_need is Need.PUBLIC:
            return None

        current = signed_in(request, touch=touch)
        if current is None:
            raise SignedOut()
        _token, record, user = current
        # An old tab may still show someone else. No header, no check: this stops mix-ups only.
        page_person = request.headers.get("X-Duckets-Person")
        if page_person is not None and page_person != user.id:
            raise PersonChanged()
        principal = Principal(
            user_id=user.id,
            session_id=record.id,
            is_admin=user.is_admin,
            role=None,
        )
        request.state.auth_record = record
        request.state.auth_user = user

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
        authority = household_read_authority(
            request.app.state.households,
            request.app.state.directory,
            household_id,
            user,
        )

        principal = Principal(
            user_id=user.id,
            session_id=record.id,
            is_admin=authority.is_admin,
            role=authority.role,
        )
        if not authority.is_admin and not _permits(authority.role, self.duckets_need):
            raise NotAllowed()
        request.state.principal = principal
        return principal


def needs(level: Need, *, touch: bool = True) -> DependsParam:
    return Depends(_AccessRequirement(level, touch))


def check_again(request: Request) -> None:
    """Rerun this request's access check after its wait: the person may have lost access since."""
    requirement = getattr(request.state, "access_requirement", None)
    if requirement is None:
        raise NotAllowed()
    requirement.check(request, touch=False)


def requires_confirm() -> DependsParam:
    return Depends(_ConfirmRequirement())


def confirmed(request: Request, record: SessionRecord) -> bool:
    return request.app.state.sessions.confirmed(record, datetime.now(UTC))


def signed_in(request: Request, *, touch: bool = True) -> tuple[str, SessionRecord, User] | None:
    token = request.cookies.get("duckets_session")
    if token is None:
        return None
    try:
        record = request.app.state.sessions.lookup(token, datetime.now(UTC), touch=touch)
    except Exception as error:
        raise DirectoryUnavailable() from error
    if record is None:
        return None
    try:
        user = request.app.state.directory.get(record.user_id)
    except Exception as error:
        raise DirectoryUnavailable() from error
    if user is None:
        return None
    return token, record, user


def household_read_authority(
    registry: HouseholdRegistry,
    directory: UserDirectory,
    household_id: str,
    user: User,
) -> HouseholdAuthority:
    guarded_directory = _DirectoryRead(directory)
    if not user.is_admin and household_id not in guarded_directory.household_ids(user.id):
        raise UnknownHousehold("Unknown household.")

    household = registry.open(household_id)
    with household.factory() as session:
        authority = effective_household_authority(
            session,
            cast(UserDirectory, guarded_directory),
            household_id,
            user,
        )
        if not authority.is_admin:
            if authority.role is None:
                key = (user.id, household_id)
                if authority.has_directory_link and key not in _ignored_directory_entries:
                    logger.warning("Ignored a directory entry with no membership.")
                    _ignored_directory_entries.add(key)
                raise UnknownHousehold("Unknown household.")
            if authority.role is Role.VIEWER and authority.viewer_until is not None:
                viewer_until = authority.viewer_until
                if isinstance(viewer_until, str):
                    viewer_until = datetime.fromisoformat(viewer_until).date()
                if viewer_until < household_today(session):
                    raise UnknownHousehold("Unknown household.")
    return authority


def _permits(role: Role, level: Need) -> bool:
    return level is Need.READ or (level is Need.WRITE and role is Role.EDITOR)
