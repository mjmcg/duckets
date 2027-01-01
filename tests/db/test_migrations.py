import os
import sqlite3

import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import inspect, select
from sqlalchemy.exc import IntegrityError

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
    assert messages[-1].startswith("0014")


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


@pytest.mark.parametrize("kind", ["plain-in-memory", "passphrase"])
def test_migrate_in_memory_and_to_an_older_version(kind, tmp_path):
    from alembic.script import ScriptDirectory

    from duckets.db.engine import alembic_config, connect_passphrase, engine_on

    connection = (
        sqlite3.connect(":memory:")
        if kind == "plain-in-memory"
        else connect_passphrase(str(tmp_path / "test.sqlite3"), "A-very-uncommon-secret-57391!")
    )
    engine = engine_on(connection)

    def ask(query):
        return connection.execute(query).fetchone()[0]

    for revision, version in (
        (("0013",), "0013"),
        ((), ScriptDirectory.from_config(alembic_config()).get_current_head()),
    ):
        migrate(engine, *revision)
        assert ask("SELECT version_num FROM alembic_version") == version
        assert ask("SELECT count(*) FROM bucket") == len(EXPECTED_ORDER)
    assert ask("PRAGMA temp_store") == 2  # In memory: what's plain must never reach the disk.
    assert ask("PRAGMA foreign_keys") == 1

    with pytest.raises(IntegrityError):  # Errors from either module reach SQLAlchemy's classes.
        with engine.begin() as conn:
            conn.exec_driver_sql("INSERT INTO household (id, name) VALUES (2, 'Example')")
    engine.dispose()
    with pytest.raises(Exception, match="closed"):
        connection.execute("SELECT 1")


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


def test_migrated_accounts_to_check(settings):
    """What 0013 fills, or leaves, shows as "to check" where a person must still decide."""
    from datetime import date

    from alembic import command

    from duckets.db import make_engine
    from duckets.db.engine import alembic_config
    from duckets.services.accounts import list_accounts, update_account

    today = date(2026, 1, 1)
    cfg = alembic_config()
    engine = make_engine(settings.data_dir / "test.sqlite3", os.urandom(32))
    try:
        with engine.begin() as conn:
            cfg.attributes["connection"] = conn
            command.upgrade(cfg, "0012")
            run = conn.exec_driver_sql
            run(
                "INSERT INTO person (id, household_id, name, birth_date) "
                "VALUES (1, 1, 'Alex', '1970-01-01')"
            )
            run(
                "INSERT INTO security (id, name, imported_name, security_type, currency, source) "
                "VALUES (1, 'Example', 'Example', 'stock', 'USD', 'manual')"
            )
            for id_, type_, name, part in (
                (1, "CHECKING", "Cash only", ("taxable", "whole")),
                (2, "CHECKING", "With a stock", ("taxable", "whole")),
                (3, "CHECKING", "Without a part", None),
                (4, "RETIREMENTPLAN", "Type not known", ("tax_deferred", "pre_tax")),
            ):
                run(
                    "INSERT INTO account (id, name, imported_name, account_type, is_closed, "
                    "is_included, tracking_mode, mapping_confirmed, source, created_at, "
                    "updated_at) VALUES (?, ?, ?, ?, 0, 1, 'holdings', 1, 'quicken', "
                    "'2026-01-01', '2026-01-01')",
                    (id_, name, name, type_),
                )
                run("INSERT INTO account_owner VALUES (?, 1, '1')", (id_,))
                if part is not None:
                    run(
                        "INSERT INTO account_source (account_id, bucket_id, kind, source) "
                        "SELECT ?, id, ?, 'quicken' FROM bucket WHERE key = ?",
                        (id_, part[1], part[0]),
                    )
            run(
                "INSERT INTO holding_snapshot (account_id, security_id, date, quantity, origin) "
                "VALUES (1, NULL, '2026-01-01', '1', 'quicken'), "
                "(2, 1, '2026-01-01', '1', 'quicken')"
            )
        migrate(engine)
        with session_factory(engine)() as session:
            rows = list_accounts(session, today)
            assert all(row.mapping_confirmed for row in rows)
            assert [(row.name, row.kind, row.to_check, len(row.sources)) for row in rows] == [
                ("Cash only", "bank", False, 1),
                ("With a stock", "bank", True, 1),
                ("Without a part", "bank", True, 0),
                ("Type not known", None, True, 1),
            ]
            with pytest.raises(ValueError, match=r"^This account holds investments, so"):
                update_account(session, 2, {"confirmed": True}, today)
    finally:
        engine.dispose()


