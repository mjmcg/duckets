"""Bring a Household backup into Duckets, always as a new household.

The file is hostile: anyone may have made it. Duckets makes a new, empty household of the file's
version, and copies values into it. Nothing of the file's is ever run, or attached to a database of
Duckets'.
"""

from __future__ import annotations

import os
import secrets
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path

from sqlalchemy import select

from duckets.backups.databases import _connect, _versions, check_database
from duckets.backups.full import _log_not_removed, _new_work_folder
from duckets.backups.household import _Connection, copy_rows
from duckets.backups.restore import _name_to_use, _swap
from duckets.db.engine import connect_passphrase, engine_on, migrate, session_factory
from duckets.households.registry import HouseholdRegistry
from duckets.households.settings import set_time_zone
from duckets.households.store import HouseholdEntry
from duckets.models import Household
from duckets.services.security_log import MAINTENANCE, record_household


def needs_passphrase(data: bytes) -> bool:
    return not data.startswith(b"SQLite format 3\0")


def import_household(
    registry: HouseholdRegistry,
    data: bytes,
    *,
    name: str | None = None,
    passphrase: str | None = None,
) -> HouseholdEntry:
    """Make a new household from a Household backup. Only Admins can open it.

    `name` is used instead of the one in the file.
    """
    with registry.maintaining():
        if not needs_passphrase(data):
            passphrase = None
        listed = {entry.id: entry.name for entry in registry.households()}
        id_ = _new_id(registry, listed)
        work = _new_work_folder(registry.settings.work_dir)
        try:
            prepared = work / "prepared.sqlite3"
            name = _prepare(registry, prepared, id_, data, passphrase, listed, name)
            _put_in_place(registry, id_, prepared, name)
        finally:
            shutil.rmtree(work, onexc=_log_not_removed)
        return HouseholdEntry(id_, f"households/{id_}.sqlite3", name)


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
        if passphrase is None:
            source.deserialize(data)
        source.execute("BEGIN")
        engine = engine_on(target)
        migrate(engine, _versions(source)[0])
        copy_rows(source, target)
        migrate(engine)
        with session_factory(engine)() as session:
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
    """Open the file that was given: in memory if it's plain, so it's never on Duckets' disk."""
    if passphrase is None:
        return sqlite3.connect(":memory:", isolation_level=None)
    file.touch(mode=0o600)
    file.write_bytes(data)
    uri = f"{file.as_uri()}?mode=ro"
    return connect_passphrase(uri, passphrase, uri=True, isolation_level=None)


def _put_in_place(registry: HouseholdRegistry, id_: str, prepared: Path, name: str) -> None:
    with registry.holding(id_):
        _swap(registry, id_, prepared, name)
        registry.open(id_)
