"""Put one household back from a Full backup, while Duckets runs, or everything into a new folder.

Who can open a household is in two files: a `membership` in the household, and a link
(`user_household`) in the accounts file. When only the household comes back, people who can't
open it today must not get in again with what the backup says. When everything does, people are
as they were in the backup, but nobody is signed in and no unused link works.
"""

from __future__ import annotations

import logging
import os
import shutil
from collections.abc import Callable
from contextlib import closing, suppress
from dataclasses import dataclass
from datetime import date, datetime
from itertools import count
from pathlib import Path

from sqlalchemy import delete, insert, select
from sqlalchemy.exc import DBAPIError
from sqlcipher3 import dbapi2 as sqlcipher

from duckets.auth.directory import (
    INSTALL_MIGRATIONS,
    UserDirectory,
    _install_engine,
    record_install,
)
from duckets.backups.archive import (
    _TIME,
    ACCOUNTS,
    Backup,
    UnreadableBackup,
    Why,
    _sync_folder,
    extract,
    read_backup,
)
from duckets.backups.databases import (
    DamagedDatabase,
    DatabaseVersion,
    _check,
    _connect,
    _refusing_damage,
    _versions,
    check_database,
    database_version,
)
from duckets.backups.full import (
    BackupFailed,
    _is_full,
    _log_not_removed,
    _new_work_folder,
    make_full_backup,
)
from duckets.db.engine import MIGRATIONS, migrate, open_existing_engine, session_factory
from duckets.households.errors import HouseholdNameTaken
from duckets.households.registry import HouseholdRegistry
from duckets.households.settings import household_today_in_zone
from duckets.households.store import (
    HouseholdEntry,
    HouseholdList,
    ensure_private_dirs,
    household_name_key,
    valid_listed_name,
    valid_name,
)
from duckets.keys import ServerKey
from duckets.models import Household, SecurityEvent
from duckets.models.access import Invite, Membership
from duckets.services.security_log import MAINTENANCE, record_household
from duckets.settings import Settings

logger = logging.getLogger("duckets")


class RestoreRefused(Exception):
    """Nothing was changed.

    `code` is `unreadable`, `other_key` or `newer`; for one household `not_in_backup`, `damaged`,
    `name_invalid`, `name_taken` or `name_not_needed`; for everything `not_empty` or
    `accounts_damaged`.
    """

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class RestoredNotOpened(Exception):
    """The household was restored, but it can't be listed or opened."""


@dataclass(frozen=True)
class RestoredPerson:
    name: str
    role: str
    viewer_until: date | None


@dataclass(frozen=True)
class Restored:
    """Admins are in neither list: they can open any household."""

    people: list[RestoredPerson]  # Who can open it now.
    kept_out: list[str]  # Who can't, but could before, or could when the backup was made.


@dataclass(frozen=True)
class RestoredInstall:
    households: int  # How many were restored.
    left_out: tuple[str, ...]  # The ids of those whose copy is damaged or missing.


@dataclass(frozen=True)
class _Member:
    role: str
    viewer_until: date | None
    can_open: bool  # With a link too.


def restore_household(
    registry: HouseholdRegistry,
    directory: UserDirectory,
    backup: Backup,
    household_id: str,
    *,
    name: str | None = None,
    now: datetime | None = None,
) -> Restored:
    """Replace a household with its copy in `backup`, once today's is in a backup of its own.

    `name` is only for a household that isn't listed. Any error but `RestoredNotOpened` means the
    household's file is as it was.
    """
    return _run(
        registry,
        backup,
        lambda: _restore(registry, directory, backup, household_id, name, now),
    )


def _run[T](registry: HouseholdRegistry, backup: Backup, restore: Callable[[], T]) -> T:
    """Run either kind of restore, and give a full disk its code."""
    # `maintaining` empties that folder, and the backup would go with it.
    if backup.path.resolve().is_relative_to(registry.settings.work_dir.resolve()):
        raise RestoreRefused("unreadable")
    try:
        return restore()
    except (OSError, sqlcipher.Error, DBAPIError) as error:
        if not _is_full(getattr(error, "orig", error)):
            raise
    raise BackupFailed("no_space")