# (type, name, parts at 0012, kind and plan type after 0013)
_ACCOUNTS_0013 = [
    ("CREDITCARD", "Example", ["liabilities whole"], "credit_card", None),
    ("MORTGAGE", "Example", ["liabilities whole"], "mortgage", None),
    ("LOAN", "Example", ["liabilities whole"], "loan", None),
    ("LIABILITY", "Example", ["liabilities whole"], "loan", None),
    ("HOMEEQUITY", "Example", ["liabilities whole"], "loan", None),
    ("ASSET", "Example", ["real_estate whole"], "asset", None),
    ("RETIREMENTIRA", "Example", ["tax_deferred pre_tax"], "retirement", "traditional_ira"),
    ("RETIREMENTROTHIRA", "Example", ["tax_free roth"], "retirement", "roth_ira"),
    ("RETIREMENTSEP", "Example", ["tax_deferred pre_tax"], "retirement", "sep"),
    ("RETIREMENTKEOGH", "Example", ["tax_deferred pre_tax"], "retirement", "keogh"),
    (
        "DEFERREDCOMPRETIREMENT401K",
        "Example split",
        ["tax_deferred pre_tax", "tax_free roth"],
        "retirement",
        "401k",
    ),
    ("DEFERREDCOMPRETIREMENTROTH401K", "Example", ["tax_free roth"], "retirement", "401k"),
    ("DEFERREDCOMPRETIREMENT403B", "Example", ["tax_deferred after_tax"], "retirement", "403b"),
    # A retirement type that doesn't name its plan isn't known, whatever its parts.
    ("RETIREMENTOTHER", "Example", ["tax_deferred pre_tax"], None, None),
    ("RETIREMENTOTHER", "Example without a part", [], None, None),
    ("DEFERREDCOMP", "Example 409A", ["tax_deferred pre_tax"], None, None),
    ("CHECKING", "Example", ["taxable whole"], "bank", None),
    ("savings", "Example lower case", ["taxable whole"], "bank", None),
    ("CASH", "Example without a part", [], "bank", None),
    ("BROKERAGENORMAL", "Example", ["taxable whole"], "brokerage", None),
    # The name is never read.
    ("BROKERAGE", "Example 529", ["taxable whole"], "brokerage", None),
    # The type and a part disagree, so the kind isn't known.
    ("BROKERAGE", "Example, tax changed", ["tax_deferred pre_tax"], None, None),
    ("RETIREMENTIRA", "Example HSA", ["tax_free whole"], None, None),
    ("BROKERAGENORMAL", "Example HSA", ["tax_free whole"], None, None),
    ("RETIREMENTPLAN", "Example, type not known", ["real_estate whole"], None, None),
    (
        "RETIREMENTROTHIRA",
        "Example, one part of two",
        ["tax_free roth", "tax_deferred pre_tax"],
        None,
        None,
    ),
    ("MADEUP", "Example", ["real_estate whole"], None, None),
]


