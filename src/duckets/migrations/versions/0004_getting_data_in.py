"""Records for imports, engine results and reconciliation.

Revision ID: 0004
Revises: 0003
"""

import sqlalchemy as sa
from alembic import op

from duckets.db.types import Money, Quantity, UtcDateTime

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None

_LEGACY_ACTIVITY_TYPES = (
    "'buy', 'sell', 'dividend', 'reinvest', 'interest', 'deposit', 'withdrawal', "
    "'transfer_in', 'transfer_out', 'split', 'fee', 'tax', 'add_shares', 'remove_shares', 'other'"
)
_NEW_ACTIVITY_TYPES = "'return_of_capital', 'capital_gain', 'short_sell', 'buy_to_cover'"


def _pk(table):
    return sa.PrimaryKeyConstraint("id", name=op.f(f"pk_{table}"))


def _fk(table, column, target):
    return sa.ForeignKeyConstraint(
        [column], [f"{target}.id"], name=op.f(f"fk_{table}_{column}_{target}")
    )


def upgrade() -> None:
    with op.batch_alter_table("activity") as batch:
        batch.drop_constraint(op.f("ck_activity_activity_type"), type_="check")
        batch.alter_column(
            "activity_type",
            existing_type=sa.String(16),
            type_=sa.String(24),
            existing_nullable=False,
        )
        batch.create_check_constraint(
            op.f("ck_activity_activity_type"),
            f"activity_type IN ({_LEGACY_ACTIVITY_TYPES}, {_NEW_ACTIVITY_TYPES})",
        )
        batch.add_column(sa.Column("subtype", sa.String(24)))
        batch.add_column(sa.Column("unit_price", Money))
        batch.add_column(
            sa.Column("is_placeholder", sa.Boolean, nullable=False, server_default=sa.false())
        )
        batch.add_column(sa.Column("acquired", sa.Date))
    with op.batch_alter_table("account") as batch:
        batch.add_column(
            sa.Column("mapping_confirmed", sa.Boolean, nullable=False, server_default=sa.false())
        )
        batch.add_column(
            sa.Column(
                "opening_mode",
                sa.String(16),
                nullable=False,
                server_default=sa.text("'full_history'"),
            )
        )
        batch.create_check_constraint(
            op.f("ck_account_opening_mode"), "opening_mode IN ('full_history', 'quicken_lots')"
        )
    with op.batch_alter_table("security") as batch:
        batch.add_column(sa.Column("quote_symbol", sa.String(32)))
        batch.add_column(sa.Column("cusip", sa.String(12)))
    with op.batch_alter_table("price") as batch:
        batch.add_column(sa.Column("fetched_at", UtcDateTime))

    op.create_table(
        "lot_assignment",
        sa.Column("id", sa.Integer, nullable=False),
        sa.Column("activity_id", sa.Integer, nullable=False),
        sa.Column("lot_activity_id", sa.Integer, nullable=False),
        sa.Column("quantity", Quantity, nullable=False),
        _pk("lot_assignment"),
        _fk("lot_assignment", "activity_id", "activity"),
        _fk("lot_assignment", "lot_activity_id", "activity"),
        sa.UniqueConstraint(
            "activity_id",
            "lot_activity_id",
            name=op.f("uq_lot_assignment_activity_id_lot_activity_id"),
        ),
    )
    op.create_table(
        "position_method",
        sa.Column("account_id", sa.Integer, nullable=False),
        sa.Column("security_id", sa.Integer, nullable=False),
        sa.Column("method", sa.String(24), nullable=False),
        sa.PrimaryKeyConstraint("account_id", "security_id", name=op.f("pk_position_method")),
        _fk("position_method", "account_id", "account"),
        _fk("position_method", "security_id", "security"),
    )
    op.create_table(
        "engine_run",
        sa.Column("id", sa.Integer, nullable=False),
        sa.Column("started_at", UtcDateTime, nullable=False),
        sa.Column("finished_at", UtcDateTime),
        sa.Column("as_of", sa.Date, nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("import_run_id", sa.Integer),
        sa.Column("summary", sa.Text),
        _pk("engine_run"),
        _fk("engine_run", "import_run_id", "import_run"),
        sa.CheckConstraint(
            "status IN ('running', 'ok', 'failed')", name=op.f("ck_engine_run_status")
        ),
    )
    op.create_table(
        "account_valuation",
        sa.Column("id", sa.Integer, nullable=False),
        sa.Column("engine_run_id", sa.Integer, nullable=False),
        sa.Column("account_id", sa.Integer, nullable=False),
        sa.Column("date", sa.Date, nullable=False),
        sa.Column("cash", Money, nullable=False),
        sa.Column("market_value", Money, nullable=False),
        sa.Column("cost_basis", Money, nullable=False),
        sa.Column("status", sa.String(24), nullable=False),
        _pk("account_valuation"),
        _fk("account_valuation", "engine_run_id", "engine_run"),
        _fk("account_valuation", "account_id", "account"),
        sa.UniqueConstraint(
            "engine_run_id",
            "account_id",
            "date",
            name=op.f("uq_account_valuation_engine_run_id_account_id_date"),
        ),
    )
    op.create_table(
        "engine_diagnostic",
        sa.Column("id", sa.Integer, nullable=False),
        sa.Column("engine_run_id", sa.Integer, nullable=False),
        sa.Column("code", sa.String(48), nullable=False),
        sa.Column("account_id", sa.Integer),
        sa.Column("subject", sa.String(64)),
        sa.Column("message", sa.Text, nullable=False),
        _pk("engine_diagnostic"),
        _fk("engine_diagnostic", "engine_run_id", "engine_run"),
        _fk("engine_diagnostic", "account_id", "account"),
    )
    op.create_table(
        "reconciliation_row",
        sa.Column("id", sa.Integer, nullable=False),
        sa.Column("engine_run_id", sa.Integer, nullable=False),
        sa.Column("account_id", sa.Integer, nullable=False),
        sa.Column("security_id", sa.Integer),
        sa.Column("quicken_units", Quantity),
        sa.Column("engine_units", Quantity),
        sa.Column("quicken_cost", Money),
        sa.Column("engine_cost", Money),
        sa.Column("status", sa.String(24), nullable=False),
        _pk("reconciliation_row"),
        _fk("reconciliation_row", "engine_run_id", "engine_run"),
        _fk("reconciliation_row", "account_id", "account"),
        _fk("reconciliation_row", "security_id", "security"),
        sa.CheckConstraint(
            "status IN ('match', 'units_differ', 'cost_differ', 'only_in_quicken', "
            "'only_in_engine')",
            name=op.f("ck_reconciliation_row_status"),
        ),
    )


def downgrade() -> None:
    for table in (
        "reconciliation_row",
        "engine_diagnostic",
        "account_valuation",
        "engine_run",
        "position_method",
        "lot_assignment",
    ):
        op.drop_table(table)
    with op.batch_alter_table("price") as batch:
        batch.drop_column("fetched_at")
    with op.batch_alter_table("security") as batch:
        batch.drop_column("cusip")
        batch.drop_column("quote_symbol")
    with op.batch_alter_table("account") as batch:
        batch.drop_constraint(op.f("ck_account_opening_mode"), type_="check")
        batch.drop_column("opening_mode")
        batch.drop_column("mapping_confirmed")
    with op.batch_alter_table("activity") as batch:
        batch.drop_column("acquired")
        batch.drop_column("is_placeholder")
        batch.drop_column("unit_price")
        batch.drop_column("subtype")
        batch.drop_constraint(op.f("ck_activity_activity_type"), type_="check")
        batch.alter_column(
            "activity_type",
            existing_type=sa.String(24),
            type_=sa.String(16),
            existing_nullable=False,
        )
        batch.create_check_constraint(
            op.f("ck_activity_activity_type"), f"activity_type IN ({_LEGACY_ACTIVITY_TYPES})"
        )