def _restore(
    registry: HouseholdRegistry,
    directory: UserDirectory,
    backup: Backup,
    household_id: str,
    name: str | None,
    now: datetime | None,
) -> Restored:
    settings, key = registry.settings, registry.server_key
    with registry.maintaining(), registry.changing_admins(30), registry.holding(household_id):
        work = _new_work_folder(settings.work_dir)
        try:
            backup = _read_again(backup)
            if household_id not in backup.manifest.households:
                raise RestoreRefused("not_in_backup")
            _refuse_another_key(backup, key, work)
            prepared = work / "prepared.sqlite3"
            name_inside = take_out(backup, household_id, prepared, key)
            listed = {entry.id: entry.name for entry in registry.households()}
            name = _name_to_use(listed, household_id, name, name_inside)

            file = settings.households_dir / f"{household_id}.sqlite3"
            is_listed = household_id in listed
            extra = [] if is_listed or not os.path.lexists(file) else [household_id]
            safety = make_full_backup(
                registry, directory, Why.RESTORE, held={household_id}, extra=extra, now=now
            )

            log, stay = None, set()
            linked = _linked(directory, household_id)
            readable = safety.good_for(household_id)
            if readable:
                with closing(_connect(file, key.for_household(household_id), "rw")) as today:
                    log = _rows(today, "SELECT * FROM security_event ORDER BY id")
                    members = _members(today, now)
                if is_listed:
                    stay = {id_ for id_, member in members.items() if member.can_open}
            if readable or not is_listed:  # Else some may have access: they lose it with the swap.
                _unlink(directory, household_id, linked - stay)
                linked &= stay
            accounts = directory.list_users()
            may_open = linked & stay & {user.id for user in accounts}

            dropped = prepare_household(
                prepared, household_id, key, backup.made_at, name=name, may_open=may_open, log=log
            )
            with closing(_connect(prepared, key.for_household(household_id), "ro")) as new:
                members = _members(new, now)
            leftover = linked - members.keys()
            restored = Restored([], [])
            for user in accounts:
                member = members.get(user.id)
                if user.is_admin:
                    continue
                if member is not None and member.can_open:
                    person = RestoredPerson(user.display_name, member.role, member.viewer_until)
                    restored.people.append(person)
                elif user.id in linked or user.id in dropped:
                    restored.kept_out.append(user.display_name)

            _swap(registry, household_id, prepared, name)
        finally:
            shutil.rmtree(work, onexc=_log_not_removed)

        # It has happened, so from here on a failure can't be reported as if it hadn't.
        try:
            _unlink(directory, household_id, leftover)
        except Exception as error:  # Without a membership the link lets nobody in.
            logger.warning("Links not removed after a restore: %s", type(error).__name__)
        try:
            registry.open(household_id)
            return restored
        except Exception as error:
            logger.warning("Restored household not opened: %s", type(error).__name__)
        raise RestoredNotOpened


def restore_everything(registry: HouseholdRegistry, backup: Backup) -> RestoredInstall:
    """Put a whole backup into a data folder that has no data in it yet."""
    return _run(registry, backup, lambda: _restore_everything(registry, backup))


def has_data(settings: Settings) -> bool:
    """Whether a data folder has anything in it that restoring everything could write over."""
    accounts = settings.install_db_path
    # SQLite would play a journal left there into the restored file.
    files = accounts, accounts.with_name(f"{accounts.name}-journal"), settings.list_path
    if any(os.path.lexists(file) for file in files):
        return True
    try:
        return bool(os.listdir(settings.households_dir))
    except FileNotFoundError:
        return False


def _restore_everything(registry: HouseholdRegistry, backup: Backup) -> RestoredInstall:
    settings, key = registry.settings, registry.server_key
    with registry.maintaining():
        if has_data(settings):
            raise RestoreRefused("not_empty")
        work = _new_work_folder(settings.work_dir)
        try:
            backup = _read_again(backup)
            accounts = work / "install.sqlite3"
            _refuse_another_key(backup, key, work)
            if not _extract_sound(
                backup, ACCOUNTS, accounts, key.for_accounts(), INSTALL_MIGRATIONS
            ):
                raise RestoreRefused("accounts_damaged")
            inside, left_out = {}, []
            for id_ in backup.manifest.households:
                target = work / f"{id_}.sqlite3"
                try:
                    inside[id_] = take_out(backup, id_, target, key)
                except RestoreRefused as refused:
                    if refused.code != "damaged":
                        raise
                    target.unlink(missing_ok=True)
                    left_out.append(id_)
            names = _names(inside)
            for id_, name in names.items():
                prepare_household(work / f"{id_}.sqlite3", id_, key, backup.made_at, name=name)
            _prepare_accounts(accounts, key, list(names), backup.made_at)
            _put_in_place(settings, work, names)
            return RestoredInstall(len(names), tuple(left_out))
        finally:
            shutil.rmtree(work, onexc=_log_not_removed)