def test_0013_down_and_up_again(settings):
    from alembic import command
    from sqlalchemy.exc import IntegrityError

    from duckets.db import make_engine
    from duckets.db.engine import alembic_config

    engine = make_engine(settings.data_dir / "test.sqlite3", os.urandom(32))
    cfg = alembic_config()

    def fill(run):
        """Every account is joint and has an activity, a lot and a holding; half are confirmed."""
        run(
            "INSERT INTO person (id, household_id, name, birth_date, planned_retirement) VALUES "
            "(1, 1, 'Alex', '1970-01-01', '2030-01-01'), (2, 1, 'Sam', '1972-01-01', NULL)"
        )
        run("INSERT INTO employer (id, name) VALUES (1, 'Example employer')")
        run(
            "INSERT INTO security (id, name, imported_name, security_type, currency, source) "
            "VALUES (1, 'Example', 'Example', 'stock', 'USD', 'manual')"
        )
        buckets = {key: id_ for key, id_ in run("SELECT key, id FROM bucket").all()}
        for id_, (type_, name, parts, _kind, _plan) in enumerate(_ACCOUNTS_0013, 1):
            run(
                "INSERT INTO account (id, name, imported_name, name_set_by_user, account_type, "
                "is_closed, is_included, tracking_mode, opening_mode, mapping_confirmed, "
                "employer_id, notes, access_rule, source, source_ref, created_at, updated_at) "
                "VALUES (?, ?, ?, 1, ?, 0, 1, 'holdings', 'quicken_lots', ?, 1, 'Example note', "
                "'Example rule', 'quicken', ?, '2026-01-01', '2026-01-02')",
                (id_, name, name, type_, id_ % 2, f"ref-{id_}"),
            )
            for part in parts:
                bucket, source_kind = part.split()
                balance = "100.10" if name == "Example split" else None
                run(
                    "INSERT INTO account_source (account_id, bucket_id, kind, balance, source) "
                    "VALUES (?, ?, ?, ?, 'manual')",
                    (id_, buckets[bucket], source_kind, balance),
                )
            for person_id in (1, 2):
                run("INSERT INTO account_owner VALUES (?, ?, '0.5')", (id_, person_id))
            run(
                "INSERT INTO activity (account_id, security_id, date, activity_type, quantity, "
                "amount, source, created_at, updated_at) VALUES (?, 1, '2026-01-01', 'buy', "
                "'1', '10', 'manual', '2026-01-01', '2026-01-01')",
                (id_,),
            )
            run(
                "INSERT INTO lot (account_id, security_id, origin, acquired, quantity, "
                "cost_basis, open_quantity, source) VALUES (?, 1, 'quicken', '2026-01-01', '1', "
                "'10', '1', 'manual')",
                (id_,),
            )
            run(
                "INSERT INTO holding_snapshot (account_id, security_id, date, quantity, origin) "
                "VALUES (?, 1, '2026-01-01', '1', 'quicken')",
                (id_,),
            )

    try:
        with engine.connect() as conn:
            cfg.attributes["connection"] = conn
            run = conn.exec_driver_sql
            driver = conn.connection.driver_connection
            driver.execute("PRAGMA foreign_keys=OFF")
            try:
                with conn.begin():
                    command.upgrade(cfg, "0012")
                    fill(run)
                    columns = {
                        table: ", ".join(f'"{c["name"]}"' for c in inspect(conn).get_columns(table))
                        for table in inspect(conn).get_table_names()
                        if table != "alembic_version"
                    }

                    def stored():
                        return {
                            table: run(f"SELECT {names} FROM {table} ORDER BY 1, 2").all()
                            for table, names in columns.items()
                        }

                    def account_rules():
                        found = inspect(conn)
                        return (
                            {c["name"] for c in found.get_check_constraints("account")},
                            {
                                tuple(k["constrained_columns"])
                                for k in found.get_foreign_keys("account")
                            },
                            {
                                tuple(u["column_names"])
                                for u in found.get_unique_constraints("account")
                            },
                        )

                    before, (checks, keys, uniques) = stored(), account_rules()
                    assert len(before["account"]) == len(_ACCOUNTS_0013)
                    assert len(before["account_owner"]) == 2 * len(_ACCOUNTS_0013)

                    for _ in range(2):
                        command.upgrade(cfg, "0013")
                        filled = run("SELECT kind, plan_type FROM account ORDER BY id").all()
                        assert filled == [(row[3], row[4]) for row in _ACCOUNTS_0013]
                        assert run("SELECT DISTINCT beneficiary_id FROM account").all() == [(None,)]
                        assert run("SELECT is_dependent FROM person").all() == [(0,), (0,)]
                        assert stored() == before
                        assert account_rules() == (
                            checks | {"ck_account_kind", "ck_account_plan_type"},
                            keys | {("beneficiary_id",)},
                            uniques,
                        )
                        for column in ("kind", "plan_type"):
                            with pytest.raises(IntegrityError, match=f"ck_account_{column}"):
                                run(f"UPDATE account SET {column} = 'made_up' WHERE id = 1")
                        with pytest.raises(IntegrityError, match="is_dependent"):
                            run("UPDATE person SET is_dependent = NULL WHERE id = 1")
                        assert run("PRAGMA foreign_key_check").all() == []

                        command.downgrade(cfg, "0012")
                        assert stored() == before
                        assert account_rules() == (checks, keys, uniques)
                        for table, gone in (
                            ("account", {"kind", "plan_type", "beneficiary_id"}),
                            ("person", {"is_dependent"}),
                        ):
                            left = {c["name"] for c in inspect(conn).get_columns(table)}
                            assert gone.isdisjoint(left)
                        assert run("PRAGMA foreign_key_check").all() == []
            finally:
                driver.execute("PRAGMA foreign_keys=ON")
    finally:
        engine.dispose()


