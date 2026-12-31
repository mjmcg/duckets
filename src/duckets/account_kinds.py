"""What each kind of account allows, and the kind a new account is guessed to be."""

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

# A part of an account with one tax treatment: (bucket_key, source_kind).
type Part = tuple[str, str]

_TAXABLE = ("taxable", "whole")
_DEBT = ("liabilities", "whole")
_PRE_TAX = ("tax_deferred", "pre_tax")
_AFTER_TAX = ("tax_deferred", "after_tax")
_ROTH = ("tax_free", "roth")
_TAX_FREE = ("tax_free", "whole")
_OTHER = ("real_estate", "whole")

WORKPLACE_PLANS = ("401k", "403b")

ADULT_529 = "A 529 belongs to an adult."
WRONG_PART = "This kind of account can't have that tax type."


@dataclass(frozen=True)
class Kind:
    securities: bool
    one_owner: bool
    # The parts each plan type allows, the default first. None is "no plan type".
    parts: Mapping[str | None, tuple[Part, ...]]


_WORKPLACE_PARTS = (_PRE_TAX, _ROTH, _AFTER_TAX)

KINDS: dict[str, Kind] = {
    "bank": Kind(False, False, {None: (_TAXABLE,)}),
    "credit_card": Kind(False, False, {None: (_DEBT,)}),
    "mortgage": Kind(False, False, {None: (_DEBT,)}),
    "loan": Kind(False, False, {None: (_DEBT,)}),
    "brokerage": Kind(True, False, {None: (_TAXABLE,)}),
    "retirement": Kind(
        True,
        True,
        {
            None: _WORKPLACE_PARTS,
            "401k": _WORKPLACE_PARTS,
            "403b": _WORKPLACE_PARTS,
            "keogh": _WORKPLACE_PARTS,
            "traditional_ira": (_PRE_TAX, _AFTER_TAX),
            "sep": (_PRE_TAX, _AFTER_TAX),
            "roth_ira": (_ROTH,),
            "409a": (_PRE_TAX,),
        },
    ),
    "education_529": Kind(True, True, {None: (_TAX_FREE,)}),
    "hsa": Kind(True, True, {None: (_TAX_FREE,)}),
    "fsa": Kind(
        False,
        True,
        {
            None: (_TAX_FREE,),
            "health_care": (_TAX_FREE,),
            "dependent_care": (_TAX_FREE,),
            "limited_purpose": (_TAX_FREE,),
        },
    ),
    # Quicken's houses and cars, until assets exist.
    "asset": Kind(False, False, {None: (_OTHER,)}),
}
PLAN_TYPES = tuple(plan for kind in KINDS.values() for plan in kind.parts if plan is not None)


def owner_problem(kind: str | None, owners_are_dependents: Sequence[bool]) -> str | None:
    """Why these owners can't own this kind of account; None when they can."""
    if kind is None:
        return None
    if KINDS[kind].one_owner and len(owners_are_dependents) > 1:
        return "This kind of account can have only one owner."
    if kind == "education_529" and any(owners_are_dependents):
        return ADULT_529
    return None


@dataclass(frozen=True)
class Proposal:
    kind: str | None
    plan_type: str | None
    part: Part


_FIXED_TYPES = {
    "CREDITCARD": "credit_card",
    "MORTGAGE": "mortgage",
    "LOAN": "loan",
    "LIABILITY": "loan",
    "HOMEEQUITY": "loan",
    "CREDITLINE": "loan",
    "ASSET": "asset",
    "REALESTATE": "asset",
    "VEHICLE": "asset",
}
_PLAN_BY_TYPE = {
    "RETIREMENTIRA": "traditional_ira",
    "RETIREMENTROTHIRA": "roth_ira",
    "RETIREMENTSEP": "sep",
    "RETIREMENTKEOGH": "keogh",
}
_HSA = re.compile(r"\bhsa\b", re.IGNORECASE)
_ROTH_WORD = re.compile(r"\broth\b", re.IGNORECASE)
# What a name says; the first match wins.
_NAME_WORDS = (
    # (?!\w) ends these words, because \b doesn't match between ")" and a space.
    (re.compile(r"\b401(?:k|\(k\))(?!\w)", re.IGNORECASE), "retirement", "401k"),
    (re.compile(r"\b403(?:b|\(b\))(?!\w)", re.IGNORECASE), "retirement", "403b"),
    (re.compile(r"\b409(?:a|\(a\))(?!\w)", re.IGNORECASE), "retirement", "409a"),
    (re.compile(r"\b529\b"), "education_529", None),
    (re.compile(r"\bfsa\b", re.IGNORECASE), "fsa", None),
    (_ROTH_WORD, "retirement", "roth_ira"),
    # Capitals only: Ira is also a first name.
    (re.compile(r"\bIRA\b"), "retirement", "traditional_ira"),
)


def _proposal(kind: str, plan_type: str | None = None, *, roth: bool = False) -> Proposal:
    return Proposal(kind, plan_type, _ROTH if roth else KINDS[kind].parts[plan_type][0])


def _named(name: str) -> Proposal | None:
    for pattern, kind, plan_type in _NAME_WORDS:
        if pattern.search(name):
            roth = plan_type in WORKPLACE_PLANS and _ROTH_WORD.search(name) is not None
            return _proposal(kind, plan_type, roth=roth)
    return None


def propose(quicken_type: str, name: str, *, cash_only: bool = False) -> Proposal:
    """Guess a new account's kind from Quicken's type, then its name. A person checks it.

    cash_only is for an account known to hold no securities, so it could be an FSA.
    """
    type_name = quicken_type.upper()
    if type_name in _FIXED_TYPES:
        return _proposal(_FIXED_TYPES[type_name])
    if _HSA.search(name):
        return _proposal("hsa")
    if type_name in _PLAN_BY_TYPE:
        return _proposal("retirement", _PLAN_BY_TYPE[type_name])
    is_retirement = type_name.startswith(("RETIREMENT", "DEFERREDCOMP"))
    if is_retirement:
        for plan_type in WORKPLACE_PLANS:
            if plan_type.upper() in type_name:
                return _proposal("retirement", plan_type, roth="ROTH" in type_name)
    named = _named(name)
    if type_name in ("CHECKING", "SAVINGS", "CASH", "MONEYMRKT"):
        return named if named is not None and named.kind == "fsa" else _proposal("bank")
    if is_retirement:
        return named or _proposal("retirement")
    if type_name.startswith("BROKERAGE"):
        # An FSA can't hold securities.
        if named is None or (named.kind == "fsa" and not cash_only):
            return _proposal("brokerage")
        return named
    return named or Proposal(None, None, _OTHER)
