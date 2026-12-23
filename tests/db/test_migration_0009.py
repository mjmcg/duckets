import os

import pytest
from alembic import command
from sqlalchemy import inspect
from sqlalchemy.exc import IntegrityError

from duckets.db import make_engine, migrate
from duckets.db.engine import alembic_config


def test_migration_0009_round_trip(settings):
    engine = make_engine(settings.data_dir / "test.sqlite3", os.urandom(32))
    cfg = alembic_config()
    try:
        with engine.connect() as conn:
            driver = conn.connection.driver_connection
            driver.execute("PRAGMA foreign_keys=OFF")
            try:
                with conn.begin():
                    cfg.attributes["connection"] = conn
                    command.upgrade(cfg, "0008")
                    conn.exec_driver_sql(
                        "UPDATE household SET name = 'Example household', "
                        "concentration_threshold = '0.23' WHERE id = 1"
                    )
                    conn.exec_driver_sql(
                        "INSERT INTO person "
                        "(id, household_id, name, birth_date) "
                        "VALUES (1, 1, 'Example person', '1970-01-01')"
                    )
            finally:
                driver.execute("PRAGMA foreign_keys=ON")

        migrate(engine)
        with engine.connect() as conn:
            assert conn.exec_driver_sql(
                "SELECT name, concentration_threshold, uid, time_zone, quicken_path, "
                "finnhub_api_key FROM household WHERE id = 1"
            ).one() == (
                "Example household",
                "0.23",
                "",
                "America/New_York",
                None,
                None,
            )
            columns = {column["name"]: column for column in inspect(conn).get_columns("household")}
            assert columns["uid"]["nullable"] is False
            assert columns["time_zone"]["nullable"] is False
            with pytest.raises(IntegrityError):
                conn.exec_driver_sql(
                    "INSERT INTO household "
                    "(id, name, concentration_threshold, uid, time_zone) "
                    "VALUES (2, 'Second', '0.10', '', 'America/New_York')"
                )
            conn.rollback()

            driver = conn.connection.driver_connection
            driver.execute("PRAGMA foreign_keys=OFF")
            try:
                with conn.begin():
                    cfg.attributes["connection"] = conn
                    command.downgrade(cfg, "0008")
                    columns = {column["name"] for column in inspect(conn).get_columns("household")}
                    assert {"uid", "time_zone", "quicken_path", "finnhub_api_key"}.isdisjoint(
                        columns
                    )
                    assert inspect(conn).get_check_constraints("household") == []
                    assert conn.exec_driver_sql(
                        "SELECT name, concentration_threshold FROM household WHERE id = 1"
                    ).one() == ("Example household", "0.23")
                    assert conn.exec_driver_sql(
                        "SELECT id, name FROM person WHERE household_id = 1"
                    ).one() == (1, "Example person")
            finally:
                driver.execute("PRAGMA foreign_keys=ON")
    finally:
        engine.dispose()


def test_0009_refuses_extra_household_rows(settings):
    engine = make_engine(settings.data_dir / "test.sqlite3", os.urandom(32))
    cfg = alembic_config()
    message = (
        "This database has household rows other than id 1; Duckets keeps one household "
        "per database. Nothing was changed."
    )
    try:
        with engine.connect() as conn:
            driver = conn.connection.driver_connection
            driver.execute("PRAGMA foreign_keys=OFF")
            try:
                with conn.begin():
                    cfg.attributes["connection"] = conn
                    command.upgrade(cfg, "0008")
                    conn.exec_driver_sql(
                        "INSERT INTO household "
                        "(id, name, concentration_threshold) "
                        "VALUES (2, 'Second household', '0.10')"
                    )
                    conn.exec_driver_sql(
                        "INSERT INTO person "
                        "(id, household_id, name, birth_date) "
                        "VALUES (1, 2, 'Example person', '1970-01-01')"
                    )
            finally:
                driver.execute("PRAGMA foreign_keys=ON")

        with pytest.raises(RuntimeError) as exc_info:
            migrate(engine)

        assert str(exc_info.value) == message
        with engine.connect() as conn:
            assert conn.exec_driver_sql("SELECT version_num FROM alembic_version").scalar_one() == (
                "0008"
            )
            assert conn.exec_driver_sql("SELECT id, name FROM household ORDER BY id").all() == [
                (1, "Our household"),
                (2, "Second household"),
            ]
            assert conn.exec_driver_sql("SELECT id, household_id, name FROM person").all() == [
                (1, 2, "Example person")
            ]
    finally:
        engine.dispose()
