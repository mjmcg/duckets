"""Keep source transaction values separate from the editable register."""

import json
from collections import defaultdict
from itertools import batched

import sqlalchemy as sa
from alembic import op

revision = "0010"
down_revision = "0009"
branch_labels = None
depends_on = None


def _records(conn):
    lines, tags, assignments = defaultdict(list), defaultdict(list), defaultdict(list)
    for row in conn.exec_driver_sql(
        "SELECT line.activity_id, line.sequence, cat.source_ref, line.amount, line.is_transfer "
        "FROM activity_line AS line LEFT JOIN category AS cat ON cat.id = line.category_id "
        "ORDER BY line.activity_id, line.sequence"
    ):
        activity_id, sequence, category_ref, amount, is_transfer = row
        lines[activity_id].append(
            {
                "sequence": sequence,
                "category_ref": category_ref,
                "amount": amount,
                "is_transfer": bool(is_transfer),
            }
        )
    for activity_id, name in conn.exec_driver_sql(
        "SELECT link.activity_id, tag.name FROM activity_tag AS link "
        "JOIN activity AS act ON act.id = link.activity_id AND act.source = link.origin "
        "JOIN tag ON tag.id = link.tag_id ORDER BY link.activity_id, link.tag_id"
    ):
        tags[activity_id].append(name)
    for activity_id, purchase_ref, units in conn.exec_driver_sql(
        "SELECT assignment.activity_id, purchase.source_ref, assignment.quantity "
        "FROM lot_assignment AS assignment JOIN activity AS purchase "
        "ON purchase.id = assignment.lot_activity_id WHERE purchase.source_ref IS NOT NULL "
        "ORDER BY assignment.activity_id, assignment.id"
    ):
        assignments[activity_id].append([purchase_ref, units])
    for row in conn.exec_driver_sql(
        "SELECT act.id, act.source, act.source_ref, COALESCE(acct.source_ref, '') AS account_ref, "
        "act.date, act.activity_type, act.subtype, act.amount, act.fee, act.payee, "
        "sec.source_ref AS security_ref, act.quantity, act.unit_price, act.acquired, "
        "partner.source_ref AS transfer_ref, act.is_placeholder "
        "FROM activity AS act JOIN account AS acct ON acct.id = act.account_id "
        "LEFT JOIN security AS sec ON sec.id = act.security_id "
        "LEFT JOIN activity AS partner ON partner.id = act.transfer_pair_id "
        "WHERE act.source_ref IS NOT NULL ORDER BY act.id"
    ).mappings():
        values = dict(row)
        activity_id, source, ref, account_ref = (
            values.pop(key) for key in ("id", "source", "source_ref", "account_ref")
        )
        values.update(
            is_placeholder=bool(values["is_placeholder"]),
            pending=False,
            lot_assignments=assignments.get(activity_id, []),
            lines=lines.get(activity_id, []),
            tags=tags.get(activity_id, []),
        )
        yield source, ref, account_ref, json.dumps(values, sort_keys=True), activity_id


def upgrade():
    op.add_column("import_change", sa.Column("added_key", sa.Text()))
    op.add_column(
        "activity", sa.Column("edited_fields", sa.Text(), nullable=False, server_default="[]")
    )
    op.create_table(
        "source_transaction",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("source", sa.String(32), nullable=False),
        sa.Column("source_ref", sa.String(128), nullable=False),
        sa.Column("account_ref", sa.String(128), nullable=False),
        sa.Column("values", sa.Text(), nullable=False),
        sa.Column("activity_id", sa.Integer(), sa.ForeignKey("activity.id")),
        sa.Column("state", sa.String(16), nullable=False),
        sa.CheckConstraint("state IN ('linked', 'deleted', 'ignored', 'held')", name="state"),
        sa.UniqueConstraint("source", "source_ref"),
    )
    op.create_index("ix_source_transaction_activity_id", "source_transaction", ["activity_id"])
    conn = op.get_bind()
    for rows in batched(_records(conn), 400):
        conn.exec_driver_sql(
            'INSERT INTO source_transaction (source, source_ref, account_ref, "values",'
            " activity_id, state) "
            "VALUES (?, ?, ?, ?, ?, 'linked')",
            list(rows),
        )
    conn.exec_driver_sql("UPDATE import_run SET undoable = 0")


def downgrade():
    op.execute("UPDATE import_run SET undoable = 0")
    op.drop_table("source_transaction")
    op.drop_column("activity", "edited_fields")
    op.drop_column("import_change", "added_key")
