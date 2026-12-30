import ast
import sys
from pathlib import Path

import pytest

TAXABLE = ("taxable", "whole")
DEBT = ("liabilities", "whole")
PRE_TAX = ("tax_deferred", "pre_tax")
AFTER_TAX = ("tax_deferred", "after_tax")
ROTH = ("tax_free", "roth")
TAX_FREE = ("tax_free", "whole")
OTHER = ("real_estate", "whole")

# kind, plan type, holds securities, one owner, parts allowed (the default first)
TABLE = [
    ("bank", None, False, False, [TAXABLE]),
    ("credit_card", None, False, False, [DEBT]),
    ("mortgage", None, False, False, [DEBT]),
    ("loan", None, False, False, [DEBT]),
    ("brokerage", None, True, False, [TAXABLE]),
    ("retirement", None, True, True, [PRE_TAX, ROTH, AFTER_TAX]),
    ("retirement", "401k", True, True, [PRE_TAX, ROTH, AFTER_TAX]),
    ("retirement", "403b", True, True, [PRE_TAX, ROTH, AFTER_TAX]),
    ("retirement", "keogh", True, True, [PRE_TAX, ROTH, AFTER_TAX]),
    ("retirement", "traditional_ira", True, True, [PRE_TAX, AFTER_TAX]),
    ("retirement", "sep", True, True, [PRE_TAX, AFTER_TAX]),
    ("retirement", "roth_ira", True, True, [ROTH]),
    ("retirement", "409a", True, True, [PRE_TAX]),
    ("education_529", None, True, True, [TAX_FREE]),
    ("hsa", None, True, True, [TAX_FREE]),
    ("fsa", None, False, True, [TAX_FREE]),
    ("fsa", "health_care", False, True, [TAX_FREE]),
    ("fsa", "dependent_care", False, True, [TAX_FREE]),
    ("fsa", "limited_purpose", False, True, [TAX_FREE]),
    ("asset", None, False, False, [OTHER]),
]


def test_kinds_table():
    from duckets.account_kinds import KINDS

    assert [
        (name, plan_type, kind.securities, kind.one_owner, list(parts))
        for name, kind in KINDS.items()
        for plan_type, parts in kind.parts.items()
    ] == TABLE