def test_0014_down_and_up_again(settings):
    from alembic import command
    from sqlalchemy.exc import IntegrityError

    from duckets.db import make_engine
    from duckets.db.engine import alembic_config

    old_roles = ("owner", "member", "view_only")
    up = {"owner": "editor", "member": "editor", "view_only": "viewer"}
    down = {"editor": "member", "viewer": "view_only"}
    made = "2026-12-20T00:00:00+00:00"
    # (role, last day): a last day on an old Owner or Member is junk, and must still be kept.
    memberships = [(role, day) for role in old_roles for day in (None, "2030-01-01")]
    # Waiting, used and expired.
    times = [("2999-01-01", None), ("2999-01-01", "2026-12-21"), ("2000-01-01", None)]
    invites = [(role, day, *when) for role, day in memberships for when in times]
    engine = make_engine(settings.data_dir / "test.sqlite3", os.urandom(32))
    cfg = alembic_config()
    try:
        with engine.begin() as conn:
            cfg.attributes["connection"] = conn
            run = conn.exec_driver_sql
            command.upgrade(cfg, "0013")
            for number, (role, day) in enumerate(memberships):
                run(
                    "INSERT INTO membership VALUES (?, ?, ?, ?)",
                    (f"{number:016x}", role, day, made),
                )
            for number, (role, day, expires, used) in enumerate(invites):
                run(
                    "INSERT INTO invite VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        *(f"{number:016x}", f"{number:064x}", f"{number}@example.test"),
                        *(role, day, f"{number + 99:016x}", expires, used),
                    ),
                )

            def stored():
                return {
                    table: [
                        dict(row) for row in run(f"SELECT * FROM {table} ORDER BY 1").mappings()
                    ]
                    for table in ("membership", "invite")
                }

            def with_roles(tables, words):
                return {
                    table: [{**row, "role": words[row["role"]]} for row in rows]
                    for table, rows in tables.items()
                }

            def rules():
                """Every column and constraint by name and meaning, without the roles' own check."""
                found = inspect(conn)
                return {
                    table: (
                        [
                            (c["name"], str(c["type"]), c["nullable"], c["default"])
                            for c in found.get_columns(table)
                        ],
                        found.get_pk_constraint(table)["constrained_columns"],
                        {
                            c["name"]: c["sqltext"]
                            for c in found.get_check_constraints(table)
                            if c["name"] != f"ck_{table}_role"
                        },
                        {
                            (u["name"], *u["column_names"])
                            for u in found.get_unique_constraints(table)
                        },
                    )
                    for table in ("membership", "invite")
                }

            def allowed_roles(table):
                allowed = set()
                for word in ("admin", *old_roles, *down):
                    before = run(f"SELECT rowid, role FROM {table} LIMIT 1").one()
                    try:
                        run(f"UPDATE {table} SET role = ? WHERE rowid = ?", (word, before[0]))
                    except IntegrityError as error:
                        assert f"ck_{table}_role" in str(error)
                    else:
                        allowed.add(word)
                        run(f"UPDATE {table} SET role = ? WHERE rowid = ?", before[::-1])
                return allowed

            before, rules_before = stored(), rules()
            assert [len(rows) for rows in before.values()] == [6, 18]

            for _ in range(2):
                command.upgrade(cfg, "0014")
                upgraded = with_roles(before, up)
                assert stored() == upgraded
                assert rules() == rules_before
                for table in upgraded:
                    assert allowed_roles(table) == {"editor", "viewer"}

                command.downgrade(cfg, "0013")
                before = with_roles(upgraded, down)
                assert stored() == before
                assert rules() == rules_before
                for table in before:
                    assert allowed_roles(table) == set(old_roles)
    finally:
        engine.dispose()
