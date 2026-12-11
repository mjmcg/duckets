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


def test_models_match_migrations(engine):
    with engine.connect() as conn:
        diffs = compare_metadata(MigrationContext.configure(conn), Base.metadata)
    assert diffs == []


def test_foreign_keys_enforced(engine):
    with engine.connect() as conn:
        assert conn.exec_driver_sql("PRAGMA foreign_keys").scalar() == 1
