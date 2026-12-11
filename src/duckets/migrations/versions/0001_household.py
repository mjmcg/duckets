"""Household core: people, institutions, buckets, accounts, owners and sources.

Revision ID: 0001
Revises:
"""

import sqlalchemy as sa
from alembic import op

from duckets.db.types import Money, Quantity, UtcDateTime

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None

BUCKETS = [
    ("taxable", "Taxable", 1, False),
    ("tax_deferred", "Tax-deferred", 2, False),
    ("tax_free", "Tax-free", 3, False),
    ("employer", "Employer equity & deferred comp", 4, False),
    ("real_estate", "Real estate & other", 5, False),
    ("liabilities", "Liabilities", 6, True),
]


def _provenance():
    return [
        sa.Column("source", sa.String(32), nullable=False),
        sa.Column("source_ref", sa.String(128)),
        sa.Column("source_note", sa.String),
        sa.Column("as_of", sa.Date),
        sa.Column("last_checked", sa.Date),
    ]


def upgrade() -> None:
    household = op.create_table(
        "household",
        sa.Column("id", sa.Integer, nullable=False),
        sa.Column("name", sa.String(200), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_household")),
    )
    bucket = op.create_table(
        "bucket",
        sa.Column("id", sa.Integer, nullable=False),
        sa.Column("key", sa.String(32), nullable=False),
        sa.Column("label", sa.String(100), nullable=False),
        sa.Column("sort_order", sa.Integer, nullable=False),
        sa.Column("is_liability", sa.Boolean, nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_bucket")),
        sa.UniqueConstraint("key", name=op.f("uq_bucket_key")),
    )
    op.create_table(
        "institution",
        sa.Column("id", sa.Integer, nullable=False),
        sa.Column("name", sa.String(200), nullable=False),
        *_provenance(),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_institution")),
        sa.UniqueConstraint("source", "source_ref", name=op.f("uq_institution_source_source_ref")),
    )
    op.create_table(
        "person",
        sa.Column("id", sa.Integer, nullable=False),
        sa.Column("household_id", sa.Integer, nullable=False),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("birth_date", sa.Date, nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_person")),
        sa.ForeignKeyConstraint(
            ["household_id"], ["household.id"], name=op.f("fk_person_household_id_household")
        ),
    )
    op.create_table(
        "account",
        sa.Column("id", sa.Integer, nullable=False),
        sa.Column("institution_id", sa.Integer),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("account_type", sa.String(32), nullable=False),
        sa.Column("cost_basis_method", sa.String(32)),
        sa.Column("is_closed", sa.Boolean, nullable=False),
        sa.Column("is_included", sa.Boolean, nullable=False),
        sa.Column("tracking_mode", sa.String(16), nullable=False),
        sa.Column("notes", sa.String),
        *_provenance(),
        sa.Column("created_at", UtcDateTime, nullable=False),
        sa.Column("updated_at", UtcDateTime, nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_account")),
        sa.UniqueConstraint("source", "source_ref", name=op.f("uq_account_source_source_ref")),
        sa.CheckConstraint(
            "tracking_mode IN ('transactions', 'holdings')", name=op.f("ck_account_tracking_mode")
        ),
        sa.ForeignKeyConstraint(
            ["institution_id"],
            ["institution.id"],
            name=op.f("fk_account_institution_id_institution"),
        ),
    )
    op.create_table(
        "account_owner",
        sa.Column("account_id", sa.Integer, nullable=False),
        sa.Column("person_id", sa.Integer, nullable=False),
        sa.Column("share", Quantity, nullable=False),
        sa.PrimaryKeyConstraint("account_id", "person_id", name=op.f("pk_account_owner")),
        sa.ForeignKeyConstraint(
            ["account_id"], ["account.id"], name=op.f("fk_account_owner_account_id_account")
        ),
        sa.ForeignKeyConstraint(
            ["person_id"], ["person.id"], name=op.f("fk_account_owner_person_id_person")
        ),
    )
    op.create_table(
        "account_source",
        sa.Column("id", sa.Integer, nullable=False),
        sa.Column("account_id", sa.Integer, nullable=False),
        sa.Column("bucket_id", sa.Integer, nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("balance", Money),
        *_provenance(),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_account_source")),
        sa.UniqueConstraint(
            "source", "source_ref", name=op.f("uq_account_source_source_source_ref")
        ),
        sa.CheckConstraint(
            "kind IN ('whole', 'pre_tax', 'roth', 'after_tax')", name=op.f("ck_account_source_kind")
        ),
        sa.ForeignKeyConstraint(
            ["account_id"], ["account.id"], name=op.f("fk_account_source_account_id_account")
        ),
        sa.ForeignKeyConstraint(
            ["bucket_id"], ["bucket.id"], name=op.f("fk_account_source_bucket_id_bucket")
        ),
    )
    op.bulk_insert(household, [{"id": 1, "name": "Our household"}])
    op.bulk_insert(
        bucket,
        [
            {"key": k, "label": lbl, "sort_order": o, "is_liability": li}
            for k, lbl, o, li in BUCKETS
        ],
    )


def downgrade() -> None:
    for table in (
        "account_source",
        "account_owner",
        "account",
        "person",
        "institution",
        "bucket",
        "household",
    ):
        op.drop_table(table)
