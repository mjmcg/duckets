"""How many backups are kept, and what's known about them.

Revision ID: i0007
Revises: i0006
"""

import sqlalchemy as sa
from alembic import op

revision = "i0007"
down_revision = "i0006"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "backup_state",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("keep_daily", sa.Integer(), nullable=False, server_default=sa.text("7")),
        sa.Column("keep_weekly", sa.Integer(), nullable=False, server_default=sa.text("3")),
        sa.Column("last_folder", sa.Text(), nullable=True),
        sa.Column("bad", sa.Text(), nullable=False, server_default=sa.text("'{}'")),
        sa.CheckConstraint("id = 1", name="one_row"),
        sa.CheckConstraint(
            "typeof(keep_daily) = 'integer' AND keep_daily BETWEEN 1 AND 90", name="keep_daily"
        ),
        sa.CheckConstraint(
            "typeof(keep_weekly) = 'integer' AND keep_weekly BETWEEN 0 AND 52", name="keep_weekly"
        ),
    )
    op.execute("INSERT INTO backup_state (id) VALUES (1)")


def downgrade() -> None:
    op.drop_table("backup_state")
