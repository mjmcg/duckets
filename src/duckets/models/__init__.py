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
    SourceBalance,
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
from duckets.models.portfolio import (
    Activity,
    ActivityLine,
    ActivityTag,
    Category,
    HoldingSnapshot,
    ImportChange,
    ImportRun,
    Lot,
    LotAssignment,
    PositionMethod,
    Price,
    Security,
    SourceCategory,
    SourceTag,
    SourceTransaction,
    Tag,
)
from duckets.models.results import AccountValuation, EngineDiagnostic, EngineRun, ReconciliationRow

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
    "ActivityLine",
    "ActivityTag",
    "Category",
    "HoldingSnapshot",
    "ImportChange",
    "ImportRun",
    "Lot",
    "LotAssignment",
    "PositionMethod",
    "Price",
    "Security",
    "SourceCategory",
    "SourceTag",
    "SourceTransaction",
    "Tag",
    "AccountValuation",
    "EngineDiagnostic",
    "EngineRun",
    "ReconciliationRow",
    "Account",
    "AccountOwner",
    "AccountSource",
    "Bucket",
    "Household",
    "Institution",
    "Person",
    "SourceBalance",
    "reorder_buckets",
    "validate_owner_shares",
]


def _parent(session: Session, obj, attr: str, model):
    """The object's parent, attached through the relationship so the parent's collection
    includes obj even when obj was created with only the parent's id."""
    parent = getattr(obj, attr)
    if parent is None:
        parent_id = getattr(obj, f"{attr}_id")
        if parent_id is None:
            return None
        parent = session.get(model, parent_id)
        if parent is not None and obj not in session.deleted:
            setattr(obj, attr, parent)
    return parent


@event.listens_for(Session, "before_flush")
def _validate(session: Session, _context, _instances) -> None:
    deleted = set(session.deleted)
    accounts, awards = set(), set()
    for obj in list(session.new) + list(session.dirty) + list(deleted):
        if isinstance(obj, Account):
            accounts.add(obj)
        elif isinstance(obj, AccountOwner):
            accounts.add(_parent(session, obj, "account", Account))
        elif isinstance(obj, EquityAward):
            awards.add(obj)
        elif isinstance(obj, AwardTranche):
            awards.add(_parent(session, obj, "award", EquityAward))
        elif obj in deleted:
            continue
        elif isinstance(obj, DeferredCompPlan):
            validate_deferred_comp(obj)
        elif isinstance(obj, IncomeStream):
            validate_income_stream(obj)
    for account in accounts - deleted - {None}:
        validate_owner_shares(account, exclude=deleted)
    for award in awards - deleted - {None}:
        validate_award(award, exclude=deleted)
