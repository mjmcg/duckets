"""Make a Full backup: the accounts file and every household, encrypted as they are."""

from __future__ import annotations

import errno
import logging
import os
import shutil
import stat
import tempfile
from collections.abc import Callable, Iterable, Set
from contextlib import AbstractContextManager, nullcontext
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sqlalchemy import Connection
from sqlcipher3 import dbapi2 as sqlcipher

from duckets import __version__
from duckets.auth.directory import UserDirectory
from duckets.backups.archive import (
    ACCOUNTS,
    Backup,
    Manifest,
    UnreadableBackup,
    Why,
    backup_files,
    backup_name,
    delete_leftovers,
    write_archive,
)
from duckets.backups.databases import DamagedDatabase, copy_database
from duckets.backups.state import read_state, remember_folder
from duckets.households.registry import HouseholdRegistry
from duckets.keys import _PLAIN_HEADER, ServerKey
from duckets.settings import Settings

logger = logging.getLogger("duckets")


class BackupFailed(Exception):
    """No backup was made.

    `code` is `folder_missing`, `folder_empty`, `folder_unusable`, `no_space` or `copy_failed`.
    """

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def make_full_backup(
    registry: HouseholdRegistry,
    directory: UserDirectory,
    why: Why,
    *,
    held: Set[str] = frozenset(),
    extra: Iterable[str] = (),
    now: datetime | None = None,
) -> Backup:
    """Back up everything. The caller is inside `registry.maintaining()`, and holds `held`."""
    settings = registry.settings
    with directory.read() as connection:
        empty = suddenly_empty(settings, connection)
    if empty and why is not Why.HAND:
        raise BackupFailed("folder_empty")
    made = write_full_backup(
        settings,
        registry.server_key,
        list(dict.fromkeys([*registry.ids(), *extra])),
        why,
        folder=settings.backup_folder,
        hold=lambda id_: nullcontext() if id_ in held else registry.holding(id_),
        now=now,
    )
    try:
        with directory.transaction() as connection:
            remember_folder(connection, settings.backup_folder)
    except Exception as error:  # The backup is there and good, so it still counts.
        logger.warning("Backup folder not remembered: %s", type(error).__name__)
    return made


def suddenly_empty(settings: Settings, connection: Connection) -> bool:
    """Whether the set folder had backups last time and has none now, as if its drive is away."""
    folder = settings.backup_folder
    if folder == settings.default_backup_folder:
        return False
    if read_state(connection).last_folder != str(folder):
        return False
    return _step("folder_unusable", lambda: folder.is_dir() and not backup_files(folder))


def write_full_backup(
    settings: Settings,
    key: ServerKey,
    household_ids: Iterable[str],
    why: Why,
    *,
    folder: Path,
    hold: Callable[[str], AbstractContextManager[None]],
    now: datetime | None = None,
) -> Backup:
    """Copy each database inside `hold`, then write them all to one ZIP in `folder`."""
    _step("folder_unusable", _check_folder, folder, folder == settings.default_backup_folder)
    folders = {folder, settings.backup_folder, settings.default_backup_folder}
    for each in folders:
        delete_leftovers(each)
    work = _step("copy_failed", _new_work_folder, settings.work_dir)
    try:
        sources = {id_: settings.households_dir / f"{id_}.sqlite3" for id_ in household_ids}
        manifest_ids = tuple(sources)
        sources[ACCOUNTS] = settings.install_db_path
        _step("folder_unusable", _check_space, sources.values(), work, folder)

        made_at = (now or datetime.now(UTC)).astimezone(UTC).replace(microsecond=0)
        while any(os.path.lexists(each / backup_name(made_at, why)) for each in folders):
            made_at += timedelta(seconds=1)

        files, problems = {}, {}
        for id_, source in sources.items():
            target = work / f"{id_}.sqlite3"
            its_key = key.for_accounts() if id_ == ACCOUNTS else key.for_household(id_)
            with nullcontext() if id_ == ACCOUNTS else hold(id_):
                problem = _step("copy_failed", _copy, source, target, its_key)
            if problem is not None:
                problems[id_] = problem
            if problem != "missing":
                files[id_] = target
        manifest = Manifest(made_at, why, __version__, manifest_ids, problems)
        return _step("folder_unusable", write_archive, folder, manifest, files)
    finally:
        shutil.rmtree(work, onexc=_log_not_removed)


def _log_not_removed(_function: object, _path: str, error: BaseException) -> None:
    """Go on to the next file. The next `maintaining` tries again."""
    logger.warning("Backup working files not removed: %s", type(error).__name__)


def same_disk(one: Path, other: Path) -> bool:
    return one.stat().st_dev == other.stat().st_dev


def _step[**P, T](code: str, run: Callable[P, T], *args: P.args, **kwargs: P.kwargs) -> T:
    """Run one part of a backup. If it fails, only a code gets out, never a path."""
    try:
        return run(*args, **kwargs)
    except UnreadableBackup:  # What was just written doesn't read back.
        code = "copy_failed"
    except (OSError, sqlcipher.Error) as error:
        if _is_full(error):
            code = "no_space"
    raise BackupFailed(code)


def _is_full(error: Exception) -> bool:
    if isinstance(error, OSError):
        return error.errno in (errno.ENOSPC, errno.EDQUOT)
    return isinstance(error, sqlcipher.OperationalError) and "full" in str(error)


def _check_folder(folder: Path, ours: bool) -> None:
    """Only the default folder is ever made: a set one that isn't there is a drive that's away."""
    if ours:
        folder.mkdir(mode=0o700, exist_ok=True)
    try:
        info = folder.stat()
    except FileNotFoundError:
        info = None
    if info is None:
        raise BackupFailed("folder_missing")
    if not stat.S_ISDIR(info.st_mode):
        raise NotADirectoryError


def _new_work_folder(work_dir: Path) -> Path:
    work_dir.mkdir(mode=0o700, exist_ok=True)
    return Path(tempfile.mkdtemp(dir=work_dir))


def _check_space(sources: Iterable[Path], work: Path, folder: Path) -> None:
    """The copies and the ZIP exist at the same time, so one disk needs room for both."""
    needed = 0
    for source in sources:
        try:
            needed += source.lstat().st_size
        except FileNotFoundError:
            continue
    if same_disk(work, folder):
        needed *= 2
    if any(shutil.disk_usage(each).free < needed for each in (work, folder)):
        raise BackupFailed("no_space")


def _copy(source: Path, target: Path, key: bytes) -> str | None:
    """Copy one database and give its problem, if it has one."""
    try:
        if not stat.S_ISREG(source.lstat().st_mode):
            return "missing"
    except FileNotFoundError:
        return "missing"
    try:
        copy_database(source, target, key)
        return None
    except DamagedDatabase:
        pass
    # The raw bytes are the best there is, unless anyone could read them: then it isn't Duckets'
    # own file. Only here: closing a database that's in use this way drops SQLite's locks on it.
    with source.open("rb") as file:
        plain = file.read(len(_PLAIN_HEADER)) == _PLAIN_HEADER
    if plain:
        target.unlink()  # It's still empty.
        return "missing"
    shutil.copyfile(source, target)
    return "damaged"
