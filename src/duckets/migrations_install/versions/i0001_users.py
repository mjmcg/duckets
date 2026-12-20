"""Users, household links and browser sessions.

Revision ID: i0001
Revises: none
"""

import sqlalchemy as sa
from alembic import op

revision = "i0001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "user",
        sa.Column("id", sa.String(16), primary_key=True),
        sa.Column("email", sa.String(254), nullable=False, unique=True),
        sa.Column("display_name", sa.String(100), nullable=False),
        sa.Column("password_hash", sa.Text(), nullable=True),
        sa.Column("is_admin", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.String(32), nullable=False),
        sa.Column("updated_at", sa.String(32), nullable=False),
        sa.CheckConstraint(
            "length(id) = 16 AND id NOT GLOB '*[^0-9a-f]*'",
            name="id",
        ),
        sa.CheckConstraint("is_admin IN (0, 1)", name="is_admin"),
    )
    op.create_table(
        "user_household",
        sa.Column("user_id", sa.String(16), nullable=False),
        sa.Column("household_id", sa.String(16), nullable=False),
        sa.ForeignKeyConstraint(["user_id"], ["user.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("user_id", "household_id"),
    )
    op.create_table(
        "session",
        sa.Column("id", sa.String(16), primary_key=True),
        sa.Column("token_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("user_id", sa.String(16), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("device", sa.String(100), nullable=False),
        sa.Column("started_at", sa.String(32), nullable=False),
        sa.Column("last_used_at", sa.String(32), nullable=False),
        sa.Column("confirmed_at", sa.String(32), nullable=True),
        sa.ForeignKeyConstraint(["user_id"], ["user.id"], ondelete="CASCADE"),
        sa.CheckConstraint(
            "length(id) = 16 AND id NOT GLOB '*[^0-9a-f]*'",
            name="id",
        ),
        sa.CheckConstraint("kind = 'browser'", name="kind"),
        sa.CheckConstraint("length(token_hash) = 64", name="token_hash"),
    )


def downgrade() -> None:
    op.drop_table("session")
    op.drop_table("user_household")
    op.drop_table("user")
