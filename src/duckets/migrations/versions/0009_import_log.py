"""Store the row changes made by an import.

Revision ID: 0009
Revises: 0008
"""

import sqlalchemy as sa
from alembic import op

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("import_run") as batch:
        batch.drop_constraint(op.f("ck_import_run_status"), type_="check")
        batch.create_check_constraint(
            op.f("ck_import_run_status"), "status IN ('running', 'ok', 'failed', 'undone')"
        )
        batch.add_column(
            sa.Column("undoable", sa.Boolean, nullable=False, server_default=sa.false())
        )
    op.create_table(
        "import_change",
        sa.Column("id", sa.Integer, nullable=False),
        sa.Column("import_run_id", sa.Integer, nullable=False),
        sa.Column("table", sa.String(64), nullable=False),
        sa.Column("row_key", sa.Text, nullable=False),
        sa.Column("action", sa.String(16), nullable=False),
        sa.Column("before", sa.Text),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_import_change")),
        sa.ForeignKeyConstraint(
            ["import_run_id"],
            ["import_run.id"],
            name=op.f("fk_import_change_import_run_id_import_run"),
        ),
        sa.CheckConstraint(
            "action IN ('add', 'change', 'remove')", name=op.f("ck_import_change_action")
        ),
    )
    op.create_index("ix_import_change_table_row_key", "import_change", ["table", "row_key"])
    op.create_index("ix_import_change_import_run_id", "import_change", ["import_run_id"])


def downgrade() -> None:
    op.drop_table("import_change")
    op.execute("UPDATE import_run SET status = 'ok' WHERE status = 'undone'")
    with op.batch_alter_table("import_run") as batch:
        batch.drop_constraint(op.f("ck_import_run_status"), type_="check")
        batch.create_check_constraint(
            op.f("ck_import_run_status"), "status IN ('running', 'ok', 'failed')"
        )
        batch.drop_column("undoable")
