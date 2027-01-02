"""What's in the backup folder, and whether an Admin should be warned about it."""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from sqlalchemy import Connection

from duckets.auth.directory import UserDirectory
from duckets.backups.archive import (
    Backup,
    UnreadableBackup,
    _name_parts,
    backup_files,
    read_backup,
)
from duckets.backups.check import _folder_is_missing, _is_gone
from duckets.backups.full import BackupFailed, suddenly_empty
from duckets.backups.state import BackupState, read_state
from duckets.jobs import JobKind, JobRun, JobStore
from duckets.settings import Settings

_TOO_OLD = timedelta(days=3)
_AHEAD = timedelta(days=1)
_NOT_FAILED = ("ok", "household_damaged", "stopped")
AWAY = ("folder_missing", "folder_unusable")  # Nobody can tell what's in it.

logger = logging.getLogger("duckets")


@dataclass(frozen=True)
class Look:
    backups: list[Backup]  # Newest first. Without the set folder's when `problem` is in AWAY.
    problem: str | None  # `folder_missing`, `folder_unusable` or `folder_empty`.


def look(settings: Settings, connection: Connection) -> Look:
    """Read both folders, each by itself: one that's away mustn't hide what's in the other."""
    found: dict[str, Backup] = {}
    problem = None
    if settings.backup_folder != settings.default_backup_folder:
        try:
            there = _read_folder(settings.backup_folder)
            # After reading it: if its drive went away meanwhile, its files only looked deleted.
            if _folder_is_missing(settings):
                problem = "folder_missing"
            else:
                found = there
                if suddenly_empty(settings, connection):
                    problem = "folder_empty"
        except (OSError, BackupFailed):
            found, problem = {}, "folder_unusable"
    try:
        # By name: two paths can lead to one file, and one name in both is one backup.
        found = _read_folder(settings.default_backup_folder) | found
    except OSError:
        problem = problem or "folder_unusable"
    newest_first = sorted(
        found.values(), key=lambda backup: (backup.made_at, backup.name), reverse=True
    )
    return Look(newest_first, problem)


def _read_folder(folder: Path) -> dict[str, Backup]:
    found = {}
    for path in backup_files(folder):
        try:
            found[path.name] = read_backup(path)
        except (UnreadableBackup, OSError):
            if not _is_gone(path):
                made_at, why = _name_parts(path.name)
                found[path.name] = Backup(path, made_at, why, None)
    return found


def backup_warning(
    seen: Look, state: BackupState, daily: JobRun | None, now: datetime
) -> str | None:
    """Which warning to show, if any. `daily` is the last daily backup that ended."""
    counted = [
        backup
        for backup in seen.backups
        if backup.manifest is not None
        and backup.name not in state.bad
        and backup.made_at <= now + _AHEAD
    ]
    if daily is not None and daily.result not in _NOT_FAILED:
        # With a problem, what's listed is only from before the folder was set.
        in_folder = counted and seen.problem is None
        last = counted[0].made_at if in_folder else daily.succeeded_at
        if last is None:
            return "none_yet"
        if now - last > _TOO_OLD:
            return "no_backup"
    if counted and seen.problem is None and counted[0].manifest.problems:
        whole = (backup for backup in counted if not backup.manifest.problems)
        if now - next(whole, counted[-1]).made_at > _TOO_OLD:
            return "incomplete"
    listed = {backup.name for backup in seen.backups}
    for name, mark in state.bad.items():
        if mark == "damaged" and (name in listed or seen.problem in AWAY):
            return "damaged"
    return None


class BackupWarning:
    """The warning, from the last look at the folder, so no request has to wait for its drive."""

    def __init__(self, settings: Settings, directory: UserDirectory, jobs: JobStore) -> None:
        self._settings = settings
        self._directory = directory
        self._jobs = jobs
        self._refreshing = threading.Lock()
        self._kept: tuple[Look, BackupState, JobRun | None] | None = None

    @property
    def seen(self) -> Look | None:
        """What was in the folder at the last look, or None before the first."""
        return self._kept[0] if self._kept is not None else None

    def refresh(self) -> None:
        """Look again. One at a time, so a slow look can't put an old answer over a newer one."""
        with self._refreshing:
            try:
                with self._directory.read() as connection:
                    seen = look(self._settings, connection)
                    state = read_state(connection)
                self._kept = seen, state, self._jobs.ended(JobKind.BACKUP, "")
            except Exception as error:
                logger.warning("Backup folder not looked at: %s", type(error).__name__)

    def current(self, now: datetime) -> str | None:
        return backup_warning(*self._kept, now) if self._kept is not None else None
