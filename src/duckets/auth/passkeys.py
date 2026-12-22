"""Passkey verification and bounded, in-memory WebAuthn ceremonies."""

from __future__ import annotations

import ipaddress
import logging
import secrets
import threading
from collections import OrderedDict
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

import webauthn
from webauthn.helpers import (
    options_to_json_dict,
    parse_authentication_credential_json,
    parse_client_data_json,
    parse_registration_credential_json,
)
from webauthn.helpers.cose import COSEAlgorithmIdentifier
from webauthn.helpers.exceptions import WebAuthnException
from webauthn.helpers.structs import (
    AuthenticatorSelectionCriteria,
    PublicKeyCredentialDescriptor,
    ResidentKeyRequirement,
    UserVerificationRequirement,
)

_LIFETIME = timedelta(minutes=5)
_MAX_PENDING = 1_000
LOCAL_PASSKEY_RP_IDS = frozenset({"localhost", "127.0.0.1", "::1"})

logger = logging.getLogger("duckets")


class PasskeysNeedAName(Exception):
    code = "passkeys_need_a_name"


class SignCountRegression(Exception):
    pass


class CeremonyStoreFull(Exception):
    pass


class PasskeyRejected(Exception):
    pass


@dataclass(frozen=True)
class Passkey:
    id: bytes
    user_id: str
    rp_id: str
    user_handle: bytes
    public_key: bytes
    sign_count: int
    prf: bool
    prf_salt: bytes
    name: str
    created_at: datetime
    last_used_at: datetime | None = None


@dataclass(frozen=True)
class Challenge:
    purpose: str
    challenge: bytes
    rp_id: str
    origin: str
    user_id: str | None
    subject: str | None
    expires_at: datetime
    user_handle: bytes | None = None


@dataclass
class SignInTicket:
    user_id: str
    email: str
    expected_password_hash: str | None
    expires_at: datetime
    failures: int = 0
    in_flight: int = 0


class CeremonyStore:
    def __init__(self, limit: int = _MAX_PENDING) -> None:
        if limit < 1:
            raise ValueError("Ceremony store limit must be positive.")
        self.limit = limit
        self._entries: OrderedDict[str, Challenge | SignInTicket] = OrderedDict()
        self._reserved_accounts: set[str] = set()
        self._lock = threading.Lock()

    def create_challenge(
        self,
        *,
        purpose: str,
        challenge: bytes,
        rp_id: str,
        origin: str,
        user_id: str | None = None,
        subject: str | None = None,
        user_handle: bytes | None = None,
    ) -> str:
        challenge_id = secrets.token_urlsafe(32)
        entry = Challenge(
            purpose=purpose,
            challenge=challenge,
            rp_id=rp_id,
            origin=origin,
            user_id=user_id,
            subject=subject,
            expires_at=now() + _LIFETIME,
            user_handle=user_handle,
        )
        self._put(challenge_id, entry)
        return challenge_id

    def take_challenge(
        self,
        challenge_id: str,
        *,
        purpose: str,
        user_id: str | None = None,
        subject: str | None = None,
    ) -> Challenge | None:
        with self._lock:
            self._purge()
            entry = self._entries.get(challenge_id)
            if not isinstance(entry, Challenge):
                return None
            del self._entries[challenge_id]
            if entry.purpose != purpose or entry.user_id != user_id or entry.subject != subject:
                return None
            return entry

    def create_ticket(
        self,
        *,
        user_id: str,
        email: str,
        expected_password_hash: str | None,
    ) -> str:
        ticket_id = secrets.token_urlsafe(32)
        self._put(
            ticket_id,
            SignInTicket(
                user_id=user_id,
                email=email,
                expected_password_hash=expected_password_hash,
                expires_at=now() + _LIFETIME,
            ),
        )
        return ticket_id

    def read_ticket(self, ticket_id: str) -> SignInTicket | None:
        with self._lock:
            self._purge()
            entry = self._entries.get(ticket_id)
        return entry if isinstance(entry, SignInTicket) and entry.expires_at > now() else None

    def admit_ticket(self, ticket_id: str) -> SignInTicket | None:
        with self._lock:
            self._purge()
            entry = self._entries.get(ticket_id)
            if (
                not isinstance(entry, SignInTicket)
                or entry.expires_at <= now()
                or entry.failures >= 5
                or entry.in_flight != 0
                or entry.user_id in self._reserved_accounts
            ):
                return None
            entry.in_flight = 1
            self._reserved_accounts.add(entry.user_id)
            return entry

    def failed_ticket(self, ticket_id: str) -> bool:
        """Count a wrong code against a ticket.

        On the fifth wrong code, release and remove the ticket and return True (also True if
        there is no such ticket). Otherwise return False without changing admission: an admitted
        ticket stays admitted and its account stays reserved, even past expiry and when the store
        is full. A caller that admitted the ticket must call release_ticket in its cleanup when
        no session starts, as sign_in_code does.
        """
        with self._lock:
            self._purge()
            entry = self._entries.get(ticket_id)
            if not isinstance(entry, SignInTicket):
                return True
            entry.failures += 1
            if entry.failures >= 5:
                self._release_ticket(entry)
                del self._entries[ticket_id]
                return True
            return False

    def release_ticket(self, ticket_id: str) -> None:
        with self._lock:
            entry = self._entries.get(ticket_id)
            if not isinstance(entry, SignInTicket):
                return
            self._release_ticket(entry)
            if entry.expires_at <= now() and entry.in_flight == 0:
                del self._entries[ticket_id]

    def consume_ticket(self, ticket_id: str) -> SignInTicket | None:
        return self.settle_ticket(ticket_id)

    def settle_ticket(self, ticket_id: str) -> SignInTicket | None:
        with self._lock:
            entry = self._entries.get(ticket_id)
            if not isinstance(entry, SignInTicket):
                return None
            del self._entries[ticket_id]
            self._release_ticket(entry)
            return entry

    def discard_ticket(self, ticket_id: str) -> SignInTicket | None:
        with self._lock:
            entry = self._entries.get(ticket_id)
            if not isinstance(entry, SignInTicket):
                return None
            del self._entries[ticket_id]
            self._release_ticket(entry)
            return entry

    def _put(self, key: str, entry: Challenge | SignInTicket) -> None:
        with self._lock:
            self._purge()
            while len(self._entries) >= self.limit:
                evictable = next(
                    (
                        entry_key
                        for entry_key, pending in self._entries.items()
                        if not isinstance(pending, SignInTicket) or pending.in_flight == 0
                    ),
                    None,
                )
                if evictable is None:
                    raise CeremonyStoreFull()
                del self._entries[evictable]
            self._entries[key] = entry

    def _release_ticket(self, entry: SignInTicket) -> None:
        if entry.in_flight == 0:
            return
        entry.in_flight = 0
        self._reserved_accounts.discard(entry.user_id)

    def _purge(self) -> None:
        current = now()
        for key, entry in list(self._entries.items()):
            if entry.expires_at <= current and (
                not isinstance(entry, SignInTicket) or entry.in_flight == 0
            ):
                del self._entries[key]


