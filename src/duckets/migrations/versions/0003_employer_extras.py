"""Employers, equity awards, deferred comp, income streams, real estate and key dates.

Revision ID: 0003
Revises: 0002
"""

import sqlalchemy as sa
from alembic import op

from duckets.db.types import Money, Quantity

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def _provenance():
    return [
        sa.Column("source", sa.String(32), nullable=False),
        sa.Column("source_ref", sa.String(128)),
        sa.Column("source_note", sa.String),
        sa.Column("as_of", sa.Date),
        sa.Column("last_checked", sa.Date),
    ]


def _fk(table, column, target):
    return sa.ForeignKeyConstraint(
        [column], [f"{target}.id"], name=op.f(f"fk_{table}_{column}_{target}")
    )


def _pk(table):
    return sa.PrimaryKeyConstraint("id", name=op.f(f"pk_{table}"))


def _uq_source(table):
    return sa.UniqueConstraint("source", "source_ref", name=op.f(f"uq_{table}_source_source_ref"))


def upgrade() -> None:
    op.create_table(
        "employer",
        sa.Column("id", sa.Integer, nullable=False),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("security_id", sa.Integer),
        _pk("employer"),
        _fk("employer", "security_id", "security"),
    )
    with op.batch_alter_table("account") as batch:
        batch.add_column(sa.Column("employer_id", sa.Integer))
        batch.create_foreign_key(
            op.f("fk_account_employer_id_employer"), "employer", ["employer_id"], ["id"]
        )
    op.create_table(
        "equity_award",
        sa.Column("id", sa.Integer, nullable=False),
        sa.Column("person_id", sa.Integer, nullable=False),
        sa.Column("employer_id", sa.Integer, nullable=False),
        sa.Column("award_type", sa.String(8), nullable=False),
        sa.Column("grant_date", sa.Date, nullable=False),
        sa.Column("units", Quantity, nullable=False),
        sa.Column("strike", Money),
        sa.Column("expires", sa.Date),
        sa.Column("notes", sa.String),
        *_provenance(),
        _pk("equity_award"),
        _uq_source("equity_award"),
        sa.CheckConstraint(
            "award_type IN ('rsu', 'psu', 'sar', 'option', 'espp')",
            name=op.f("ck_equity_award_award_type"),
        ),
        _fk("equity_award", "person_id", "person"),
        _fk("equity_award", "employer_id", "employer"),
    )
    op.create_table(
        "award_tranche",
        sa.Column("id", sa.Integer, nullable=False),
        sa.Column("award_id", sa.Integer, nullable=False),
        sa.Column("vest_date", sa.Date, nullable=False),
        sa.Column("units", Quantity, nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        _pk("award_tranche"),
        sa.CheckConstraint(
            "status IN ('unvested', 'vested', 'released', 'exercised', 'forfeited')",
            name=op.f("ck_award_tranche_status"),
        ),
        _fk("award_tranche", "award_id", "equity_award"),
    )
    op.create_table(
        "deferred_comp_plan",
        sa.Column("id", sa.Integer, nullable=False),
        sa.Column("person_id", sa.Integer, nullable=False),
        sa.Column("employer_id", sa.Integer, nullable=False),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("balance", Money),
        sa.Column("account_id", sa.Integer),
        sa.Column("payout_trigger", sa.String),
        *_provenance(),
        _pk("deferred_comp_plan"),
        _uq_source("deferred_comp_plan"),
        _fk("deferred_comp_plan", "person_id", "person"),
        _fk("deferred_comp_plan", "employer_id", "employer"),
        _fk("deferred_comp_plan", "account_id", "account"),
    )
    op.create_table(
        "deferred_comp_payout",
        sa.Column("id", sa.Integer, nullable=False),
        sa.Column("plan_id", sa.Integer, nullable=False),
        sa.Column("year", sa.Integer, nullable=False),
        sa.Column("amount", Money, nullable=False),
        _pk("deferred_comp_payout"),
        sa.UniqueConstraint("plan_id", "year", name=op.f("uq_deferred_comp_payout_plan_id_year")),
        _fk("deferred_comp_payout", "plan_id", "deferred_comp_plan"),
    )
    op.create_table(
        "income_stream",
        sa.Column("id", sa.Integer, nullable=False),
        sa.Column("person_id", sa.Integer, nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("monthly_amount", Money, nullable=False),
        sa.Column("start_date", sa.Date),
        sa.Column("start_age", Quantity),
        sa.Column("cola", sa.Boolean, nullable=False),
        sa.Column("survivor_fraction", Quantity, nullable=False),
        sa.Column("dollars", sa.String(8), nullable=False),
        *_provenance(),
        _pk("income_stream"),
        _uq_source("income_stream"),
        sa.CheckConstraint(
            "kind IN ('social_security', 'pension', 'other')", name=op.f("ck_income_stream_kind")
        ),
        sa.CheckConstraint(
            "dollars IN ('today', 'nominal')", name=op.f("ck_income_stream_dollars")
        ),
        _fk("income_stream", "person_id", "person"),
    )
    op.create_table(
        "real_estate",
        sa.Column("id", sa.Integer, nullable=False),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("account_id", sa.Integer),
        sa.Column("value", Money),
        sa.Column("cost_basis", Money),
        sa.Column("mortgage_account_id", sa.Integer),
        *_provenance(),
        _pk("real_estate"),
        _uq_source("real_estate"),
        _fk("real_estate", "account_id", "account"),
        _fk("real_estate", "mortgage_account_id", "account"),
    )
    op.create_table(
        "real_estate_improvement",
        sa.Column("id", sa.Integer, nullable=False),
        sa.Column("real_estate_id", sa.Integer, nullable=False),
        sa.Column("date", sa.Date, nullable=False),
        sa.Column("description", sa.String(200), nullable=False),
        sa.Column("amount", Money, nullable=False),
        _pk("real_estate_improvement"),
        _fk("real_estate_improvement", "real_estate_id", "real_estate"),
    )
    op.create_table(
        "key_date",
        sa.Column("id", sa.Integer, nullable=False),
        sa.Column("person_id", sa.Integer),
        sa.Column("date", sa.Date, nullable=False),
        sa.Column("label", sa.String(200), nullable=False),
        sa.Column("kind", sa.String(8), nullable=False),
        _pk("key_date"),
        sa.CheckConstraint("kind IN ('entered', 'derived')", name=op.f("ck_key_date_kind")),
        _fk("key_date", "person_id", "person"),
    )


def downgrade() -> None:
    for table in (
        "key_date",
        "real_estate_improvement",
        "real_estate",
        "income_stream",
        "deferred_comp_payout",
        "deferred_comp_plan",
        "award_tranche",
        "equity_award",
    ):
        op.drop_table(table)
    with op.batch_alter_table("account") as batch:
        batch.drop_constraint(op.f("fk_account_employer_id_employer"), type_="foreignkey")
        batch.drop_column("employer_id")
    op.drop_table("employer")
