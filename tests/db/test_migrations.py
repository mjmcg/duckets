import os

import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import inspect, select

from duckets.db import migrate, session_factory
from duckets.db.base import Base
from duckets.models import Bucket, Household

EXPECTED_ORDER = ["taxable", "tax_deferred", "tax_free", "employer", "real_estate", "liabilities"]


def _state(engine):
    with session_factory(engine)() as s:
        households = s.scalars(select(Household)).all()
        buckets = s.scalars(select(Bucket).order_by(Bucket.sort_order)).all()
        return households, buckets


def test_migrate_creates_household_and_buckets(engine):
    households, buckets = _state(engine)
    assert len(households) == 1
    assert [b.key for b in buckets] == EXPECTED_ORDER
    assert [b.is_liability for b in buckets] == [False] * 5 + [True]
    assert buckets[3].label == "Employer equity & deferred comp"


def test_migrate_is_idempotent(engine):
    migrate(engine)
    households, buckets = _state(engine)
    assert len(households) == 1 and len(buckets) == 6


# Expression indexes can't be compared by autogenerate on SQLite; test_expression_indexes_exist
# checks them directly.
@pytest.mark.filterwarnings("ignore:Skipped unsupported reflection of expression-based index")
@pytest.mark.filterwarnings("ignore:autogenerate skipping metadata-specified expression-based")
def test_models_match_migrations(engine):
    with engine.connect() as conn:
        diffs = compare_metadata(MigrationContext.configure(conn), Base.metadata)
    assert diffs == []


def test_foreign_keys_enforced(engine):
    with engine.connect() as conn:
        assert conn.exec_driver_sql("PRAGMA foreign_keys").scalar() == 1


def test_expression_indexes_exist(engine):
    with engine.connect() as conn:
        sql = conn.exec_driver_sql(
            "SELECT sql FROM sqlite_master WHERE name = 'uq_holding_snapshot_key'"
        ).scalar()
    assert sql is not None and "coalesce(security_id, 0)" in sql and "UNIQUE" in sql


def test_alembic_env_needs_a_db_argument(tmp_path, monkeypatch, capfd):
    from alembic.config import Config
    from alembic.config import main as alembic_main

    monkeypatch.setenv("DUCKETS_DATA_DIR", str(tmp_path / "unexpected-app-data"))

    with pytest.raises(SystemExit) as stop:
        alembic_main(["upgrade", "head"])
    assert stop.value.code == 2
    assert capfd.readouterr().err == (
        "Pass -x db=PATH (a scratch database, never a household's).\n"
    )

    scratch = tmp_path / "scratch.sqlite3"
    alembic_main(["-x", f"db={scratch}", "upgrade", "head"])
    capfd.readouterr()
    messages = []
    monkeypatch.setattr(
        Config,
        "print_stdout",
        lambda _self, text, *args: messages.append(text % args if args else str(text)),
    )
    alembic_main(["-x", f"db={scratch}", "current"])
    assert messages[-1].startswith("0012")


def test_upgrade_with_rows_present(settings):
    """Batch migrations rebuild tables; they must work on a database that holds real rows."""
    from alembic import command

    from duckets.db import make_engine
    from duckets.db.engine import alembic_config

    eng = make_engine(settings.data_dir / "test.sqlite3", os.urandom(32))
    cfg = alembic_config()
    with eng.begin() as conn:
        cfg.attributes["connection"] = conn
        command.upgrade(cfg, "0002")
    with eng.begin() as conn:
        conn.exec_driver_sql(
            "INSERT INTO person (id, household_id, name, birth_date) "
            "VALUES (1, 1, 'Z', '1970-01-01')"
        )
        conn.exec_driver_sql(
            "INSERT INTO account (id, name, account_type, is_closed, is_included, tracking_mode,"
            " source, created_at, updated_at) VALUES (1, 'A', 'brokerage', 0, 1, 'transactions',"
            " 'manual', '2026-01-01', '2026-01-01')"
        )
        conn.exec_driver_sql("INSERT INTO account_owner VALUES (1, 1, '1')")
        conn.exec_driver_sql(
            "INSERT INTO account_source (account_id, bucket_id, kind, source) "
            "VALUES (1, 1, 'whole', 'manual')"
        )
    migrate(eng)
    with eng.connect() as conn:
        assert conn.exec_driver_sql("SELECT count(*) FROM account_owner").scalar() == 1
        assert conn.exec_driver_sql("PRAGMA foreign_keys").scalar() == 1
    eng.dispose()


