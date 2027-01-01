"""Delete a household from this Duckets, once it's in a backup. Its backups stay."""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import Connection

from duckets.auth.directory import UserDirectory, record_install
from duckets.backups.archive import Backup, Why
from duckets.backups.full import make_full_backup
from duckets.households.errors import UnknownHousehold
from duckets.households.registry import HouseholdRegistry

logger = logging.getLogger("duckets")


@dataclass(frozen=True)
class Deleted:
    backup: Backup  # Made first. A household that's damaged or missing isn't in it.
    file_left: bool  # The file couldn't be deleted. Deleting it again finishes the job.


def is_there(registry: HouseholdRegistry, household_id: str) -> bool:
    """Whether there's anything to delete: it's listed, or its file is still there."""
    file = registry.settings.households_dir / f"{household_id}.sqlite3"
    return household_id in registry.ids() or os.path.lexists(file)


def delete_household(
    registry: HouseholdRegistry,
    directory: UserDirectory,
    household_id: str,
    *,
    now: datetime | None = None,
) -> Deleted:
    """Back everything up, then delete a household's file and people's links to it.

    Any error means nothing was deleted. The household is never opened, so it may be damaged.
    """
    # Until the file is gone: a save in between would be in neither it nor the backup.
    with registry.maintaining(), registry.changing_admins(30), registry.holding(household_id):
        if not is_there(registry, household_id):
            raise UnknownHousehold("Unknown household.")
        backup = make_full_backup(
            registry, directory, Why.DELETE, held={household_id}, extra=[household_id], now=now
        )
        file_gone = None
        try:
            with directory.transaction() as connection:
                _log_and_unlink(connection, household_id)
                file_gone = registry.remove(household_id)
        except Exception:
            if file_gone is None:
                raise
            # It has happened, so this can't be reported as if it hadn't.
            try:
                with directory.transaction() as connection:
                    _log_and_unlink(connection, household_id)
            except Exception as error:  # Without the household, a link lets nobody in.
                logger.warning("Links not removed after a delete: %s", type(error).__name__)
        return Deleted(backup, file_left=not file_gone)


def _log_and_unlink(connection: Connection, household_id: str) -> None:
    record_install(connection, "household_deleted", maintenance=True, detail=household_id)
    connection.exec_driver_sql("DELETE FROM user_household WHERE household_id = ?", (household_id,))
