"""Back everything up before a new version of Duckets changes the layout of its files."""

from __future__ import annotations

import logging
import shutil
import stat
from collections.abc import Iterator
from contextlib import nullcontext, suppress
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory

from sqlalchemy.exc import SQLAlchemyError
from sqlcipher3 import dbapi2 as sqlcipher

from duckets.backups.archive import (
    ACCOUNTS,
    Backup,
    UnreadableBackup,
    Why,
    backup_files,
    extract,
    read_backup,
)
from duckets.backups.databases import (
    DamagedDatabase,
    DatabaseVersion,
    check_database,
    database_version,
)
from duckets.backups.full import BackupFailed, write_full_backup
from duckets.backups.state import remember_folder
from duckets.db.engine import MIGRATIONS, open_existing_engine
from duckets.households.errors import HouseholdUnavailable, UpdateBackupFailed
from duckets.households.store import HouseholdList, HouseholdListError
from duckets.keys import ServerKey
from duckets.settings import Settings

logger = logging.getLogger("duckets")


def back_up_before_update(settings: Settings, key: ServerKey) -> set[str]:
    """Make a Full backup if opening any file here would update it, unless there's one already.

    The caller has the data folder to itself, and hasn't opened anything in it yet. If no backup
    can be made, nothing may be opened: that's `UpdateBackupFailed`. Gives the files that are out
    of date and in a backup, so only those may be updated.
    """
    # Here, as in `registry.py`: `auth`, `households` and this package need each other.
    from duckets.auth.directory import INSTALL_MIGRATIONS

    try:
        ids = [entry.id for entry in HouseholdList(settings).entries()]
    except HouseholdListError:  # If it can be read later, the registry still won't update any.
        ids = []
    older = {}
    if _is_older(settings.install_db_path, key.for_accounts(), INSTALL_MIGRATIONS):
        older[ACCOUNTS] = settings.install_db_path
    for id_ in ids:
        path = settings.households_dir / f"{id_}.sqlite3"
        if _is_older(path, key.for_household(id_), MIGRATIONS):
            older[id_] = path
    if not older:  # Before any look at the backup folder: it can be a share that's asleep.
        return set()
    _clear_work(settings.work_dir)
    if _is_backed_up(settings, key, older):
        return set(older)
    made = _make_backup(settings, key, ids)
    if ACCOUNTS not in older:  # Otherwise it must stay as it is in the backup until its update.
        _remember(settings, key, made)
    return {id_ for id_ in older if made.good_for(id_) or _left_out(made, id_)}


def _make_backup(settings: Settings, key: ServerKey, ids: list[str]) -> Backup:
    write = partial(write_full_backup, settings, key, ids, Why.UPDATE, hold=nullcontext)
    try:
        if _is_suddenly_empty(settings, key):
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


def _remember(settings: Settings, key: ServerKey, made: Backup) -> None:
    """Save where it went, and log it.

    Never the default folder: then a set one that's suddenly empty wouldn't be noticed any more.
    """
    from duckets.auth.directory import record_install

    engine = open_existing_engine(settings.install_db_path, key.for_accounts())
    try:
        with engine.begin() as connection:
            if made.path.parent != settings.default_backup_folder:
                remember_folder(connection, settings.backup_folder)
            record_install(connection, "backup_made", maintenance=True, detail=Why.UPDATE.value)
    except Exception as error:  # The backup is there and good, so it still counts.
        logger.warning("Backup before an update not logged: %s", type(error).__name__)
    finally:
        engine.dispose()


def _is_older(path: Path, key: bytes, migrations: Path) -> bool:
    """Whether opening this file would update it. One that can't be read mustn't stop the start."""
    try:
        return (
            stat.S_ISREG(path.lstat().st_mode)
            and database_version(path, key, migrations) is DatabaseVersion.OLDER
        )
    except (OSError, sqlcipher.Error, DamagedDatabase):
        return False


def _clear_work(work_dir: Path) -> None:
    """Whatever is in it was left by a crash, and could take the room a backup needs."""
    with suppress(OSError):
        if work_dir.is_symlink():  # It goes, and what it leads to stays as it is.
            work_dir.unlink()
    shutil.rmtree(work_dir, ignore_errors=True)


def _is_backed_up(settings: Settings, key: ServerKey, older: dict[str, Path]) -> bool:
    """Whether a backup has these files as they are, so an update that keeps failing adds none."""
    try:
        changed = max(path.stat().st_mtime for path in older.values())
    except OSError:  # It can't tell, and one too many does no harm.
        return False
    now = datetime.now(UTC)
    return any(
        changed < backup.made_at.timestamp()
        and backup.made_at <= now
        and all(backup.good_for(id_) or _left_out(backup, id_) for id_ in older)
        and _has_good_copies(backup, settings, key, older)  # Last: it copies whole databases.
        for backup in _readable_backups(settings)
    )


def _readable_backups(settings: Settings) -> Iterator[Backup]:
    """Each folder and file on its own: one that can't be read mustn't hide a good backup."""
    for folder in dict.fromkeys([settings.backup_folder, settings.default_backup_folder]):
        try:
            paths = backup_files(folder)
        except OSError:
            continue
        for path in paths:
            with suppress(OSError, UnreadableBackup):
                yield read_backup(path)


def _left_out(backup: Backup, id_: str) -> bool:
    return backup.manifest.problems.get(id_) == "damaged"


def _has_good_copies(
    backup: Backup, settings: Settings, key: ServerKey, older: dict[str, Path]
) -> bool:
    """Open each copy: what a backup says about itself proves nothing.

    A file it left out as damaged counts if it still is: the next backup would leave it out too.
    """
    try:
        settings.work_dir.mkdir(mode=0o700, exist_ok=True)
        with TemporaryDirectory(dir=settings.work_dir, ignore_cleanup_errors=True) as work:
            for id_, path in older.items():
                its_key = key.for_accounts() if id_ == ACCOUNTS else key.for_household(id_)
                if _left_out(backup, id_):
                    if not _is_damaged(path, its_key):
                        return False
                    continue
                copy = Path(work, f"{id_}.sqlite3")
                extract(backup, id_, copy)
                check_database(copy, its_key)
                copy.unlink()  # One at a time, so it needs the room for one.
    except (OSError, sqlcipher.Error, DamagedDatabase, UnreadableBackup):
        return False
    return True


def _is_damaged(path: Path, key: bytes) -> bool:
    try:
        check_database(path, key)
    except DamagedDatabase:
        return True
    return False


def _is_suddenly_empty(settings: Settings, key: ServerKey) -> bool:
    """As `suddenly_empty`, which also reads the marks of bad backups: those can't be trusted."""
    folder = settings.backup_folder
    if folder == settings.default_backup_folder or _last_folder(settings, key) != str(folder):
        return False
    try:
        return folder.is_dir() and not backup_files(folder)
    except OSError:
        pass
    raise BackupFailed("folder_unusable")


def _last_folder(settings: Settings, key: ServerKey) -> str | None:
    """Where the last backup went, or None before `i0007`, or if the accounts file isn't there.

    Not through `UserDirectory`, which would update it.
    """
    engine = open_existing_engine(settings.install_db_path, key.for_accounts())
    try:
        with engine.connect() as connection:
            return connection.exec_driver_sql("SELECT last_folder FROM backup_state").scalar()
    except (HouseholdUnavailable, SQLAlchemyError):
        return None
    finally:
        engine.dispose()
