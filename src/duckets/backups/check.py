"""The weekly check: does every backup still open?"""

from __future__ import annotations

import threading
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from sqlcipher3 import dbapi2 as sqlcipher

from duckets.auth.directory import UserDirectory
from duckets.backups.archive import (
    ACCOUNTS,
    Backup,
    UnreadableBackup,
    backup_files,
    extract,
    list_backups,
)
from duckets.backups.databases import DamagedDatabase, check_database
from duckets.backups.full import BackupFailed, _is_full, suddenly_empty
from duckets.backups.state import save_bad
from duckets.db.engine import connect_encrypted
from duckets.households.errors import HouseholdBusy
from duckets.households.registry import HouseholdRegistry
from duckets.settings import Settings

_PAUSE_SECONDS = 0.05


def check_backups(
    registry: HouseholdRegistry, directory: UserDirectory, stop: threading.Event
) -> str:
    """Open every copy in every backup, mark the bad ones and give the job's result.

    Only what's in a file is damage. If the folder, a disk or the lock fails, or `stop` is set,
    the check ends there and the old marks stay.
    """
    settings = registry.settings
    found: dict[str, set[str | None]] = {}  # Each name's copies: both folders can have one.
    try:
        if _folder_is_missing(settings):
            return "folder_missing"
        for backup in list_backups(settings):
            # The pause lets in a restore that's waiting for the lock.
            if stop.wait(_PAUSE_SECONDS):
                return "stopped"
            with registry.maintaining():
                problem = _problem(backup, registry)
            if problem is None or not _is_gone(backup.path):
                found.setdefault(backup.name, set()).add(problem)
        # The best copy's: a mark can let someone delete them all.
        bad = {
            name: "other_key" if "other_key" in problems else "damaged"
            for name, problems in found.items()
            if None not in problems
        }
        with registry.maintaining():  # So nobody deletes one between this look and the save.
            folders = {settings.backup_folder, settings.default_backup_folder}
            there = {path.name for folder in folders for path in backup_files(folder)}
            # After that look: if its drive went away by then, its backups only looked deleted.
            if _folder_is_missing(settings):
                return "folder_missing"
            with directory.read() as connection:
                if suddenly_empty(settings, connection):
                    return "folder_empty"
            bad = {name: mark for name, mark in bad.items() if name in there}
            with directory.transaction() as connection:
                save_bad(connection, bad)
    except HouseholdBusy:
        return "busy"
    except BackupFailed as failed:
        return failed.code
    except (OSError, sqlcipher.OperationalError) as error:
        return "no_space" if _is_full(error) else "folder_unusable"
    return "damage_found" if "damaged" in bad.values() else "ok"


def _folder_is_missing(settings: Settings) -> bool:
    """Only a set one: the default one isn't made until there's a backup for it."""
    return settings.backup_folder != settings.default_backup_folder and _is_gone(
        settings.backup_folder
    )


def _is_gone(path: Path) -> bool:
    """Any error but "not found" goes through: a share that drops out isn't a deleted file."""
    try:
        path.stat()
    except FileNotFoundError:
        return True
    return False


def _problem(backup: Backup, registry: HouseholdRegistry) -> str | None:
    """Take out each copy and check it. The caller is inside `registry.maintaining()`."""
    if backup.manifest is None:
        return "damaged"
    key, work_dir = registry.server_key, registry.settings.work_dir
    work_dir.mkdir(mode=0o700, exist_ok=True)
    other_key = False
    with TemporaryDirectory(dir=work_dir, ignore_cleanup_errors=True) as work:
        for id_ in (ACCOUNTS, *backup.manifest.households):
            if id_ in backup.manifest.problems:
                continue
            copy = Path(work, f"{id_}.sqlite3")
            its_key = key.for_accounts() if id_ == ACCOUNTS else key.for_household(id_)
            try:
                extract(backup, id_, copy)
                if id_ == ACCOUNTS and not _opens(copy, its_key):
                    other_key = True
                if not other_key:  # Otherwise only the ZIP's own checksums can tell.
                    check_database(copy, its_key)
            except (UnreadableBackup, DamagedDatabase):
                return "damaged"
            copy.unlink()  # One at a time, so it needs the room for one.
    return "other_key" if other_key else None


def _opens(path: Path, key: bytes) -> bool:
    """Whether this key fits. Only the first page is read: damage further on isn't the key's."""
    with closing(connect_encrypted(str(path), key)) as connection:
        try:
            connection.execute("PRAGMA user_version").fetchone()
        except sqlcipher.OperationalError:
            raise
        except sqlcipher.DatabaseError:
            return False
    return True
