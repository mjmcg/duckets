"""Two household roles, Editor and Viewer. Being an Admin isn't one: the install holds that.

Revision ID: 0014
Revises: 0013
"""

from alembic import op

revision = "0014"
down_revision = "0013"
branch_labels = None
depends_on = None


def _rename(words: dict[str, str], allowed: str) -> None:
    for table in ("membership", "invite"):
        check = op.f(f"ck_{table}_role")
        with op.batch_alter_table(table) as batch:
            batch.drop_constraint(check, type_="check")
        for old, new in words.items():
            op.get_bind().exec_driver_sql(f"UPDATE {table} SET role = ? WHERE role = ?", (new, old))
        with op.batch_alter_table(table) as batch:
            batch.create_check_constraint(check, f"role IN ({allowed})")


def upgrade() -> None:
    _rename(
        {"owner": "editor", "member": "editor", "view_only": "viewer"},
        "'editor', 'viewer'",
    )


def downgrade() -> None:
    _rename(
        {"editor": "member", "viewer": "view_only"},
        "'owner', 'member', 'view_only'",
    )