ceremonies = CeremonyStore()


def now() -> datetime:
    return datetime.now(UTC)


def account_user_handle(user_id: str) -> bytes:
    return bytes.fromhex(user_id)


def usable_network_rp_ids(hosts: Iterable[str]) -> frozenset[str]:
    return frozenset(host.lower() for host in hosts) - LOCAL_PASSKEY_RP_IDS


def relying_party(request) -> tuple[str, str]:
    raw_host = request.headers.get("host", "")
    try:
        parsed = urlsplit(f"//{raw_host}")
        port = parsed.port
    except ValueError:
        raise PasskeysNeedAName() from None
    hostname = parsed.hostname
    if (
        not hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path
        or parsed.query
        or parsed.fragment
        or hostname.endswith(".")
        or parsed.netloc != raw_host
        or (port is None and raw_host.endswith(":"))
    ):
        raise PasskeysNeedAName()
    rp_id = hostname.lower()
    try:
        ipaddress.ip_address(rp_id)
    except ValueError:
        pass
    else:
        raise PasskeysNeedAName()
    scheme = request.url.scheme.lower()
    default_port = 443 if scheme == "https" else 80 if scheme == "http" else None
    server = request.scope.get("server")
    served_port = server[1] if server is not None and len(server) > 1 else None
    if port is not None and port != default_port and port != served_port:
        raise PasskeysNeedAName()
    origin_host = rp_id
    if port is not None and not (
        (scheme == "https" and port == 443) or (scheme == "http" and port == 80)
    ):
        origin_host = f"{origin_host}:{port}"
    origin = f"{scheme}://{origin_host}"
    return rp_id, origin


def registration_options(
    *,
    rp_id: str,
    origin: str,
    purpose: str,
    user_name: str,
    display_name: str | None = None,
    user_id: str | bytes | None = None,
    subject: str | None = None,
    signed_user_id: str | None = None,
    existing: tuple[Passkey, ...] = (),
) -> dict[str, Any]:
    if isinstance(user_id, str):
        handle = account_user_handle(user_id)
    elif isinstance(user_id, bytes):
        handle = user_id
    else:
        handle = secrets.token_bytes(32)
    challenge = secrets.token_bytes(32)
    options = webauthn.generate_registration_options(
        rp_id=rp_id,
        rp_name="Duckets",
        user_name=user_name,
        user_display_name=display_name or user_name,
        user_id=handle,
        challenge=challenge,
        authenticator_selection=AuthenticatorSelectionCriteria(
            resident_key=ResidentKeyRequirement.REQUIRED,
            require_resident_key=True,
            user_verification=UserVerificationRequirement.REQUIRED,
        ),
        exclude_credentials=[PublicKeyCredentialDescriptor(id=passkey.id) for passkey in existing],
        supported_pub_key_algs=[
            COSEAlgorithmIdentifier.ECDSA_SHA_256,
            COSEAlgorithmIdentifier.RSASSA_PKCS1_v1_5_SHA_256,
        ],
    )
    payload = options_to_json_dict(options)
    payload["extensions"] = {"prf": {}}
    payload["challenge_id"] = ceremonies.create_challenge(
        purpose=purpose,
        challenge=challenge,
        rp_id=rp_id,
        origin=origin,
        user_id=signed_user_id,
        subject=subject,
        user_handle=handle,
    )
    return payload


