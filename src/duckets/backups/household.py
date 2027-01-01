"""Take one household out of Duckets, as one SQLite file that any tool can open.

Its rows are copied into a new, empty database. Never copy the household's file and delete from it:
SQLite can leave what was deleted in the file's unused space.
"""

from __future__ import annotations

import shutil
import sqlite3
from contextlib import closing, suppress
from pathlib import Path

from sqlalchemy.exc import DBAPIError
from sqlcipher3 import dbapi2 as sqlcipher

from duckets.auth.passwords import WeakPassword, check_new_password
from duckets.backups.databases import DamagedDatabase, _check, _connect, _refusing_damage
from duckets.backups.full import BackupFailed, _is_full, _log_not_removed, _new_work_folder
from duckets.backups.restore import is_damaged
from duckets.db.engine import connect_passphrase, engine_on, migrate
from duckets.households.errors import HouseholdUnavailable
from duckets.households.registry import HouseholdRegistry, OpenHousehold
from duckets.services.security_log import MAINTENANCE, record_household

MAX_IMPORT_BYTES = 200_000_000

# What a Household backup leaves behind: tables, and columns as `table.column`. Everything else
# goes. Keys, paths and who signs in must be here; a test lists every column there is.
STAYS = frozenset(
    {
        "membership",
        "invite",
        "security_event",
        "household.uid",
        "household.quicken_path",
        "household.finnhub_api_key",
    }
)

_Connection = sqlcipher.Connection | sqlite3.Connection


def make_household_backup(
    registry: HouseholdRegistry, household_id: str, passphrase: str | None
) -> bytes:
    """Give the whole file: encrypted with the passphrase, or plain SQLite when it's None.

    `WeakPassword` refuses the passphrase, which is never saved, logged or in an error.
    """
    if passphrase is not None:
        check_new_password(passphrase)
        if "\0" in passphrase:  # SQLite's statements end there.
            raise WeakPassword("invalid")
    with registry.maintaining():
        household = _open(registry, household_id)
        with household.writing(timeout=30):
            try:
                return _make(registry, household, passphrase)
            except (OSError, sqlite3.Error, sqlcipher.Error, DBAPIError, DamagedDatabase) as error:
                # Here `DamagedDatabase` is the new file: a damaged household has its own code.
                full = _is_full(getattr(error, "orig", error))
        raise BackupFailed("no_space" if full else "copy_failed")


def copy_rows(source: _Connection, target: _Connection) -> None:
    """Empty each of `target`'s tables that goes, and fill it with `source`'s rows.

    The caller begins `source`'s transaction. After an error, `target` is of no use.
    """
    target.execute("PRAGMA foreign_keys = OFF")
    with target:  # Commits, or rolls back after an error.
        target.execute("BEGIN")
        tables = target.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
        for (table,) in tables:
            if table in STAYS or table == "alembic_version":
                continue
            columns = [row[1] for row in target.execute(f"PRAGMA table_info([{table}])")]
            goes = [column for column in columns if f"{table}.{column}" not in STAYS]
            # In brackets: SQLite reads an unknown name in quotes as text.
            names = ", ".join(f"[{column}]" for column in goes)
            marks = ", ".join("?" for _column in goes)
            target.execute(f"DELETE FROM [{table}]")
            # It takes one row at a time from the cursor, so they're never all in memory.
            target.executemany(
                f"INSERT INTO [{table}] ({names}) VALUES ({marks})",
                source.execute(f"SELECT {names} FROM [{table}]"),
            )
        if target.execute("PRAGMA foreign_key_check").fetchone() is not None:
            raise sqlite3.IntegrityError("A row points at one that isn't there.")
    target.execute("PRAGMA foreign_keys = ON")


def _file_and_key(registry: HouseholdRegistry, household_id: str) -> tuple[Path, bytes]:
    file = registry.settings.households_dir / f"{household_id}.sqlite3"
    return file, registry.server_key.for_household(household_id)


def _open(registry: HouseholdRegistry, household_id: str) -> OpenHousehold:
    try:
        return registry.open(household_id)
    except HouseholdUnavailable:
        damaged = False
        with suppress(OSError, sqlcipher.Error):  # It can't be read, which isn't damage.
            damaged = is_damaged(*_file_and_key(registry, household_id))
        if not damaged:
            raise
    raise BackupFailed("household_damaged")


def _make(registry: HouseholdRegistry, household: OpenHousehold, passphrase: str | None) -> bytes:
    # Closed before the log is saved, or that would wait for it and fail.
    with closing(_connect(*_file_and_key(registry, household.id), "rw")) as source:
        sound = False
        with suppress(DamagedDatabase):
            # First, because a damaged page can be read as blanks. Its transaction stays open, so
            # what's copied is what was checked.
            _refusing_damage(_check, source)
            sound = True
        if not sound:
            raise BackupFailed("household_damaged")
        if passphrase is None:
            made = _plain(source)
        else:
            made = _encrypted(source, passphrase, registry.settings.work_dir)
    with household.factory() as session:
        detail = "not_encrypted" if passphrase is None else "encrypted"
        record_household(session, MAINTENANCE, "household_backup_made", detail=detail)
        session.commit()
    return made


def _plain(source: sqlcipher.Connection) -> bytes:
    """Make it in memory: nothing plain is ever written to Duckets' disk."""
    with closing(sqlite3.connect(":memory:")) as target:
        _fill(source, target)
        if target.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise DamagedDatabase
        return target.serialize()


def _encrypted(source: sqlcipher.Connection, passphrase: str, work_dir: Path) -> bytes:
    work = _new_work_folder(work_dir)
    try:
        file = work / "household.sqlite3"
        file.touch(mode=0o600)
        with closing(connect_passphrase(str(file), passphrase)) as target:
            _fill(source, target)
        uri = f"{file.as_uri()}?mode=ro"
        with closing(
            connect_passphrase(uri, passphrase, uri=True, isolation_level=None)
        ) as written:
            _check(written)
        return file.read_bytes()
    finally:
        shutil.rmtree(work, onexc=_log_not_removed)


def _fill(source: sqlcipher.Connection, target: _Connection) -> None:
    migrate(engine_on(target))
    copy_rows(source, target)
