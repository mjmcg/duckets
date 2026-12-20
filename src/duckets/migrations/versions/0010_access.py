"""Household memberships, trusted Admins and invites.

Revision ID: 0010
Revises: 0009
"""

import sqlalchemy as sa
from alembic import op

revision = "0010"
down_revision = "0009"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "membership",
        sa.Column("user_id", sa.String(16), primary_key=True),
        sa.Column("role", sa.String(16), nullable=False),
        sa.Column("viewer_until", sa.Date(), nullable=True),
        sa.Column("created_at", sa.String(32), nullable=False),
        sa.CheckConstraint(
            "length(user_id) = 16 AND user_id NOT GLOB '*[^0-9a-f]*'",
            name="user_id",
        ),
        sa.CheckConstraint("role IN ('owner', 'member', 'view_only')", name="role"),
    )
    op.create_table(
        "install_admin",
        sa.Column("user_id", sa.String(16), primary_key=True),
        sa.Column("added_at", sa.String(32), nullable=False),
        sa.CheckConstraint(
            "length(user_id) = 16 AND user_id NOT GLOB '*[^0-9a-f]*'",
            name="user_id",
        ),
    )
    op.create_table(
        "invite",
        sa.Column("id", sa.String(16), primary_key=True),
        sa.Column("code_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("email_key", sa.String(254), nullable=False),
        sa.Column("role", sa.String(16), nullable=False),
        sa.Column("viewer_until", sa.Date(), nullable=True),
        sa.Column("created_by", sa.String(16), nullable=False),
        sa.Column("expires_at", sa.String(32), nullable=False),
        sa.Column("used_at", sa.String(32), nullable=True),
        sa.CheckConstraint(
            "length(id) = 16 AND id NOT GLOB '*[^0-9a-f]*'",
            name="id",
        ),
        sa.CheckConstraint("role IN ('owner', 'member', 'view_only')", name="role"),
        sa.CheckConstraint("length(code_hash) = 64", name="code_hash"),
    )


def downgrade() -> None:
    op.drop_table("invite")
    op.drop_table("install_admin")
    op.drop_table("membership")
