"""Count an account's wrong passwords and codes, across restarts.

Revision ID: i0006
Revises: i0005
"""

import sqlalchemy as sa
from alembic import op

revision = "i0006"
down_revision = "i0005"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Not a batch: rebuilding `user` can delete the sessions that point to it.
    op.add_column(
        "user",
        sa.Column(
            "wrong_tries",
            sa.Integer(),
            sa.CheckConstraint(
                "typeof(wrong_tries) = 'integer' AND wrong_tries >= 0", name="wrong_tries"
            ),
            nullable=False,
            server_default=sa.text("0"),
        ),
    )


def downgrade() -> None:
    op.drop_column("user", "wrong_tries")
