"""Bring a Household export into Duckets, always as a new household.

The file is hostile: anyone may have made it. Duckets makes a new, empty household of the file's
version, and copies values into it. Nothing of the file's is ever run, or attached to a database of
Duckets'.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import re
import secrets
import shutil
import sqlite3
from collections.abc import Callable
from contextlib import closing, suppress
from pathlib import Path

from sqlalchemy import select
from sqlcipher3 import dbapi2 as sqlcipher

from duckets.backups.databases import (
    DatabaseVersion,
    _compare,
    _connect,
    _versions,
    check_database,
)
from duckets.backups.full import BackupFailed, _is_full, _log_not_removed, _new_work_folder
from duckets.backups.household import MAX_IMPORT_BYTES, STAYS, _Connection, copy_rows
from duckets.backups.restore import RestoreRefused, _name_to_use, _swap
from duckets.db.engine import (
    MIGRATIONS,
    connect_passphrase,
    engine_on,
    migrate,
    session_factory,
)
from duckets.households.registry import HouseholdRegistry
from duckets.households.settings import set_time_zone
from duckets.households.store import HouseholdEntry
from duckets.models import Household
from duckets.services.security_log import MAINTENANCE, record_household

# SQLCipher takes a passphrase written like this as the key itself, with or without its salt.
_KEY = re.compile(rb"x'([0-9a-f]{64})(?:[0-9a-f]{32})?'", re.IGNORECASE)


class ImportRefused(Exception):
    """Nothing was changed.

    `code` is `too_large`, `passphrase_needed`, `wrong_passphrase`, `newer`, `name_invalid`,
    `name_taken` or `unreadable`.
    """

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def needs_passphrase(data: bytes) -> bool:
    return not data.startswith(b"SQLite format 3\0")


def import_household(
    registry: HouseholdRegistry,
    data: bytes,
    *,
    name: str | None = None,
    passphrase: str | None = None,
) -> HouseholdEntry:
    """Make a new household from a Household export. Only Admins can open it.

    `name` is used instead of the one in the file. A passphrase for a plain file is ignored.
    It raises `ImportRefused`, or `BackupFailed` with `no_space` or `copy_failed`: then nothing of
    it is left.
    """
    with registry.maintaining():
        if len(data) > MAX_IMPORT_BYTES:
            raise ImportRefused("too_large")
        if not data:
            raise ImportRefused("unreadable")
        if not needs_passphrase(data):
            passphrase = None  # From here on, None means the file is plain.
        elif passphrase is None:
            raise ImportRefused("passphrase_needed")
        listed = {entry.id: entry.name for entry in registry.households()}
        id_ = _new_id(registry, listed)
        unreadable = ImportRefused("unreadable")
        work = _step(unreadable, _new_work_folder, registry.settings.work_dir)
        try:
            prepared = work / "prepared.sqlite3"
            name = _step(
                unreadable, _prepare, registry, prepared, id_, data, passphrase, listed, name
            )
            _step(BackupFailed("copy_failed"), _put_in_place, registry, id_, prepared, name)
        finally:
            shutil.rmtree(work, onexc=_log_not_removed)
        return HouseholdEntry(id_, f"households/{id_}.sqlite3", name)


def _step[**P, T](failure: Exception, run: Callable[P, T], *args: P.args, **kwargs: P.kwargs) -> T:
    """Run one part. If it fails, only a code gets out, never a value, a name or a path."""
    try:
        return run(*args, **kwargs)
    except ImportRefused:
        raise
    except RestoreRefused as refused:
        failure = ImportRefused(refused.code)
    except Exception as error:  # An odd file can fail anywhere, with any class of error.
        if _is_full(getattr(error, "orig", error)):
            failure = BackupFailed("no_space")
    raise failure


def _new_id(registry: HouseholdRegistry, listed: dict[str, str]) -> str:
    """One that isn't listed, and that no file has: a file left there would be replaced."""
    while True:
        id_ = secrets.token_hex(8)
        file = registry.settings.households_dir / f"{id_}.sqlite3"
        if id_ not in listed and not os.path.lexists(file):
            return id_


def _prepare(
    registry: HouseholdRegistry,
    prepared: Path,
    id_: str,
    data: bytes,
    passphrase: str | None,
    listed: dict[str, str],
    asked: str | None,
) -> str:
    """Make the new household's file from `data`, and give its name."""
    key = registry.server_key.for_household(id_)
    prepared.touch(mode=0o600)
    with (
        closing(_connect_source(data, passphrase, prepared.with_name("given.sqlite3"))) as source,
        closing(_connect(prepared, key, "rw")) as target,
    ):
        if isinstance(source, sqlite3.Connection):
            source.deserialize(data)
            source.setconfig(sqlite3.SQLITE_DBCONFIG_DEFENSIVE, True)
        _begin_reading(source)
        engine = engine_on(target)
        migrate(engine, _version(source))
        _check_structure(source, target)
        _check_pages(source)
        copy_rows(source, target)
        migrate(engine)
        with session_factory(engine)() as session:
            _clear_what_stays(session.connection().exec_driver_sql)
            household = session.scalars(select(Household)).one()
            set_time_zone(session, household.time_zone)
            name = _name_to_use(listed, id_, asked, household.name)
            household.name, household.uid = name, id_
            detail = "not_encrypted" if passphrase is None else "encrypted"
            record_household(session, MAINTENANCE, "household_imported", detail=detail)
            session.commit()
    check_database(prepared, key)
    return name


