import ast
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from duckets.services.rules import access_rule, age_date, rmd_age

BIRTH = date(1970, 3, 15)
PLAN_401K = ("retirement", "401k")
IRA = ("retirement", "traditional_ira")
ROTH_IRA = ("retirement", "roth_ira")
HSA = ("hsa", None)


@pytest.mark.parametrize(
    ("birth", "age"),
    [
        (date(1949, 6, 30), Decimal("70.5")),
        (date(1949, 7, 1), Decimal("72")),
        (date(1950, 12, 31), Decimal("72")),
        (date(1951, 1, 1), Decimal("73")),
        (date(1959, 12, 31), Decimal("73")),
        (date(1960, 1, 1), Decimal("75")),
    ],
)
def test_rmd_age_boundaries(birth, age):
    result = rmd_age(birth)
    assert isinstance(result, Decimal)
    assert result == age


@pytest.mark.parametrize(
    ("birth", "years", "months", "expected"),
    [
        (date(1972, 2, 29), 55, 0, date(2027, 2, 28)),
        (date(1970, 8, 31), 59, 6, date(2030, 2, 28)),
    ],
)
def test_age_date_leap_day(birth, years, months, expected):
    assert age_date(birth, years, months) == expected


@pytest.mark.parametrize(
    ("type_", "source_kind"),
    [(PLAN_401K, "pre_tax"), (("retirement", "403b"), "after_tax")],
)
def test_access_rule_401k_pre_tax(type_, source_kind):
    assert access_rule(*type_, "tax_deferred", source_kind, BIRTH) == (
        "Penalty-free from 59½ (Sep 2029), or from 55 (Mar 2025) "
        "if you leave the employer in or after that year · RMDs from 75 (Mar 2045)"
    )


def test_access_rule_workplace_whole_uses_general_text():
    assert access_rule(*PLAN_401K, "tax_deferred", "whole", BIRTH) == (
        "Penalty-free from 59½ (Sep 2029) · RMDs from 75 (Mar 2045)"
    )


def test_access_rule_taxable():
    assert access_rule("brokerage", None, "taxable", "whole", BIRTH) == "Available any time."


@pytest.mark.parametrize(
    ("birth", "expected"),
    [
        (BIRTH, "Penalty-free from 59½ (Sep 2029) · RMDs from 75 (Mar 2045)"),
        (date(1949, 3, 1), "Penalty-free from 59½ (Sep 2008) · RMDs from 70½ (Sep 2019)"),
    ],
)
def test_access_rule_ira(birth, expected):
    assert access_rule(*IRA, "tax_deferred", "whole", birth) == expected


def test_access_rule_roth_401k():
    assert access_rule(*PLAN_401K, "tax_free", "roth", BIRTH) == (
        "Earnings penalty-free from 59½ (Sep 2029) once the account is 5 years old · no RMDs"
    )


def test_access_rule_roth_ira():
    assert access_rule(*ROTH_IRA, "tax_free", "roth", BIRTH) == (
        "Contributions any time; earnings from 59½ (Sep 2029) "
        "once the account is 5 years old · no RMDs"
    )


def test_access_rule_hsa():
    assert access_rule(*HSA, "tax_free", "whole", BIRTH) == (
        "Medical expenses any time; anything from 65 (Mar 2035), taxed if not medical"
    )


@pytest.mark.parametrize("bucket", ["employer", "real_estate", "liabilities", "unknown"])
def test_access_rule_no_rule_buckets(bucket):
    assert access_rule(*PLAN_401K, bucket, "pre_tax", BIRTH) == ""


@pytest.mark.parametrize(
    ("kind", "plan_type", "bucket", "source_kind", "expected"),
    [
        (
            "education_529",
            None,
            "tax_free",
            "whole",
            "Qualified education costs any time; "
            "earnings spent on anything else are usually taxed, plus 10%",
        ),
        (
            "fsa",
            "health_care",
            "tax_free",
            "whole",
            "Eligible expenses only; money left at the end of the plan year may be lost",
        ),
        (
            "retirement",
            "409a",
            "tax_deferred",
            "pre_tax",
            "Paid on the schedule set with the employer",
        ),
        # No kind or plan type yet: the general texts, and nothing where kinds differ.
        (
            None,
            None,
            "tax_deferred",
            "pre_tax",
            "Penalty-free from 59½ (Sep 2029) · RMDs from 75 (Mar 2045)",
        ),
        (
            "retirement",
            None,
            "tax_deferred",
            "pre_tax",
            "Penalty-free from 59½ (Sep 2029) · RMDs from 75 (Mar 2045)",
        ),
        # Only a Roth IRA's contributions are known to be free to take.
        *(
            (
                kind,
                plan_type,
                "tax_free",
                "roth",
                "Earnings penalty-free from 59½ (Sep 2029) "
                "once the account is 5 years old · no RMDs",
            )
            for kind, plan_type in ((None, None), ("retirement", None), ("retirement", "keogh"))
        ),
        (None, None, "tax_free", "whole", ""),
        (None, None, "taxable", "whole", "Available any time."),
    ],
)
def test_access_rule_by_kind(kind, plan_type, bucket, source_kind, expected):
    assert access_rule(kind, plan_type, bucket, source_kind, BIRTH) == expected


@pytest.mark.parametrize(
    ("type_", "bucket", "source_kind", "expected"),
    [
        (
            PLAN_401K,
            "tax_deferred",
            "pre_tax",
            "Penalty-free from 59½, or from 55 if you leave the employer in or after that year "
            "· RMDs by birth year",
        ),
        (IRA, "tax_deferred", "whole", "Penalty-free from 59½ · RMDs by birth year"),
        (
            PLAN_401K,
            "tax_free",
            "roth",
            "Earnings penalty-free from 59½ once the account is 5 years old · no RMDs",
        ),
        (
            ROTH_IRA,
            "tax_free",
            "roth",
            "Contributions any time; earnings from 59½ once the account is 5 years old · no RMDs",
        ),
        (
            HSA,
            "tax_free",
            "whole",
            "Medical expenses any time; anything from 65, taxed if not medical",
        ),
    ],
)
def test_access_rule_without_birth(type_, bucket, source_kind, expected):
    assert access_rule(*type_, bucket, source_kind, None) == expected


def test_services_dont_import_fastapi_or_use_today():
    services = Path(__file__).resolve().parents[2] / "src" / "duckets" / "services"
    for path in services.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Import):
                assert all(alias.name.split(".")[0] != "fastapi" for alias in node.names), path
            elif isinstance(node, ast.ImportFrom):
                assert (node.module or "").split(".")[0] != "fastapi", path
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                assert node.func.attr != "today", path
