"""Remove the obsolete passkey active flag.

Revision ID: i0003
Revises: i0002
"""

import sqlalchemy as sa
from alembic import op

revision = "i0003"
down_revision = "i0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("DELETE FROM passkey WHERE active = 0")
    with op.batch_alter_table("passkey") as batch:
        batch.drop_constraint("active", type_="check")
        batch.drop_column("active")


def downgrade() -> None:
    with op.batch_alter_table("passkey") as batch:
        batch.add_column(
            sa.Column(
                "active",
                sa.Boolean(),
                nullable=False,
                server_default=sa.true(),
            )
        )
        batch.create_check_constraint("active", "active IN (0, 1)")