def _connect_source(data: bytes, passphrase: str | None, file: Path) -> _Connection:
    """Connect to the file that was given: in memory if it's plain, so it's never on the disk."""
    if passphrase is None:
        return sqlite3.connect(":memory:", isolation_level=None)
    if _opens_first_page(data, passphrase):
        file.touch(mode=0o600)
        file.write_bytes(data)
        with suppress(sqlcipher.Error):
            uri = f"{file.as_uri()}?mode=ro"
            return connect_passphrase(uri, passphrase, uri=True, isolation_level=None)
    raise ImportRefused("wrong_passphrase")


def _opens_first_page(data: bytes, passphrase: str) -> bool:
    """Check the passphrase in memory, against the code at the end of the file's first page.

    SQLCipher can't open a file from memory, and a wrong file, which may not be encrypted at all,
    mustn't reach the disk. This is SQLCipher 4's standard page layout, the one
    `connect_passphrase` promises.
    """
    page, salt = data[:4096], data[:16]
    typed = passphrase.encode(errors="surrogatepass")  # What isn't text is refused, never quoted.
    if written_as_key := _KEY.fullmatch(typed):
        key = bytes.fromhex(written_as_key[1].decode())
    else:
        key = hashlib.pbkdf2_hmac("sha512", typed, salt, 256_000, 32)
    code_key = hashlib.pbkdf2_hmac("sha512", key, bytes(byte ^ 0x3A for byte in salt), 2, 32)
    code = hmac.digest(code_key, page[16:-64] + (1).to_bytes(4, "little"), "sha512")
    return len(page) == 4096 and hmac.compare_digest(code, page[-64:])


def _begin_reading(source: _Connection) -> None:
    """Turn off what a hostile file could use, then read it for the first time."""
    for setting in (
        "trusted_schema = OFF",
        "query_only = ON",
        "cell_size_check = ON",
        "ignore_check_constraints = ON",  # Else checking its pages runs its own rules.
    ):
        source.execute(f"PRAGMA {setting}")
    source.execute("BEGIN")
    with suppress(sqlcipher.Error):  # Only from an encrypted file: a plain one's are `sqlite3`'s.
        source.execute("SELECT count(*) FROM sqlite_master").fetchone()
        return
    raise ImportRefused("wrong_passphrase")


def _version(source: _Connection) -> str:
    if _columns(source, "alembic_version") != {"version_num"}:
        raise ImportRefused("unreadable")
    versions = _versions(source)
    compared = _compare(versions, MIGRATIONS)
    if compared is DatabaseVersion.NEWER:
        raise ImportRefused("newer")
    if compared is DatabaseVersion.NONE:
        raise ImportRefused("unreadable")
    return versions[0]


def _columns(connection: _Connection, table: str) -> set[str]:
    """A table's columns. Anything that runs when it's read is refused: a view, a virtual table, or
    a column that's worked out from others."""
    kinds = [row[:3] for row in connection.execute(f"PRAGMA table_list([{table}])")]
    columns = connection.execute(f"PRAGMA table_xinfo([{table}])").fetchall()
    if kinds != [("main", table, "table")] or any(column[6] for column in columns):
        raise ImportRefused("unreadable")
    return {column[1] for column in columns}


def _check_structure(source: _Connection, target: _Connection) -> None:
    """Refuse a file that isn't made as Duckets makes one of its version.

    It compares names, never the SQL: two good files can list their rules in another order.
    """
    theirs, ours = (
        set(connection.execute("SELECT type, name FROM sqlite_master"))
        for connection in (source, target)
    )
    for type_, name in theirs ^ ours:
        # SQLite makes these itself, and another tool may have added some.
        if type_ not in ("table", "index") or not name.startswith("sqlite_"):
            raise ImportRefused("unreadable")
    for type_, name in theirs:
        if type_ == "table":  # SQLite's own too: checking its pages reads them all.
            columns = _columns(source, name)
            if (type_, name) in ours and columns != _columns(target, name):
                raise ImportRefused("unreadable")


def _check_pages(source: _Connection) -> None:
    if (
        # SQLite can read a damaged page of an encrypted file as blanks, and find nothing wrong.
        # This finds it, and does nothing on a plain file.
        source.execute("PRAGMA cipher_integrity_check").fetchall()
        # Never `integrity_check`: it runs what's in the file's indexes.
        or source.execute("PRAGMA quick_check").fetchall() != [("ok",)]
    ):
        raise ImportRefused("unreadable")


def _clear_what_stays(execute: Callable[[str], object]) -> None:
    """Again, after the update: one from an older version could have filled it."""
    for stays in STAYS - {"household.uid"}:  # The new household gets its own.
        table, _, column = stays.partition(".")
        execute(f"UPDATE {table} SET {column} = NULL" if column else f"DELETE FROM {table}")


def _put_in_place(registry: HouseholdRegistry, id_: str, prepared: Path, name: str) -> None:
    with registry.holding(id_):
        opened = False
        try:
            _swap(registry, id_, prepared, name)
            registry.open(id_)
            opened = True
        finally:
            if not opened:  # Listed or not, and whether its file is there or not.
                registry.remove(id_)
