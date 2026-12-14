"""Keep imported names separate from chosen account and security names.

Revision ID: 0007
Revises: 0006
"""

import sqlalchemy as sa
from alembic import op

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None


def upgrade() -> None:
    for table in ("account", "security"):
        with op.batch_alter_table(table) as batch:
            batch.add_column(sa.Column("imported_name", sa.String(200)))
            batch.add_column(
                sa.Column(
                    "name_set_by_user", sa.Boolean(), nullable=False, server_default=sa.false()
                )
            )
        op.execute(f"UPDATE {table} SET imported_name = name")
        with op.batch_alter_table(table) as batch:
            batch.alter_column("imported_name", existing_type=sa.String(200), nullable=False)


def downgrade() -> None:
    for table in ("security", "account"):
        with op.batch_alter_table(table) as batch:
            batch.drop_column("name_set_by_user")
            batch.drop_column("imported_name")
