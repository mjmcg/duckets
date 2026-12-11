"""Securities, prices, activities, lots, holding snapshots and import runs.

Revision ID: 0002
Revises: 0001
"""

import sqlalchemy as sa
from alembic import op

from duckets.db.types import Money, Quantity, UtcDateTime

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def _provenance():
    return [
        sa.Column("source", sa.String(32), nullable=False),
        sa.Column("source_ref", sa.String(128)),
        sa.Column("source_note", sa.String),
        sa.Column("as_of", sa.Date),
        sa.Column("last_checked", sa.Date),
    ]


def _fk(table, column, target):
    return sa.ForeignKeyConstraint(
        [column], [f"{target}.id"], name=op.f(f"fk_{table}_{column}_{target}")
    )


def upgrade() -> None:
    op.create_table(
        "security",
        sa.Column("id", sa.Integer, nullable=False),
        sa.Column("symbol", sa.String(32)),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("security_type", sa.String(16), nullable=False),
        sa.Column("currency", sa.String(3), nullable=False),
        *_provenance(),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_security")),
        sa.UniqueConstraint("source", "source_ref", name=op.f("uq_security_source_source_ref")),
        sa.CheckConstraint(
            "security_type IN ('stock', 'etf', 'mutual_fund', 'bond', 'cash', "
            "'collective_fund', 'other')",
            name=op.f("ck_security_security_type"),
        ),
    )
    op.create_table(
        "price",
        sa.Column("id", sa.Integer, nullable=False),
        sa.Column("security_id", sa.Integer, nullable=False),
        sa.Column("date", sa.Date, nullable=False),
        sa.Column("close", Money, nullable=False),
        sa.Column("provider", sa.String(32), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_price")),
        sa.UniqueConstraint(
            "security_id", "date", "provider", name=op.f("uq_price_security_id_date_provider")
        ),
        _fk("price", "security_id", "security"),
    )
    op.create_table(
        "activity",
        sa.Column("id", sa.Integer, nullable=False),
        sa.Column("account_id", sa.Integer, nullable=False),
        sa.Column("security_id", sa.Integer),
        sa.Column("date", sa.Date, nullable=False),
        sa.Column("activity_type", sa.String(16), nullable=False),
        sa.Column("quantity", Quantity),
        sa.Column("amount", Money),
        sa.Column("fee", Money),
        sa.Column("transfer_pair_id", sa.Integer),
        sa.Column("memo", sa.String),
        *_provenance(),
        sa.Column("created_at", UtcDateTime, nullable=False),
        sa.Column("updated_at", UtcDateTime, nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_activity")),
        sa.UniqueConstraint("source", "source_ref", name=op.f("uq_activity_source_source_ref")),
        sa.CheckConstraint(
            "activity_type IN ('buy', 'sell', 'dividend', 'reinvest', 'interest', 'deposit', "
            "'withdrawal', 'transfer_in', 'transfer_out', 'split', 'fee', 'tax', 'add_shares', "
            "'remove_shares', 'other')",
            name=op.f("ck_activity_activity_type"),
        ),
        _fk("activity", "account_id", "account"),
        _fk("activity", "security_id", "security"),
        _fk("activity", "transfer_pair_id", "activity"),
    )
    op.create_table(
        "lot",
        sa.Column("id", sa.Integer, nullable=False),
        sa.Column("account_id", sa.Integer, nullable=False),
        sa.Column("security_id", sa.Integer, nullable=False),
        sa.Column("origin", sa.String(16), nullable=False),
        sa.Column("acquired", sa.Date, nullable=False),
        sa.Column("quantity", Quantity, nullable=False),
        sa.Column("cost_basis", Money, nullable=False),
        sa.Column("open_quantity", Quantity, nullable=False),
        *_provenance(),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_lot")),
        sa.UniqueConstraint("source", "source_ref", name=op.f("uq_lot_source_source_ref")),
        sa.CheckConstraint(
            "origin IN ('quicken', 'snapshot', 'engine')", name=op.f("ck_lot_origin")
        ),
        _fk("lot", "account_id", "account"),
        _fk("lot", "security_id", "security"),
    )
    op.create_table(
        "holding_snapshot",
        sa.Column("id", sa.Integer, nullable=False),
        sa.Column("account_id", sa.Integer, nullable=False),
        sa.Column("security_id", sa.Integer),
        sa.Column("date", sa.Date, nullable=False),
        sa.Column("quantity", Quantity, nullable=False),
        sa.Column("cost_basis", Money),
        sa.Column("market_value", Money),
        sa.Column("origin", sa.String(16), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_holding_snapshot")),
        sa.CheckConstraint(
            "origin IN ('quicken', 'snapshot', 'engine')", name=op.f("ck_holding_snapshot_origin")
        ),
        _fk("holding_snapshot", "account_id", "account"),
        _fk("holding_snapshot", "security_id", "security"),
    )
    op.create_index(
        "uq_holding_snapshot_key",
        "holding_snapshot",
        ["account_id", sa.text("coalesce(security_id, 0)"), "date", "origin"],
        unique=True,
    )
    op.create_table(
        "import_run",
        sa.Column("id", sa.Integer, nullable=False),
        sa.Column("source", sa.String(32), nullable=False),
        sa.Column("started_at", UtcDateTime, nullable=False),
        sa.Column("finished_at", UtcDateTime),
        sa.Column("file_label", sa.String(200)),
        sa.Column("added", sa.Integer, nullable=False),
        sa.Column("changed", sa.Integer, nullable=False),
        sa.Column("removed", sa.Integer, nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("summary", sa.String),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_import_run")),
        sa.CheckConstraint(
            "status IN ('running', 'ok', 'failed')", name=op.f("ck_import_run_status")
        ),
    )


def downgrade() -> None:
    op.drop_table("import_run")
    op.drop_index("uq_holding_snapshot_key", table_name="holding_snapshot")
    for table in ("holding_snapshot", "lot", "activity", "price", "security"):
        op.drop_table(table)
