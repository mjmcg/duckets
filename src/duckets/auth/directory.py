"""The install user directory and its private SQLite database."""

from __future__ import annotations

import os
import re
import secrets
import stat
import unicodedata
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import URL, Connection, Engine, create_engine, event
from sqlalchemy.exc import OperationalError
from sqlcipher3 import dbapi2 as sqlcipher

from duckets.auth import totp
from duckets.auth.passkeys import Passkey
from duckets.auth.passwords import hash_password, verify_password_hash
from duckets.db.engine import connect_encrypted
from duckets.households.store import HIDDEN, VARIATION_MARKS, valid_id, valid_name
from duckets.keys import load_server_key
from duckets.settings import Settings

INSTALL_MIGRATIONS = Path(__file__).resolve().parent.parent / "migrations_install"
MAX_EMAIL_LENGTH = 254
_ABSOLUTE_LIFETIME = timedelta(days=30)
_IDLE_LIFETIME = timedelta(hours=12)
_USER_ID = re.compile(r"[0-9a-f]{16}")


class EmailTaken(Exception):
    code = "email_taken"


class InvalidEmail(Exception):
    code = "invalid_email"


class InvalidDisplayName(Exception):
    code = "invalid_display_name"


class InvalidPasskeyName(Exception):
    code = "invalid_passkey_name"


class LastAdmin(Exception):
    code = "last_admin"


class LastSignIn(Exception):
    code = "last_sign_in"


class PasswordNeeded(Exception):
    code = "password_needed"


class PasskeyTaken(Exception):
    code = "passkey_taken"


class SetupComplete(Exception):
    code = "setup_complete"


class UnknownUser(Exception):
    code = "unknown_user"


class CredentialChanged(Exception):
    code = "sign_in_failed"


class SignedOut(Exception):
    code = "signed_out"


class DatabaseBusy(Exception):
    code = "busy_try_again"


class InvalidHouseholdId(Exception):
    code = "invalid_household"


_NO_EXPECTED_HASH = object()
_PENDING_TOTP_LIFETIME = timedelta(minutes=10)
_CAPPED_REFUSALS_A_DAY = 100


@dataclass(frozen=True)
class User:
    id: str
    email: str
    display_name: str
    has_password: bool
    is_admin: bool