@pytest.mark.parametrize(
    ("quicken_type", "name", "kind", "plan_type", "part"),
    [
        # 1. Debts and assets: the name doesn't count.
        ("CREDITCARD", "Example", "credit_card", None, DEBT),
        ("CREDITCARD", "HSA card", "credit_card", None, DEBT),
        ("MORTGAGE", "Example", "mortgage", None, DEBT),
        ("LOAN", "HSA 401k", "loan", None, DEBT),
        ("LIABILITY", "Example", "loan", None, DEBT),
        ("HOMEEQUITY", "Example", "loan", None, DEBT),
        ("CREDITLINE", "Example HSA", "loan", None, DEBT),
        ("ASSET", "Roth", "asset", None, OTHER),
        ("REALESTATE", "Example", "asset", None, OTHER),
        ("REALESTATE", "Example HSA", "asset", None, OTHER),
        ("VEHICLE", "Example", "asset", None, OTHER),
        ("mortgage", "Example", "mortgage", None, DEBT),
        ("realestate", "Example", "asset", None, OTHER),
        # 2. HSA in the name wins over every other type.
        ("CHECKING", "Example HSA", "hsa", None, TAX_FREE),
        ("BROKERAGENORMAL", "hsa 401k", "hsa", None, TAX_FREE),
        ("RETIREMENTIRA", "Example (hSa)", "hsa", None, TAX_FREE),
        ("MADEUP", "HSA", "hsa", None, TAX_FREE),
        # 3. Types that name the plan: the name doesn't count.
        ("RETIREMENTIRA", "Roth", "retirement", "traditional_ira", PRE_TAX),
        ("RETIREMENTROTHIRA", "Example", "retirement", "roth_ira", ROTH),
        ("RETIREMENTSEP", "Example", "retirement", "sep", PRE_TAX),
        ("RETIREMENTKEOGH", "Example", "retirement", "keogh", PRE_TAX),
        ("DEFERREDCOMPRETIREMENT401K", "Roth 401(k)", "retirement", "401k", PRE_TAX),
        ("DEFERREDCOMPRETIREMENTROTH401K", "Example", "retirement", "401k", ROTH),
        ("DEFERREDCOMPRETIREMENT403B", "Example", "retirement", "403b", PRE_TAX),
        ("RETIREMENTROTH403B", "Example", "retirement", "403b", ROTH),
        ("retirement401k", "Example", "retirement", "401k", PRE_TAX),
        # 4. Bank types: only FSA in the name counts.
        ("CHECKING", "Example", "bank", None, TAXABLE),
        ("SAVINGS", "Mira savings", "bank", None, TAXABLE),
        ("CASH", "Example", "bank", None, TAXABLE),
        ("MONEYMRKT", "Example", "bank", None, TAXABLE),
        ("MONEYMRKT", "Example FSA", "fsa", None, TAX_FREE),
        ("CHECKING", "Roth", "bank", None, TAXABLE),
        ("checking", "Example fsa", "fsa", None, TAX_FREE),
        # 5. A retirement type that doesn't name the plan: the name, else no plan type.
        ("RETIREMENT", "Example", "retirement", None, PRE_TAX),
        ("DEFERREDCOMP", "Example 409A", "retirement", "409a", PRE_TAX),
        ("RETIREMENTOTHER", "Example 409(a)", "retirement", "409a", PRE_TAX),
        # 6. Brokerage types: the name, but an FSA can't hold securities.
        ("BROKERAGE", "Example", "brokerage", None, TAXABLE),
        ("BROKERAGENORMAL", "Example", "brokerage", None, TAXABLE),
        ("BROKERAGE", "FSA", "brokerage", None, TAXABLE),
        ("BROKERAGE", "Savings", "brokerage", None, TAXABLE),
        ("BROKERAGE", "Hsaio brokerage", "brokerage", None, TAXABLE),
        ("BROKERAGE", "Ira's brokerage", "brokerage", None, TAXABLE),
        ("BROKERAGE", "401k", "retirement", "401k", PRE_TAX),
        ("BROKERAGE", "Example 401(K)", "retirement", "401k", PRE_TAX),
        ("BROKERAGE", "Roth 401(k)", "retirement", "401k", ROTH),
        ("BROKERAGE", "Example 403b", "retirement", "403b", PRE_TAX),
        ("BROKERAGE", "403(b) roth", "retirement", "403b", ROTH),
        ("BROKERAGE", "Example 529 plan", "education_529", None, TAX_FREE),
        ("BROKERAGE", "Roth IRA", "retirement", "roth_ira", ROTH),
        ("BROKERAGE", "Example IRA", "retirement", "traditional_ira", PRE_TAX),
        ("BROKERAGE", "Example 1529", "brokerage", None, TAXABLE),
        # A plan name in brackets ends where a word ends.
        ("BROKERAGE", "Example 401(k)etchup", "brokerage", None, TAXABLE),
        ("BROKERAGE", "Example 403(b)onds", "brokerage", None, TAXABLE),
        ("BROKERAGE", "Example 409(a)ble", "brokerage", None, TAXABLE),
        ("BROKERAGE", "Example 401(k)-old", "retirement", "401k", PRE_TAX),
        ("BROKERAGE", "Example 403(b)-old", "retirement", "403b", PRE_TAX),
        ("BROKERAGE", "Example 409(a)-old", "retirement", "409a", PRE_TAX),
        # 7. Any other type: the name, else no kind.
        ("MADEUP", "Mira savings", None, None, OTHER),
        ("MADEUP", "Example FSA", "fsa", None, TAX_FREE),
        ("MADEUP", "Example 529", "education_529", None, TAX_FREE),
    ],
)
def test_propose(quicken_type, name, kind, plan_type, part):
    from duckets.account_kinds import Proposal, propose

    guess = Proposal(kind, plan_type, part)
    assert propose(quicken_type, name) == propose(quicken_type, name, cash_only=False) == guess
    # Holding only cash changes nothing but a brokerage named FSA.
    if (quicken_type, name) == ("BROKERAGE", "FSA"):
        guess = Proposal("fsa", None, TAX_FREE)
    assert propose(quicken_type, name, cash_only=True) == guess


def test_account_kinds_uses_only_the_standard_library():
    path = Path(__file__).resolve().parents[1] / "src/duckets/account_kinds.py"
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        names = (
            [alias.name for alias in node.names]
            if isinstance(node, ast.Import)
            else [node.module or ""]
            if isinstance(node, ast.ImportFrom)
            else []
        )
        assert all(name.split(".")[0] in sys.stdlib_module_names for name in names)
