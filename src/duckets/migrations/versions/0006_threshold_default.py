"""Employer concentration threshold defaults to 10%.

Revision ID: 0006
Revises: 0005
"""

import sqlalchemy as sa
from alembic import op

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None


def _set_default(old: str, new: str) -> None:
    with op.batch_alter_table("household") as batch:
        batch.alter_column("concentration_threshold", server_default=sa.text(f"'{new}'"))
    op.execute(
        sa.text(
            "UPDATE household SET concentration_threshold = :new "
            "WHERE concentration_threshold = :old"
        ).bindparams(new=new, old=old)
    )


def upgrade() -> None:
    _set_default("0.15", "0.10")


def downgrade() -> None:
    _set_default("0.10", "0.15")
