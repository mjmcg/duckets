"""Own categories and tags, keeping separate links to source names.

Downgrade is best effort: it cannot recover removed provenance, original spellings of
merged rows, or separate origins for an activity tag that collapsed to one row.
"""

import sqlalchemy as sa
from alembic import op

from duckets.db.types import Money

revision = "0011"
down_revision = "0010"
branch_labels = None
depends_on = None


def _swap_category(*, owned: bool) -> None:
    op.rename_table("category", "_old_category")
    op.rename_table("activity_line", "_old_activity_line")
    provenance = (
        (sa.Column("name_set_by_user", sa.Boolean, nullable=False, server_default=sa.false()),)
        if owned
        else (
            sa.Column("source", sa.String(32), nullable=False),
            sa.Column("source_ref", sa.String(128)),
            sa.Column("source_note", sa.String),
            sa.Column("as_of", sa.Date),
            sa.Column("last_checked", sa.Date),
            sa.UniqueConstraint("source", "source_ref"),
        )
    )
    op.create_table(
        "category",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("parent_id", sa.Integer, sa.ForeignKey("category.id")),
        *provenance,
    )
    op.create_table(
        "activity_line",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("activity_id", sa.Integer, sa.ForeignKey("activity.id"), nullable=False),
        sa.Column("sequence", sa.Integer, nullable=False),
        sa.Column("category_id", sa.Integer, sa.ForeignKey("category.id")),
        sa.Column("amount", Money),
        sa.Column("is_transfer", sa.Boolean, nullable=False),
        sa.UniqueConstraint("activity_id", "sequence"),
    )


def _finish_category_swap() -> None:
    op.execute(
        "INSERT INTO activity_line (id, activity_id, sequence, category_id, amount, is_transfer)"
        " SELECT id, activity_id, sequence, category_id, amount, is_transfer"
        " FROM _old_activity_line"
    )
    op.drop_table("_old_activity_line")
    # A legacy table can point at itself even when all other references are gone.
    op.execute("UPDATE _old_category SET parent_id = NULL")
    op.drop_table("_old_category")


def _swap_activity_tag(*, owned: bool) -> None:
    op.rename_table("activity_tag", "_old_activity_tag")
    legacy = (
        ()
        if owned
        else (
            sa.Column("origin", sa.String(16), primary_key=True),
            sa.CheckConstraint("origin IN ('quicken', 'duckets')", name="origin"),
        )
    )
    op.create_table(
        "activity_tag",
        sa.Column("activity_id", sa.Integer, sa.ForeignKey("activity.id"), primary_key=True),
        sa.Column("tag_id", sa.Integer, sa.ForeignKey("tag.id"), primary_key=True),
        *legacy,
    )


def _merge_categories(conn) -> dict[int, int]:
    merged: dict[int, int] = {}
    while collisions := conn.exec_driver_sql(
        "SELECT id, keep_id FROM ("
        " SELECT id, min(id) OVER (PARTITION BY coalesce(parent_id, 0), name COLLATE NOCASE)"
        " AS keep_id FROM category"
        ") WHERE id != keep_id ORDER BY id"
    ).all():
        for old, keep in collisions:
            conn.exec_driver_sql(
                "UPDATE _old_activity_line SET category_id=? WHERE category_id=?", (keep, old)
            )
            conn.exec_driver_sql("UPDATE category SET parent_id=? WHERE parent_id=?", (keep, old))
            conn.exec_driver_sql("DELETE FROM category WHERE id=?", (old,))
            merged[old] = keep
    for id_, keep in merged.items():
        while keep in merged:
            keep = merged[keep]
        merged[id_] = keep
    return merged


