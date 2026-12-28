"""Password policy and Argon2id operations."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from argon2 import PasswordHasher
from argon2.exceptions import VerificationError, VerifyMismatchError

MAX_PASSWORD_LENGTH = 1024
_COMMON_PASSWORDS = Path(__file__).resolve().parent / "data" / "common-passwords.txt"
_DUMMY_HASH = (
    "$argon2id$v=19$m=65536,t=3,p=4$"
    "BuWQlUsLT/54lcmIrJAvzw$"
    "ZEaCD4t5oakTO5bjVI/rgU9sg7k33n84/1Rm+FHg0bY"
)
_hasher = PasswordHasher()


class WeakPassword(Exception):
    """A fixed password-policy code without echoing the rejected input."""

    def __init__(self, code: str):
        self.code = code
        super().__init__()


@lru_cache(maxsize=1)
def _common_passwords() -> frozenset[str]:
    with _COMMON_PASSWORDS.open(encoding="utf-8") as common:
        return frozenset(line.strip().casefold() for line in common if line.strip())


def check_new_password(password: str) -> None:
    try:
        password.encode("utf-8")
    except UnicodeEncodeError:
        raise WeakPassword("invalid") from None
    length = len(password)
    if length < 12:
        raise WeakPassword("too_short")
    if length > MAX_PASSWORD_LENGTH:
        raise WeakPassword("too_long")
    if password.casefold() in _common_passwords():
        raise WeakPassword("too_common")


def hash_password(password: str) -> str:
    check_new_password(password)
    return _hasher.hash(password)


def verify_password_hash(stored: str | None, password: str) -> bool:
    valid = len(password) <= MAX_PASSWORD_LENGTH
    if valid:
        try:
            password.encode("utf-8")
        except UnicodeEncodeError:
            valid = False
    if not valid:
        password = ""
    try:
        verified = _hasher.verify(stored or _DUMMY_HASH, password)
    except (VerifyMismatchError, VerificationError):
        verified = False
    return stored is not None and valid and verified
