"""Back everything up before a new version of Duckets changes the layout of its files."""

from __future__ import annotations

import logging
import stat
from collections.abc import Callable
from contextlib import nullcontext
from datetime import UTC, datetime
from functools import partial
from pathlib import Path

from sqlalchemy import Connection
from sqlalchemy.exc import SQLAlchemyError
from sqlcipher3 import dbapi2 as sqlcipher

from duckets.backups.archive import ACCOUNTS, Backup, Why, list_backups
from duckets.backups.databases import DamagedDatabase, DatabaseVersion, database_version
from duckets.backups.full import BackupFailed, suddenly_empty, write_full_backup
from duckets.backups.state import read_state
from duckets.db.engine import MIGRATIONS, open_existing_engine
from duckets.households.errors import HouseholdUnavailable, UpdateBackupFailed
from duckets.households.store import HouseholdList, HouseholdListError
from duckets.keys import ServerKey
from duckets.settings import Settings

logger = logging.getLogger("duckets")


def back_up_before_update(settings: Settings, key: ServerKey) -> Backup | None:
    """Make a Full backup if opening any file here would update it, unless there's one already.

    The caller has the data folder to itself, and hasn't opened anything in it yet. If no backup
    can be made, nothing may be opened: that's `UpdateBackupFailed`.
    """
    # Here, as in `registry.py`: `auth`, `households` and this package need each other.
    from duckets.auth.directory import INSTALL_MIGRATIONS

    try:
        ids = [entry.id for entry in HouseholdList(settings).entries()]
    except HouseholdListError:  # Then no household can be opened, so none can be updated.
        ids = []
    older = {}
    if _is_older(settings.install_db_path, key.for_accounts(), INSTALL_MIGRATIONS):
        older[ACCOUNTS] = settings.install_db_path
    for id_ in ids:
        path = settings.households_dir / f"{id_}.sqlite3"
        if _is_older(path, key.for_household(id_), MIGRATIONS):
            older[id_] = path
    if not older:  # Before any look at the backup folder: it can be a share that's asleep.
        return None
    if _is_backed_up(settings, key, older):
        return None

    write = partial(write_full_backup, settings, key, ids, Why.UPDATE, hold=nullcontext)
    try:
        if _ask_accounts(settings, key, partial(suddenly_empty, settings), False):
            raise BackupFailed("folder_empty")
        return write(folder=settings.backup_folder)
    except BackupFailed as failed:
        code = failed.code
    if settings.backup_folder != settings.default_backup_folder:
        logger.warning(
            "Backup folder not used (%s): the backup before an update goes in the data folder.",
            code,
        )
        try:
            return write(folder=settings.default_backup_folder)
        except BackupFailed as failed:
            code = failed.code
    raise UpdateBackupFailed(code)


def _is_older(path: Path, key: bytes, migrations: Path) -> bool:
    """Whether opening this file would update it. One that can't be opened can't be updated."""
    try:
        return (
            stat.S_ISREG(path.lstat().st_mode)
            and database_version(path, key, migrations) is DatabaseVersion.OLDER
        )
    except (OSError, sqlcipher.Error, DamagedDatabase):
        return False


def _is_backed_up(settings: Settings, key: ServerKey, older: dict[str, Path]) -> bool:
    """Whether a backup has these files as they are, so an update that keeps failing adds none."""
    bad = _ask_accounts(settings, key, lambda connection: read_state(connection).bad, {})
    try:
        changed = max(path.stat().st_mtime for path in older.values())
        backups = list_backups(settings)
    except OSError:  # It can't tell, and one too many does no harm.
        return False
    now = datetime.now(UTC)
    return any(
        _covers(backup, older)
        and changed < backup.made_at.timestamp()
        and backup.made_at <= now
        and backup.name not in bad
        for backup in backups
    )


def _covers(backup: Backup, older: dict[str, Path]) -> bool:
    """A file it left out as damaged counts: the next backup would leave it out too."""
    if backup.manifest is None:
        return False
    return older.keys() <= {ACCOUNTS, *backup.manifest.households} and not any(
        backup.manifest.problems.get(id_) == "missing" for id_ in older
    )


def _ask_accounts[T](
    settings: Settings, key: ServerKey, ask: Callable[[Connection], T], unknown: T
) -> T:
    """Ask the accounts file about backups. It knows nothing before `i0007`, or if it isn't there.

    Not through `UserDirectory`, which would update it.
    """
    engine = open_existing_engine(settings.install_db_path, key.for_accounts())
    try:
        with engine.connect() as connection:
            return ask(connection)
    except (HouseholdUnavailable, SQLAlchemyError):
        return unknown
    finally:
        engine.dispose()
