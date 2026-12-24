"""Household people, roles, invites and session controls."""

import logging
from functools import partial
from typing import Annotated

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from duckets.api.access import DirectoryUnavailable, needs, requires_confirm
from duckets.api.deps import get_session
from duckets.api.encode import respond
from duckets.api.errors import error_response
from duckets.api.inputs import DateText
from duckets.api.security_log import actor
from duckets.auth.directory import DatabaseBusy, UnknownUser
from duckets.models.access import Need, NotAllowed, Principal, Role
from duckets.services.people_access import (
    AlreadyInHousehold,
    InvalidAccessInput,
    UnknownPerson,
    change_user,
    create_invite,
    ensure_household_user,
    list_people,
    remove_household_user,
    remove_invite,
    session_user_id,
)
from duckets.services.security_log import record_household

router = APIRouter(prefix="/access")
DbSession = Annotated[Session, Depends(get_session)]
logger = logging.getLogger("duckets")


class _Input(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class _Invite(_Input):
    email: str
    role: str
    viewer_until: DateText | None = None


class _UserChange(_Input):
    role: str | None = None
    viewer_until: DateText | None = None


@router.get("/users", dependencies=[needs(Need.READ)])
def get_users(request: Request, session: DbSession) -> JSONResponse:
    return respond({"users": list_people(session, request.app.state.directory)})


@router.post(
    "/invites",
    dependencies=[needs(Need.OWNER), requires_confirm()],
)
def invite_user(
    request: Request,
    body: _Invite,
    session: DbSession,
) -> JSONResponse:
    principal: Principal = request.state.principal
    try:
        grant = create_invite(
            session,
            request.app.state.directory,
            request.path_params["household_id"],
            principal,
            body.email,
            body.role,
            body.viewer_until,
        )
    except AlreadyInHousehold:
        return error_response(
            409,
            "already_in_household",
            "That person already belongs to this household.",
        )
    except InvalidAccessInput as error:
        return error_response(422, error.code, error.message)
    except NotAllowed:
        return error_response(403, "not_allowed", "You can't do that.")
    record_household(
        session,
        actor(request),
        "invite_created",
        subject_id=grant.id,
        detail=grant.role.value,
    )
    session.commit()
    return respond(
        {
            "id": grant.id,
            "link": f"/invite/{grant.token}",
            "expires_at": grant.expires_at,
        },
        status=201,
    )


@router.delete("/invites/{invite_id}", dependencies=[needs(Need.OWNER)])
def delete_invite(request: Request, invite_id: str, session: DbSession) -> Response:
    if not remove_invite(session, invite_id):
        return error_response(404, "unknown_invite", "No such invite.")
    record_household(session, actor(request), "invite_removed", subject_id=invite_id)
    session.commit()
    return Response(status_code=204)


@router.patch(
    "/users/{user_id}",
    dependencies=[needs(Need.OWNER), requires_confirm()],
)
def change_household_user(
    request: Request,
    user_id: str,
    body: _UserChange,
    session: DbSession,
) -> JSONResponse:
    link_added = False
    try:
        try:
            existing_user = request.app.state.directory.get(user_id)
        except Exception as error:
            raise DirectoryUnavailable() from error
        if existing_user is None:
            return error_response(404, "unknown_user", "No such person.")
        role_supplied = "role" in body.model_fields_set
        viewer_until_supplied = "viewer_until" in body.model_fields_set
        had_membership, end_date_changed = change_user(
            session,
            request.app.state.directory,
            request.state.principal,
            user_id,
            role_value=body.role,
            role_supplied=role_supplied,
            viewer_until=body.viewer_until,
            viewer_until_supplied=viewer_until_supplied,
        )
        household_id = request.path_params["household_id"]
        link_needed = False
        if role_supplied or viewer_until_supplied:
            # Even the same role: sending it can add a missing link, and so let the person in.
            changed = partial(
                record_household,
                session,
                actor(request),
                "role_changed",
                subject_id=user_id,
                subject_name=existing_user.display_name,
            )
            changed(detail=body.role if role_supplied else "viewer_until")
            if role_supplied and body.role == Role.VIEW_ONLY and end_date_changed:
                changed(detail="viewer_until")
            try:
                linked_households = request.app.state.directory.household_ids(user_id)
            except Exception as error:
                raise DirectoryUnavailable() from error
            link_needed = household_id not in linked_households
        if link_needed and had_membership:
            session.commit()
        if link_needed:
            try:
                link_added = request.app.state.directory.add_household(
                    user_id,
                    household_id,
                )
            except UnknownUser:
                session.rollback()
                return error_response(404, "unknown_user", "No such person.")
            except Exception as error:
                session.rollback()
                logger.warning("Directory link write failed: %s", type(error).__name__)
                return error_response(
                    503,
                    "busy_try_again",
                    "Duckets is busy. Try again.",
                )
        if not link_needed or not had_membership:
            session.commit()
    except (UnknownPerson, UnknownUser):
        session.rollback()
        return error_response(404, "unknown_user", "No such person.")
    except InvalidAccessInput as error:
        return error_response(422, error.code, error.message)
    except NotAllowed:
        return error_response(403, "not_allowed", "You can't do that.")
    except BaseException as error:
        cleanup_errors = []
        try:
            session.rollback()
        except BaseException as cleanup_error:
            cleanup_errors.append(cleanup_error)
        if link_added:
            try:
                request.app.state.directory.remove_household(
                    user_id,
                    request.path_params["household_id"],
                )
            except BaseException as cleanup_error:
                cleanup_errors.append(cleanup_error)
        if cleanup_errors:
            raise BaseExceptionGroup(
                "role commit failed and transaction cleanup failed",
                [error, *cleanup_errors],
            ) from None
        raise
    return respond({"id": user_id})


@router.delete(
    "/users/{user_id}",
    dependencies=[needs(Need.OWNER), requires_confirm()],
)
def remove_user(
    request: Request,
    user_id: str,
    session: DbSession,
) -> Response:
    try:
        remove_household_user(
            session,
            request.app.state.directory,
            request.state.principal,
            user_id,
        )
    except UnknownPerson:
        return error_response(404, "unknown_user", "No such person.")
    except NotAllowed:
        return error_response(403, "not_allowed", "You can't do that.")
    try:
        removed = request.app.state.directory.get(user_id)
    except Exception as error:
        raise DirectoryUnavailable() from error
    record_household(
        session,
        actor(request),
        "user_removed",
        subject_id=user_id,
        subject_name=removed.display_name if removed is not None else None,
    )
    session.commit()
    try:
        request.app.state.directory.remove_household(
            user_id,
            request.path_params["household_id"],
        )
    except (DatabaseBusy, OSError, SQLAlchemyError) as error:
        logger.warning("Skipped directory-link cleanup: %s", type(error).__name__)
    return Response(status_code=204)


@router.get("/users/{user_id}/sessions", dependencies=[needs(Need.OWNER)])
def list_user_sessions(
    request: Request,
    user_id: str,
    session: DbSession,
) -> JSONResponse:
    try:
        ensure_household_user(
            session,
            request.app.state.directory,
            request.state.principal,
            user_id,
        )
    except UnknownPerson:
        return error_response(404, "unknown_user", "No such person.")
    return respond(
        {
            "sessions": [
                {
                    "id": record.id,
                    "kind": record.kind,
                    "device": record.device,
                    "started_at": record.started_at,
                    "last_used_at": record.last_used_at,
                    "confirmed_at": record.confirmed_at,
                }
                for record in request.app.state.sessions.list(user_id)
            ]
        }
    )


@router.delete("/users/{user_id}/sessions", dependencies=[needs(Need.OWNER)])
def end_household_user_sessions(
    request: Request,
    user_id: str,
    session: DbSession,
) -> Response:
    try:
        ensure_household_user(
            session,
            request.app.state.directory,
            request.state.principal,
            user_id,
        )
        request.app.state.sessions.end_all(user_id, by=request.state.principal.session_id)
    except UnknownPerson:
        return error_response(404, "unknown_user", "No such person.")
    except (OSError, SQLAlchemyError) as error:
        raise DirectoryUnavailable() from error
    response = Response(status_code=204)
    if user_id == request.state.principal.user_id:
        response.delete_cookie(
            "duckets_session",
            httponly=True,
            secure=True,
            samesite="strict",
            path="/",
        )
    return response


@router.delete("/sessions/{session_id}", dependencies=[needs(Need.OWNER)])
def end_household_user_session(
    request: Request,
    session_id: str,
    session: DbSession,
) -> Response:
    user_id = session_user_id(request.app.state.directory, session_id)
    if user_id is None:
        return error_response(404, "unknown_session", "No such session.")
    try:
        ensure_household_user(
            session,
            request.app.state.directory,
            request.state.principal,
            user_id,
        )
    except UnknownPerson:
        return error_response(404, "unknown_session", "No such session.")
    request.app.state.sessions.end(session_id, by=request.state.principal.session_id)
    response = Response(status_code=204)
    if session_id == request.state.principal.session_id:
        response.delete_cookie(
            "duckets_session",
            httponly=True,
            secure=True,
            samesite="strict",
            path="/",
        )
    return response
