"""Which backups to delete after a new daily one."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from datetime import date, datetime, timedelta

from duckets.backups.archive import ACCOUNTS, Backup, Why
from duckets.backups.state import BackupState

_KEPT_FOR = timedelta(days=30)  # Those made before an update, a restore or a delete.
_AHEAD = timedelta(days=1)


def to_delete(
    backups: list[Backup],
    state: BackupState,
    listed_ids: Iterable[str],
    now: datetime,
    local: Callable[[datetime], date],
) -> list[Backup]:
    """Give the backups that are no longer needed. `local` turns a time into the server's date.

    One that can't be read, is marked bad or is dated ahead isn't counted or deleted: counted, it
    would push out a good one.
    """
    sound = sorted(
        (
            backup
            for backup in backups
            if backup.manifest is not None
            and backup.name not in state.bad
            and backup.made_at <= now + _AHEAD
        ),
        key=lambda backup: backup.made_at,
        reverse=True,
    )
    days: dict[date, Backup] = {}
    for backup in sound:
        if backup.why is Why.DAILY:
            days.setdefault(local(backup.made_at), backup)
    # Calendar weeks: weeks counted back from today would move, and nothing would get old enough.
    weeks: dict[tuple[int, int], Backup] = {}
    for day, backup in days.items():
        weeks.setdefault(day.isocalendar()[:2], backup)
    daily = list(days.values())[: state.keep_daily]
    weekly = [backup for backup in weeks.values() if backup not in daily][: state.keep_weekly]
    last_good = [
        next((backup for backup in sound if backup.good_for(id_)), None)
        for id_ in (ACCOUNTS, *listed_ids)
    ]
    # By name, as the marks are: two folders can be one, and hold the same file twice.
    kept = {backup.name for backup in (*daily, *weekly, *last_good) if backup is not None}
    return [
        backup
        for backup in sound
        if backup.name not in kept
        and backup.why is not Why.HAND
        and (backup.why is Why.DAILY or now - backup.made_at > _KEPT_FOR)
    ]
