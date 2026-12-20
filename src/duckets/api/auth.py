"""Setup, password sign-in and browser-session routes."""

from __future__ import annotations

import asyncio
import base64
import binascii
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict
from starlette.concurrency import run_in_threadpool
from webauthn.helpers.exceptions import WebAuthnException

from duckets.api.access import needs, requires_confirm, signed_in
from duckets.api.encode import respond
from duckets.api.errors import error_response
from duckets.auth.directory import (
    CredentialChanged,
    EmailTaken,
    InvalidDisplayName,
    InvalidEmail,
    InvalidPasskeyName,
    LastSignIn,
    PasskeyTaken,
    PasswordNeeded,
    SetupComplete,
    SignedOut,
    UnknownUser,
    User,
    email_key,
)
from duckets.auth.limits import TooManyAttempts, passkey_options_limiter
from duckets.auth.passkeys import (
    PasskeysNeedAName,
    SignCountRegression,
    authentication_options,
    ceremonies,
    registration_options,
    relying_party,
    verify_authentication,
    verify_registration,
)
from duckets.auth.passkeys import credential_id as passkey_credential_id
from duckets.auth.passwords import WeakPassword, hash_password
from duckets.auth.sessions import SessionRecord, TOTPRequired
from duckets.auth.setup import start_first_user
from duckets.auth.totp import new_secret, otpauth_uri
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
    pending_passkey_invite_activation,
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
    password: str | None = None
    challenge_id: str | None = None
    passkey: dict[str, Any] | None = None


class _SignIn(_Input):
    email: str
    password: str


class _Password(_Input):
    current: str | None = None
    new: str


class _Confirm(_Input):
    password: str | None = None
    challenge_id: str | None = None
    passkey: dict[str, Any] | None = None


class _ResetPassword(_Input):
    password: str | None = None
    challenge_id: str | None = None
    passkey: dict[str, Any] | None = None


class _InviteAccept(_Input):
    display_name: str | None = None
    password: str | None = None
    challenge_id: str | None = None
    passkey: dict[str, Any] | None = None


class _SetupPasskeyOptions(_Input):
    code: str


class _PasskeyInput(_Input):
    challenge_id: str
    passkey: dict[str, Any]


class _NamedPasskeyInput(_PasskeyInput):
    name: str


class _PasskeyName(_Input):
    name: str


class _TotpCode(_Input):
    code: str


class _SignInCode(_TotpCode):
    ticket: str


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

    challenge = (
        ceremonies.take_challenge(body.challenge_id or "", purpose="setup")
        if body.passkey is not None
        else None
    )
    code = request.app.state.setup_code
    if code is None or not code.check(body.code):
        return error_response(401, "setup_failed", "The setup code isn't correct.")

    if (body.password is None) == (body.passkey is None):
        return error_response(422, "invalid", "Choose a password or a passkey.")
    passkey = None
    if body.passkey is not None:
        if challenge is None or not _challenge_matches_request(request, challenge):
            return _passkey_failed()
        try:
            passkey = verify_registration(
                challenge,
                body.passkey,
                user_id="",
                name="Setup passkey",
            )
        except (WebAuthnException, ValueError):
            return _passkey_failed()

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
            passkey=passkey,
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


@router.post("/setup/passkey-options", dependencies=[needs(Need.PUBLIC)])
def setup_passkey_options(request: Request, body: _SetupPasskeyOptions) -> JSONResponse:
    directory = request.app.state.directory
    if directory.has_users():
        return error_response(409, "setup_complete", "The first user is already set up.")
    code = request.app.state.setup_code
    if code is None or not code.check(body.code):
        return error_response(401, "setup_failed", "The setup code isn't correct.")
    try:
        rp_id, origin = relying_party(request)
    except PasskeysNeedAName:
        return _passkeys_need_a_name()
    return respond(
        registration_options(
            rp_id=rp_id,
            origin=origin,
            purpose="setup",
            user_name="Duckets setup",
            display_name="Duckets first user",
        )
    )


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
            request.app.state.sessions.start_password,
            user.id,
            kind="browser",
            device=_device(request),
            expected_password_hash=expected_hash,
        )
    except TOTPRequired:
        ticket = ceremonies.create_ticket(
            user_id=user.id,
            email=user.email,
            expected_password_hash=expected_hash,
        )
        return JSONResponse(
            {
                "error": {
                    "code": "code_needed",
                    "message": "Enter the six-digit authenticator code.",
                },
                "ticket": ticket,
            },
            status_code=401,
        )
    except CredentialChanged:
        limiter.failed(key, address, datetime.now(UTC))
        return _sign_in_failed()
    limiter.succeeded(key)
    response = respond({"id": user.id})
    _set_cookie(response, token)
    return response


