"""Store Quicken payees and splits, and track tag ownership.

Revision ID: 0008
Revises: 0007
"""

import sqlalchemy as sa
from alembic import op

from duckets.db.types import Money

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None


def _fk(table: str, column: str, target: str) -> sa.ForeignKeyConstraint:
    return sa.ForeignKeyConstraint(
        [column], [f"{target}.id"], name=op.f(f"fk_{table}_{column}_{target}")
    )


def upgrade() -> None:
    op.add_column("activity", sa.Column("payee", sa.Text))
    op.create_table(
        "category",
        sa.Column("id", sa.Integer, nullable=False),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("parent_id", sa.Integer),
        sa.Column("source", sa.String(32), nullable=False),
        sa.Column("source_ref", sa.String(128)),
        sa.Column("source_note", sa.String),
        sa.Column("as_of", sa.Date),
        sa.Column("last_checked", sa.Date),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_category")),
        sa.UniqueConstraint("source", "source_ref", name=op.f("uq_category_source_source_ref")),
        _fk("category", "parent_id", "category"),
    )
    op.create_table(
        "activity_line",
        sa.Column("id", sa.Integer, nullable=False),
        sa.Column("activity_id", sa.Integer, nullable=False),
        sa.Column("sequence", sa.Integer, nullable=False),
        sa.Column("category_id", sa.Integer),
        sa.Column("amount", Money),
        sa.Column("is_transfer", sa.Boolean, nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_activity_line")),
        sa.UniqueConstraint(
            "activity_id", "sequence", name=op.f("uq_activity_line_activity_id_sequence")
        ),
        _fk("activity_line", "activity_id", "activity"),
        _fk("activity_line", "category_id", "category"),
    )
    op.create_table(
        "tag",
        sa.Column("id", sa.Integer, nullable=False),
        sa.Column("name", sa.String(100, collation="NOCASE"), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_tag")),
        sa.UniqueConstraint("name", name=op.f("uq_tag_name")),
    )
    op.create_table(
        "activity_tag",
        sa.Column("activity_id", sa.Integer, nullable=False),
        sa.Column("tag_id", sa.Integer, nullable=False),
        sa.Column("origin", sa.String(16), nullable=False),
        sa.PrimaryKeyConstraint("activity_id", "tag_id", "origin", name=op.f("pk_activity_tag")),
        sa.CheckConstraint("origin IN ('quicken', 'duckets')", name=op.f("ck_activity_tag_origin")),
        _fk("activity_tag", "activity_id", "activity"),
        _fk("activity_tag", "tag_id", "tag"),
    )


def downgrade() -> None:
    for table in ("activity_tag", "tag", "activity_line", "category"):
        op.drop_table(table)
    op.drop_column("activity", "payee")
