"""One-time sign-in resets and Duckets Admin invites.

Revision ID: i0001a
Revises: i0001
"""

import sqlalchemy as sa
from alembic import op

revision = "i0001a"
down_revision = "i0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "reset_token",
        sa.Column("id", sa.String(16), primary_key=True),
        sa.Column("user_id", sa.String(16), nullable=False),
        sa.Column("created_by", sa.String(16), nullable=False),
        sa.Column("token_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("expires_at", sa.String(32), nullable=False),
        sa.Column("used_at", sa.String(32), nullable=True),
        sa.ForeignKeyConstraint(["user_id"], ["user.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["created_by"], ["user.id"], ondelete="CASCADE"),
        sa.CheckConstraint(
            "length(id) = 16 AND id NOT GLOB '*[^0-9a-f]*'",
            name="id",
        ),
        sa.CheckConstraint("length(token_hash) = 64", name="token_hash"),
    )
    op.create_table(
        "admin_invite",
        sa.Column("id", sa.String(16), primary_key=True),
        sa.Column("code_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("email_key", sa.String(254), nullable=False),
        sa.Column("created_by", sa.String(16), nullable=False),
        sa.Column("expires_at", sa.String(32), nullable=False),
        sa.Column("used_at", sa.String(32), nullable=True),
        sa.ForeignKeyConstraint(["created_by"], ["user.id"], ondelete="CASCADE"),
        sa.CheckConstraint(
            "length(id) = 16 AND id NOT GLOB '*[^0-9a-f]*'",
            name="id",
        ),
        sa.CheckConstraint("length(code_hash) = 64", name="code_hash"),
    )


def downgrade() -> None:
    op.drop_table("admin_invite")
    op.drop_table("reset_token")
