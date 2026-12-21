"""One-time setup code for the first user."""

from __future__ import annotations

import secrets
import sys
import threading
from contextlib import ExitStack
from datetime import UTC, datetime

from sqlalchemy import text

from duckets.auth.passkeys import Passkey
from duckets.auth.sessions import SessionRecord, SessionStore
from duckets.households.registry import HouseholdRegistry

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
    households: HouseholdRegistry,
    email: str,
    display_name: str,
    password: str | None,
    device: str,
    *,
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
    opened_households = [households.open(household_id) for household_id in households.ids()]
    with ExitStack() as stack:
        for household in opened_households:
            stack.enter_context(household.writing(timeout=30))
        household_sessions = [
            stack.enter_context(household.factory()) for household in opened_households
        ]
        adopted = []
        try:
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
                )
                for household_session in household_sessions:
                    inserted = household_session.execute(
                        text(
                            """
                            INSERT OR IGNORE INTO install_admin (user_id, added_at)
                            VALUES (:user_id, :added_at)
                            """
                        ),
                        {"user_id": user_id, "added_at": _stamp(now)},
                    )
                    if inserted.rowcount == 1:
                        adopted.append(household_session)
                    household_session.commit()
        except BaseException as error:
            cleanup_errors = []
            for household_session in reversed(adopted):
                try:
                    household_session.rollback()
                    household_session.execute(
                        text("DELETE FROM install_admin WHERE user_id = :user_id"),
                        {"user_id": user_id},
                    )
                    household_session.commit()
                except BaseException as cleanup_error:
                    cleanup_errors.append(cleanup_error)
            if cleanup_errors:
                raise BaseExceptionGroup(
                    "setup failed and household adoption cleanup failed",
                    [error, *cleanup_errors],
                ) from None
            raise
    return token, user_id, record


def _stamp(value: datetime) -> str:
    return value.astimezone(UTC).isoformat(timespec="microseconds")
