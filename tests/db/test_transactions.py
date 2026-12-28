import os

import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.orm import Session

from duckets.db import make_engine, migrate
from duckets.db.engine import command, open_existing_engine, open_readonly_engine
from duckets.models import AccountSource, Bucket, Institution


def _insert_in_savepoint(session):
    with session.begin_nested():
        session.add(Institution(source="manual", name="Test Firm"))
        session.flush()


def _institution_count(engine):
    with Session(engine) as fresh:
        return fresh.scalar(select(func.count()).select_from(Institution))


def test_released_first_savepoint_rolls_back_with_its_transaction(session, engine):
    _insert_in_savepoint(session)
    session.rollback()
    assert _institution_count(engine) == 0


def test_savepoint_after_a_select_rolls_back_with_its_transaction(session, engine):
    session.execute(select(1))
    _insert_in_savepoint(session)
    session.rollback()
    assert _institution_count(engine) == 0


def test_commit_after_a_released_savepoint_keeps_the_row(session, engine):
    _insert_in_savepoint(session)
    session.commit()
    assert _institution_count(engine) == 1


def test_driver_leaves_transactions_to_sqlalchemy(engine):
    with engine.connect() as conn:
        assert conn.connection.driver_connection.isolation_level is None


@pytest.mark.parametrize(
    "constructor",
    [
        pytest.param(make_engine, id="make-engine"),
        pytest.param(open_existing_engine, id="open-existing-engine"),
        pytest.param(open_readonly_engine, id="open-readonly-engine"),
    ],
)
def test_sql_errors_hide_parameters(tmp_path, constructor):
    secret = "vti-secret-value"
    path = tmp_path / "diagnostic.db"
    key = os.urandom(32)
    setup_engine = make_engine(path, key)
    try:
        with setup_engine.begin() as connection:
            connection.exec_driver_sql("CREATE TABLE diagnostic_test (value TEXT UNIQUE)")
            connection.exec_driver_sql("INSERT INTO diagnostic_test (value) VALUES (?)", (secret,))
    finally:
        setup_engine.dispose()

    engine = constructor(path, key)
    try:
        with engine.begin() as connection:
            with pytest.raises(DBAPIError) as raised:
                connection.exec_driver_sql(
                    "INSERT INTO diagnostic_test (value) VALUES (?)",
                    (secret,),
                )
    finally:
        engine.dispose()

    assert secret not in str(raised.value)


def test_foreign_keys_enforced_in_every_transaction(session, engine):
    # Keep the migration connection checked out so the session must use a new connection.
    with engine.connect():
        bucket_id = session.scalar(select(Bucket.id).where(Bucket.key == "taxable"))
        assert bucket_id is not None
        session.rollback()
        for _ in range(2):
            session.add(
                AccountSource(account_id=100, bucket_id=bucket_id, kind="whole", source="manual")
            )
            with pytest.raises(IntegrityError, match="FOREIGN KEY constraint failed"):
                session.flush()
            session.rollback()
            session.connection()  # Start an empty physical transaction.
            session.commit()


def test_migrate_runs_with_foreign_keys_off(settings, monkeypatch):
    upgrade = command.upgrade
    foreign_keys = []

    def record_foreign_keys(cfg, revision):
        foreign_keys.append(
            cfg.attributes["connection"].exec_driver_sql("PRAGMA foreign_keys").scalar()
        )
        upgrade(cfg, revision)

    monkeypatch.setattr(command, "upgrade", record_foreign_keys)
    engine = make_engine(settings.data_dir / "test.sqlite3", os.urandom(32))
    try:
        migrate(engine)
        assert foreign_keys == [0]
        with engine.connect() as conn:
            assert conn.exec_driver_sql("PRAGMA foreign_keys").scalar() == 1
    finally:
        engine.dispose()


def test_migrate_restores_foreign_keys_after_failed_upgrade(settings, monkeypatch):
    upgrade = command.upgrade
    upgraded_on = []

    def fail_after_upgrade(cfg, revision):
        upgraded_on.append(cfg.attributes["connection"].connection.driver_connection)
        upgrade(cfg, revision)
        raise RuntimeError("synthetic migration failure")

    monkeypatch.setattr(command, "upgrade", fail_after_upgrade)
    engine = make_engine(settings.data_dir / "test.sqlite3", os.urandom(32))
    try:
        with pytest.raises(RuntimeError, match="^synthetic migration failure$"):
            migrate(engine)
        with engine.connect() as conn:
            assert upgraded_on == [conn.connection.driver_connection]
            assert conn.exec_driver_sql("PRAGMA foreign_keys").scalar() == 1
    finally:
        engine.dispose()