@router.post("/sign-in/code", dependencies=[needs(Need.PUBLIC)])
async def sign_in_code(request: Request, body: _SignInCode) -> JSONResponse:
    ticket = ceremonies.read_ticket(body.ticket)
    if ticket is None:
        return _sign_in_failed()
    arrival = datetime.now(UTC)
    address = _address(request)
    limiter = request.app.state.sign_in_limiter
    key = email_key(ticket.email)
    try:
        limiter.check(key, address, arrival)
    except TooManyAttempts as error:
        return _limited(error)
    admitted = ceremonies.admit_ticket(body.ticket)
    if admitted is None:
        return _sign_in_failed()
    settled = False
    try:
        try:
            started = await run_in_threadpool(
                request.app.state.sessions.start_code,
                admitted,
                body.code,
                None,
                kind="browser",
                device=_device(request),
            )
        except CredentialChanged:
            limiter.failed(key, address, datetime.now(UTC))
            return _sign_in_failed()
        if started is None:
            limiter.failed(key, address, datetime.now(UTC))
            ceremonies.failed_ticket(body.ticket)
            settled = True
            return _sign_in_failed()
        token, record = started
        consumed = ceremonies.consume_ticket(body.ticket)
        if consumed is None:
            await run_in_threadpool(request.app.state.sessions.end, record.id)
            settled = True
            limiter.failed(key, address, datetime.now(UTC))
            return _sign_in_failed()
        limiter.succeeded(key)
        settled = True
        response = respond({"id": consumed.user_id})
        _set_cookie(response, token)
        return response
    finally:
        if not settled:
            ceremonies.release_ticket(body.ticket)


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


@router.post("/passkey/sign-in/options", dependencies=[needs(Need.PUBLIC)])
def passkey_sign_in_options(request: Request) -> JSONResponse:
    address = _address(request)
    limiter = passkey_options_limiter(request.app)
    try:
        limiter.admit(address, datetime.now(UTC))
    except TooManyAttempts as error:
        return _limited(error)
    try:
        rp_id, origin = relying_party(request)
    except PasskeysNeedAName:
        return _passkeys_need_a_name()
    options = authentication_options(
        rp_id=rp_id,
        origin=origin,
        purpose="sign-in",
    )
    return respond(options)


@router.post("/passkey/sign-in", dependencies=[needs(Need.PUBLIC)])
async def passkey_sign_in(request: Request, body: _PasskeyInput) -> JSONResponse:
    address = _address(request)
    limiter = request.app.state.sign_in_limiter
    key = f"passkey:{address}"
    try:
        limiter.check(key, address, datetime.now(UTC))
    except TooManyAttempts as error:
        return _limited(error)
    challenge = ceremonies.take_challenge(body.challenge_id, purpose="sign-in")
    if challenge is None or not _challenge_matches_request(request, challenge):
        limiter.failed(key, address, datetime.now(UTC))
        return _passkey_sign_in_failed()
    try:
        identifier = passkey_credential_id(body.passkey)
    except (WebAuthnException, ValueError):
        limiter.failed(key, address, datetime.now(UTC))
        return _passkey_sign_in_failed()
    passkey = await run_in_threadpool(
        request.app.state.directory.get_passkey,
        identifier,
    )
    if passkey is None:
        limiter.failed(key, address, datetime.now(UTC))
        return _passkey_sign_in_failed()
    try:
        new_sign_count = await run_in_threadpool(
            verify_authentication,
            challenge,
            body.passkey,
            passkey,
        )
    except (WebAuthnException, SignCountRegression, ValueError):
        limiter.failed(key, address, datetime.now(UTC))
        return _passkey_sign_in_failed()
    try:
        token, _record = await run_in_threadpool(
            request.app.state.sessions.start_passkey,
            passkey,
            new_sign_count,
            kind="browser",
            device=_device(request),
        )
    except (CredentialChanged, ValueError):
        limiter.failed(key, address, datetime.now(UTC))
        return _passkey_sign_in_failed()
    limiter.succeeded(key)
    response = respond({"id": passkey.user_id})
    _set_cookie(response, token)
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
            "totp_on": request.app.state.directory.totp_on(user.id),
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


