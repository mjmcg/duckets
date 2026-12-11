import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import select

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
