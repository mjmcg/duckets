"""The install user directory and its private SQLite database."""

from __future__ import annotations

import os
import re
import secrets
import sqlite3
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

from duckets.auth import totp
from duckets.auth.passkeys import Passkey
from duckets.auth.passwords import hash_password, verify_password_hash
from duckets.households.store import valid_id, valid_name
from duckets.settings import Settings

INSTALL_MIGRATIONS = Path(__file__).resolve().parent.parent / "migrations_install"
MAX_EMAIL_LENGTH = 254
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


@dataclass(frozen=True)
class User:
    id: str
    email: str
    display_name: str
    has_password: bool
    is_admin: bool


class UserDirectory:
    def __init__(self, settings: Settings) -> None:
        self._engine: Engine | None = None
        open_private_install_database(settings.install_db_path)
        engine = _install_engine(settings.install_db_path)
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

    def create_user(
        self,
        email: str,
        display_name: str,
        password: str | None = None,
        *,
        password_hash: str | None = None,
    ) -> str:
        email = _email_key(email)
        display_name = _display_name(display_name)
        if password is not None and password_hash is not None:
            raise ValueError("Choose one prepared password or raw password.")
        if password is not None:
            password_hash = hash_password(password)
        with self._transaction() as connection:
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
    ) -> str:
        prepared = self.prepare_first_user(email, display_name, password)
        if connection is not None:
            return self._insert_first_user(connection, *prepared)
        with self._transaction() as own_connection:
            return self._insert_first_user(own_connection, *prepared)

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
    ) -> str:
        if connection.exec_driver_sql("SELECT EXISTS (SELECT 1 FROM user)").scalar_one():
            raise SetupComplete()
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
                exists = connection.exec_driver_sql(
                    "SELECT 1 FROM session WHERE id = ? AND user_id = ?",
                    (except_session, user_id),
                ).scalar()
                if exists is None:
                    raise SignedOut()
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

    def create_user_with_passkey(
        self,
        email: str,
        display_name: str,
        passkey: Passkey,
    ) -> str:
        email_value = _email_key(email)
        display_name_value = _display_name(display_name)
        with self._transaction() as connection:
            if (
                connection.exec_driver_sql(
                    "SELECT 1 FROM user WHERE email = ?",
                    (email_value,),
                ).scalar()
                is not None
            ):
                raise EmailTaken()
            user_id = _new_user_id(connection)
            now = _timestamp()
            connection.exec_driver_sql(
                """
                INSERT INTO user
                    (id, email, display_name, password_hash, is_admin, created_at, updated_at)
                VALUES (?, ?, ?, NULL, ?, ?, ?)
                """,
                (
                    user_id,
                    email_value,
                    display_name_value,
                    int(
                        connection.exec_driver_sql(
                            "SELECT EXISTS (SELECT 1 FROM user)"
                        ).scalar_one()
                        == 0
                    ),
                    now,
                    now,
                ),
            )
            self._insert_passkey(connection, user_id, passkey)
            return user_id

    def list_passkeys(self, user_id: str) -> list[Passkey]:
        with self._read() as connection:
            rows = (
                connection.exec_driver_sql(
                    """
                    SELECT *
                    FROM passkey
                    WHERE user_id = ? AND active = 1
                    ORDER BY created_at, id
                    """,
                    (user_id,),
                )
                .mappings()
                .all()
            )
        return [_passkey(row) for row in rows]

    def has_inactive_passkeys(self, user_id: str) -> bool:
        with self._read() as connection:
            return bool(
                connection.exec_driver_sql(
                    "SELECT EXISTS (SELECT 1 FROM passkey WHERE user_id = ? AND active = 0)",
                    (user_id,),
                ).scalar_one()
            )

    def get_passkey(self, passkey_id: bytes) -> Passkey | None:
        with self._read() as connection:
            row = (
                connection.exec_driver_sql(
                    "SELECT * FROM passkey WHERE id = ? AND active = 1",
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
                WHERE id = ? AND user_id = ? AND active = 1
                """,
                (name, passkey_id, user_id),
            )
        return result.rowcount == 1

    def delete_passkey(
        self,
        user_id: str,
        passkey_id: bytes,
        *,
        except_session: str | None = None,
    ) -> bool:
        with self._transaction() as connection:
            row = connection.exec_driver_sql(
                """
                SELECT u.password_hash, (
                    SELECT COUNT(*) FROM passkey WHERE user_id = ? AND active = 1
                )
                FROM user AS u
                WHERE u.id = ?
                """,
                (user_id, user_id),
            ).one_or_none()
            if row is None:
                raise UnknownUser()
            password_hash, passkey_count = row
            owned = connection.exec_driver_sql(
                "SELECT 1 FROM passkey WHERE id = ? AND user_id = ? AND active = 1",
                (passkey_id, user_id),
            ).scalar()
            if owned is None:
                return False
            if password_hash is None and passkey_count <= 1:
                raise LastSignIn()
            result = connection.exec_driver_sql(
                "DELETE FROM passkey WHERE id = ? AND user_id = ? AND active = 1",
                (passkey_id, user_id),
            )
            if result.rowcount == 1:
                _revoke_other_sessions(connection, user_id, except_session)
            return result.rowcount == 1

    def mark_passkey_used(self, passkey: Passkey, new_sign_count: int) -> bool:
        used_at = _timestamp()
        with self._transaction() as connection:
            result = connection.exec_driver_sql(
                """
                UPDATE passkey
                SET sign_count = ?, last_used_at = ?
                WHERE id = ?
                  AND active = 1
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
        *,
        except_session: str | None = None,
    ) -> None:
        with self._transaction() as connection:
            row = connection.exec_driver_sql(
                """
                SELECT password_hash, (
                    SELECT COUNT(*) FROM passkey WHERE user_id = ? AND active = 1
                )
                FROM user
                WHERE id = ?
                """,
                (user_id, user_id),
            ).one_or_none()
            if row is None:
                raise UnknownUser()
            _password_hash, passkey_count = row
            if passkey_count == 0:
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

    def start_totp(
        self,
        user_id: str,
        secret: str,
        current: datetime | None = None,
    ) -> None:
        with self._transaction() as connection:
            current = totp.now()
            self._discard_expired_totp_pending(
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
        current: datetime | None,
        *,
        except_session: str | None = None,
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
            return True

    def consume_totp(
        self,
        user_id: str,
        code: str,
        current: datetime | None,
    ) -> bool:
        with self._transaction() as connection:
            current = totp.now()
            self._discard_expired_totp_pending(
                connection,
                current=current,
                user_id=user_id,
            )
            row = connection.exec_driver_sql(
                "SELECT secret, last_step FROM totp_credential WHERE user_id = ?",
                (user_id,),
            ).first()
            if row is None:
                return False
            step = totp.verify(row[0], code, now=current, last_step=row[1])
            if step is None:
                return False
            result = connection.exec_driver_sql(
                """
                UPDATE totp_credential
                SET last_step = ?
                WHERE user_id = ? AND (last_step IS NULL OR last_step < ?)
                """,
                (step, user_id, step),
            )
            return result.rowcount == 1

    def totp_on(self, user_id: str) -> bool:
        with self._transaction() as connection:
            self._discard_expired_totp_pending(
                connection,
                current=totp.now(),
                user_id=user_id,
            )
            return bool(
                connection.exec_driver_sql(
                    "SELECT EXISTS (SELECT 1 FROM totp_credential WHERE user_id = ?)",
                    (user_id,),
                ).scalar_one()
            )

    def pending_totp_secret(self, user_id: str) -> str | None:
        with self._transaction() as connection:
            self._discard_expired_totp_pending(
                connection,
                current=totp.now(),
                user_id=user_id,
            )
            return connection.exec_driver_sql(
                "SELECT secret FROM totp_pending WHERE user_id = ?",
                (user_id,),
            ).scalar_one_or_none()

    def delete_totp(
        self,
        user_id: str,
        *,
        except_session: str | None = None,
    ) -> None:
        with self._transaction() as connection:
            self._discard_expired_totp_pending(
                connection,
                current=totp.now(),
                user_id=user_id,
            )
            connection.exec_driver_sql("DELETE FROM totp_credential WHERE user_id = ?", (user_id,))
            connection.exec_driver_sql("DELETE FROM totp_pending WHERE user_id = ?", (user_id,))
            _revoke_other_sessions(connection, user_id, except_session)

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
                    id, user_id, rp_id, user_handle, public_key, sign_count, prf,
                    prf_salt, name, created_at, last_used_at, active
                )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                passkey.id,
                user_id,
                passkey.rp_id,
                passkey.user_handle,
                passkey.public_key,
                passkey.sign_count,
                int(passkey.prf),
                passkey.prf_salt,
                name,
                passkey.created_at.astimezone(UTC).isoformat(timespec="microseconds"),
                (
                    passkey.last_used_at.astimezone(UTC).isoformat(timespec="microseconds")
                    if passkey.last_used_at is not None
                    else None
                ),
                int(passkey.active),
            ),
        )

    def activate_passkeys(self, user_id: str) -> None:
        with self._transaction() as connection:
            if (
                connection.exec_driver_sql(
                    "SELECT 1 FROM user WHERE id = ?",
                    (user_id,),
                ).scalar()
                is None
            ):
                raise UnknownUser()
            connection.exec_driver_sql(
                "UPDATE passkey SET active = 1 WHERE user_id = ?",
                (user_id,),
            )

    def set_admin(self, user_id: str, value: bool) -> None:
        with self._transaction() as connection:
            row = connection.exec_driver_sql(
                "SELECT is_admin FROM user WHERE id = ?", (user_id,)
            ).first()
            if row is None:
                raise UnknownUser()
            if not value and bool(row[0]):
                admins = connection.exec_driver_sql(
                    "SELECT COUNT(*) FROM user WHERE is_admin = 1"
                ).scalar_one()
                if admins <= 1:
                    raise LastAdmin()
            connection.exec_driver_sql(
                "UPDATE user SET is_admin = ?, updated_at = ? WHERE id = ?",
                (int(value), _timestamp(), user_id),
            )

    def delete_user(self, user_id: str) -> None:
        with self._transaction() as connection:
            row = connection.exec_driver_sql(
                "SELECT is_admin FROM user WHERE id = ?",
                (user_id,),
            ).first()
            if row is None:
                raise UnknownUser()
            if row[0]:
                admins = connection.exec_driver_sql(
                    "SELECT COUNT(*) FROM user WHERE is_admin = 1"
                ).scalar_one()
                if admins <= 1:
                    raise LastAdmin()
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
            if isinstance(error.orig, sqlite3.OperationalError) and (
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


def _install_engine(path: Path) -> Engine:
    engine = create_engine(
        URL.create("sqlite+pysqlite", database=str(path)),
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
    return _email_key(value)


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
        prf=bool(row["prf"]),
        prf_salt=bytes(row["prf_salt"]),
        name=row["name"],
        created_at=_utc_time(row["created_at"]),
        last_used_at=_utc_time(row["last_used_at"]) if row["last_used_at"] is not None else None,
        active=bool(row["active"]),
    )


def _utc_time(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)


def _revoke_other_sessions(
    connection: Connection,
    user_id: str,
    except_session: str | None,
) -> None:
    if except_session is None:
        connection.exec_driver_sql("DELETE FROM session WHERE user_id = ?", (user_id,))
        return
    exists = connection.exec_driver_sql(
        "SELECT 1 FROM session WHERE id = ? AND user_id = ?",
        (except_session, user_id),
    ).scalar()
    if exists is None:
        raise SignedOut()
    connection.exec_driver_sql(
        "DELETE FROM session WHERE user_id = ? AND id != ?",
        (user_id, except_session),
    )
