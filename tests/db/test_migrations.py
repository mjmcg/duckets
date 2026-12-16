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


def test_upgrade_with_rows_present(settings):
    """Batch migrations rebuild tables; they must work on a database that holds real rows."""
    from alembic import command

    from duckets.db import make_engine
    from duckets.db.engine import alembic_config

    eng = make_engine(settings)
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

    engine = make_engine(settings)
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

    engine = make_engine(settings)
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


def test_0009_up_and_down(settings):
    from alembic import command

    from duckets.db import make_engine
    from duckets.db.engine import alembic_config

    engine = make_engine(settings)
    cfg = alembic_config()
    try:
        with engine.connect() as conn:
            cfg.attributes["connection"] = conn
            with conn.begin():
                command.upgrade(cfg, "0008")
                conn.exec_driver_sql(
                    "INSERT INTO import_run "
                    "(id, source, started_at, added, changed, removed, status) "
                    "VALUES (1, 'quicken', '2025-01-02', 0, 0, 0, 'ok')"
                )
                conn.exec_driver_sql(
                    "INSERT INTO engine_run (started_at, as_of, status, import_run_id) "
                    "VALUES ('2025-01-02', '2025-01-02', 'ok', 1)"
                )
            migrate(engine)
            driver = conn.connection.driver_connection
            driver.execute("PRAGMA foreign_keys=OFF")
            try:
                with conn.begin():
                    assert "import_change" in inspect(conn).get_table_names()
                    assert conn.exec_driver_sql("SELECT undoable FROM import_run").scalar_one() == 0
                    indexes = inspect(conn).get_indexes("import_change")
                    assert ["table", "row_key"] in [index["column_names"] for index in indexes]
                    assert conn.exec_driver_sql("PRAGMA foreign_key_check").all() == []
                    assert conn.exec_driver_sql("SELECT import_run_id FROM engine_run").all() == [
                        (1,)
                    ]
                    conn.exec_driver_sql("UPDATE import_run SET status = 'undone'")
                    conn.exec_driver_sql(
                        'INSERT INTO import_change (import_run_id, "table", row_key, action) '
                        "VALUES (1, 'activity', '{\"id\": 1}', 'add')"
                    )
                    command.downgrade(cfg, "0008")
                    assert "import_change" not in inspect(conn).get_table_names()
                    assert "undoable" not in {
                        c["name"] for c in inspect(conn).get_columns("import_run")
                    }
                    assert (
                        conn.exec_driver_sql("SELECT status FROM import_run").scalar_one() == "ok"
                    )
                    assert conn.exec_driver_sql("SELECT import_run_id FROM engine_run").all() == [
                        (1,)
                    ]
                    assert conn.exec_driver_sql("PRAGMA foreign_key_check").all() == []
            finally:
                driver.execute("PRAGMA foreign_keys=ON")
    finally:
        engine.dispose()


def test_0010_up_and_down(settings):
    import json

    from alembic import command

    from duckets.db import make_engine
    from duckets.db.engine import alembic_config

    engine = make_engine(settings)
    cfg = alembic_config()
    try:
        with engine.begin() as conn:
            cfg.attributes["connection"] = conn
            command.upgrade(cfg, "0009")
            conn.exec_driver_sql(
                "INSERT INTO account (id, name, account_type, is_closed, is_included,"
                " tracking_mode,"
                " source, source_ref, created_at, updated_at, opening_mode, imported_name)"
                " VALUES (1, 'Synthetic Checking', 'checking', 0, 1, 'transactions',"
                " 'quicken', 'checking', '2025-01-02', '2025-01-02', 'full_history', 'Checking')"
            )
            conn.exec_driver_sql(
                "INSERT INTO activity (id, account_id, date, activity_type, amount, source,"
                " source_ref, created_at, updated_at) VALUES"
                " (1, 1, '2025-01-02', 'deposit', '10.00', 'quicken', 'deposit', '2025-01-02',"
                " '2025-01-02'), (2, 1, '2025-01-02', 'deposit', '20', 'manual', NULL,"
                " '2025-01-02', '2025-01-02')"
            )
            conn.exec_driver_sql(
                "INSERT INTO import_run (source, started_at, added, changed, removed,"
                " status, undoable)"
                " VALUES ('quicken', '2025-01-02', 1, 0, 0, 'ok', 1)"
            )
            command.upgrade(cfg, "0010")
            (source, ref, account, activity, state, raw) = conn.exec_driver_sql(
                'SELECT source, source_ref, account_ref, activity_id, state, "values"'
                " FROM source_transaction"
            ).one()
            assert (source, ref, account, activity, state) == (
                "quicken",
                "deposit",
                "checking",
                1,
                "linked",
            )
            assert json.loads(raw) == {
                "date": "2025-01-02",
                "activity_type": "deposit",
                "subtype": None,
                "amount": "10.00",
                "fee": None,
                "payee": None,
                "security_ref": None,
                "quantity": None,
                "unit_price": None,
                "acquired": None,
                "transfer_ref": None,
                "is_placeholder": False,
                "pending": False,
                "lot_assignments": [],
                "lines": [],
                "tags": [],
            }
            assert conn.exec_driver_sql("SELECT edited_fields FROM activity ORDER BY id").all() == [
                ("[]",),
                ("[]",),
            ]
            assert conn.exec_driver_sql("SELECT undoable FROM import_run").scalar_one() == 0
            conn.exec_driver_sql("UPDATE import_run SET undoable = 1")
            command.downgrade(cfg, "0009")
            assert conn.exec_driver_sql("SELECT undoable FROM import_run").scalar_one() == 0
            assert "source_transaction" not in inspect(conn).get_table_names()
            assert "edited_fields" not in {
                col["name"] for col in inspect(conn).get_columns("activity")
            }
            assert conn.exec_driver_sql("SELECT id FROM activity ORDER BY id").all() == [(1,), (2,)]
            assert conn.exec_driver_sql("PRAGMA foreign_key_check").all() == []
    finally:
        engine.dispose()