@router.delete(
    "/password",
    dependencies=[needs(Need.SIGNED_IN), requires_confirm()],
)
async def delete_password(request: Request) -> Response:
    current = await run_in_threadpool(_signed_in, request)
    if current is None:
        return _sign_in_required()
    _token, record, user = current
    try:
        await run_in_threadpool(
            request.app.state.directory.disable_password,
            user.id,
            except_session=record.id,
        )
    except LastSignIn:
        return error_response(
            409,
            "last_sign_in",
            "Keep a password or a passkey so you can sign in.",
        )
    return Response(status_code=204)


@router.post("/confirm/options", dependencies=[needs(Need.SIGNED_IN)])
async def confirm_options(request: Request) -> JSONResponse:
    current = await run_in_threadpool(_signed_in, request)
    if current is None:
        return _sign_in_required()
    _token, _record, user = current
    passkeys = await run_in_threadpool(request.app.state.directory.list_passkeys, user.id)
    if not passkeys:
        return error_response(409, "passkey_needed", "Add a passkey before using one.")
    try:
        rp_id, origin = relying_party(request)
    except PasskeysNeedAName:
        return _passkeys_need_a_name()
    return respond(
        authentication_options(
            rp_id=rp_id,
            origin=origin,
            purpose="confirm",
            user_id=user.id,
            existing=tuple(passkeys),
        )
    )


@router.post("/confirm", dependencies=[needs(Need.SIGNED_IN)])
async def confirm(request: Request, body: _Confirm) -> Response:
    current = await run_in_threadpool(_signed_in, request)
    if current is None:
        return _sign_in_required()
    _token, record, user = current
    if (body.password is None) == (body.passkey is None):
        return error_response(422, "invalid", "Choose a password or a passkey.")
    arrival = datetime.now(UTC)
    limiter = request.app.state.confirm_limiter
    address = _address(request)
    key = email_key(user.email)
    try:
        limiter.check(key, address, arrival)
    except TooManyAttempts as error:
        return _limited(error)
    if body.password is not None:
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
    else:
        challenge = ceremonies.take_challenge(
            body.challenge_id or "",
            purpose="confirm",
            user_id=user.id,
        )
        if challenge is None or not _challenge_matches_request(request, challenge):
            limiter.failed(key, address, datetime.now(UTC))
            return _passkey_failed()
        try:
            identifier = passkey_credential_id(body.passkey)
        except (WebAuthnException, ValueError):
            limiter.failed(key, address, datetime.now(UTC))
            return _passkey_failed()
        passkey = await run_in_threadpool(
            request.app.state.directory.get_passkey,
            identifier,
        )
        if passkey is None or passkey.user_id != user.id:
            limiter.failed(key, address, datetime.now(UTC))
            return _passkey_failed()
        try:
            new_sign_count = await run_in_threadpool(
                verify_authentication,
                challenge,
                body.passkey,
                passkey,
                allow_missing_user_handle=True,
            )
        except (WebAuthnException, SignCountRegression, ValueError):
            limiter.failed(key, address, datetime.now(UTC))
            return _passkey_failed()
        if not await run_in_threadpool(
            request.app.state.directory.mark_passkey_used,
            passkey,
            new_sign_count,
        ):
            limiter.failed(key, address, datetime.now(UTC))
            return _passkey_failed()
    limiter.succeeded(key)
    await run_in_threadpool(
        request.app.state.sessions.confirm,
        record.id,
        datetime.now(UTC),
    )
    return Response(status_code=204)


