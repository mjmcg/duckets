"""Account access text, planned retirement and employer concentration threshold.

Revision ID: 0005
Revises: 0004
"""

import sqlalchemy as sa
from alembic import op

from duckets.db.types import Quantity

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("account", sa.Column("access_rule", sa.String, nullable=True))
    op.add_column("person", sa.Column("planned_retirement", sa.Date, nullable=True))
    op.add_column(
        "household",
        sa.Column(
            "concentration_threshold", Quantity, nullable=False, server_default=sa.text("'0.15'")
        ),
    )


def downgrade() -> None:
    op.drop_column("household", "concentration_threshold")
    op.drop_column("person", "planned_retirement")
    op.drop_column("account", "access_rule")
