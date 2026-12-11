"""Duckets' data model. Importing this package registers every table."""

from sqlalchemy import event
from sqlalchemy.orm import Session

from duckets.models.employer import (
    AwardTranche,
    DeferredCompPayout,
    DeferredCompPlan,
    Employer,
    EquityAward,
    validate_award,
    validate_deferred_comp,
)
from duckets.models.household import (
    Account,
    AccountOwner,
    AccountSource,
    Bucket,
    Household,
    Institution,
    Person,
    reorder_buckets,
    validate_owner_shares,
)
from duckets.models.household_extras import (
    IncomeStream,
    KeyDate,
    RealEstate,
    RealEstateImprovement,
    validate_income_stream,
)
from duckets.models.portfolio import Activity, HoldingSnapshot, ImportRun, Lot, Price, Security

__all__ = [
    "AwardTranche",
    "DeferredCompPayout",
    "DeferredCompPlan",
    "Employer",
    "EquityAward",
    "IncomeStream",
    "KeyDate",
    "RealEstate",
    "RealEstateImprovement",
    "validate_award",
    "validate_deferred_comp",
    "validate_income_stream",
    "Activity",
    "HoldingSnapshot",
    "ImportRun",
    "Lot",
    "Price",
    "Security",
    "Account",
    "AccountOwner",
    "AccountSource",
    "Bucket",
    "Household",
    "Institution",
    "Person",
    "reorder_buckets",
    "validate_owner_shares",
]


@event.listens_for(Session, "before_flush")
def _validate(session: Session, _context, _instances) -> None:
    """Validators run on every flush, so no code path can save an invalid row."""
    for obj in list(session.new) + list(session.dirty):
        if isinstance(obj, (Account, AccountOwner)):
            account = obj if isinstance(obj, Account) else obj.account
            if account is not None:
                validate_owner_shares(account)
        elif isinstance(obj, (EquityAward, AwardTranche)):
            award = obj if isinstance(obj, EquityAward) else obj.award
            if award is not None:
                validate_award(award)
        elif isinstance(obj, DeferredCompPlan):
            validate_deferred_comp(obj)
        elif isinstance(obj, IncomeStream):
            validate_income_stream(obj)