def test_migration_0004_upgrades_and_downgrades(engine):
    from alembic import command

    from duckets.db.engine import alembic_config

    new_tables = {
        "lot_assignment",
        "position_method",
        "engine_run",
        "account_valuation",
        "engine_diagnostic",
        "reconciliation_row",
    }
    new_columns = {
        "activity": {"subtype", "unit_price", "is_placeholder", "acquired"},
        "account": {"mapping_confirmed", "opening_mode"},
        "security": {"quote_symbol", "cusip"},
        "price": {"fetched_at"},
    }

    cfg = alembic_config()
    with engine.begin() as conn:
        upgraded = inspect(conn)
        assert new_tables <= set(upgraded.get_table_names())
        for table, names in new_columns.items():
            assert names <= {column["name"] for column in upgraded.get_columns(table)}
        activity_columns = {column["name"]: column for column in upgraded.get_columns("activity")}
        assert activity_columns["activity_type"]["type"].length == 24

        cfg.attributes["connection"] = conn
        command.downgrade(cfg, "0003")

        downgraded = inspect(conn)
        assert new_tables.isdisjoint(downgraded.get_table_names())
        for table, names in new_columns.items():
            assert names.isdisjoint(column["name"] for column in downgraded.get_columns(table))
        activity_columns = {column["name"]: column for column in downgraded.get_columns("activity")}
        assert activity_columns["activity_type"]["type"].length == 16
        checks = {
            check["name"]: check["sqltext"]
            for check in downgraded.get_check_constraints("activity")
        }
        assert checks["ck_activity_activity_type"] == (
            "activity_type IN ('buy', 'sell', 'dividend', 'reinvest', 'interest', 'deposit', "
            "'withdrawal', 'transfer_in', 'transfer_out', 'split', 'fee', 'tax', 'add_shares', "
            "'remove_shares', 'other')"
        )


def test_0007_copies_names(settings):
    from alembic import command

    from duckets.db import make_engine
    from duckets.db.engine import alembic_config

    engine = make_engine(settings.data_dir / "test.sqlite3", os.urandom(32))
    cfg = alembic_config()
    names = {
        "account": ["Example Brokerage", "Example Long Brokerage Account"],
        "security": ["Example Stock", "Example Long Collective Investment Fund"],
    }
    try:
        with engine.connect() as conn:
            cfg.attributes["connection"] = conn
            driver = conn.connection.driver_connection
            driver.execute("PRAGMA foreign_keys=OFF")
            try:
                with conn.begin():
                    command.upgrade(cfg, "0006")
                    conn.exec_driver_sql(
                        "INSERT INTO account (name, account_type, is_closed, is_included, "
                        "tracking_mode, source, created_at, updated_at) "
                        "VALUES (?, 'BROKERAGE', 0, 1, 'holdings', 'manual', "
                        "'2026-01-01', '2026-01-01')",
                        [(name,) for name in names["account"]],
                    )
                    conn.exec_driver_sql(
                        "INSERT INTO security (name, security_type, currency, source) "
                        "VALUES (?, 'collective_fund', 'USD', 'manual')",
                        [(name,) for name in names["security"]],
                    )
                    conn.exec_driver_sql(
                        "INSERT INTO account_source (account_id, bucket_id, kind, source) "
                        "VALUES (1, 1, 'whole', 'manual')"
                    )
                    command.upgrade(cfg, "0007")
                    for table, expected in names.items():
                        rows = conn.exec_driver_sql(
                            f"SELECT name, imported_name, name_set_by_user FROM {table} ORDER BY id"
                        ).all()
                        assert rows == [(name, name, 0) for name in expected]
                        columns = {
                            column["name"]: column for column in inspect(conn).get_columns(table)
                        }
                        assert not columns["imported_name"]["nullable"]
                        assert not columns["name_set_by_user"]["nullable"]
                    command.downgrade(cfg, "0006")
                    for table, expected in names.items():
                        columns = {column["name"] for column in inspect(conn).get_columns(table)}
                        assert {"imported_name", "name_set_by_user"}.isdisjoint(columns)
                        assert (
                            conn.exec_driver_sql(f"SELECT name FROM {table} ORDER BY id")
                            .scalars()
                            .all()
                            == expected
                        )
                    assert not conn.exec_driver_sql("PRAGMA foreign_key_check").all()
                    assert (
                        conn.exec_driver_sql("SELECT account_id FROM account_source").scalar() == 1
                    )
            finally:
                driver.execute("PRAGMA foreign_keys=ON")
    finally:
        engine.dispose()


