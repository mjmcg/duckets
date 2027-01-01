"""Copy and check one encrypted database.

Never `open()` a database that's in use: closing it would drop SQLite's own locks on the file.
"""

from __future__ import annotations

import os
import time
from collections.abc import Callable
from contextlib import closing
from enum import Enum, auto
from pathlib import Path

from alembic.script import ScriptDirectory
from sqlcipher3 import dbapi2 as sqlcipher

from duckets.db.engine import connect_encrypted

WAIT_SECONDS = 30
_SQLITE_DONE = 101


class DamagedDatabase(Exception):
    """The file is damaged, isn't a database, or was made with another key."""


class DatabaseVersion(Enum):
    CURRENT = auto()
    OLDER = auto()
    NEWER = auto()
    NONE = auto()


def copy_database(source: Path, target: Path, key: bytes) -> None:
    """Copy a database that may be in use to a new file, and check both.

    `DamagedDatabase` always means the source.
    """
    os.close(os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    # Read/write, because read-only can't recover the file after a crash.
    with closing(_connect(source, key, "rw")) as original:
        # First, because a damaged page can be copied as blanks that pass every check. Its
        # transaction stays open, so what's copied is what was checked.
        _refusing_damage(_check, original)
        deadline = time.monotonic() + WAIT_SECONDS

        def give_up(status: int, _remaining: int, _total: int) -> None:
            if status != _SQLITE_DONE and time.monotonic() > deadline:
                raise sqlcipher.OperationalError("The database is busy.")

        with closing(_connect(target, key, "rw")) as copy:
            original.backup(copy, progress=give_up)

    try:
        check_database(target, key)
        return
    except DamagedDatabase:
        pass
    raise sqlcipher.OperationalError("The copy is damaged.")


def check_database(path: Path, key: bytes) -> None:
    """Raise `DamagedDatabase` unless every page is sound and there's something in it."""
    with closing(_connect(path, key, "ro")) as connection:
        _refusing_damage(_check, connection)


def database_version(path: Path, key: bytes, migrations: Path) -> DatabaseVersion:
    """Compare a file's own migration with the ones this Duckets has in `migrations`."""
    with closing(_connect(path, key, "rw")) as connection:
        versions = _refusing_damage(_versions, connection)
    return _compare(versions, migrations)


def _compare(versions: list[object], migrations: Path) -> DatabaseVersion:
    if len(versions) != 1:
        return DatabaseVersion.NONE
    script = ScriptDirectory(str(migrations))
    if versions[0] == script.get_current_head():
        return DatabaseVersion.CURRENT
    known = {revision.revision for revision in script.walk_revisions()}
    return DatabaseVersion.OLDER if versions[0] in known else DatabaseVersion.NEWER


def _connect(path: Path, key: bytes, mode: str) -> sqlcipher.Connection:
    return connect_encrypted(
        f"{path.absolute().as_uri()}?mode={mode}",
        key,
        uri=True,
        timeout=WAIT_SECONDS,
        isolation_level=None,
    )


def _refusing_damage[T](
    read: Callable[[sqlcipher.Connection], T], connection: sqlcipher.Connection
) -> T:
    try:
        return read(connection)
    except sqlcipher.OperationalError:  # Locked, or a full disk: never damage.
        raise
    except sqlcipher.DatabaseError:  # Raised again below, without SQLite's own error behind it.
        pass
    raise DamagedDatabase


def _check(connection: sqlcipher.Connection) -> None:
    connection.execute("BEGIN")
    if (
        # An empty file passes both of the checks below.
        connection.execute("SELECT count(*) FROM sqlite_master").fetchone() == (0,)
        or connection.execute("PRAGMA cipher_integrity_check").fetchall()
        or connection.execute("PRAGMA integrity_check").fetchall() != [("ok",)]
    ):
        raise DamagedDatabase


def _versions(connection: sqlcipher.Connection) -> list[object]:
    table = "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'alembic_version'"
    if connection.execute(table).fetchone() is None:
        return []
    return [row[0] for row in connection.execute("SELECT version_num FROM alembic_version")]
