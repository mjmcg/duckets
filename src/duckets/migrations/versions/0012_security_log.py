"""The household's security log.

Revision ID: 0012
Revises: 0011
"""

import sqlalchemy as sa
from alembic import op

revision = "0012"
down_revision = "0011"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # No foreign keys: a row outlives the person it names.
    op.create_table(
        "security_event",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("at", sa.String(32), nullable=False),
        sa.Column("actor_kind", sa.String(16), nullable=False),
        sa.Column("actor_id", sa.String(16), nullable=True),
        sa.Column("actor_name", sa.String(100), nullable=True),
        sa.Column("session_id", sa.String(16), nullable=True),
        sa.Column("device", sa.String(100), nullable=True),
        sa.Column("action", sa.String(32), nullable=False),
        sa.Column("subject_id", sa.String(16), nullable=True),
        sa.Column("subject_name", sa.String(100), nullable=True),
        sa.Column("detail", sa.String(32), nullable=True),
        sa.CheckConstraint("actor_kind IN ('user', 'maintenance')", name="actor_kind"),
    )


def downgrade() -> None:
    op.drop_table("security_event")