def test_0008_up_and_down(settings):
    from alembic import command

    from duckets.db import make_engine
    from duckets.db.engine import alembic_config

    engine = make_engine(settings.data_dir / "test.sqlite3", os.urandom(32))
    cfg = alembic_config()
    try:
        with engine.begin() as conn:
            cfg.attributes["connection"] = conn
            command.upgrade(cfg, "0007")
            conn.exec_driver_sql(
                "INSERT INTO account (id, name, imported_name, account_type, is_closed, "
                "is_included, tracking_mode, source, created_at, updated_at) VALUES "
                "(1, 'Example', 'Example', 'CHECKING', 0, 1, 'transactions', 'manual', "
                "'2025-01-02', '2025-01-02')"
            )
            conn.exec_driver_sql(
                "INSERT INTO activity (id, account_id, date, activity_type, source, created_at, "
                "updated_at) VALUES (1, 1, '2025-01-02', 'deposit', 'manual', "
                "'2025-01-02', '2025-01-02')"
            )
            conn.exec_driver_sql(
                "INSERT INTO lot_assignment (activity_id, lot_activity_id, quantity) "
                "VALUES (1, 1, '1')"
            )
            tables = {"category", "activity_line", "tag", "activity_tag"}
            command.upgrade(cfg, "0008")
            assert tables <= set(inspect(conn).get_table_names())
            payee = next(c for c in inspect(conn).get_columns("activity") if c["name"] == "payee")
            assert payee["nullable"]
            assert conn.exec_driver_sql("SELECT id, payee FROM activity").all() == [(1, None)]

            command.downgrade(cfg, "0007")
            assert tables.isdisjoint(inspect(conn).get_table_names())
            assert "payee" not in {c["name"] for c in inspect(conn).get_columns("activity")}
            assert conn.exec_driver_sql("SELECT id FROM activity").all() == [(1,)]
            assert conn.exec_driver_sql("SELECT activity_id FROM lot_assignment").all() == [(1,)]
            assert conn.exec_driver_sql("PRAGMA foreign_key_check").all() == []
    finally:
        engine.dispose()


def test_0012_down_and_up_again(settings):
    from alembic import command

    from duckets.db import make_engine
    from duckets.db.engine import alembic_config

    engine = make_engine(settings.data_dir / "test.sqlite3", os.urandom(32))
    cfg = alembic_config()
    try:
        with engine.begin() as conn:
            cfg.attributes["connection"] = conn
            command.upgrade(cfg, "0011")
            conn.exec_driver_sql(
                "INSERT INTO membership VALUES ('aaaaaaaaaaaaaaaa', 'owner', NULL, '2026-12-20')"
            )
            before = conn.exec_driver_sql("SELECT * FROM membership").all()

            command.upgrade(cfg, "0012")
            columns = {
                c["name"]: c["nullable"] for c in inspect(conn).get_columns("security_event")
            }
            assert list(columns) == [
                "id",
                "at",
                "actor_kind",
                "actor_id",
                "actor_name",
                "session_id",
                "device",
                "action",
                "subject_id",
                "subject_name",
                "detail",
            ]
            assert {name for name, nullable in columns.items() if not nullable} == {
                "id",
                "at",
                "actor_kind",
                "action",
            }
            assert inspect(conn).get_foreign_keys("security_event") == []
            conn.exec_driver_sql(
                "INSERT INTO security_event (at, actor_kind, action) "
                "VALUES ('2026-12-20', 'maintenance', 'command_run')"
            )

            command.downgrade(cfg, "0011")
            assert not inspect(conn).has_table("security_event")
            command.upgrade(cfg, "0012")
            assert conn.exec_driver_sql("SELECT * FROM security_event").all() == []
            assert conn.exec_driver_sql("SELECT * FROM membership").all() == before
    finally:
        engine.dispose()
