"""Remove the unused passkey secret-key (PRF) columns.

Revision ID: i0004
Revises: i0003
"""

import sqlalchemy as sa
from alembic import op

revision = "i0004"
down_revision = "i0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("passkey") as batch:
        batch.drop_constraint("prf", type_="check")
        batch.drop_constraint("prf_salt", type_="check")
        batch.drop_column("prf")
        batch.drop_column("prf_salt")


def downgrade() -> None:
    with op.batch_alter_table("passkey") as batch:
        batch.add_column(
            sa.Column("prf", sa.Boolean(), nullable=False, server_default=sa.text("0"))
        )
        batch.add_column(
            sa.Column(
                "prf_salt",
                sa.LargeBinary(32),
                nullable=False,
                server_default=sa.text("(zeroblob(32))"),
            )
        )
        batch.create_check_constraint("prf", "prf IN (0, 1)")
        batch.create_check_constraint("prf_salt", "length(prf_salt) = 32")