def authentication_options(
    *,
    rp_id: str,
    origin: str,
    purpose: str,
    user_id: str | None = None,
    existing: tuple[Passkey, ...] = (),
) -> dict[str, Any]:
    challenge = secrets.token_bytes(32)
    options = webauthn.generate_authentication_options(
        rp_id=rp_id,
        challenge=challenge,
        allow_credentials=[PublicKeyCredentialDescriptor(id=passkey.id) for passkey in existing],
        user_verification=UserVerificationRequirement.REQUIRED,
    )
    payload = options_to_json_dict(options)
    payload["challenge_id"] = ceremonies.create_challenge(
        purpose=purpose,
        challenge=challenge,
        rp_id=rp_id,
        origin=origin,
        user_id=user_id,
    )
    return payload


def verify_registration(
    challenge: Challenge,
    credential: dict[str, Any],
    *,
    user_id: str,
    name: str,
) -> Passkey:
    if challenge.user_handle is None:
        _reject_passkey("PasskeyRejected")
    parsed = _passkey_library(parse_registration_credential_json, credential)
    client_data = _passkey_library(parse_client_data_json, parsed.response.client_data_json)
    if client_data.cross_origin not in {None, False}:
        _reject_passkey("PasskeyRejected")
    verified = _passkey_library(
        webauthn.verify_registration_response,
        credential=credential,
        expected_challenge=challenge.challenge,
        expected_rp_id=challenge.rp_id,
        expected_origin=challenge.origin,
        require_user_verification=True,
        supported_pub_key_algs=[
            COSEAlgorithmIdentifier.ECDSA_SHA_256,
            COSEAlgorithmIdentifier.RSASSA_PKCS1_v1_5_SHA_256,
        ],
    )
    extensions = credential.get("clientExtensionResults")
    prf = (
        isinstance(extensions, dict)
        and isinstance(extensions.get("prf"), dict)
        and extensions["prf"].get("enabled") is True
    )
    return Passkey(
        id=verified.credential_id,
        user_id=user_id,
        rp_id=challenge.rp_id,
        user_handle=challenge.user_handle,
        public_key=verified.credential_public_key,
        sign_count=verified.sign_count,
        prf=prf,
        prf_salt=secrets.token_bytes(32),
        name=name,
        created_at=now(),
    )


def credential_id(credential: dict[str, Any]) -> bytes:
    return _passkey_library(parse_authentication_credential_json, credential).raw_id


def verify_authentication(
    challenge: Challenge,
    credential: dict[str, Any],
    passkey: Passkey,
    *,
    allow_missing_user_handle: bool = False,
) -> int:
    parsed = _passkey_library(parse_authentication_credential_json, credential)
    if passkey.rp_id != challenge.rp_id:
        _reject_passkey("PasskeyRejected")
    if parsed.response.user_handle is None:
        if not allow_missing_user_handle:
            _reject_passkey("PasskeyRejected")
    elif parsed.response.user_handle != passkey.user_handle:
        _reject_passkey("PasskeyRejected")
    client_data = _passkey_library(parse_client_data_json, parsed.response.client_data_json)
    if client_data.cross_origin not in {None, False}:
        _reject_passkey("PasskeyRejected")
    verified = _passkey_library(
        webauthn.verify_authentication_response,
        credential=credential,
        expected_challenge=challenge.challenge,
        expected_rp_id=challenge.rp_id,
        expected_origin=challenge.origin,
        credential_public_key=passkey.public_key,
        credential_current_sign_count=0,
        require_user_verification=True,
    )
    new_count = verified.new_sign_count
    if not (new_count == passkey.sign_count == 0) and new_count <= passkey.sign_count:
        logger.warning("A passkey's sign count went backwards.")
        raise SignCountRegression()
    return new_count


def _passkey_library(function: Callable[..., Any], *args, **kwargs) -> Any:
    try:
        return function(*args, **kwargs)
    except (WebAuthnException, ValueError, UnicodeDecodeError) as error:
        logger.warning("Passkey rejected: %s", type(error).__name__)
        raise PasskeyRejected() from None


def _reject_passkey(class_name: str) -> None:
    logger.warning("Passkey rejected: %s", class_name)
    raise PasskeyRejected()
