"""One-time setup code for the first user."""

from __future__ import annotations

import secrets
import sys
import threading
from datetime import UTC, datetime

from duckets.auth.passkeys import Passkey
from duckets.auth.sessions import SessionRecord, SessionStore

_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
_CODE_LENGTH = 12


class SetupCode:
    def __init__(self) -> None:
        self.active = True
        self._wrong_tries = 0
        self.code = self._new_code()
        self._lock = threading.Lock()

    @staticmethod
    def _new_code() -> str:
        return "".join(secrets.choice(_ALPHABET) for _attempt in range(_CODE_LENGTH))

    @property
    def formatted(self) -> str:
        return "-".join(self.code[index : index + 4] for index in range(0, _CODE_LENGTH, 4))

    @property
    def value(self) -> str:
        return self.code

    def print(self) -> None:
        print(
            f"Duckets setup code: {self.formatted} (first sign-up only)",
            file=sys.stderr,
            flush=True,
        )

    def check(self, candidate: object) -> bool:
        with self._lock:
            if not self.active or not isinstance(candidate, str):
                return False
            normalized = candidate.strip().replace(" ", "").replace("-", "")
            if (
                len(normalized) == _CODE_LENGTH
                and normalized.isascii()
                and secrets.compare_digest(normalized.upper(), self.code)
            ):
                return True
            self._wrong_tries += 1
            if self._wrong_tries == 5:
                self.code = self._new_code()
                self._wrong_tries = 0
                self.print()
            return False

    def clear(self) -> None:
        with self._lock:
            self.active = False


def start_first_user(
    sessions: SessionStore,
    email: str,
    display_name: str,
    password: str | None,
    device: str,
    *,
    address: str,
    passkey: Passkey | None = None,
    user_id: str | None = None,
) -> tuple[str, str, SessionRecord]:
    if (password is None) == (passkey is None):
        raise ValueError("Choose one first sign-in method.")
    token = secrets.token_urlsafe(32)
    session_id = secrets.token_hex(8)
    device = device.strip()[:100] or "Unknown browser"
    now = datetime.now(UTC)
    prepared = sessions.directory.prepare_first_user(email, display_name, password)
    with sessions.directory.transaction() as connection:
        user_id = sessions.directory._insert_first_user(
            connection,
            *prepared,
            user_id=user_id,
        )
        if passkey is not None:
            sessions.directory._insert_passkey(connection, user_id, passkey)
        record = sessions._insert_session(
            connection,
            token=token,
            session_id=session_id,
            user_id=user_id,
            kind="browser",
            device=device,
            now=now,
            how="setup",
            address=address,
        )
    return token, user_id, record
