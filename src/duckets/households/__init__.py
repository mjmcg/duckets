"""Per-household storage and database registry."""

from duckets.households.errors import (
    HouseholdBusy,
    HouseholdNameTaken,
    HouseholdUnavailable,
    ReadOnlyRegistry,
    UnknownHousehold,
)
from duckets.households.owner import DataFolderBusy, OwnerLock, synced_folder
from duckets.households.registry import HouseholdRegistry, OpenHousehold
from duckets.households.store import (
    HOUSEHOLD_ID,
    HouseholdEntry,
    HouseholdList,
    HouseholdListError,
    valid_id,
)

__all__ = [
    "HOUSEHOLD_ID",
    "DataFolderBusy",
    "HouseholdBusy",
    "HouseholdEntry",
    "HouseholdList",
    "HouseholdListError",
    "HouseholdNameTaken",
    "HouseholdRegistry",
    "HouseholdUnavailable",
    "OpenHousehold",
    "OwnerLock",
    "ReadOnlyRegistry",
    "UnknownHousehold",
    "synced_folder",
    "valid_id",
]
