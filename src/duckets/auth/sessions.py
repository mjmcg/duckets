"""Opaque hashed browser-session storage."""

from __future__ import annotations

import hashlib
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal

from sqlalchemy import Connection, RowMapping

from duckets.auth import totp
from duckets.auth.directory import (
    _ABSOLUTE_LIFETIME,
    _IDLE_LIFETIME,
    CredentialChanged,
    DatabaseBusy,
    SignedOut,
    UserDirectory,
    record_install,
)
from duckets.auth.passkeys import Passkey, SignInTicket

_LAST_USED_INTERVAL = timedelta(minutes=1)
_WRONG_TRIES_TO_LOCK = 10  # Passwords and codes; only a reset link unlocks.
_NO_EXPECTED_HASH = object()
SignInMethod = Literal["password", "passkey", "code", "invite", "reset", "setup"]


class TOTPRequired(Exception):
    pass


@dataclass(frozen=True)
class SessionRecord:
    id: str
    user_id: str
    kind: str
    device: str
    started_at: datetime
    last_used_at: datetime
    confirmed_at: datetime | None


class SessionStore:
    def __init__(self, directory: UserDirectory) -> None:
        self.directory = directory

    def start(
        self,
        user_id: str,
        kind: Literal["browser"],
        device: str,
        *,
        how: SignInMethod,
        address: str,
        expected_password_hash: str | None | object = _NO_EXPECTED_HASH,
    ) -> tuple[str, SessionRecord]:
        if kind != "browser":
            raise ValueError("unsupported session kind")
        if self.directory.get(user_id) is None:
            raise ValueError("unknown session user")
        token = secrets.token_urlsafe(32)
        session_id = secrets.token_hex(8)
        device = device.strip()[:100] or "Unknown browser"
        now = datetime.now(UTC)
        with self.directory.transaction() as connection:
            if expected_password_hash is not _NO_EXPECTED_HASH:
                stored = connection.exec_driver_sql(
                    "SELECT password_hash FROM user WHERE id = ?", (user_id,)
                ).scalar_one_or_none()
                if stored != expected_password_hash:
                    raise CredentialChanged()
            record = self._insert_session(
                connection,
                token=token,
                session_id=session_id,
                user_id=user_id,
                kind=kind,
                device=device,
                now=now,
                how=how,
                address=address,
            )
        return token, record

    def start_password(
        self,
        user_id: str,
        kind: Literal["browser"],
        device: str,
        *,
        address: str,
        expected_password_hash: str | None,
    ) -> tuple[str, SessionRecord]:
        if kind != "browser":
            raise ValueError("unsupported session kind")
        token = secrets.token_urlsafe(32)
        session_id = secrets.token_hex(8)
        device = device.strip()[:100] or "Unknown browser"
        needs_code = False
        record = None
        with self.directory.transaction() as connection:
            now = datetime.now(UTC)
            self.directory._discard_expired_totp_pending(
                connection,
                current=totp.now(),
                user_id=user_id,
            )
            row = connection.exec_driver_sql(
                """
                SELECT password_hash, EXISTS (
                    SELECT 1 FROM totp_credential WHERE user_id = user.id
                ), wrong_tries
                FROM user
                WHERE id = ?
                """,
                (user_id,),
            ).one_or_none()
            if row is None or row[0] != expected_password_hash or row[2] >= _WRONG_TRIES_TO_LOCK:
                raise CredentialChanged()
            if bool(row[1]):
                needs_code = True
            else:
                record = self._insert_session(
                    connection,
                    token=token,
                    session_id=session_id,
                    user_id=user_id,
                    kind=kind,
                    device=device,
                    now=now,
                    how="password",
                    address=address,
                )
        if needs_code:
            raise TOTPRequired()
        assert record is not None
        return token, record

    def start_passkey(
        self,
        passkey: Passkey,
        new_sign_count: int,
        kind: Literal["browser"],
        device: str,
        *,
        address: str,
    ) -> tuple[str, SessionRecord]:
        if kind != "browser":
            raise ValueError("unsupported session kind")
        token = secrets.token_urlsafe(32)
        session_id = secrets.token_hex(8)
        device = device.strip()[:100] or "Unknown browser"
        now = datetime.now(UTC)
        with self.directory.transaction() as connection:
            result = connection.exec_driver_sql(
                """
                UPDATE passkey
                SET sign_count = ?, last_used_at = ?
                WHERE id = ?
                  AND user_id = ?
                  AND rp_id = ?
                  AND user_handle = ?
                  AND public_key = ?
                  AND ((sign_count = 0 AND ? = 0) OR sign_count < ?)
                """,
                (
                    new_sign_count,
                    _stamp(now),
                    passkey.id,
                    passkey.user_id,
                    passkey.rp_id,
                    passkey.user_handle,
                    passkey.public_key,
                    new_sign_count,
                    new_sign_count,
                ),
            )
            if result.rowcount != 1:
                raise CredentialChanged()
            record = self._insert_session(
                connection,
                token=token,
                session_id=session_id,
                user_id=passkey.user_id,
                kind=kind,
                device=device,
                now=now,
                how="passkey",
                address=address,
            )
        return token, record

    def start_code(
        self,
        ticket: SignInTicket,
        code: str,
        kind: Literal["browser"],
        device: str,
        *,
        address: str,
    ) -> tuple[str, SessionRecord] | None:
        if kind != "browser":
            raise ValueError("unsupported session kind")
        device = device.strip()[:100] or "Unknown browser"
        token = secrets.token_urlsafe(32)
        session_id = secrets.token_hex(8)
        with self.directory.transaction() as connection:
            now = datetime.now(UTC)
            current = totp.now()
            self.directory._discard_expired_totp_pending(
                connection,
                current=current,
                user_id=ticket.user_id,
            )
            row = (
                connection.exec_driver_sql(
                    """
                    SELECT u.password_hash, u.wrong_tries, t.secret, t.last_step
                    FROM user AS u
                    JOIN totp_credential AS t ON t.user_id = u.id
                    WHERE u.id = ?
                    """,
                    (ticket.user_id,),
                )
                .mappings()
                .first()
            )
            if (
                row is None
                or row["password_hash"] != ticket.expected_password_hash
                or row["wrong_tries"] >= _WRONG_TRIES_TO_LOCK
            ):
                raise CredentialChanged()
            step = totp.verify(
                row["secret"],
                code,
                now=current,
                last_step=row["last_step"],
            )
            if step is None:
                return None
            result = connection.exec_driver_sql(
                """
                UPDATE totp_credential
                SET last_step = ?
                WHERE user_id = ?
                  AND (last_step IS NULL OR last_step < ?)
                """,
                (step, ticket.user_id, step),
            )
            if result.rowcount != 1:
                return None
            record = self._insert_session(
                connection,
                token=token,
                session_id=session_id,
                user_id=ticket.user_id,
                kind=kind,
                device=device,
                now=now,
                how="code",
                address=address,
            )
        return token, record

    def add_passkey(self, current: SessionRecord, passkey: Passkey) -> None:
        with self.directory.transaction() as connection:
            now = datetime.now(UTC)
            absolute_cutoff = _stamp(now - _ABSOLUTE_LIFETIME)
            idle_cutoff = _stamp(now - _IDLE_LIFETIME)
            row = (
                connection.exec_driver_sql(
                    """
                    SELECT *
                    FROM session
                    WHERE id = ?
                      AND user_id = ?
                      AND started_at > ?
                      AND last_used_at > ?
                    """,
                    (
                        current.id,
                        current.user_id,
                        absolute_cutoff,
                        idle_cutoff,
                    ),
                )
                .mappings()
                .first()
            )
            if row is None or not self.confirmed(_record(row), now):
                raise SignedOut()
            if passkey.user_id != current.user_id:
                raise CredentialChanged()
            self.directory._insert_passkey(connection, current.user_id, passkey)
            record_install(connection, "passkey_added", by_session=current.id)

    def start_totp(self, current: SessionRecord, secret: str) -> None:
        with self.directory.transaction() as connection:
            now = datetime.now(UTC)
            row = (
                connection.exec_driver_sql(
                    """
                    SELECT *
                    FROM session
                    WHERE id = ?
                      AND user_id = ?
                      AND started_at > ?
                      AND last_used_at > ?
                    """,
                    (
                        current.id,
                        current.user_id,
                        _stamp(now - _ABSOLUTE_LIFETIME),
                        _stamp(now - _IDLE_LIFETIME),
                    ),
                )
                .mappings()
                .first()
            )
            if row is None or not self.confirmed(_record(row), now):
                raise SignedOut()
            self.directory._start_totp(
                connection,
                current.user_id,
                secret,
                current=totp.now(),
            )

    def _insert_session(
        self,
        connection: Connection,
        *,
        token: str,
        session_id: str,
        user_id: str,
        kind: Literal["browser"],
        device: str,
        now: datetime,
        how: SignInMethod,
        address: str,
    ) -> SessionRecord:
        """Start a session and log it: the one place that does, so no way in goes unrecorded."""
        # A later way in that doesn't prove who they are (a remembered computer) mustn't confirm it.
        connection.exec_driver_sql(
            """
            INSERT INTO session
                (id, token_hash, user_id, kind, device, started_at, last_used_at, confirmed_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                session_id,
                _token_hash(token),
                user_id,
                kind,
                device,
                _stamp(now),
                _stamp(now),
                _stamp(now),
            ),
        )
        record_install(connection, "signed_in", by_session=session_id, address=address, detail=how)
        if how != "passkey":  # A passkey is a way in while the password is locked, not a key to it.
            connection.exec_driver_sql("UPDATE user SET wrong_tries = 0 WHERE id = ?", (user_id,))
        return SessionRecord(
            session_id,
            user_id,
            kind,
            device,
            now,
            now,
            now,
        )

    def lookup(self, token: str, now: datetime, *, touch: bool = True) -> SessionRecord | None:
        """Find a live session; `touch=False` reads it without counting as use."""
        now = _utc(now)
        token_hash = _token_hash(token)
        absolute_cutoff = _stamp(now - _ABSOLUTE_LIFETIME)
        idle_cutoff = _stamp(now - _IDLE_LIFETIME)
        touch_cutoff = _stamp(now - _LAST_USED_INTERVAL)
        with self.directory.read() as connection:
            row = _lookup_session(
                connection,
                token_hash,
                absolute_cutoff=absolute_cutoff,
                idle_cutoff=idle_cutoff,
            )
        if row is None:
            return None

        record = _record(row)
        if not touch or record.last_used_at > now - _LAST_USED_INTERVAL:
            return record

        # Idle expiry can be up to one minute early, or sooner when a busy touch is skipped.
        try:
            with self.directory.transaction() as connection:
                connection.exec_driver_sql(
                    """
                    UPDATE session
                    SET last_used_at = ?
                    WHERE token_hash = ?
                      AND last_used_at <= ?
                      AND started_at > ?
                      AND last_used_at > ?
                    """,
                    (_stamp(now), token_hash, touch_cutoff, absolute_cutoff, idle_cutoff),
                )
        except DatabaseBusy:
            pass
        with self.directory.read() as connection:
            row = _lookup_session(
                connection,
                token_hash,
                absolute_cutoff=absolute_cutoff,
                idle_cutoff=idle_cutoff,
            )
        return _record(row) if row is not None else None

    def is_live(self, token: str, now: datetime) -> bool:
        now = _utc(now)
        with self.directory.read() as connection:
            row = _lookup_session(
                connection,
                _token_hash(token),
                absolute_cutoff=_stamp(now - _ABSOLUTE_LIFETIME),
                idle_cutoff=_stamp(now - _IDLE_LIFETIME),
            )
        return row is not None

    def purge_expired(self, now: datetime) -> None:
        now = _utc(now)
        with self.directory.transaction() as connection:
            connection.exec_driver_sql(
                """
                DELETE FROM session
                WHERE started_at <= ? OR last_used_at <= ?
                """,
                (
                    _stamp(now - _ABSOLUTE_LIFETIME),
                    _stamp(now - _IDLE_LIFETIME),
                ),
            )

    def end(self, session_id: str, *, by: str) -> None:
        """End one session; `by` is the session that asked."""
        with self.directory.transaction() as connection:
            user_id = connection.exec_driver_sql(
                "SELECT user_id FROM session WHERE id = ?", (session_id,)
            ).scalar_one_or_none()
            if user_id is None:
                return
            if session_id == by:
                record_install(connection, "signed_out", by_session=by)
            else:
                record_install(
                    connection,
                    "session_ended",
                    by_session=by,
                    subject_id=user_id,
                    detail=session_id,
                )
            connection.exec_driver_sql("DELETE FROM session WHERE id = ?", (session_id,))

    def end_all(self, user_id: str, *, by: str, except_session: str | None = None) -> None:
        """End a person's sessions; `by` is the session that asked."""
        with self.directory.transaction() as connection:
            found = connection.exec_driver_sql(
                "SELECT 1 FROM session WHERE user_id = ? AND id IS NOT ?",
                (user_id, except_session),
            ).first()
            if found is None:
                return
            record_install(connection, "signed_out_everywhere", by_session=by, subject_id=user_id)
            if except_session is None:
                connection.exec_driver_sql("DELETE FROM session WHERE user_id = ?", (user_id,))
                return
            connection.exec_driver_sql(
                """
                DELETE FROM session
                WHERE user_id = ? AND id != ?
                """,
                (user_id, except_session),
            )

    def list(self, user_id: str) -> list[SessionRecord]:
        now = datetime.now(UTC)
        with self.directory.read() as connection:
            rows = (
                connection.exec_driver_sql(
                    """
                SELECT *
                FROM session
                WHERE user_id = ?
                  AND started_at > ?
                  AND last_used_at > ?
                ORDER BY started_at DESC, rowid DESC
                """,
                    (
                        user_id,
                        _stamp(now - _ABSOLUTE_LIFETIME),
                        _stamp(now - _IDLE_LIFETIME),
                    ),
                )
                .mappings()
                .all()
            )
        return [_record(row) for row in rows]

    def confirm(self, session_id: str, now: datetime) -> None:
        with self.directory.transaction() as connection:
            connection.exec_driver_sql(
                "UPDATE session SET confirmed_at = ? WHERE id = ?",
                (_stamp(_utc(now)), session_id),
            )

    @staticmethod
    def confirmed(record: SessionRecord | None, now: datetime) -> bool:
        if record is None or record.confirmed_at is None:
            return False
        # One later than now, after the clock was set back, would count for longer than 30 minutes.
        return record.confirmed_at <= _utc(now) < record.confirmed_at + timedelta(minutes=30)


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _stamp(value: datetime) -> str:
    return _utc(value).isoformat(timespec="microseconds")


def _lookup_session(
    connection: Connection,
    token_hash: str,
    *,
    absolute_cutoff: str,
    idle_cutoff: str,
) -> RowMapping | None:
    return (
        connection.exec_driver_sql(
            """
            SELECT *
            FROM session
            WHERE token_hash = ?
              AND started_at > ?
              AND last_used_at > ?
            """,
            (token_hash, absolute_cutoff, idle_cutoff),
        )
        .mappings()
        .first()
    )


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _record(row: RowMapping) -> SessionRecord:
    return SessionRecord(
        id=row["id"],
        user_id=row["user_id"],
        kind=row["kind"],
        device=row["device"],
        started_at=_utc(datetime.fromisoformat(row["started_at"])),
        last_used_at=_utc(datetime.fromisoformat(row["last_used_at"])),
        confirmed_at=(
            _utc(datetime.fromisoformat(row["confirmed_at"]))
            if row["confirmed_at"] is not None
            else None
        ),
    )
