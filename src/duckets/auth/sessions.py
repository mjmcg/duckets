"""Opaque hashed browser-session storage."""

from __future__ import annotations

import hashlib
import secrets
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Literal

from sqlalchemy import RowMapping

from duckets.auth.directory import UserDirectory

_ABSOLUTE_LIFETIME = timedelta(days=30)
_IDLE_LIFETIME = timedelta(hours=12)
_LAST_USED_INTERVAL = timedelta(minutes=1)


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
        self, user_id: str, kind: Literal["browser"], device: str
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
            connection.exec_driver_sql(
                """
                INSERT INTO session
                    (id, token_hash, user_id, kind, device, started_at, last_used_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    session_id,
                    _token_hash(token),
                    user_id,
                    kind,
                    device,
                    _stamp(now),
                    _stamp(now),
                ),
            )
        return token, SessionRecord(
            session_id,
            user_id,
            kind,
            device,
            now,
            now,
            None,
        )

    def lookup(self, token: str, now: datetime) -> SessionRecord | None:
        now = _utc(now)
        with self.directory.transaction() as connection:
            row = (
                connection.exec_driver_sql(
                    "SELECT * FROM session WHERE token_hash = ?", (_token_hash(token),)
                )
                .mappings()
                .first()
            )
            if row is None:
                return None
            record = _record(row)
            if now >= record.started_at + _ABSOLUTE_LIFETIME or now >= (
                record.last_used_at + _IDLE_LIFETIME
            ):
                connection.exec_driver_sql("DELETE FROM session WHERE id = ?", (record.id,))
                return None
            if now >= record.last_used_at + _LAST_USED_INTERVAL:
                connection.exec_driver_sql(
                    "UPDATE session SET last_used_at = ? WHERE id = ?",
                    (_stamp(now), record.id),
                )
                record = replace(record, last_used_at=now)
            return record

    def end(self, session_id: str) -> None:
        with self.directory.transaction() as connection:
            connection.exec_driver_sql("DELETE FROM session WHERE id = ?", (session_id,))

    def end_all(self, user_id: str, *, except_session: str | None = None) -> None:
        with self.directory.transaction() as connection:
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
        with self.directory._read() as connection:
            rows = (
                connection.exec_driver_sql(
                    """
                SELECT *
                FROM session
                WHERE user_id = ?
                ORDER BY started_at DESC, rowid DESC
                """,
                    (user_id,),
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
        return _utc(now) < record.confirmed_at + timedelta(minutes=30)


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _stamp(value: datetime) -> str:
    return _utc(value).isoformat(timespec="microseconds")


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
