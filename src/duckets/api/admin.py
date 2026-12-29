"""Install-wide Admin routes."""

from functools import partial

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict

from duckets.api.access import check_again, confirmed, needs, requires_confirm
from duckets.api.deps import acquire_write_admission
from duckets.api.encode import respond
from duckets.api.errors import error_response
from duckets.auth.directory import LastAdmin, UnknownUser
from duckets.models.access import Need
from duckets.services.people_access import (
    AlreadyInHousehold,
    InvalidAccessInput,
    create_admin_invite,
    create_reset,
    delete_account,
    list_admin_invites,
    revoke_admin_invite,
    set_admin,
)
from duckets.text import mask_numbers

router = APIRouter(prefix="/admin")


class _Input(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class _AdminUpdate(_Input):
    admin: bool


class _AdminInvite(_Input):
    email: str
    admin: bool


@router.get("/users", dependencies=[needs(Need.ADMIN)])
def list_users(request: Request) -> JSONResponse:
    directory = request.app.state.directory
    names = {entry.id: entry.name for entry in request.app.state.households.households()}

    def household_names(user_id: str) -> list[str]:
        # A link can outlive its household; that one has no name to show.
        listed = [names[id_] for id_ in directory.household_ids(user_id) if id_ in names]
        return [mask_numbers(name) for name in sorted(listed, key=str.casefold)]

    answer = respond(
        {
            "users": [
                {
                    "id": user.id,
                    "email": user.email,
                    "display_name": user.display_name,
                    "is_admin": user.is_admin,
                    "households": household_names(user.id),
                }
                for user in directory.list_users()
            ]
        }
    )
    check_again(request)  # Access can be lost during the read.
    return answer


@router.get("/invites", dependencies=[needs(Need.ADMIN)])
def list_invites(request: Request) -> JSONResponse:
    answer = respond({"invites": list_admin_invites(request.app.state.directory)})
    check_again(request)  # Access can be lost during the read.
    return answer


@router.post(
    "/invites",
    dependencies=[needs(Need.ADMIN), requires_confirm()],
)
def invite_admin(request: Request, body: _AdminInvite) -> JSONResponse:
    if not body.admin:
        return error_response(422, "invalid", "Choose Admin for an Admin invite.")
    try:
        grant = create_admin_invite(
            request.app.state.directory,
            approver=request.state.principal.user_id,
            approver_session=request.state.principal.session_id,
            email=body.email,
        )
    except AlreadyInHousehold:
        return error_response(
            409,
            "already_in_household",
            "That person is already an Admin.",
        )
    except InvalidAccessInput as error:
        return error_response(422, error.code, error.message)
    return respond(
        {
            "id": grant.id,
            "link": f"/invite/{grant.token}",
            "expires_at": grant.expires_at,
        },
        status=201,
    )


@router.delete("/invites/{invite_id}", dependencies=[needs(Need.ADMIN)])
def revoke_invite(request: Request, invite_id: str) -> Response:
    if not revoke_admin_invite(
        request.app.state.directory,
        approver=request.state.principal.user_id,
        approver_session=request.state.principal.session_id,
        invite_id=invite_id,
    ):
        return error_response(404, "unknown_invite", "No such invite.")
    return Response(status_code=204)


@router.patch(
    "/users/{user_id}",
    dependencies=[needs(Need.ADMIN), requires_confirm()],
)
def change_admin(request: Request, user_id: str, body: _AdminUpdate) -> JSONResponse:
    if not body.admin and user_id == request.state.principal.user_id:
        return error_response(
            409,
            "cannot_demote_self",
            "Only another Admin can stop you being one.",
        )
    try:
        set_admin(
            request.app.state.households,
            request.app.state.directory,
            approver=request.state.principal.user_id,
            approver_session=request.state.principal.session_id,
            user_id=user_id,
            value=body.admin,
        )
    except UnknownUser:
        return error_response(404, "unknown_user", "No such person.")
    except LastAdmin:
        return error_response(409, "last_admin", "Keep at least one Admin.")
    return respond({"id": user_id, "admin": body.admin})


@router.delete("/users/{user_id}", dependencies=[needs(Need.ADMIN)])
def remove_user(request: Request, user_id: str) -> Response:
    if user_id == request.state.principal.user_id:
        return error_response(
            409,
            "cannot_delete_self",
            "You can't delete the account you're signed in with.",
        )
    try:
        delete_account(
            request.app.state.households,
            request.app.state.directory,
            approver=request.state.principal.user_id,
            approver_session=request.state.principal.session_id,
            user_id=user_id,
            confirmed=confirmed(request, request.state.auth_record),
            admit=partial(acquire_write_admission, request),
        )
    except UnknownUser:
        return error_response(404, "unknown_user", "No such person.")
    except LastAdmin:
        return error_response(409, "last_admin", "Keep at least one Admin.")
    return Response(status_code=204)


@router.post(
    "/users/{user_id}/reset",
    dependencies=[needs(Need.ADMIN), requires_confirm()],
)
def reset_user(request: Request, user_id: str) -> JSONResponse:
    if user_id == request.state.principal.user_id:
        return error_response(
            409,
            "use_recovery",
            "You can't reset your own sign-in here. Change your password, or ask another Admin "
            "to reset it. If there isn't one, run duckets reset-admin on the computer that runs "
            "Duckets.",
        )
    try:
        grant = create_reset(
            request.app.state.directory,
            approver=request.state.principal.user_id,
            approver_session=request.state.principal.session_id,
            user_id=user_id,
        )
    except UnknownUser:
        return error_response(404, "unknown_user", "No such person.")
    return respond(
        {
            "link": f"/reset/{grant.token}",
            "expires_at": grant.expires_at,
        },
        status=201,
    )
