"""Access rules and milestone date arithmetic."""

from calendar import monthrange
from datetime import date
from decimal import Decimal

from duckets.account_kinds import WORKPLACE_PLANS
from duckets.models import Account


def rmd_age(birth: date) -> Decimal:
    if birth < date(1949, 7, 1):
        return Decimal("70.5")
    if birth < date(1951, 1, 1):
        return Decimal("72")
    if birth < date(1960, 1, 1):
        return Decimal("73")
    return Decimal("75")


def age_date(birth: date, years: int, months: int = 0) -> date:
    carry, month_index = divmod(birth.month - 1 + months, 12)
    year = birth.year + years + carry
    month = month_index + 1
    return date(year, month, min(birth.day, monthrange(year, month)[1]))


def _rmd_milestone(birth: date) -> tuple[str, date]:
    age = rmd_age(birth)
    years = int(age)
    if age != years:
        return f"{years}½", age_date(birth, years, 6)
    return str(years), age_date(birth, years)


def access_rule(
    kind: str | None,
    plan_type: str | None,
    bucket_key: str,
    source_kind: str,
    birth: date | None,
) -> str:
    def at_age(label: str, years: int, months: int = 0) -> str:
        if birth is None:
            return label
        return f"{label} ({age_date(birth, years, months):%b %Y})"

    if bucket_key == "taxable":
        return "Available any time."

    is_workplace_plan = plan_type in WORKPLACE_PLANS
    if bucket_key == "tax_deferred":
        if plan_type == "409a":
            return "Paid on the schedule set with the employer"
        access = f"Penalty-free from {at_age('59½', 59, 6)}"
        if is_workplace_plan and source_kind in ("pre_tax", "after_tax"):
            access += (
                f", or from {at_age('55', 55)} if you leave the employer in or after that year"
            )
        if birth is None:
            return f"{access} · RMDs by birth year"
        age, day = _rmd_milestone(birth)
        return f"{access} · RMDs from {age} ({day:%b %Y})"

    if bucket_key == "tax_free" and source_kind == "roth":
        access = (
            "Contributions any time; earnings from"
            if plan_type == "roth_ira"
            else "Earnings penalty-free from"
        )
        return f"{access} {at_age('59½', 59, 6)} once the account is 5 years old · no RMDs"

    if bucket_key == "tax_free" and source_kind == "whole":
        if kind == "hsa":
            return (
                f"Medical expenses any time; anything from {at_age('65', 65)}, taxed if not medical"
            )
        if kind == "education_529":
            return (
                "Qualified education costs any time; "
                "earnings spent on anything else are usually taxed, plus 10%"
            )
        if kind == "fsa":
            return "Eligible expenses only; money left at the end of the plan year may be lost"

    return ""


def account_access_rule(account: Account, bucket_key: str, source_kind: str) -> str:
    override = account.access_rule
    if override is not None and override.strip():
        return override
    birth = account.owners[0].person.birth_date if len(account.owners) == 1 else None
    return access_rule(account.kind, account.plan_type, bucket_key, source_kind, birth)