def test_0010_then_same_read_changes_nothing(engine, tmp_path):
    from alembic import command

    from duckets.db.engine import alembic_config
    from duckets.importers.resolve import resolve
    from tests.importers.test_resolve_commit_undo import _statement
    from tests.quicken.synth import split_purchase
    from tests.quicken.test_importer import _import

    bundle = split_purchase()
    cfg = alembic_config()
    factory = session_factory(engine)
    with factory.begin() as session:
        assert _import(session, tmp_path / "first", bundle).status == "ok"
    with engine.begin() as conn:
        cfg.attributes["connection"] = conn
        assert "source_transaction" in inspect(conn).get_table_names()
        command.downgrade(cfg, "0009")
        command.upgrade(cfg, "head")
    with factory.begin() as session:
        assert resolve(session, _statement(tmp_path / "plan", bundle)).changes == ()
        run = _import(session, tmp_path / "second", bundle)
        assert run.status == "ok"
        assert (run.added, run.changed, run.removed) == (0, 0, 0)


def _migration_0011_seed(conn):
    conn.exec_driver_sql(
        "INSERT INTO account (id, name, imported_name, account_type, is_closed, is_included,"
        " tracking_mode, source, source_ref, created_at, updated_at) VALUES"
        " (1, 'Example', 'Example', 'checking', 0, 1, 'transactions', 'quicken',"
        " 'checking', '2025-01-02', '2025-01-02')"
    )
    conn.exec_driver_sql(
        "INSERT INTO category (id, name, parent_id, source, source_ref) VALUES"
        " (1, 'Food', NULL, 'quicken', 'food'), (2, 'food', NULL, 'quicken', 'food-alt'),"
        " (3, 'Groceries', 1, 'quicken', 'groceries'),"
        " (4, 'groceries', 2, 'quicken', 'groceries-alt'),"
        " (5, 'Household', NULL, 'duckets', NULL), (6, 'Supplies', 5, 'quicken', 'supplies')"
    )
    conn.exec_driver_sql(
        "INSERT INTO activity (id, account_id, date, activity_type, source, source_ref,"
        " created_at, updated_at) VALUES"
        " (1, 1, '2025-01-02', 'withdrawal', 'quicken', 'purchase', '2025-01-02', '2025-01-02'),"
        " (2, 1, '2025-01-02', 'withdrawal', 'manual', NULL, '2025-01-02', '2025-01-02')"
    )
    conn.exec_driver_sql(
        "INSERT INTO activity_line (activity_id, sequence, category_id, amount, is_transfer)"
        " VALUES (1, 0, 3, '-10', 0), (1, 1, 4, '-20', 0), (2, 0, 6, '-30', 0)"
    )
    conn.exec_driver_sql("INSERT INTO tag (id, name) VALUES (1, 'Vacation'), (2, 'Office')")
    conn.exec_driver_sql(
        "INSERT INTO activity_tag VALUES (1, 1, 'quicken'), (1, 1, 'duckets'),"
        " (1, 2, 'duckets'), (2, 1, 'duckets')"
    )
    conn.exec_driver_sql(
        "INSERT INTO import_run (id, source, started_at, added, changed, removed, status, undoable)"
        " VALUES (1, 'quicken', '2025-01-02', 1, 0, 0, 'ok', 1)"
    )


