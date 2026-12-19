"""Household lifecycle errors shared without importing the registry."""


class UnknownHousehold(Exception):
    """The id is invalid or is not in the install's household list."""


class HouseholdUnavailable(Exception):
    """The listed household database could not be opened."""


class HouseholdBusy(Exception):
    """A household's write lock could not be acquired."""


class HouseholdNameTaken(Exception):
    """A household name is already present in the install."""

    def __init__(self) -> None:
        super().__init__("A household with that name already exists.")


class ReadOnlyRegistry(Exception):
    """A write was attempted on a read-only registry."""

    def __init__(self) -> None:
        super().__init__("This Duckets is read-only while another one runs.")