def upgrade() -> None:
    conn = op.get_bind()
    _swap_category(owned=True)
    # Stage the original links before merging any paths.
    links = conn.exec_driver_sql(
        "SELECT child.id, child.source, child.source_ref, child.name, parent.source_ref"
        " FROM _old_category AS child"
        " LEFT JOIN _old_category AS parent ON parent.id=child.parent_id"
        " WHERE child.source_ref IS NOT NULL ORDER BY child.id"
    ).all()
    op.execute(
        "INSERT INTO category (id, name, parent_id) SELECT id, name, parent_id FROM _old_category"
    )
    merged = _merge_categories(conn)
    _finish_category_swap()
    op.create_index(
        "uq_category_parent_name",
        "category",
        [sa.text("coalesce(parent_id, 0)"), sa.text("name COLLATE NOCASE")],
        unique=True,
    )
    op.create_table(
        "source_category",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("source", sa.String(32), nullable=False),
        sa.Column("source_ref", sa.String(128), nullable=False),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("parent_ref", sa.String(128)),
        sa.Column("category_id", sa.Integer, sa.ForeignKey("category.id")),
        sa.Column("category_set_by_user", sa.Boolean, nullable=False, server_default=sa.false()),
        sa.UniqueConstraint("source", "source_ref"),
    )
    if links:
        conn.exec_driver_sql(
            "INSERT INTO source_category (source, source_ref, name, parent_ref, category_id)"
            " VALUES (?, ?, ?, ?, ?)",
            [
                (source, ref, name, parent_ref, merged.get(id_, id_))
                for id_, source, ref, name, parent_ref in links
            ],
        )
    _swap_activity_tag(owned=True)
    op.create_table(
        "source_tag",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("source", sa.String(32), nullable=False),
        sa.Column("name", sa.String(100, collation="NOCASE"), nullable=False),
        sa.Column("tag_id", sa.Integer, sa.ForeignKey("tag.id")),
        sa.UniqueConstraint("source", "name"),
    )
    op.execute(
        "INSERT INTO source_tag (source, name, tag_id)"
        " SELECT DISTINCT old.origin, tag.name, tag.id FROM _old_activity_tag AS old"
        " JOIN tag ON tag.id=old.tag_id WHERE old.origin!='duckets' ORDER BY old.origin, tag.id"
    )
    op.execute(
        "UPDATE activity SET edited_fields=json_insert(edited_fields, '$[#]', 'tags')"
        " WHERE source_ref IS NOT NULL AND EXISTS ("
        " SELECT 1 FROM _old_activity_tag WHERE activity_id=activity.id AND origin='duckets'"
        ") AND NOT EXISTS (SELECT 1 FROM json_each(edited_fields) WHERE value='tags')"
    )
    op.execute(
        "INSERT INTO activity_tag (activity_id, tag_id)"
        " SELECT DISTINCT activity_id, tag_id FROM _old_activity_tag"
    )
    op.drop_table("_old_activity_tag")
    op.add_column("account", sa.Column("last_four", sa.String(4)))
    op.create_table(
        "source_balance",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("account_id", sa.Integer, sa.ForeignKey("account.id"), nullable=False),
        sa.Column("source", sa.String(32), nullable=False),
        sa.Column("balance", Money, nullable=False),
        sa.Column("date", sa.Date, nullable=False),
        sa.UniqueConstraint("account_id", "source", "date"),
    )
    op.execute("UPDATE import_run SET undoable=0")


def downgrade() -> None:
    op.execute("UPDATE import_run SET undoable=0")
    op.drop_table("source_balance")
    op.drop_column("account", "last_four")
    _swap_category(owned=False)
    op.execute(
        "INSERT INTO category (id, name, parent_id, source, source_ref)"
        " SELECT cat.id, cat.name, cat.parent_id, coalesce(link.source, 'duckets'), link.source_ref"
        " FROM _old_category AS cat LEFT JOIN source_category AS link ON link.id=("
        " SELECT min(first.id) FROM source_category AS first WHERE first.category_id=cat.id)"
    )
    op.execute(
        "INSERT INTO category (name, parent_id, source, source_ref)"
        " SELECT cat.name, cat.parent_id, link.source, link.source_ref FROM source_category AS link"
        " JOIN _old_category AS cat ON cat.id=link.category_id"
        " WHERE link.id!=(SELECT min(first.id) FROM source_category AS first"
        " WHERE first.category_id=cat.id)"
        " ORDER BY link.id"
    )
    op.drop_table("source_category")
    _finish_category_swap()
    _swap_activity_tag(owned=False)
    op.execute(
        "INSERT INTO activity_tag (activity_id, tag_id, origin)"
        " SELECT old.activity_id, old.tag_id, CASE WHEN act.source='quicken' AND EXISTS ("
        " SELECT 1 FROM source_transaction AS record"
        " JOIN json_each(record.\"values\", '$.tags') AS name"
        " WHERE record.activity_id=act.id AND record.source=act.source"
        " AND name.value=tag.name COLLATE NOCASE"
        ") THEN act.source ELSE 'duckets' END"
        " FROM _old_activity_tag AS old JOIN activity AS act ON act.id=old.activity_id"
        " JOIN tag ON tag.id=old.tag_id"
    )
    op.drop_table("_old_activity_tag")
    op.drop_table("source_tag")
