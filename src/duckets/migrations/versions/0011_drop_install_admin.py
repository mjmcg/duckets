"""Drop each household's own list of trusted Admins.

Revision ID: 0011
Revises: 0010
"""

import sqlalchemy as sa
from alembic import op

revision = "0011"
down_revision = "0010"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.drop_table("install_admin")


def downgrade() -> None:
    op.create_table(
        "install_admin",
        sa.Column("user_id", sa.String(16), primary_key=True),
        sa.Column("added_at", sa.String(32), nullable=False),
        sa.CheckConstraint(
            "length(user_id) = 16 AND user_id NOT GLOB '*[^0-9a-f]*'",
            name="user_id",
        ),
    )