def _names(inside: dict[str, str]) -> dict[str, str]:
    """Each household's own name, or a new one if it can't be listed or another one has it."""
    names, used = {}, set()
    for id_, name in inside.items():
        if valid_listed_name(name) and household_name_key(name) not in used:
            names[id_] = name
            used.add(household_name_key(name))
    numbered = (f"Household {number}" for number in count(1))
    free = (name for name in numbered if household_name_key(name) not in used)
    return {id_: names.get(id_) or next(free) for id_ in inside}


def _prepare_accounts(
    target: Path, key: ServerKey, household_ids: list[str], made_at: datetime
) -> None:
    """Bring it up to date, and forget every way in that may have ended since the backup."""
    engine = _install_engine(target, key.for_accounts())
    try:
        UserDirectory._migrate(engine)
        with engine.connect() as connection:
            connection.info["duckets_write"] = True  # Else this engine begins no transaction.
            with connection.begin():
                for table in ("session", "totp_pending", "job"):
                    connection.exec_driver_sql(f"DELETE FROM {table}")
                for table in ("reset_token", "admin_invite"):
                    connection.exec_driver_sql(f"DELETE FROM {table} WHERE used_at IS NULL")
                marks = ", ".join("?" for _id in household_ids)
                connection.exec_driver_sql(
                    f"DELETE FROM user_household WHERE household_id NOT IN ({marks})",
                    tuple(household_ids),
                )
                connection.exec_driver_sql("UPDATE backup_state SET last_folder = NULL")
                detail = made_at.strftime(_TIME)
                record_install(connection, "install_restored", maintenance=True, detail=detail)
    finally:
        engine.dispose()


def _put_in_place(settings: Settings, work: Path, names: dict[str, str]) -> None:
    """All of it or none: the accounts file goes last, and after a failure nothing is left."""
    ensure_private_dirs(settings)
    files = [settings.households_dir / f"{id_}.sqlite3" for id_ in names]
    try:
        for file in files:
            os.replace(work / file.name, file)
        _sync_folder(settings.households_dir)
        households = HouseholdList(settings)
        for id_, name in names.items():
            households.add(HouseholdEntry(id_, f"households/{id_}.sqlite3", name))
        os.replace(work / "install.sqlite3", settings.install_db_path)
        _sync_folder(settings.data_dir)
    except BaseException:  # A Ctrl-C too, which can come just after the accounts file is in place.
        for file in (settings.install_db_path, settings.list_path, *files):
            with suppress(OSError):
                file.unlink()
        raise


def prepare_household(
    target: Path,
    household_id: str,
    key: ServerKey,
    made_at: datetime,
    *,
    name: str | None = None,
    may_open: set[str] | None = None,
    log: list[dict] | None = None,
) -> list[str]:
    """Get a file from `take_out` ready to replace a household's. `made_at` is the backup's time.

    Only people in `may_open` keep their membership: give the ids of the rest. `log` replaces its
    security log. None leaves the name, the people or the log as the backup has them.
    """
    its_key = key.for_household(household_id)
    engine = open_existing_engine(target, its_key)
    try:
        migrate(engine)
        with session_factory(engine)() as session:
            session.execute(delete(Invite).where(Invite.used_at.is_(None)))
            dropped = []
            if may_open is not None:
                members = session.scalars(select(Membership.user_id)).all()
                dropped = [id_ for id_ in members if id_ not in may_open]
                session.execute(delete(Membership).where(Membership.user_id.in_(dropped)))
            if log is not None:
                session.execute(delete(SecurityEvent))
                if log:
                    session.execute(insert(SecurityEvent), log)
            detail = made_at.strftime(_TIME)
            record_household(session, MAINTENANCE, "household_restored", detail=detail)
            if name is not None:
                session.get_one(Household, 1).name = name
            session.commit()
    finally:
        engine.dispose()
    try:
        check_database(target, its_key)
        return dropped
    except DamagedDatabase:  # It was sound when it came out of the backup.
        pass
    raise BackupFailed("copy_failed")


def household_names(backup: Backup, key: ServerKey, folder: Path) -> dict[str, str | None]:
    """The households in a backup, by id. A name is None when its file can't be read."""
    backup = _read_again(backup)
    _refuse_another_key(backup, key, folder)
    names = {}
    for id_ in backup.manifest.households:
        target = folder / f"{id_}.sqlite3"
        try:
            names[id_] = take_out(backup, id_, target, key)
        except RestoreRefused:
            names[id_] = None
        finally:
            target.unlink(missing_ok=True)
    return names


