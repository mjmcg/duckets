"""A deterministic, software-only WebAuthn authenticator for synthetic tests."""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
from typing import Any

import cbor2
from cryptography.hazmat.primitives.asymmetric import ec, ed25519, padding, rsa
from cryptography.hazmat.primitives.hashes import SHA256
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat


def _base64url(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def _unbase64url(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


class SoftwareAuthenticator:
    def __init__(self, algorithm: str = "ES256") -> None:
        if algorithm not in {"ES256", "RS256", "EdDSA"}:
            raise ValueError("unsupported synthetic authenticator algorithm")
        self.algorithm = algorithm
        self.credential_id = secrets.token_bytes(32)
        if algorithm == "ES256":
            self.private_key = ec.generate_private_key(ec.SECP256R1())
        elif algorithm == "RS256":
            self.private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        else:
            self.private_key = ed25519.Ed25519PrivateKey.generate()
        self.sign_count = 0
        self.rp_id: str | None = None
        self.user_handle: bytes | None = None

    def register(
        self,
        options: dict[str, Any],
        *,
        origin: str,
        prf_enabled: bool = True,
        cross_origin: bool = False,
    ) -> dict[str, Any]:
        self.rp_id = options["rp"]["id"]
        self.user_handle = _unbase64url(options["user"]["id"])
        public_key = self._public_key_cbor()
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
        client_data = self._client_data(
            options["challenge"],
            "webauthn.create",
            origin,
            cross_origin,
        )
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
        cross_origin: bool = False,
    ) -> dict[str, Any]:
        assert self.rp_id is not None
        if sign_count is None:
            self.sign_count += 1
        else:
            self.sign_count = sign_count
        client_data = self._client_data(
            options["challenge"],
            "webauthn.get",
            origin,
            cross_origin,
        )
        auth_data = (
            hashlib.sha256(self.rp_id.encode()).digest()
            + b"\x05"
            + self.sign_count.to_bytes(4, "big")
        )
        signature_base = auth_data + hashlib.sha256(client_data).digest()
        if self.algorithm == "ES256":
            signature = self.private_key.sign(signature_base, ec.ECDSA(SHA256()))
        elif self.algorithm == "RS256":
            signature = self.private_key.sign(signature_base, padding.PKCS1v15(), SHA256())
        else:
            signature = self.private_key.sign(signature_base)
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

    def _public_key_cbor(self) -> bytes:
        if self.algorithm == "ES256":
            numbers = self.private_key.public_key().public_numbers()
            return cbor2.dumps(
                {
                    1: 2,
                    3: -7,
                    -1: 1,
                    -2: numbers.x.to_bytes(32, "big"),
                    -3: numbers.y.to_bytes(32, "big"),
                }
            )
        if self.algorithm == "RS256":
            numbers = self.private_key.public_key().public_numbers()
            return cbor2.dumps(
                {
                    1: 3,
                    3: -257,
                    -1: numbers.n.to_bytes((numbers.n.bit_length() + 7) // 8, "big"),
                    -2: numbers.e.to_bytes((numbers.e.bit_length() + 7) // 8, "big"),
                }
            )
        return cbor2.dumps(
            {
                1: 1,
                3: -8,
                -1: 6,
                -2: self.private_key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw),
            }
        )

    @staticmethod
    def _client_data(
        challenge: str,
        kind: str,
        origin: str,
        cross_origin: bool,
    ) -> bytes:
        return json.dumps(
            {
                "challenge": challenge,
                "crossOrigin": cross_origin,
                "origin": origin,
                "type": kind,
            },
            separators=(",", ":"),
        ).encode()
