"""Duckets' data model. Importing this package registers every table."""

from sqlalchemy import event
from sqlalchemy.orm import Session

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
from duckets.models.portfolio import Activity, HoldingSnapshot, ImportRun, Lot, Price, Security

__all__ = [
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
        account = obj if isinstance(obj, Account) else getattr(obj, "account", None)
        if isinstance(account, Account) and isinstance(obj, (Account, AccountOwner)):
            validate_owner_shares(account)
