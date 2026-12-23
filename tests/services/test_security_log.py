from datetime import UTC, datetime

import pytest
from sqlalchemy import select

from duckets.auth.directory import SignedOut, UserDirectory, record_install
from duckets.auth.sessions import SessionStore
from duckets.models import SecurityEvent
from duckets.services.security_log import MAINTENANCE, Actor, record_household

EMAIL = "actor@example.test"


@pytest.fixture
def directory(settings):
    directory = UserDirectory(settings)
    yield directory
    directory.close()


def _install_rows(directory):
    with directory.read() as connection:
        rows = connection.exec_driver_sql("SELECT * FROM security_event ORDER BY id").mappings()
        return [dict(row) for row in rows]


def test_install_writer_reads_the_actor_from_the_session(directory):
    user_id = directory.create_user(EMAIL, "Actor")
    subject_id = directory.create_user("subject@example.test", "Subject")
    _token, record = SessionStore(directory).start(
        user_id, kind="browser", how="password", address="127.0.0.1", device="Test browser"
    )
    before = datetime.now(UTC).isoformat(timespec="microseconds")

    with directory.transaction() as connection:
        connection.exec_driver_sql("DELETE FROM security_event")
        record_install(
            connection,
            "admin_added",
            by_session=record.id,
            subject_id=subject_id,
            address="a" * 80,
            detail="invite",
        )
        record_install(connection, "password_set", by_user=user_id, device="Given browser")
        record_install(connection, "household_removed", maintenance=True, detail="c" * 16)
        record_install(connection, "signed_in", outcome="refused", detail="password")

    rows = _install_rows(directory)
    assert all(before <= row.pop("at") for row in rows)
    empty = dict.fromkeys(
        (
            "actor_id",
            "actor_email",
            "session_id",
            "device",
            "address",
            "subject_id",
            "subject_email",
            "detail",
        )
    )
    assert rows == [
        {
            "id": 1,
            "actor_kind": "user",
            "actor_id": user_id,
            "actor_email": EMAIL,
            "session_id": record.id,
            "device": "Test browser",
            "address": "a" * 64,
            "action": "admin_added",
            "outcome": "ok",
            "subject_id": subject_id,
            "subject_email": "subject@example.test",
            "detail": "invite",
        },
        {
            **empty,
            "id": 2,
            "actor_kind": "user",
            "actor_id": user_id,
            "actor_email": EMAIL,
            "device": "Given browser",
            "action": "password_set",
            "outcome": "ok",
        },
        {
            **empty,
            "id": 3,
            "actor_kind": "maintenance",
            "action": "household_removed",
            "outcome": "ok",
            "detail": "c" * 16,
        },
        {
            **empty,
            "id": 4,
            "actor_kind": "user",
            "action": "signed_in",
            "outcome": "refused",
            "detail": "password",
        },
    ]


def test_writers_refuse_a_missing_actor(directory, session):
    with pytest.raises(ValueError, match="needs an actor"):
        with directory.transaction() as connection:
            record_install(connection, "password_set")
    with pytest.raises(SignedOut):
        with directory.transaction() as connection:
            record_install(connection, "password_set", by_session="0" * 16)
    assert _install_rows(directory) == []

    with pytest.raises(TypeError):
        record_household(session, action="household_created")
    with pytest.raises(ValueError, match="needs an actor"):
        record_household(session, None, "household_created")
    assert session.scalars(select(SecurityEvent)).all() == []

    record_household(session, MAINTENANCE, "command_run", detail="accounts")
    record_household(session, Actor("a" * 16, "Actor", None, "Test browser"), "invite_accepted")
    assert [
        (row.actor_kind, row.actor_id, row.actor_name, row.device)
        for row in session.scalars(select(SecurityEvent).order_by(SecurityEvent.id))
    ] == [
        ("maintenance", None, None, None),
        ("user", "a" * 16, "Actor", "Test browser"),
    ]
