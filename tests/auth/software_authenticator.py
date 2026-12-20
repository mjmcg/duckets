"""A deterministic, software-only WebAuthn authenticator for synthetic tests."""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
from typing import Any

import cbor2
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.hashes import SHA256


def _base64url(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def _unbase64url(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


class SoftwareAuthenticator:
    def __init__(self) -> None:
        self.credential_id = secrets.token_bytes(32)
        self.private_key = ec.generate_private_key(ec.SECP256R1())
        self.sign_count = 0
        self.rp_id: str | None = None
        self.user_handle: bytes | None = None

    def register(
        self,
        options: dict[str, Any],
        *,
        origin: str,
        prf_enabled: bool = True,
    ) -> dict[str, Any]:
        self.rp_id = options["rp"]["id"]
        self.user_handle = _unbase64url(options["user"]["id"])
        numbers = self.private_key.public_key().public_numbers()
        public_key = cbor2.dumps(
            {
                1: 2,
                3: -7,
                -1: 1,
                -2: numbers.x.to_bytes(32, "big"),
                -3: numbers.y.to_bytes(32, "big"),
            }
        )
        auth_data = (
            hashlib.sha256(self.rp_id.encode()).digest()
            + b"\x45"
            + b"\x00\x00\x00\x00"
            + bytes(16)
            + len(self.credential_id).to_bytes(2, "big")
            + self.credential_id
            + public_key
        )
        attestation = cbor2.dumps(
            {
                "fmt": "none",
                "attStmt": {},
                "authData": auth_data,
            }
        )
        client_data = self._client_data(options["challenge"], "webauthn.create", origin)
        encoded_id = _base64url(self.credential_id)
        return {
            "id": encoded_id,
            "rawId": encoded_id,
            "type": "public-key",
            "response": {
                "clientDataJSON": _base64url(client_data),
                "attestationObject": _base64url(attestation),
            },
            "clientExtensionResults": {
                "prf": {
                    "enabled": prf_enabled,
                }
            },
        }

    def authenticate(
        self,
        options: dict[str, Any],
        *,
        origin: str,
        sign_count: int | None = None,
    ) -> dict[str, Any]:
        assert self.rp_id is not None
        if sign_count is None:
            self.sign_count += 1
        else:
            self.sign_count = sign_count
        client_data = self._client_data(options["challenge"], "webauthn.get", origin)
        auth_data = (
            hashlib.sha256(self.rp_id.encode()).digest()
            + b"\x05"
            + self.sign_count.to_bytes(4, "big")
        )
        signature = self.private_key.sign(
            auth_data + hashlib.sha256(client_data).digest(),
            ec.ECDSA(SHA256()),
        )
        encoded_id = _base64url(self.credential_id)
        response: dict[str, Any] = {
            "authenticatorData": _base64url(auth_data),
            "clientDataJSON": _base64url(client_data),
            "signature": _base64url(signature),
        }
        if self.user_handle is not None:
            response["userHandle"] = _base64url(self.user_handle)
        return {
            "id": encoded_id,
            "rawId": encoded_id,
            "type": "public-key",
            "response": response,
            "clientExtensionResults": {},
        }

    @staticmethod
    def _client_data(challenge: str, kind: str, origin: str) -> bytes:
        return json.dumps(
            {
                "challenge": challenge,
                "crossOrigin": False,
                "origin": origin,
                "type": kind,
            },
            separators=(",", ":"),
        ).encode()
