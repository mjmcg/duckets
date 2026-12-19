"""Keep household identity and settings in each household database.

Revision ID: 0009
Revises: 0008
"""

import sqlalchemy as sa
from alembic import op

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None


def upgrade() -> None:
    extra_household = (
        op.get_bind().exec_driver_sql("SELECT 1 FROM household WHERE id != 1 LIMIT 1").scalar()
    )
    if extra_household is not None:
        raise RuntimeError(
            "This database has household rows other than id 1; Duckets keeps one household "
            "per database. Nothing was changed."
        )
    with op.batch_alter_table("household") as batch:
        batch.add_column(
            sa.Column("uid", sa.String(16), nullable=False, server_default=sa.text("''"))
        )
        batch.add_column(
            sa.Column(
                "time_zone",
                sa.String(64),
                nullable=False,
                server_default=sa.text("'America/New_York'"),
            )
        )
        batch.add_column(sa.Column("quicken_path", sa.String(1024)))
        batch.add_column(sa.Column("finnhub_api_key", sa.String(200)))
        batch.create_check_constraint("single_row", "id = 1")


def downgrade() -> None:
    with op.batch_alter_table("household") as batch:
        batch.drop_constraint(op.f("ck_household_single_row"), type_="check")
        batch.drop_column("finnhub_api_key")
        batch.drop_column("quicken_path")
        batch.drop_column("time_zone")
        batch.drop_column("uid")
