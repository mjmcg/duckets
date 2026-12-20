"""Six-digit RFC 6238 authenticator codes."""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import secrets
import struct
from datetime import UTC, datetime
from urllib.parse import quote

_STEP_SECONDS = 30
_WINDOW = 1


def new_secret() -> str:
    return base64.b32encode(secrets.token_bytes(20)).decode("ascii").rstrip("=")


def now() -> datetime:
    return datetime.now(UTC)


def verify(
    secret: str,
    code: str,
    timestamp: datetime,
    last_step: int | None,
) -> int | None:
    if not isinstance(code, str) or len(code) != 6 or not code.isascii() or not code.isdecimal():
        return None
    try:
        key = base64.b32decode(secret + "=" * (-len(secret) % 8), casefold=True)
    except (binascii.Error, ValueError):
        return None
    instant = timestamp.astimezone(UTC) if timestamp.tzinfo else timestamp.replace(tzinfo=UTC)
    current = int(instant.timestamp()) // _STEP_SECONDS
    for step in range(current - _WINDOW, current + _WINDOW + 1):
        if last_step is not None and step <= last_step:
            continue
        digest = hmac.new(key, struct.pack(">Q", step), hashlib.sha1).digest()
        offset = digest[-1] & 0x0F
        value = int.from_bytes(digest[offset : offset + 4], "big") & 0x7FFFFFFF
        if hmac.compare_digest(f"{value % 1_000_000:06d}", code):
            return step
    return None


def otpauth_uri(secret: str, email: str) -> str:
    account = quote(f"Duckets:{email}", safe="")
    return (
        f"otpauth://totp/{account}?secret={secret}&issuer=Duckets&algorithm=SHA1&digits=6&period=30"
    )