@router.get("/passkeys", dependencies=[needs(Need.SIGNED_IN)])
async def list_passkeys(request: Request) -> JSONResponse:
    current = await run_in_threadpool(_signed_in, request)
    if current is None:
        return _sign_in_required()
    _token, _record, user = current
    records = await run_in_threadpool(request.app.state.directory.list_passkeys, user.id)
    return respond(
        {
            "passkeys": [
                {
                    "id": _encode_passkey_id(passkey.id),
                    "name": passkey.name,
                    "created_at": passkey.created_at,
                    "last_used_at": passkey.last_used_at,
                }
                for passkey in records
            ]
        }
    )


@router.post(
    "/passkeys/options",
    dependencies=[needs(Need.SIGNED_IN), requires_confirm()],
)
async def passkey_options(request: Request) -> JSONResponse:
    current = await run_in_threadpool(_signed_in, request)
    if current is None:
        return _sign_in_required()
    _token, _record, user = current
    try:
        rp_id, origin = relying_party(request)
    except PasskeysNeedAName:
        return _passkeys_need_a_name()
    existing = await run_in_threadpool(request.app.state.directory.list_passkeys, user.id)
    return respond(
        registration_options(
            rp_id=rp_id,
            origin=origin,
            purpose="add-passkey",
            user_name=user.email,
            display_name=user.display_name,
            user_id=bytes.fromhex(user.id),
            signed_user_id=user.id,
            existing=tuple(existing),
        )
    )


@router.post(
    "/passkeys",
    dependencies=[needs(Need.SIGNED_IN), requires_confirm()],
)
async def add_passkey(request: Request, body: _NamedPasskeyInput) -> JSONResponse:
    current = await run_in_threadpool(_signed_in, request)
    if current is None:
        return _sign_in_required()
    _token, record, user = current
    challenge = ceremonies.take_challenge(
        body.challenge_id,
        purpose="add-passkey",
        user_id=user.id,
    )
    if challenge is None or not _challenge_matches_request(request, challenge):
        return _passkey_failed()
    try:
        passkey = verify_registration(
            challenge,
            body.passkey,
            user_id=user.id,
            name=body.name,
        )
    except (WebAuthnException, ValueError):
        return _passkey_failed()
    try:
        await run_in_threadpool(request.app.state.sessions.add_passkey, record, passkey)
    except InvalidPasskeyName:
        return error_response(422, "invalid_passkey_name", "Enter a passkey name.")
    except PasskeyTaken:
        return error_response(409, "passkey_taken", "That passkey is already registered.")
    return respond(
        {
            "id": _encode_passkey_id(passkey.id),
            "name": passkey.name,
        },
        status=201,
    )


@router.patch("/passkeys/{passkey_id}", dependencies=[needs(Need.SIGNED_IN)])
async def rename_passkey(
    request: Request,
    passkey_id: str,
    body: _PasskeyName,
) -> Response:
    current = await run_in_threadpool(_signed_in, request)
    if current is None:
        return _sign_in_required()
    _token, _record, user = current
    identifier = _decode_passkey_id(passkey_id)
    if identifier is None:
        return _unknown_passkey()
    try:
        changed = await run_in_threadpool(
            request.app.state.directory.rename_passkey,
            user.id,
            identifier,
            body.name,
        )
    except InvalidPasskeyName:
        return error_response(422, "invalid_passkey_name", "Enter a passkey name.")
    if not changed:
        return _unknown_passkey()
    return Response(status_code=204)