def test_0011_up_and_down(settings, tmp_path):
    from alembic import command
    from fastapi.testclient import TestClient

    from duckets.app import create_app
    from duckets.db.engine import alembic_config

    app = create_app(settings, web_dist=tmp_path / "dist")
    engine, cfg = app.state.engine, alembic_config()
    try:
        with TestClient(app, base_url="http://127.0.0.1:8423") as client:
            with engine.begin() as conn:
                cfg.attributes["connection"] = conn
                command.downgrade(cfg, "0009")
                _migration_0011_seed(conn)
                command.upgrade(cfg, "0010")
                conn.exec_driver_sql("UPDATE import_run SET undoable = 1")
                command.upgrade(cfg, "0011")
                index = conn.exec_driver_sql(
                    "SELECT sql FROM sqlite_master WHERE name='uq_category_parent_name'"
                ).scalar_one()
                assert "coalesce(parent_id, 0)" in index.lower() and "COLLATE NOCASE" in index
                assert conn.exec_driver_sql("SELECT last_four FROM account").scalar_one() is None
                assert "source_balance" in inspect(conn).get_table_names()
                assert conn.exec_driver_sql(
                    "SELECT id FROM category ORDER BY id"
                ).scalars().all() == [
                    1,
                    3,
                    5,
                    6,
                ]
                assert conn.exec_driver_sql(
                    "SELECT parent_ref, category_id FROM source_category"
                    " WHERE source_ref='supplies'"
                ).one() == (None, 6)
                assert not conn.exec_driver_sql(
                    "SELECT 1 FROM source_category WHERE category_id=5"
                ).all()
                assert conn.exec_driver_sql(
                    "SELECT DISTINCT category_set_by_user FROM source_category"
                ).scalars().all() == [0]
                assert conn.exec_driver_sql(
                    "SELECT source, name, tag_id FROM source_tag"
                ).one() == ("quicken", "Vacation", 1)
                assert (
                    conn.exec_driver_sql(
                        "SELECT edited_fields FROM activity WHERE id=1"
                    ).scalar_one()
                    == '["tags"]'
                )
                assert conn.exec_driver_sql("PRAGMA foreign_key_check").all() == []
            response = client.get("/api/imports/1")
            assert response.status_code == 200 and response.json()["undoable"] is False
            with engine.begin() as conn:
                cfg.attributes["connection"] = conn
                conn.exec_driver_sql("UPDATE import_run SET undoable = 1")
                command.downgrade(cfg, "0010")
                assert "last_four" not in {
                    col["name"] for col in inspect(conn).get_columns("account")
                }
                assert {"source_category", "source_tag", "source_balance"}.isdisjoint(
                    inspect(conn).get_table_names()
                )
                assert conn.exec_driver_sql(
                    "SELECT source, source_ref FROM category WHERE id=5"
                ).one() == ("duckets", None)
                assert (
                    conn.exec_driver_sql(
                        "SELECT origin FROM activity_tag WHERE activity_id=2"
                    ).scalar_one()
                    == "duckets"
                )
                assert conn.exec_driver_sql("PRAGMA foreign_key_check").all() == []
            response = client.get("/api/imports/1")
            assert response.status_code == 200 and response.json()["undoable"] is False
    finally:
        engine.dispose()


def _shown_taxonomy(conn):
    categories = {
        id_: (name.casefold(), parent)
        for id_, name, parent in conn.exec_driver_sql("SELECT id, name, parent_id FROM category")
    }

    def path(id_):
        names = []
        while id_ is not None:
            name, id_ = categories[id_]
            names.append(name)
        return tuple(reversed(names))

    return (
        [
            (activity, sequence, path(category))
            for activity, sequence, category in conn.exec_driver_sql(
                "SELECT activity_id, sequence, category_id FROM activity_line"
                " ORDER BY activity_id, sequence"
            )
        ],
        set(
            conn.exec_driver_sql(
                "SELECT activity_id, name FROM activity_tag JOIN tag ON tag.id=activity_tag.tag_id"
            ).all()
        ),
    )


def test_migration_keeps_shown_names(settings):
    from alembic import command

    from duckets.db import make_engine
    from duckets.db.engine import alembic_config

    engine, cfg = make_engine(settings), alembic_config()
    try:
        with engine.begin() as conn:
            cfg.attributes["connection"] = conn
            command.upgrade(cfg, "0009")
            _migration_0011_seed(conn)
            command.upgrade(cfg, "0010")
            expected = _shown_taxonomy(conn)
            command.upgrade(cfg, "0011")
            assert _shown_taxonomy(conn) == expected
            assert (
                conn.exec_driver_sql(
                    "SELECT category_id FROM source_category WHERE source_ref = 'groceries-alt'"
                ).scalar_one()
                == 3
            )
            command.downgrade(cfg, "0010")
            assert _shown_taxonomy(conn) == expected
            assert (
                conn.exec_driver_sql(
                    "SELECT count(*) FROM category WHERE source='quicken'"
                ).scalar_one()
                == 5
            )
    finally:
        engine.dispose()
