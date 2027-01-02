"""The accounts file's one row about backups. `last_folder` is a path: never log or show it."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy import Connection


@dataclass(frozen=True)
class BackupState:
    keep_daily: int
    keep_weekly: int
    last_folder: str | None
    bad: dict[str, str]  # A backup's name to "damaged" or "other_key".


def read_state(connection: Connection) -> BackupState:
    keep_daily, keep_weekly, last_folder, bad = connection.exec_driver_sql(
        "SELECT keep_daily, keep_weekly, last_folder, bad FROM backup_state"
    ).one()
    return BackupState(keep_daily, keep_weekly, last_folder, json.loads(bad))


def remember_folder(connection: Connection, folder: Path) -> None:
    connection.exec_driver_sql("UPDATE backup_state SET last_folder = ?", (str(folder),))


def forget_folder(connection: Connection) -> None:
    """Call it when someone deletes the folder's last backup: it's empty on purpose now."""
    connection.exec_driver_sql("UPDATE backup_state SET last_folder = NULL")


def save_keep(connection: Connection, daily: int, weekly: int) -> None:
    connection.exec_driver_sql(
        "UPDATE backup_state SET keep_daily = ?, keep_weekly = ?", (daily, weekly)
    )


def save_bad(connection: Connection, bad: dict[str, str]) -> None:
    connection.exec_driver_sql("UPDATE backup_state SET bad = ?", (json.dumps(bad),))
