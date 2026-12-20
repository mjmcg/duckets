"""Setup, password sign-in and browser-session routes."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict
from starlette.concurrency import run_in_threadpool

from duckets.api.access import needs, requires_confirm, signed_in
from duckets.api.encode import respond
from duckets.api.errors import error_response
from duckets.auth.directory import (
    CredentialChanged,
    EmailTaken,
    InvalidDisplayName,
    InvalidEmail,
    SetupComplete,
    SignedOut,
    UnknownUser,
    User,
    email_key,
)
from duckets.auth.limits import TooManyAttempts
from duckets.auth.passwords import WeakPassword, hash_password
from duckets.auth.sessions import SessionRecord
from duckets.auth.setup import start_first_user
from duckets.models.access import Need
from duckets.services.people_access import (
    AlreadyInHousehold,
    HouseholdsLocked,
    InvalidAccessInput,
    InvalidInvite,
    InvalidReset,
    SignInFirst,
    accept_admin_invite,
    accept_household_invite,
    invite_signup_needed,
    read_admin_invite,
    read_household_invite,
    read_reset,
)
from duckets.services.people_access import finish_reset as finish_password_reset
from duckets.text import mask_numbers

router = APIRouter(prefix="/auth")

_PASSWORD_MESSAGES = {
    "too_short": "Use at least 12 characters.",
    "too_long": "Use no more than 1024 characters.",
    "too_common": "Choose a less common password.",
    "invalid": "The password isn't valid.",
}


class _Input(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class _Setup(_Input):
    code: str
    email: str
    display_name: str
    password: str


class _SignIn(_Input):
    email: str
    password: str


class _Password(_Input):
    current: str | None = None
    new: str


class _Confirm(_Input):
    password: str


class _ResetPassword(_Input):
    password: str


class _InviteAccept(_Input):
    display_name: str | None = None
    password: str | None = None


@router.get("/state", dependencies=[needs(Need.PUBLIC)])
def state(request: Request) -> JSONResponse:
    directory = request.app.state.directory
    return respond(
        {
            "setup_needed": not directory.has_users(),
            "signed_in": _signed_in(request) is not None,
        }
    )


@router.post("/setup", dependencies=[needs(Need.PUBLIC)])
async def setup(request: Request, body: _Setup) -> JSONResponse:
    directory = request.app.state.directory
    if await run_in_threadpool(directory.has_users):
        return error_response(409, "setup_complete", "The first user is already set up.")

    code = request.app.state.setup_code
    if code is None or not code.check(body.code):
        return error_response(401, "setup_failed", "The setup code isn't correct.")

    try:
        token, user_id, _record = await _run_argon(
            request,
            start_first_user,
            request.app.state.sessions,
            request.app.state.households,
            body.email,
            body.display_name,
            body.password,
            _device(request),
        )
    except TimeoutError:
        return error_response(503, "busy_try_again", "Duckets is busy. Try again.")
    except WeakPassword as error:
        return error_response(422, error.code, _PASSWORD_MESSAGES[error.code])
    except (InvalidEmail, InvalidDisplayName):
        return error_response(422, "invalid", "The request isn't valid.")
    except EmailTaken:
        return error_response(409, "email_taken", "That email can't be used.")
    except SetupComplete:
        return error_response(409, "setup_complete", "The first user is already set up.")

    code.clear()
    request.app.state.setup_code = None
    response = respond({"id": user_id}, status=201)
    _set_cookie(response, token)
    return response


@router.post("/sign-in", dependencies=[needs(Need.PUBLIC)])
async def sign_in(request: Request, body: _SignIn) -> JSONResponse:
    arrival = datetime.now(UTC)
    directory = request.app.state.directory
    user = await run_in_threadpool(directory.find, body.email)
    key = email_key(body.email)
    address = _address(request)
    limiter = request.app.state.sign_in_limiter
    try:
        limiter.check(key, address, arrival)
    except TooManyAttempts as error:
        return _limited(error)

    try:
        verified, expected_hash = await _run_argon(
            request,
            directory.verify_password_snapshot,
            user.id if user is not None else None,
            body.password,
            admission=lambda: limiter.check(key, address, datetime.now(UTC)),
        )
    except TooManyAttempts as error:
        return _limited(error)
    except TimeoutError:
        return error_response(503, "busy_try_again", "Duckets is busy. Try again.")

    if not verified:
        limiter.failed(key, address, datetime.now(UTC))
        return _sign_in_failed()

    try:
        token, _record = await run_in_threadpool(
            request.app.state.sessions.start,
            user.id,
            kind="browser",
            device=_device(request),
            expected_password_hash=expected_hash,
        )
    except CredentialChanged:
        limiter.failed(key, address, datetime.now(UTC))
        return _sign_in_failed()
    limiter.succeeded(key)
    response = respond({"id": user.id})
    _set_cookie(response, token)
    return response


@router.post("/sign-out", dependencies=[needs(Need.SIGNED_IN)])
def sign_out(request: Request) -> Response:
    current = _signed_in(request)
    if current is None:
        return _sign_in_required()
    _token, record, _user = current
    request.app.state.sessions.end(record.id)
    response = Response(status_code=204)
    _clear_cookie(response)
    return response


@router.get("/me", dependencies=[needs(Need.SIGNED_IN)])
def me(request: Request) -> JSONResponse:
    current = _signed_in(request)
    if current is None:
        return _sign_in_required()
    _token, _record, user = current
    return respond(
        {
            "id": user.id,
            "email": user.email,
            "display_name": user.display_name,
            "is_admin": user.is_admin,
            "has_password": user.has_password,
        }
    )


@router.post(
    "/password",
    dependencies=[needs(Need.SIGNED_IN), requires_confirm()],
)
async def password(request: Request, body: _Password) -> Response:
    current = await run_in_threadpool(_signed_in, request)
    if current is None:
        return _sign_in_required()
    _token, record, user = current
    directory = request.app.state.directory
    arrival = datetime.now(UTC)
    limiter = request.app.state.sign_in_limiter
    address = _address(request)
    key = email_key(user.email)

    if user.has_password:
        if body.current is None:
            return error_response(422, "current_password_required", "Enter the current password.")
        try:
            limiter.check(key, address, arrival)
        except TooManyAttempts as error:
            return _limited(error)
        try:
            verified, expected_hash = await _run_argon(
                request,
                directory.verify_password_snapshot,
                user.id,
                body.current,
                admission=lambda: limiter.check(key, address, datetime.now(UTC)),
            )
        except TooManyAttempts as error:
            return _limited(error)
        except TimeoutError:
            return error_response(503, "busy_try_again", "Duckets is busy. Try again.")
        if not verified:
            limiter.failed(key, address, datetime.now(UTC))
            return _sign_in_failed()
        limiter.succeeded(key)
    else:
        expected_hash = None

    try:
        await _run_argon(
            request,
            directory.set_password,
            user.id,
            body.new,
            expected_hash=expected_hash,
            except_session=record.id,
        )
    except TimeoutError:
        return error_response(503, "busy_try_again", "Duckets is busy. Try again.")
    except CredentialChanged:
        limiter.failed(key, address, datetime.now(UTC))
        return _sign_in_failed()
    except SignedOut:
        return _signed_out()
    except WeakPassword as error:
        return error_response(422, error.code, _PASSWORD_MESSAGES[error.code])
    return Response(status_code=200)


@router.post("/confirm", dependencies=[needs(Need.SIGNED_IN)])
async def confirm(request: Request, body: _Confirm) -> Response:
    current = await run_in_threadpool(_signed_in, request)
    if current is None:
        return _sign_in_required()
    _token, record, user = current
    arrival = datetime.now(UTC)
    limiter = request.app.state.confirm_limiter
    address = _address(request)
    key = email_key(user.email)
    try:
        limiter.check(key, address, arrival)
    except TooManyAttempts as error:
        return _limited(error)
    try:
        verified = await _run_argon(
            request,
            request.app.state.directory.verify_password,
            user.id,
            body.password,
            admission=lambda: limiter.check(key, address, datetime.now(UTC)),
        )
    except TooManyAttempts as error:
        return _limited(error)
    except TimeoutError:
        return error_response(503, "busy_try_again", "Duckets is busy. Try again.")
    if not verified:
        limiter.failed(key, address, datetime.now(UTC))
        return error_response(
            401,
            "confirm_failed",
            "That password doesn't match.",
        )
    limiter.succeeded(key)
    await run_in_threadpool(
        request.app.state.sessions.confirm,
        record.id,
        datetime.now(UTC),
    )
    return Response(status_code=204)


@router.get("/invite/{token}", dependencies=[needs(Need.PUBLIC)])
def read_invite(request: Request, token: str) -> JSONResponse:
    try:
        if token.startswith("admin."):
            admin_invite = read_admin_invite(request.app.state.directory, token)
            return respond(
                {
                    "household_name": None,
                    "email": admin_invite.email,
                    "role": "admin",
                }
            )
        invite = read_household_invite(request.app.state.households, token)
    except InvalidInvite:
        return error_response(404, "invite_invalid", "That invite is no longer valid.")
    return respond(
        {
            "household_name": mask_numbers(invite.household_name),
            "email": invite.email,
            "role": invite.role,
        }
    )


@router.post("/invite/{token}", dependencies=[needs(Need.PUBLIC)])
async def accept_invite(
    request: Request,
    token: str,
    body: _InviteAccept,
) -> JSONResponse:
    try:
        current = await run_in_threadpool(signed_in, request)
        needs_signup = await run_in_threadpool(
            invite_signup_needed,
            request.app.state.households,
            request.app.state.directory,
            token,
            current[2].id if current is not None else None,
        )
        password_hash = (
            await _run_argon(request, hash_password, body.password)
            if needs_signup and body.password is not None
            else None
        )
        if token.startswith("admin."):
            user_id, created = await run_in_threadpool(
                accept_admin_invite,
                request.app.state.households,
                request.app.state.directory,
                token,
                signed_user_id=current[2].id if current is not None else None,
                display_name=body.display_name,
                password_hash=password_hash,
            )
        else:
            user_id, created = await run_in_threadpool(
                accept_household_invite,
                request.app.state.households,
                request.app.state.directory,
                token,
                signed_user_id=current[2].id if current is not None else None,
                display_name=body.display_name,
                password_hash=password_hash,
            )
    except TimeoutError:
        return error_response(503, "busy_try_again", "Duckets is busy. Try again.")
    except InvalidInvite:
        return error_response(404, "invite_invalid", "That invite is no longer valid.")
    except UnknownUser:
        return error_response(404, "invite_invalid", "That invite is no longer valid.")
    except SignInFirst:
        return error_response(
            409,
            "sign_in_first",
            "Sign in as the invited email before accepting.",
        )
    except AlreadyInHousehold:
        return error_response(
            409,
            "already_in_household",
            "That person already belongs to this household.",
        )
    except HouseholdsLocked:
        return error_response(
            409,
            "households_locked",
            "Unlock every household before accepting an Admin invite.",
        )
    except InvalidAccessInput as error:
        return error_response(422, error.code, error.message)
    except (InvalidEmail, InvalidDisplayName):
        return error_response(422, "invalid", "The request isn't valid.")
    except WeakPassword as error:
        return error_response(422, error.code, _PASSWORD_MESSAGES[error.code])
    response = respond({"id": user_id}, status=201 if created else 200)
    if created:
        session_token, _record = await run_in_threadpool(
            request.app.state.sessions.start,
            user_id,
            kind="browser",
            device=_device(request),
        )
        _set_cookie(response, session_token)
    return response


@router.get("/reset/{token}", dependencies=[needs(Need.PUBLIC)])
def read_reset_token(request: Request, token: str) -> JSONResponse:
    try:
        grant = read_reset(
            request.app.state.households,
            request.app.state.directory,
            token,
        )
    except InvalidReset:
        return error_response(404, "reset_invalid", "That reset link is no longer valid.")
    return respond(
        {
            "expires_at": grant.expires_at,
        }
    )


@router.post("/reset/{token}", dependencies=[needs(Need.PUBLIC)])
async def finish_reset(request: Request, token: str, body: _ResetPassword) -> JSONResponse:
    try:
        await run_in_threadpool(
            read_reset,
            request.app.state.households,
            request.app.state.directory,
            token,
        )
        password_hash = await _run_argon(request, hash_password, body.password)
        session_token, user_id, _record = await run_in_threadpool(
            finish_password_reset,
            request.app.state.households,
            request.app.state.sessions,
            token,
            password_hash,
            _device(request),
        )
    except TimeoutError:
        return error_response(503, "busy_try_again", "Duckets is busy. Try again.")
    except InvalidReset:
        return error_response(404, "reset_invalid", "That reset link is no longer valid.")
    except WeakPassword as error:
        return error_response(422, error.code, _PASSWORD_MESSAGES[error.code])
    response = respond({"id": user_id})
    _set_cookie(response, session_token)
    return response


@router.get("/sessions", dependencies=[needs(Need.SIGNED_IN)])
def sessions(request: Request) -> JSONResponse:
    current = _signed_in(request)
    if current is None:
        return _sign_in_required()
    _token, current_record, user = current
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
                    "current": record.id == current_record.id,
                }
                for record in request.app.state.sessions.list(user.id)
            ]
        }
    )


@router.delete("/sessions/{session_id}", dependencies=[needs(Need.SIGNED_IN)])
def delete_session(request: Request, session_id: str) -> Response:
    current = _signed_in(request)
    if current is None:
        return _sign_in_required()
    _token, record, user = current
    if not any(item.id == session_id for item in request.app.state.sessions.list(user.id)):
        return error_response(404, "unknown_session", "No such session.")
    request.app.state.sessions.end(session_id)
    response = Response(status_code=204)
    if session_id == record.id:
        _clear_cookie(response)
    return response


async def _run_argon(request: Request, function, *args, admission=None, **kwargs):
    semaphore: asyncio.Semaphore = request.app.state.sign_in_semaphore
    await asyncio.wait_for(semaphore.acquire(), timeout=5)
    try:
        if admission is not None:
            admission()
        return await run_in_threadpool(function, *args, **kwargs)
    finally:
        semaphore.release()


def _signed_in(request: Request) -> tuple[str, SessionRecord, User] | None:
    return signed_in(request)


def _set_cookie(response: Response, token: str) -> None:
    response.set_cookie(
        "duckets_session",
        token,
        httponly=True,
        secure=True,
        samesite="strict",
        path="/",
    )


def _clear_cookie(response: Response) -> None:
    response.delete_cookie(
        "duckets_session",
        httponly=True,
        secure=True,
        samesite="strict",
        path="/",
    )


def _sign_in_failed() -> JSONResponse:
    return error_response(401, "sign_in_failed", "That email and password don't match.")


def _sign_in_required() -> JSONResponse:
    return error_response(401, "sign_in_required", "Sign in to continue.")


def _signed_out() -> JSONResponse:
    response = error_response(401, "signed_out", "Sign in again to continue.")
    _clear_cookie(response)
    return response


def _limited(error: TooManyAttempts) -> JSONResponse:
    return error_response(
        429,
        "too_many_attempts",
        "Too many sign-in attempts. Try again later.",
        headers={"Retry-After": str(error.retry_after_s)},
    )


def _address(request: Request) -> str:
    return request.client.host if request.client is not None else "unknown"


def _device(request: Request) -> str:
    user_agent = request.headers.get("user-agent", "")
    lower = user_agent.casefold()
    browser = (
        "Edge"
        if any(token in lower for token in ("edg/", "edga/", "edgios/"))
        else "Firefox"
        if "firefox/" in lower or "fxios/" in lower
        else "Chrome"
        if "chrome/" in lower or "crios/" in lower
        else "Safari"
        if "safari/" in lower
        else "Browser"
    )
    platform = (
        "Windows"
        if "windows" in lower
        else "iPhone"
        if "iphone" in lower
        else "iPad"
        if "ipad" in lower
        else "Android"
        if "android" in lower
        else "macOS"
        if "mac os" in lower
        else "Linux"
        if "linux" in lower
        else "Unknown platform"
    )
    return f"{browser} on {platform}"[:100]