@router.delete(
    "/passkeys/{passkey_id}",
    dependencies=[needs(Need.SIGNED_IN), requires_confirm()],
)
async def remove_passkey(request: Request, passkey_id: str) -> Response:
    current = await run_in_threadpool(_signed_in, request)
    if current is None:
        return _sign_in_required()
    _token, record, user = current
    identifier = _decode_passkey_id(passkey_id)
    if identifier is None:
        return _unknown_passkey()
    try:
        deleted = await run_in_threadpool(
            request.app.state.directory.delete_passkey,
            user.id,
            identifier,
            except_session=record.id,
        )
    except LastSignIn:
        return error_response(
            409,
            "last_sign_in",
            "Keep a password or another passkey so you can sign in.",
        )
    if not deleted:
        return _unknown_passkey()
    return Response(status_code=204)


@router.post(
    "/totp/start",
    dependencies=[needs(Need.SIGNED_IN), requires_confirm()],
)
async def start_totp(request: Request) -> JSONResponse:
    current = await run_in_threadpool(_signed_in, request)
    if current is None:
        return _sign_in_required()
    _token, _record, user = current
    secret = new_secret()
    try:
        await run_in_threadpool(
            request.app.state.directory.start_totp,
            user.id,
            secret,
        )
    except PasswordNeeded:
        return error_response(
            409,
            "password_needed",
            "Add a password before turning on an authenticator code.",
        )
    return respond({"secret": secret, "otpauth_uri": otpauth_uri(secret, user.email)})


@router.post(
    "/totp/finish",
    dependencies=[needs(Need.SIGNED_IN), requires_confirm()],
)
async def finish_totp(request: Request, body: _TotpCode) -> Response:
    current = await run_in_threadpool(_signed_in, request)
    if current is None:
        return _sign_in_required()
    _token, record, user = current
    verified = await run_in_threadpool(
        request.app.state.directory.finish_totp,
        user.id,
        body.code,
        None,
        except_session=record.id,
    )
    if not verified:
        return error_response(401, "code_failed", "That authenticator code isn't correct.")
    return Response(status_code=204)