class UserDirectory:
    def __init__(self, settings: Settings) -> None:
        key = load_server_key(settings).for_accounts()  # First: a refused key changes nothing.
        self._engine: Engine | None = None
        open_private_install_database(settings.install_db_path)
        engine = _install_engine(settings.install_db_path, key)
        try:
            self._migrate(engine)
        except BaseException:
            engine.dispose()
            raise
        self._engine = engine
        try:
            with self._transaction() as connection:
                self._discard_expired_totp_pending(connection, current=totp.now())
        except BaseException:
            self.close()
            raise

    @staticmethod
    def _migrate(engine: Engine) -> None:
        config = Config()
        config.set_main_option("script_location", str(INSTALL_MIGRATIONS))
        with engine.connect() as connection:
            driver = connection.connection.driver_connection
            driver.execute("PRAGMA foreign_keys=OFF")
            try:
                connection.info["duckets_write"] = True
                try:
                    with connection.begin():
                        config.attributes["connection"] = connection
                        command.upgrade(config, "head")
                        broken = connection.exec_driver_sql("PRAGMA foreign_key_check").fetchall()
                        if broken:
                            raise RuntimeError(
                                "install migration left "
                                f"{len(broken)} row(s) pointing at missing rows"
                            )
                finally:
                    connection.info.pop("duckets_write", None)
            finally:
                driver.execute("PRAGMA foreign_keys=ON")

    def close(self) -> None:
        engine = self._engine
        self._engine = None
        if engine is not None:
            engine.dispose()

    def has_users(self) -> bool:
        with self._read() as connection:
            return bool(
                connection.exec_driver_sql("SELECT EXISTS (SELECT 1 FROM user)").scalar_one()
            )

    def new_user_id(self) -> str:
        with self._read() as connection:
            return _new_user_id(connection)

    def has_usable_sign_in(self, rp_ids: frozenset[str]) -> bool:
        with self._read() as connection:
            if bool(
                connection.exec_driver_sql(
                    "SELECT EXISTS (SELECT 1 FROM user WHERE password_hash IS NOT NULL)"
                ).scalar_one()
            ):
                return True
            if not rp_ids:
                return False
            placeholders = ", ".join("?" for _rp_id in rp_ids)
            return bool(
                connection.exec_driver_sql(
                    f"""
                    SELECT EXISTS (
                        SELECT 1
                        FROM passkey
                        WHERE rp_id IN ({placeholders})
                    )
                    """,
                    tuple(sorted(rp_ids)),
                ).scalar_one()
            )

    def create_user(
        self,
        email: str,
        display_name: str,
        password: str | None = None,
        *,
        password_hash: str | None = None,
        connection: Connection | None = None,
    ) -> str:
        email = _email_key(email)
        display_name = _display_name(display_name)
        if password is not None and password_hash is not None:
            raise ValueError("Choose one prepared password or raw password.")
        if password is not None:
            password_hash = hash_password(password)
        if connection is not None:
            return self._insert_user(connection, email, display_name, password_hash)
        with self._transaction() as owned_connection:
            return self._insert_user(owned_connection, email, display_name, password_hash)

    @staticmethod
    def _insert_user(
        connection: Connection,
        email: str,
        display_name: str,
        password_hash: str | None,
    ) -> str:
        if (
            connection.exec_driver_sql("SELECT 1 FROM user WHERE email = ?", (email,)).scalar()
            is not None
        ):
            raise EmailTaken()
        user_id = _new_user_id(connection)
        first = not bool(
            connection.exec_driver_sql("SELECT EXISTS (SELECT 1 FROM user)").scalar_one()
        )
        now = _timestamp()
        connection.exec_driver_sql(
            """
            INSERT INTO user
                (id, email, display_name, password_hash, is_admin, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (user_id, email, display_name, password_hash, int(first), now, now),
        )
        return user_id

    def create_first_user(
        self,
        email: str,
        display_name: str,
        password: str,
        *,
        connection: Connection | None = None,
        user_id: str | None = None,
    ) -> str:
        prepared = self.prepare_first_user(email, display_name, password)
        if connection is not None:
            return self._insert_first_user(connection, *prepared, user_id=user_id)
        with self._transaction() as own_connection:
            return self._insert_first_user(
                own_connection,
                *prepared,
                user_id=user_id,
            )

    @staticmethod
    def prepare_first_user(
        email: str,
        display_name: str,
        password: str | None,
    ) -> tuple[str, str, str | None]:
        email = _email_key(email)
        display_name = _display_name(display_name)
        password_hash = hash_password(password) if password is not None else None
        return email, display_name, password_hash

    @staticmethod
    def _insert_first_user(
        connection: Connection,
        email: str,
        display_name: str,
        password_hash: str | None,
        *,
        user_id: str | None = None,
    ) -> str:
        if connection.exec_driver_sql("SELECT EXISTS (SELECT 1 FROM user)").scalar_one():
            raise SetupComplete()
        if user_id is None:
            user_id = _new_user_id(connection)
        now = _timestamp()
        connection.exec_driver_sql(
            """
            INSERT INTO user
                (id, email, display_name, password_hash, is_admin, created_at, updated_at)
            VALUES (?, ?, ?, ?, 1, ?, ?)
            """,
            (user_id, email, display_name, password_hash, now, now),
        )
        return user_id

    def find(self, email: str) -> User | None:
        try:
            key = _email_key(email)
        except InvalidEmail:
            return None
        with self._read() as connection:
            row = (
                connection.exec_driver_sql("SELECT * FROM user WHERE email = ?", (key,))
                .mappings()
                .first()
            )
        return _user(row) if row is not None else None

    def get(self, user_id: str) -> User | None:
        with self._read() as connection:
            row = (
                connection.exec_driver_sql("SELECT * FROM user WHERE id = ?", (user_id,))
                .mappings()
                .first()
            )
        return _user(row) if row is not None else None

    def list_users(self) -> list[User]:
        with self._read() as connection:
            rows = (
                connection.exec_driver_sql("SELECT * FROM user ORDER BY email, id").mappings().all()
            )
        return [_user(row) for row in rows]

    def admin_count(self) -> int:
        with self._read() as connection:
            return int(
                connection.exec_driver_sql(
                    "SELECT COUNT(*) FROM user WHERE is_admin = 1"
                ).scalar_one()
            )

    def set_password(
        self,
        user_id: str,
        password: str,
        *,
        expected_hash: str | None | object = _NO_EXPECTED_HASH,
        except_session: str | None = None,
    ) -> None:
        password_hash = hash_password(password)
        with self._transaction() as connection:
            if except_session is not None:
                _require_session(connection, user_id, except_session)
            row = connection.exec_driver_sql(
                "SELECT password_hash FROM user WHERE id = ?", (user_id,)
            ).first()
            if row is None:
                raise UnknownUser()
            if expected_hash is not _NO_EXPECTED_HASH and row[0] != expected_hash:
                raise CredentialChanged()
            changed_at = _timestamp()
            result = connection.exec_driver_sql(
                "UPDATE user SET password_hash = ?, updated_at = ? WHERE id = ?",
                (password_hash, changed_at, user_id),
            )
            if result.rowcount != 1:
                raise UnknownUser()
            connection.exec_driver_sql(
                """
                UPDATE reset_token
                SET used_at = ?
                WHERE user_id = ? AND used_at IS NULL
                """,
                (changed_at, user_id),
            )
            if except_session is not None:
                connection.exec_driver_sql(
                    "DELETE FROM session WHERE user_id = ? AND id != ?",
                    (user_id, except_session),
                )
            record_install(connection, "password_set", by_session=except_session, by_user=user_id)

    def verify_password_snapshot(
        self, user_id: str | None, password: str
    ) -> tuple[bool, str | None]:
        stored = None
        if user_id is not None:
            with self._read() as connection:
                stored = connection.exec_driver_sql(
                    "SELECT password_hash FROM user WHERE id = ?", (user_id,)
                ).scalar_one_or_none()
        return verify_password_hash(stored, password), stored

    def verify_password(self, user_id: str | None, password: str) -> bool:
        verified, _stored = self.verify_password_snapshot(user_id, password)
        return verified

    def list_passkeys(self, user_id: str) -> list[Passkey]:
        with self._read() as connection:
            rows = (
                connection.exec_driver_sql(
                    """
                    SELECT *
                    FROM passkey
                    WHERE user_id = ?
                    ORDER BY created_at, id
                    """,
                    (user_id,),
                )
                .mappings()
                .all()
            )
        return [_passkey(row) for row in rows]

    def get_passkey(self, passkey_id: bytes) -> Passkey | None:
        with self._read() as connection:
            row = (
                connection.exec_driver_sql(
                    "SELECT * FROM passkey WHERE id = ?",
                    (passkey_id,),
                )
                .mappings()
                .first()
            )
        return _passkey(row) if row is not None else None

    def add_passkey(self, user_id: str, passkey: Passkey) -> None:
        with self._transaction() as connection:
            self._insert_passkey(connection, user_id, passkey)

    def rename_passkey(self, user_id: str, passkey_id: bytes, name: str) -> bool:
        name = _passkey_name(name)
        with self._transaction() as connection:
            result = connection.exec_driver_sql(
                """
                UPDATE passkey
                SET name = ?
                WHERE id = ? AND user_id = ?
                """,
                (name, passkey_id, user_id),
            )
        return result.rowcount == 1

    def delete_passkey(
        self,
        user_id: str,
        passkey_id: bytes,
        *,
        rp_ids: frozenset[str],
        except_session: str,
    ) -> bool:
        with self._transaction() as connection:
            row = connection.exec_driver_sql(
                """
                SELECT password_hash
                FROM user AS u
                WHERE id = ?
                """,
                (user_id,),
            ).one_or_none()
            if row is None:
                raise UnknownUser()
            password_hash = row[0]
            owned = connection.exec_driver_sql(
                "SELECT 1 FROM passkey WHERE id = ? AND user_id = ?",
                (passkey_id, user_id),
            ).scalar()
            if owned is None:
                return False
            if (
                password_hash is None
                and _usable_passkey_count(
                    connection,
                    user_id,
                    rp_ids,
                    excluding=passkey_id,
                )
                == 0
            ):
                raise LastSignIn()
            result = connection.exec_driver_sql(
                "DELETE FROM passkey WHERE id = ? AND user_id = ?",
                (passkey_id, user_id),
            )
            if result.rowcount == 1:
                _revoke_other_sessions(connection, user_id, except_session)
                record_install(connection, "passkey_removed", by_session=except_session)
            return result.rowcount == 1

    def mark_passkey_used(self, passkey: Passkey, new_sign_count: int) -> bool:
        used_at = _timestamp()
        with self._transaction() as connection:
            result = connection.exec_driver_sql(
                """
                UPDATE passkey
                SET sign_count = ?, last_used_at = ?
                WHERE id = ?
                  AND ((sign_count = 0 AND ? = 0) OR sign_count < ?)
                """,
                (
                    new_sign_count,
                    used_at,
                    passkey.id,
                    new_sign_count,
                    new_sign_count,
                ),
            )
            return result.rowcount == 1

    def disable_password(
        self,
        user_id: str,
        rp_ids: frozenset[str],
        *,
        except_session: str,
    ) -> None:
        with self._transaction() as connection:
            row = connection.exec_driver_sql(
                """
                SELECT password_hash
                FROM user
                WHERE id = ?
                """,
                (user_id,),
            ).one_or_none()
            if row is None:
                raise UnknownUser()
            password_hash = row[0]
            if password_hash is None:
                return
            if _usable_passkey_count(connection, user_id, rp_ids) == 0:
                raise LastSignIn()
            changed_at = _timestamp()
            connection.exec_driver_sql(
                "UPDATE user SET password_hash = NULL, updated_at = ? WHERE id = ?",
                (changed_at, user_id),
            )
            connection.exec_driver_sql("DELETE FROM totp_credential WHERE user_id = ?", (user_id,))
            connection.exec_driver_sql("DELETE FROM totp_pending WHERE user_id = ?", (user_id,))
            connection.exec_driver_sql(
                """
                UPDATE reset_token
                SET used_at = ?
                WHERE user_id = ? AND used_at IS NULL
                """,
                (changed_at, user_id),
            )
            _revoke_other_sessions(connection, user_id, except_session)
            record_install(connection, "password_removed", by_session=except_session)

    @staticmethod
    def _start_totp(
        connection: Connection,
        user_id: str,
        secret: str,
        *,
        current: datetime,
    ) -> None:
        UserDirectory._discard_expired_totp_pending(
            connection,
            current=current,
            user_id=user_id,
        )
        password_hash = connection.exec_driver_sql(
            "SELECT password_hash FROM user WHERE id = ?",
            (user_id,),
        ).scalar_one_or_none()
        if password_hash is None:
            raise PasswordNeeded()
        connection.exec_driver_sql(
            """
            INSERT INTO totp_pending (user_id, secret, created_at)
            VALUES (?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE
            SET secret = excluded.secret, created_at = excluded.created_at
            """,
            (user_id, secret, current.isoformat(timespec="microseconds")),
        )

    def finish_totp(
        self,
        user_id: str,
        code: str,
        *,
        except_session: str,
    ) -> bool:
        with self._transaction() as connection:
            current = totp.now()
            self._discard_expired_totp_pending(
                connection,
                current=current,
                user_id=user_id,
            )
            row = connection.exec_driver_sql(
                "SELECT secret, created_at FROM totp_pending WHERE user_id = ?",
                (user_id,),
            ).first()
            if row is None:
                return False
            secret = row[0]
            step = totp.verify(secret, code, now=current, last_step=None)
            if step is None:
                return False
            connection.exec_driver_sql(
                """
                INSERT INTO totp_credential (user_id, secret, last_step)
                VALUES (?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE
                SET secret = excluded.secret, last_step = excluded.last_step
                """,
                (user_id, secret, step),
            )
            connection.exec_driver_sql("DELETE FROM totp_pending WHERE user_id = ?", (user_id,))
            _revoke_other_sessions(connection, user_id, except_session)
            record_install(connection, "code_turned_on", by_session=except_session)
            return True

    def totp_on(self, user_id: str) -> bool:
        with self._read() as connection:
            return bool(
                connection.exec_driver_sql(
                    "SELECT EXISTS (SELECT 1 FROM totp_credential WHERE user_id = ?)",
                    (user_id,),
                ).scalar_one()
            )

    def pending_totp_secret(self, user_id: str) -> str | None:
        current = totp.now()
        current = current.astimezone(UTC) if current.tzinfo else current.replace(tzinfo=UTC)
        cutoff = (current - _PENDING_TOTP_LIFETIME).isoformat(timespec="microseconds")
        with self._read() as connection:
            return connection.exec_driver_sql(
                "SELECT secret FROM totp_pending WHERE user_id = ? AND created_at > ?",
                (user_id, cutoff),
            ).scalar_one_or_none()

    def delete_totp(
        self,
        user_id: str,
        *,
        except_session: str,
    ) -> None:
        with self._transaction() as connection:
            _require_session(connection, user_id, except_session)
            self._discard_expired_totp_pending(
                connection,
                current=totp.now(),
                user_id=user_id,
            )
            removed = connection.exec_driver_sql(
                "DELETE FROM totp_credential WHERE user_id = ?",
                (user_id,),
            ).rowcount
            connection.exec_driver_sql("DELETE FROM totp_pending WHERE user_id = ?", (user_id,))
            if removed == 1:
                _revoke_other_sessions(connection, user_id, except_session)
                record_install(connection, "code_turned_off", by_session=except_session)

    @staticmethod
    def _discard_expired_totp_pending(
        connection: Connection,
        *,
        current: datetime,
        user_id: str | None = None,
    ) -> None:
        current = current.astimezone(UTC) if current.tzinfo else current.replace(tzinfo=UTC)
        cutoff = (current - _PENDING_TOTP_LIFETIME).isoformat(timespec="microseconds")
        if user_id is None:
            connection.exec_driver_sql(
                "DELETE FROM totp_pending WHERE created_at <= ?",
                (cutoff,),
            )
            return
        connection.exec_driver_sql(
            "DELETE FROM totp_pending WHERE user_id = ? AND created_at <= ?",
            (user_id, cutoff),
        )

    @staticmethod
    def _insert_passkey(connection: Connection, user_id: str, passkey: Passkey) -> None:
        name = _passkey_name(passkey.name)
        if (
            connection.exec_driver_sql("SELECT 1 FROM user WHERE id = ?", (user_id,)).scalar()
            is None
        ):
            raise UnknownUser()
        if (
            connection.exec_driver_sql("SELECT 1 FROM passkey WHERE id = ?", (passkey.id,)).scalar()
            is not None
        ):
            raise PasskeyTaken()
        connection.exec_driver_sql(
            """
            INSERT INTO passkey
                (
                    id, user_id, rp_id, user_handle, public_key, sign_count,
                    name, created_at, last_used_at
                )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                passkey.id,
                user_id,
                passkey.rp_id,
                passkey.user_handle,
                passkey.public_key,
                passkey.sign_count,
                name,
                passkey.created_at.astimezone(UTC).isoformat(timespec="microseconds"),
                (
                    passkey.last_used_at.astimezone(UTC).isoformat(timespec="microseconds")
                    if passkey.last_used_at is not None
                    else None
                ),
            ),
        )

    def set_admin(self, user_id: str, value: bool) -> None:
        with self._transaction() as connection:
            self._set_admin(connection, user_id, value)

    @classmethod
    def _set_admin(cls, connection: Connection, user_id: str, value: bool) -> None:
        if not value:
            cls._require_another_admin(connection, user_id)
        changed_at = _timestamp()
        updated = connection.exec_driver_sql(
            "UPDATE user SET is_admin = ?, updated_at = ? WHERE id = ?",
            (int(value), changed_at, user_id),
        )
        if updated.rowcount != 1:
            raise UnknownUser()
        if not value:
            # Links check that their maker is an Admin, so being one again would revive them.
            for table in ("reset_token", "admin_invite"):
                connection.exec_driver_sql(
                    f"UPDATE {table} SET used_at = ? WHERE created_by = ? AND used_at IS NULL",
                    (changed_at, user_id),
                )

    @staticmethod
    def _require_another_admin(connection: Connection, user_id: str) -> None:
        """Refuse to go on if this person doesn't exist or is the last Duckets Admin."""
        is_admin = connection.exec_driver_sql(
            "SELECT is_admin FROM user WHERE id = ?", (user_id,)
        ).scalar_one_or_none()
        if is_admin is None:
            raise UnknownUser()
        if is_admin:
            admins = connection.exec_driver_sql(
                "SELECT COUNT(*) FROM user WHERE is_admin = 1"
            ).scalar_one()
            if admins <= 1:
                raise LastAdmin()

    def delete_user(
        self,
        user_id: str,
        *,
        connection: Connection | None = None,
    ) -> None:
        if connection is not None:
            self._delete_user(connection, user_id)
            return
        with self._transaction() as owned_connection:
            self._delete_user(owned_connection, user_id)

    @classmethod
    def _delete_user(cls, connection: Connection, user_id: str) -> None:
        cls._require_another_admin(connection, user_id)
        connection.exec_driver_sql("DELETE FROM user WHERE id = ?", (user_id,))

    def add_household(self, user_id: str, household_id: str) -> bool:
        if not valid_id(household_id):
            raise InvalidHouseholdId()
        with self._transaction() as connection:
            if (
                connection.exec_driver_sql("SELECT 1 FROM user WHERE id = ?", (user_id,)).scalar()
                is None
            ):
                raise UnknownUser()
            inserted = connection.exec_driver_sql(
                "INSERT OR IGNORE INTO user_household (user_id, household_id) VALUES (?, ?)",
                (user_id, household_id),
            )
            return inserted.rowcount == 1

    def remove_household(self, user_id: str, household_id: str) -> None:
        if not valid_id(household_id):
            raise InvalidHouseholdId()
        with self._transaction() as connection:
            connection.exec_driver_sql(
                "DELETE FROM user_household WHERE user_id = ? AND household_id = ?",
                (user_id, household_id),
            )

    def household_ids(self, user_id: str) -> list[str]:
        with self._read() as connection:
            rows = connection.exec_driver_sql(
                """
                SELECT household_id
                FROM user_household
                WHERE user_id = ?
                ORDER BY household_id
                """,
                (user_id,),
            ).all()
        return [row[0] for row in rows]

    def log_refusal(
        self,
        action: str,
        *,
        user_id: str | None,
        session_id: str | None,
        device: str,
        address: str,
        detail: str,
    ) -> None:
        """Log a refused try at a sign-in, and count it towards the account's lock.

        `user_id` is None when no account is behind it.
        """
        with self._transaction() as connection:
            # The sign-in limits hold down the rest: one address can use many made-up names,
            # a right password without its code isn't a wrong try, and passkeys can be refused
            # from many addresses.
            if user_id is None or detail in ("code_needed", "passkey"):
                a_day_ago = datetime.now(UTC) - timedelta(hours=24)
                logged = connection.exec_driver_sql(
                    """
                    SELECT COUNT(*)
                    FROM security_event
                    WHERE outcome = 'refused' AND action = ? AND at > ? AND actor_id IS ?
                      AND (actor_id IS NULL OR detail = ?)
                    """,
                    (action, a_day_ago.isoformat(timespec="microseconds"), user_id, detail),
                ).scalar_one()
                # shortcut: a flood of made-up names hides that day's other made-up names,
                # count them instead of dropping them if that ever matters.
                if logged >= _CAPPED_REFUSALS_A_DAY:
                    return
            if session_id is not None:
                try:
                    _require_session(connection, user_id, session_id)
                except SignedOut:
                    session_id = None  # Signing out meanwhile mustn't lose the row.
            record_install(
                connection,
                action,
                by_session=session_id,
                by_user=user_id,
                device=device,
                address=address,
                outcome="refused",
                detail=detail,
            )
            if action == "signed_in" and detail in ("password", "code"):
                connection.exec_driver_sql(
                    """
                    UPDATE user
                    SET wrong_tries = wrong_tries + 1
                    WHERE id = ? AND password_hash IS NOT NULL
                    """,
                    (user_id,),
                )

    @contextmanager
    def transaction(self) -> Iterator[Connection]:
        with self._transaction() as connection:
            yield connection

    @contextmanager
    def read(self) -> Iterator[Connection]:
        with self._read() as connection:
            yield connection

    @contextmanager
    def _transaction(self) -> Iterator[Connection]:
        engine = self._engine
        if engine is None:
            raise RuntimeError("user directory is closed")
        try:
            with engine.connect() as connection:
                connection.info["duckets_write"] = True
                try:
                    with connection.begin():
                        yield connection
                finally:
                    connection.info.pop("duckets_write", None)
        except OperationalError as error:
            if isinstance(error.orig, sqlcipher.OperationalError) and (
                "locked" in str(error.orig).casefold() or "busy" in str(error.orig).casefold()
            ):
                raise DatabaseBusy() from None
            raise

    @contextmanager
    def _read(self) -> Iterator[Connection]:
        engine = self._engine
        if engine is None:
            raise RuntimeError("user directory is closed")
        with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
            yield connection


def open_private_install_database(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    flags = os.O_RDWR | os.O_CREAT
    flags |= getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(path, flags, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise OSError("install database path is not a regular file")
        if os.name != "nt":
            os.fchmod(descriptor, 0o600)
    finally:
        os.close(descriptor)


def _install_engine(path: Path, key: bytes) -> Engine:
    engine = create_engine(
        URL.create("sqlite+pysqlite", database=str(path)),
        module=sqlcipher,
        creator=lambda: connect_encrypted(str(path), key, check_same_thread=False),
        hide_parameters=True,
    )

    @event.listens_for(engine, "connect")
    def _pragmas(dbapi_connection, _record):
        dbapi_connection.isolation_level = None
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute("PRAGMA busy_timeout=1000")
        cursor.close()

    @event.listens_for(engine, "begin")
    def _begin(connection):
        if connection.info.get("duckets_write"):
            connection.exec_driver_sql("BEGIN IMMEDIATE")

    return engine


def _email_key(value: object) -> str:
    if not isinstance(value, str):
        raise InvalidEmail()
    key = email_key(value)
    if (
        len(key) > MAX_EMAIL_LENGTH
        or key.count("@") != 1
        or not all(key.split("@"))
        or any(unicodedata.category(char) in {"Cc", "Cf", "Cs"} for char in key)
    ):
        raise InvalidEmail()
    return key


def email_key(value: str) -> str:
    return value.strip().casefold()


def validated_email_key(value: object) -> str:
    """A new invite's email. Saved emails keep the looser `_email_key`, so they still sign in."""
    key = _email_key(value)
    if HIDDEN.search(key) or VARIATION_MARKS.search(key) or any(char.isspace() for char in key):
        raise InvalidEmail()
    return key


def _display_name(value: object) -> str:
    if not valid_name(value):
        raise InvalidDisplayName()
    return value


def _passkey_name(value: object) -> str:
    if not valid_name(value):
        raise InvalidPasskeyName()
    return value


def _new_user_id(connection: Connection) -> str:
    for _attempt in range(20):
        value = secrets.token_hex(8)
        if (
            _USER_ID.fullmatch(value)
            and connection.exec_driver_sql("SELECT 1 FROM user WHERE id = ?", (value,)).scalar()
            is None
        ):
            return value
    raise RuntimeError("user id generator failed")


def _timestamp() -> str:
    return datetime.now(UTC).isoformat(timespec="microseconds")


def _user(row) -> User:
    return User(
        id=row["id"],
        email=row["email"],
        display_name=row["display_name"],
        has_password=row["password_hash"] is not None,
        is_admin=bool(row["is_admin"]),
    )


def _passkey(row) -> Passkey:
    return Passkey(
        id=bytes(row["id"]),
        user_id=row["user_id"],
        rp_id=row["rp_id"],
        user_handle=bytes(row["user_handle"]),
        public_key=bytes(row["public_key"]),
        sign_count=int(row["sign_count"]),
        name=row["name"],
        created_at=_utc_time(row["created_at"]),
        last_used_at=_utc_time(row["last_used_at"]) if row["last_used_at"] is not None else None,
    )


def _utc_time(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)


def _usable_passkey_count(
    connection: Connection,
    user_id: str,
    rp_ids: frozenset[str],
    *,
    excluding: bytes | None = None,
) -> int:
    if not rp_ids:
        return 0
    placeholders = ", ".join("?" for _rp_id in rp_ids)
    exclusions = ""
    values: tuple[object, ...] = (user_id, *sorted(rp_ids))
    if excluding is not None:
        exclusions = " AND id != ?"
        values = (*values, excluding)
    return int(
        connection.exec_driver_sql(
            f"""
            SELECT COUNT(*)
            FROM passkey
            WHERE user_id = ? AND rp_id IN ({placeholders}){exclusions}
            """,
            values,
        ).scalar_one()
    )


def record_install(
    connection: Connection,
    action: str,
    *,
    by_session: str | None = None,
    by_user: str | None = None,
    maintenance: bool = False,
    subject_id: str | None = None,
    subject_email: str | None = None,
    device: str | None = None,
    address: str | None = None,
    outcome: str = "ok",
    detail: str | None = None,
) -> None:
    """Add one row to the install's security log, in the caller's transaction.

    It reads the emails and the session's device here, so call it before deleting their rows.
    """
    actor_id, actor_email = by_user, None
    if by_session is not None:
        actor = connection.exec_driver_sql(
            """
            SELECT u.id, u.email, s.device
            FROM session AS s
            JOIN user AS u ON u.id = s.user_id
            WHERE s.id = ?
            """,
            (by_session,),
        ).first()
        if actor is None:
            raise SignedOut()
        actor_id, actor_email, device = actor
    elif by_user is not None:
        actor_email = _email_of(connection, by_user)
    elif outcome == "ok" and not maintenance:
        raise ValueError("a security event needs an actor")
    if subject_id is not None and subject_email is None:
        subject_email = _email_of(connection, subject_id)
    connection.exec_driver_sql(
        """
        INSERT INTO security_event
            (
                at, actor_kind, actor_id, actor_email, session_id, device, address,
                action, outcome, subject_id, subject_email, detail
            )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            _timestamp(),
            "maintenance" if maintenance else "user",
            actor_id,
            actor_email,
            by_session,
            device,
            address[:64] if address is not None else None,
            action,
            outcome,
            subject_id,
            subject_email,
            detail,
        ),
    )


def _email_of(connection: Connection, user_id: str) -> str | None:
    return connection.exec_driver_sql(
        "SELECT email FROM user WHERE id = ?", (user_id,)
    ).scalar_one_or_none()


def _require_session(
    connection: Connection,
    user_id: str,
    except_session: str,
) -> None:
    """Refuse a session that has ended or run out, by the limits `SessionStore.lookup` uses."""
    now = datetime.now(UTC)
    live = connection.exec_driver_sql(
        """
        SELECT 1
        FROM session
        WHERE id = ? AND user_id = ? AND started_at > ? AND last_used_at > ?
        """,
        (
            except_session,
            user_id,
            (now - _ABSOLUTE_LIFETIME).isoformat(timespec="microseconds"),
            (now - _IDLE_LIFETIME).isoformat(timespec="microseconds"),
        ),
    ).scalar()
    if live is None:
        raise SignedOut()


def _revoke_other_sessions(
    connection: Connection,
    user_id: str,
    except_session: str,
) -> None:
    _require_session(connection, user_id, except_session)
    connection.exec_driver_sql(
        "DELETE FROM session WHERE user_id = ? AND id != ?",
        (user_id, except_session),
    )
