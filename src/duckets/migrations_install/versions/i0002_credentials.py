"""Passkeys and TOTP credentials.

Revision ID: i0002
Revises: i0001a
"""

import sqlalchemy as sa
from alembic import op

revision = "i0002"
down_revision = "i0001a"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "passkey",
        sa.Column("id", sa.LargeBinary(), primary_key=True),
        sa.Column("user_id", sa.String(16), nullable=False),
        sa.Column("rp_id", sa.String(255), nullable=False),
        sa.Column("user_handle", sa.LargeBinary(64), nullable=False),
        sa.Column("public_key", sa.LargeBinary(), nullable=False),
        sa.Column("sign_count", sa.BigInteger(), nullable=False),
        sa.Column("prf", sa.Boolean(), nullable=False),
        sa.Column("prf_salt", sa.LargeBinary(32), nullable=False),
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column("created_at", sa.String(32), nullable=False),
        sa.Column("last_used_at", sa.String(32), nullable=True),
        sa.Column("active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.ForeignKeyConstraint(["user_id"], ["user.id"], ondelete="CASCADE"),
        sa.CheckConstraint("length(id) > 0", name="id"),
        sa.CheckConstraint("length(rp_id) BETWEEN 1 AND 255", name="rp_id"),
        sa.CheckConstraint("length(user_handle) BETWEEN 1 AND 64", name="user_handle"),
        sa.CheckConstraint("sign_count >= 0", name="sign_count"),
        sa.CheckConstraint("prf IN (0, 1)", name="prf"),
        sa.CheckConstraint("length(prf_salt) = 32", name="prf_salt"),
        sa.CheckConstraint("length(name) BETWEEN 1 AND 100", name="name"),
        sa.CheckConstraint("active IN (0, 1)", name="active"),
    )
    op.create_table(
        "totp_credential",
        sa.Column("user_id", sa.String(16), primary_key=True),
        sa.Column("secret", sa.String(32), nullable=False),
        sa.Column("last_step", sa.BigInteger(), nullable=True),
        sa.ForeignKeyConstraint(["user_id"], ["user.id"], ondelete="CASCADE"),
        sa.CheckConstraint("length(secret) = 32", name="secret"),
        sa.CheckConstraint(
            "last_step IS NULL OR last_step >= 0",
            name="last_step",
        ),
    )
    op.create_table(
        "totp_pending",
        sa.Column("user_id", sa.String(16), primary_key=True),
        sa.Column("secret", sa.String(32), nullable=False),
        sa.Column("created_at", sa.String(32), nullable=False),
        sa.ForeignKeyConstraint(["user_id"], ["user.id"], ondelete="CASCADE"),
        sa.CheckConstraint("length(secret) = 32", name="secret"),
    )


def downgrade() -> None:
    op.drop_table("totp_pending")
    op.drop_table("totp_credential")
    op.drop_table("passkey")
