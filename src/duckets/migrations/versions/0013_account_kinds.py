"""Account kinds, plan types, beneficiaries and dependents.

Revision ID: 0013
Revises: 0012
"""

import sqlalchemy as sa
from alembic import op

revision = "0013"
down_revision = "0012"
branch_labels = None
depends_on = None

_KINDS = (
    "'bank', 'credit_card', 'mortgage', 'loan', 'brokerage', 'retirement', 'education_529', "
    "'hsa', 'fsa', 'asset'"
)
_PLAN_TYPES = (
    "'401k', '403b', 'keogh', 'traditional_ira', 'sep', 'roth_ira', '409a', 'health_care', "
    "'dependent_care', 'limited_purpose'"
)

# This migration's own copy of the rules, so later changes to account_kinds.py can't change it.
_TAXABLE = {("taxable", "whole")}
_DEBT = {("liabilities", "whole")}
_IRA = {("tax_deferred", "pre_tax"), ("tax_deferred", "after_tax")}
_ROTH = {("tax_free", "roth")}
_BY_TYPE = {
    "CREDITCARD": ("credit_card", None, _DEBT),
    "MORTGAGE": ("mortgage", None, _DEBT),
    "LOAN": ("loan", None, _DEBT),
    "LIABILITY": ("loan", None, _DEBT),
    "HOMEEQUITY": ("loan", None, _DEBT),
    "ASSET": ("asset", None, {("real_estate", "whole")}),
    "RETIREMENTIRA": ("retirement", "traditional_ira", _IRA),
    "RETIREMENTROTHIRA": ("retirement", "roth_ira", _ROTH),
    "RETIREMENTSEP": ("retirement", "sep", _IRA),
    "RETIREMENTKEOGH": ("retirement", "keogh", _IRA | _ROTH),
    "CHECKING": ("bank", None, _TAXABLE),
    "SAVINGS": ("bank", None, _TAXABLE),
    "CASH": ("bank", None, _TAXABLE),
}


def _from_type(account_type):
    """(kind, plan type, parts allowed) by Quicken's type alone, or None."""
    name = account_type.upper()
    if name in _BY_TYPE:
        return _BY_TYPE[name]
    if name.startswith(("RETIREMENT", "DEFERREDCOMP")):
        for plan_type in ("401k", "403b"):
            if plan_type.upper() in name:
                return "retirement", plan_type, _IRA | _ROTH
    if name.startswith("BROKERAGE"):
        return "brokerage", None, _TAXABLE
    return None


def upgrade() -> None:
    op.add_column(
        "person",
        sa.Column("is_dependent", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    with op.batch_alter_table("account") as batch:
        batch.add_column(sa.Column("kind", sa.String(16)))
        batch.add_column(sa.Column("plan_type", sa.String(16)))
        batch.add_column(sa.Column("beneficiary_id", sa.Integer()))
        batch.create_check_constraint(op.f("ck_account_kind"), f"kind IN ({_KINDS})")
        batch.create_check_constraint(op.f("ck_account_plan_type"), f"plan_type IN ({_PLAN_TYPES})")
        batch.create_foreign_key(
            op.f("fk_account_beneficiary_id_person"), "person", ["beneficiary_id"], ["id"]
        )

    conn = op.get_bind()
    parts = {}
    for account_id, bucket_key, source_kind in conn.exec_driver_sql(
        "SELECT s.account_id, b.key, s.kind FROM account_source s JOIN bucket b "
        "ON b.id = s.bucket_id"
    ).all():
        parts.setdefault(account_id, set()).add((bucket_key, source_kind))
    for account_id, account_type in conn.exec_driver_sql(
        "SELECT id, account_type FROM account"
    ).all():
        found = _from_type(account_type)
        # A part the kind doesn't allow means the type isn't the whole story: a person decides.
        if found is not None and parts.get(account_id, set()) <= found[2]:
            conn.exec_driver_sql(
                "UPDATE account SET kind = ?, plan_type = ? WHERE id = ?",
                (found[0], found[1], account_id),
            )


def downgrade() -> None:
    with op.batch_alter_table("account") as batch:
        batch.drop_constraint(op.f("fk_account_beneficiary_id_person"), type_="foreignkey")
        batch.drop_constraint(op.f("ck_account_plan_type"), type_="check")
        batch.drop_constraint(op.f("ck_account_kind"), type_="check")
        batch.drop_column("beneficiary_id")
        batch.drop_column("plan_type")
        batch.drop_column("kind")
    op.drop_column("person", "is_dependent")
