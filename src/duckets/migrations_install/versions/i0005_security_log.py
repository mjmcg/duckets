"""The install's security log.

Revision ID: i0005
Revises: i0004
"""

import sqlalchemy as sa
from alembic import op

revision = "i0005"
down_revision = "i0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # No foreign keys: a row outlives the account it names.
    op.create_table(
        "security_event",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("at", sa.String(32), nullable=False),
        sa.Column("actor_kind", sa.String(16), nullable=False),
        sa.Column("actor_id", sa.String(16), nullable=True),
        sa.Column("actor_email", sa.String(254), nullable=True),
        sa.Column("session_id", sa.String(16), nullable=True),
        sa.Column("device", sa.String(100), nullable=True),
        sa.Column("address", sa.String(64), nullable=True),
        sa.Column("action", sa.String(32), nullable=False),
        sa.Column("outcome", sa.String(16), nullable=False),
        sa.Column("subject_id", sa.String(16), nullable=True),
        sa.Column("subject_email", sa.String(254), nullable=True),
        sa.Column("detail", sa.String(32), nullable=True),
        sa.CheckConstraint("actor_kind IN ('user', 'maintenance')", name="actor_kind"),
        sa.CheckConstraint("outcome IN ('ok', 'refused')", name="outcome"),
    )
    op.create_index("ix_security_event_outcome", "security_event", ["outcome", "action", "at"])


def downgrade() -> None:
    op.drop_table("security_event")