@router.delete(
    "/totp",
    dependencies=[needs(Need.SIGNED_IN), requires_confirm()],
)
async def delete_totp(request: Request) -> Response:
    current = await run_in_threadpool(_signed_in, request)
    if current is None:
        return _sign_in_required()
    _token, record, user = current
    await run_in_threadpool(
        request.app.state.directory.delete_totp,
        user.id,
        except_session=record.id,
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
    created_passkey_user = None
    provisional_accepted = False
    try:
        if not token.startswith("admin."):
            recovery_user_id = await run_in_threadpool(
                pending_passkey_invite_activation,
                request.app.state.households,
                request.app.state.directory,
                token,
            )
            if recovery_user_id is not None:
                await run_in_threadpool(
                    request.app.state.directory.activate_passkeys,
                    recovery_user_id,
                )
                session_token, _record = await run_in_threadpool(
                    request.app.state.sessions.start,
                    recovery_user_id,
                    kind="browser",
                    device=_device(request),
                )
                response = respond({"id": recovery_user_id})
                _set_cookie(response, session_token)
                return response
        current = await run_in_threadpool(signed_in, request)
        signed_user_id = current[2].id if current is not None else None
        invite_challenge = (
            ceremonies.take_challenge(
                body.challenge_id or "",
                purpose="invite",
                user_id=signed_user_id,
                subject=token,
            )
            if body.passkey is not None
            else None
        )
        needs_signup = await run_in_threadpool(
            invite_signup_needed,
            request.app.state.households,
            request.app.state.directory,
            token,
            current[2].id if current is not None else None,
        )
        passkey = None
        password_hash = None
        if not needs_signup and body.passkey is not None:
            return error_response(
                409,
                "passkey_not_needed",
                "Sign in to accept this invite; add passkeys from your security page.",
            )
        if needs_signup and body.password is not None and body.passkey is not None:
            return error_response(422, "invalid", "Choose a password or a passkey.")
        if needs_signup and body.passkey is not None:
            if invite_challenge is None or not _challenge_matches_request(
                request, invite_challenge
            ):
                return _passkey_failed()
            try:
                passkey = verify_registration(
                    invite_challenge,
                    body.passkey,
                    user_id="",
                    name="Invite passkey",
                    active=False,
                )
            except (WebAuthnException, ValueError):
                return _passkey_failed()
            invite_email = _invite_email(request, token)
            created_passkey_user = await run_in_threadpool(
                request.app.state.directory.create_user_with_passkey,
                invite_email,
                body.display_name,
                passkey,
            )
            signed_user_id = created_passkey_user
        elif needs_signup and body.password is not None:
            password_hash = await _run_argon(request, hash_password, body.password)
        if token.startswith("admin."):
            user_id, created = await run_in_threadpool(
                accept_admin_invite,
                request.app.state.households,
                request.app.state.directory,
                token,
                signed_user_id=signed_user_id,
                display_name=body.display_name,
                password_hash=password_hash,
                activate_passkey=created_passkey_user is not None,
            )
        else:
            user_id, created = await run_in_threadpool(
                accept_household_invite,
                request.app.state.households,
                request.app.state.directory,
                token,
                signed_user_id=signed_user_id,
                display_name=body.display_name,
                password_hash=password_hash,
            )
        provisional_accepted = created_passkey_user is not None
        if created_passkey_user is not None and not token.startswith("admin."):
            await run_in_threadpool(
                request.app.state.directory.activate_passkeys,
                user_id,
            )
    except TimeoutError:
        return error_response(503, "busy_try_again", "Duckets is busy. Try again.")
    except InvalidInvite:
        return error_response(404, "invite_invalid", "That invite is no longer valid.")
    except UnknownUser:
        return error_response(404, "invite_invalid", "That invite is no longer valid.")
    except EmailTaken:
        return error_response(
            409,
            "sign_in_first",
            "Sign in as the invited email before accepting.",
        )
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
    except (InvalidEmail, InvalidDisplayName, InvalidPasskeyName):
        return error_response(422, "invalid", "The request isn't valid.")
    except WeakPassword as error:
        return error_response(422, error.code, _PASSWORD_MESSAGES[error.code])
    except (WebAuthnException, PasskeyTaken):
        return _passkey_failed()
    finally:
        if created_passkey_user is not None and not provisional_accepted:
            await _discard_invite_user(request, created_passkey_user)
    response = respond(
        {"id": user_id},
        status=201 if created or created_passkey_user is not None else 200,
    )
    if created or created_passkey_user is not None:
        session_token, _record = await run_in_threadpool(
            request.app.state.sessions.start,
            user_id,
            kind="browser",
            device=_device(request),
        )
        _set_cookie(response, session_token)
    return response


@router.post("/invite/{token}/passkey-options", dependencies=[needs(Need.PUBLIC)])
async def invite_passkey_options(request: Request, token: str) -> JSONResponse:
    try:
        current = await run_in_threadpool(signed_in, request)
        signed_user_id = current[2].id if current is not None else None
        needs_signup = await run_in_threadpool(
            invite_signup_needed,
            request.app.state.households,
            request.app.state.directory,
            token,
            signed_user_id,
        )
        if not needs_signup:
            return error_response(
                409,
                "passkey_not_needed",
                "Sign in to accept this invite; add passkeys from your security page.",
            )
        email = _invite_email(request, token)
    except InvalidInvite:
        return error_response(404, "invite_invalid", "That invite is no longer valid.")
    except SignInFirst:
        return error_response(
            409,
            "sign_in_first",
            "Sign in as the invited email before accepting.",
        )
    try:
        rp_id, origin = relying_party(request)
    except PasskeysNeedAName:
        return _passkeys_need_a_name()
    return respond(
        registration_options(
            rp_id=rp_id,
            origin=origin,
            purpose="invite",
            user_name=email,
            display_name=email,
            user_id=signed_user_id,
            signed_user_id=signed_user_id,
            subject=token,
            existing=(),
        )
    )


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


@router.post("/reset/{token}/passkey-options", dependencies=[needs(Need.PUBLIC)])
async def reset_passkey_options(request: Request, token: str) -> JSONResponse:
    try:
        grant = await run_in_threadpool(
            read_reset,
            request.app.state.households,
            request.app.state.directory,
            token,
        )
    except InvalidReset:
        return error_response(404, "reset_invalid", "That reset link is no longer valid.")
    try:
        rp_id, origin = relying_party(request)
    except PasskeysNeedAName:
        return _passkeys_need_a_name()
    return respond(
        registration_options(
            rp_id=rp_id,
            origin=origin,
            purpose="reset",
            user_name="Duckets account",
            display_name="Duckets account",
            user_id=grant.user_id,
            signed_user_id=None,
            subject=token,
        )
    )


@router.post("/reset/{token}", dependencies=[needs(Need.PUBLIC)])
async def finish_reset(request: Request, token: str, body: _ResetPassword) -> JSONResponse:
    if (body.password is None) == (body.passkey is None):
        return error_response(422, "invalid", "Choose a password or a passkey.")
    challenge = (
        ceremonies.take_challenge(
            body.challenge_id or "",
            purpose="reset",
            subject=token,
        )
        if body.passkey is not None
        else None
    )
    try:
        grant = await run_in_threadpool(
            read_reset,
            request.app.state.households,
            request.app.state.directory,
            token,
        )
        passkey = None
        password_hash = None
        if body.password is not None:
            password_hash = await _run_argon(request, hash_password, body.password)
        else:
            if challenge is None or not _challenge_matches_request(request, challenge):
                return _passkey_failed()
            try:
                passkey = verify_registration(
                    challenge,
                    body.passkey,
                    user_id=grant.user_id,
                    name="Reset passkey",
                )
            except (WebAuthnException, ValueError):
                return _passkey_failed()
        session_token, user_id, _record = await run_in_threadpool(
            finish_password_reset,
            request.app.state.households,
            request.app.state.sessions,
            token,
            password_hash,
            _device(request),
            passkey=passkey,
        )
    except TimeoutError:
        return error_response(503, "busy_try_again", "Duckets is busy. Try again.")
    except InvalidReset:
        return error_response(404, "reset_invalid", "That reset link is no longer valid.")
    except WeakPassword as error:
        return error_response(422, error.code, _PASSWORD_MESSAGES[error.code])
    except WebAuthnException:
        return _passkey_failed()
    except PasskeyTaken:
        return error_response(409, "passkey_taken", "That passkey is already registered.")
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


def _passkey_sign_in_failed() -> JSONResponse:
    return error_response(401, "sign_in_failed", "That passkey isn't recognised.")


def _passkey_failed() -> JSONResponse:
    return error_response(401, "passkey_failed", "That passkey couldn't be confirmed.")


def _passkeys_need_a_name() -> JSONResponse:
    return error_response(
        409,
        "passkeys_need_a_name",
        "Use a named host for passkeys.",
    )


def _unknown_passkey() -> JSONResponse:
    return error_response(404, "unknown_passkey", "No such passkey.")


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


def _encode_passkey_id(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def _decode_passkey_id(value: str) -> bytes | None:
    try:
        decoded = base64.b64decode(
            value + "=" * (-len(value) % 4),
            altchars=b"-_",
            validate=True,
        )
    except (binascii.Error, ValueError):
        return None
    return decoded if decoded and _encode_passkey_id(decoded) == value else None


def _challenge_matches_request(request: Request, challenge) -> bool:
    try:
        return relying_party(request) == (challenge.rp_id, challenge.origin)
    except PasskeysNeedAName:
        return False


def _invite_email(request: Request, token: str) -> str:
    if token.startswith("admin."):
        return read_admin_invite(request.app.state.directory, token).email
    return read_household_invite(request.app.state.households, token).email


async def _discard_invite_user(request: Request, user_id: str | None) -> None:
    if user_id is not None:
        await run_in_threadpool(request.app.state.directory.delete_user, user_id)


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