def is_damaged(file: Path, key: bytes) -> bool:
    """Whether today's household would be left out of the safety backup, and so lost."""
    if file.is_symlink() or not file.is_file():  # Missing, as a backup sees it.
        return False
    try:
        # As a backup opens it: read-only can't recover the file after a crash.
        with closing(_connect(file, key, "rw")) as connection:
            _refusing_damage(_check, connection)
        return False
    except DamagedDatabase:
        return True


def _read_again(backup: Backup) -> Backup:
    """It may have changed since it was listed."""
    try:
        return read_backup(backup.path)
    except UnreadableBackup:
        pass
    raise RestoreRefused("unreadable")


def _refuse_another_key(backup: Backup, key: ServerKey, folder: Path) -> None:
    """Say so first: with another key, every household in it looks damaged."""
    if not backup.good_for(ACCOUNTS):
        return
    target = folder / "accounts.sqlite3"
    opens = True
    try:
        extract(backup, ACCOUNTS, target)
        with closing(_connect(target, key.for_accounts(), "ro")) as connection:
            _refusing_damage(_versions, connection)
    except UnreadableBackup:  # This entry is bad, which says nothing about the key.
        pass
    except DamagedDatabase:
        opens = False
    finally:
        target.unlink(missing_ok=True)
    if not opens:
        raise RestoreRefused("other_key")


def take_out(backup: Backup, household_id: str, target: Path, key: ServerKey) -> str:
    """Copy a household out to `target`, in a folder of the caller's own, and give its name.

    It's refused unless it's sound and the right one. The caller removes the file, even then.
    """
    its_key, inside = key.for_household(household_id), None
    if _extract_sound(backup, household_id, target, its_key, MIGRATIONS):
        with closing(_connect(target, its_key, "ro")) as connection:
            inside = connection.execute("SELECT uid, name FROM household WHERE id = 1").fetchone()
    if inside is None or inside[0] != household_id:
        raise RestoreRefused("damaged")
    return inside[1]


def _extract_sound(backup: Backup, id_: str, target: Path, key: bytes, migrations: Path) -> bool:
    """Copy a database out, and say whether it's sound. A newer Duckets' one is refused."""
    version = DatabaseVersion.NONE
    if backup.good_for(id_):
        try:
            extract(backup, id_, target)
            check_database(target, key)
            version = database_version(target, key, migrations)
        except (UnreadableBackup, DamagedDatabase):
            pass
    if version is DatabaseVersion.NEWER:
        raise RestoreRefused("newer")
    return version is not DatabaseVersion.NONE


def _name_to_use(listed: dict[str, str], household_id: str, asked: str | None, inside: str) -> str:
    if household_id in listed:
        if asked is not None:
            raise RestoreRefused("name_not_needed")
        return listed[household_id]
    name = inside if asked is None else asked
    if not (valid_listed_name(name) if asked is None else valid_name(name)):
        raise RestoreRefused("name_invalid")
    if household_name_key(name) in map(household_name_key, listed.values()):
        raise RestoreRefused("name_taken")
    return name


def _swap(registry: HouseholdRegistry, household_id: str, prepared: Path, name: str) -> None:
    try:
        registry.replace_file(household_id, prepared, name)
        return
    except HouseholdNameTaken:  # By a household made since the name was checked.
        pass
    raise RestoreRefused("name_taken")


def _rows(connection: sqlcipher.Connection, query: str) -> list[dict]:
    cursor = connection.execute(query)
    columns = [column[0] for column in cursor.description]
    return [dict(zip(columns, row, strict=True)) for row in cursor]


def _members(connection: sqlcipher.Connection, now: datetime | None) -> dict[str, _Member]:
    (household,) = _rows(connection, "SELECT time_zone FROM household")
    today = household_today_in_zone(household["time_zone"], now)
    members = {}
    for row in _rows(connection, "SELECT user_id, role, viewer_until FROM membership"):
        until = row["viewer_until"] and date.fromisoformat(row["viewer_until"])
        members[row["user_id"]] = _Member(row["role"], until, until is None or until >= today)
    return members


def _linked(directory: UserDirectory, household_id: str) -> set[str]:
    with directory.read() as connection:
        query = "SELECT user_id FROM user_household WHERE household_id = ?"
        return {row[0] for row in connection.exec_driver_sql(query, (household_id,))}


def _unlink(directory: UserDirectory, household_id: str, user_ids: set[str]) -> None:
    if not user_ids:  # Don't wait for the accounts file, or fail, over nothing.
        return
    with directory.transaction() as connection:
        for user_id in user_ids:
            connection.exec_driver_sql(
                "DELETE FROM user_household WHERE user_id = ? AND household_id = ?",
                (user_id, household_id),
            )
