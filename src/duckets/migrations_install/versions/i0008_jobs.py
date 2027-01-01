"""Each job's latest run.

Revision ID: i0008
Revises: i0007
"""

import sqlalchemy as sa
from alembic import op

revision = "i0008"
down_revision = "i0007"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "job",
        sa.Column("kind", sa.String(16), primary_key=True),
        # A household's id, or '' for a job that belongs to the install.
        sa.Column("household_id", sa.String(16), primary_key=True),
        sa.Column("started_at", sa.String(32), nullable=False),
        sa.Column("finished_at", sa.String(32), nullable=True),
        sa.Column("succeeded_at", sa.String(32), nullable=True),
        sa.Column("result", sa.String(32), nullable=True),
        sa.Column("tries", sa.Integer(), nullable=False),
        sa.CheckConstraint("kind IN ('quicken', 'prices', 'backup', 'check')", name="kind"),
        sa.CheckConstraint("length(household_id) IN (0, 16)", name="household_id"),
        sa.CheckConstraint("typeof(tries) = 'integer' AND tries >= 0", name="tries"),
    )


def downgrade() -> None:
    op.drop_table("job")
