"""The jobs Duckets runs by itself: how each one's latest run went, and when the next is due."""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import astuple, dataclass, replace
from datetime import UTC, date, datetime, timedelta
from enum import Enum, StrEnum, auto

from duckets.auth.directory import UserDirectory
from duckets.backups.archive import Why, list_backups
from duckets.backups.full import BackupFailed, make_full_backup
from duckets.backups.keep import to_delete
from duckets.backups.state import read_state
from duckets.households.errors import HouseholdBusy
from duckets.households.registry import HouseholdRegistry

_WORKED = ("ok", "damage_found")  # A check that finds damage has done its work.
_WAITS = [timedelta(minutes=minutes) for minutes in (5, 15, 60)]
_BACKUP_TIME = timedelta(hours=3)
_CHECK_EVERY = timedelta(days=7)

logger = logging.getLogger("duckets")


class JobKind(StrEnum):
    QUICKEN = "quicken"
    PRICES = "prices"
    BACKUP = "backup"
    CHECK = "check"


@dataclass(frozen=True)
class JobRun:
    kind: JobKind
    household_id: str  # "" for a job that belongs to the install.
    started_at: datetime
    finished_at: datetime | None  # None while it runs, or if a crash ended it.
    succeeded_at: datetime | None  # The last time it worked, in this run or an earlier one.
    result: str | None  # A code, never a name or a path.
    tries: int  # Failures since its last usual time.


class Due(Enum):
    USUAL = auto()  # Its usual time, which starts the count of failures again.
    AGAIN = auto()  # Another try after a failure.


def quicken_due(run: JobRun | None, now: datetime, *, first: bool) -> Due | None:
    """At each start. `first`, here and below: this is the first look since starting."""
    return Due.USUAL if first else _again(run, now)


def prices_due(
    last_pass: datetime | None, now: datetime, interval: timedelta, market_open: bool
) -> bool:
    """At the start, then while the market is open. A failure waits for the next pass."""
    if last_pass is None:
        return True
    return market_open and not now - interval < last_pass <= now


def backup_due(
    run: JobRun | None, now: datetime, local: Callable[[datetime], datetime], *, first: bool
) -> Due | None:
    """Once a day, from 3:00 on or at the start. `local` turns a time into the server's own."""
    today = local(now).date()
    worked, tried = _times(run, now)
    if worked is not None and local(worked).date() == today:
        return None
    damaged = tried is not None and run.result == "household_damaged"
    if damaged and local(tried).date() == today:  # Another copy of a damaged file doesn't help.
        return None

    def backup_day(at: datetime) -> date:
        return (local(at) - _BACKUP_TIME).date()

    if first or (
        backup_day(now) == today and (tried is None or backup_day(tried) < backup_day(now))
    ):
        return Due.USUAL
    return None if damaged else _again(run, now)


def check_due(
    run: JobRun | None, now: datetime, local: Callable[[datetime], datetime], *, first: bool
) -> Due | None:
    """A week after it last worked. After its last try fails, the next day."""
    worked, tried = _times(run, now)
    if worked is not None and now - worked < _CHECK_EVERY:
        return None
    if first or tried is None or run.tries == 0:
        return Due.USUAL
    if run.tries > len(_WAITS) and local(tried).date() < local(now).date():
        return Due.USUAL
    return _again(run, now)


def _times(run: JobRun | None, now: datetime) -> tuple[datetime | None, datetime | None]:
    """When it last worked and last ended. A time ahead (the clock was wrong) counts as never."""
    times = (run.succeeded_at, run.finished_at) if run is not None else (None, None)
    worked, tried = (at if at is not None and at <= now else None for at in times)
    return worked, tried


def _again(run: JobRun | None, now: datetime) -> Due | None:
    _worked, tried = _times(run, now)
    if tried is None or not 1 <= run.tries <= len(_WAITS):
        return None
    return Due.AGAIN if now - tried >= _WAITS[run.tries - 1] else None


def server_time(at: datetime) -> datetime:
    """A time as this computer's own clock shows it."""
    return at.astimezone()


def daily_backup(registry: HouseholdRegistry, directory: UserDirectory) -> str:
    """Make a Full backup, then delete the old ones. Gives the job's result."""
    try:
        with registry.maintaining():
            made = make_full_backup(registry, directory, Why.DAILY)
            _delete_old(registry, directory)
    except BackupFailed as failed:
        return failed.code
    except HouseholdBusy:
        return "busy"
    return "household_damaged" if made.manifest.problems else "ok"


def _delete_old(registry: HouseholdRegistry, directory: UserDirectory) -> None:
    """Whatever goes wrong here, the new backup is there and good, so it still counts."""
    try:
        with directory.read() as connection:
            state = read_state(connection)
        old = to_delete(
            list_backups(registry.settings),
            state,
            registry.ids(),
            datetime.now(UTC),
            lambda at: server_time(at).date(),
        )
    except Exception as error:
        logger.warning("Old backup not deleted: %s", type(error).__name__)
        return
    for backup in old:
        try:
            backup.path.unlink()
        except OSError as error:
            logger.warning("Old backup not deleted: %s", type(error).__name__)


class JobStore:
    """Each job's latest run, in memory and in the accounts file.

    What's due comes from memory, so a job whose result can't be saved isn't run again and again.
    """

    def __init__(self, directory: UserDirectory) -> None:
        self._directory = directory
        with directory.read() as connection:
            rows = connection.exec_driver_sql(
                "SELECT kind, household_id, started_at, finished_at, succeeded_at, result, tries "
                "FROM job"
            ).all()
        self._runs = {}
        for kind, household_id, *stamps, result, tries in rows:
            times = [stamp and datetime.fromisoformat(stamp) for stamp in stamps]
            run = JobRun(JobKind(kind), household_id, *times, result, tries)
            self._runs[run.kind, run.household_id] = run
        self._running: set[tuple[JobKind, str]] = set()
        self._ended = {
            key: run if run.finished_at is not None else replace(run, result="stopped")
            for key, run in self._runs.items()
        }

    def get(self, kind: JobKind, household_id: str) -> JobRun | None:
        return self._runs.get((kind, household_id))

    def is_running(self, kind: JobKind, household_id: str) -> bool:
        return (kind, household_id) in self._running

    def ended(self, kind: JobKind, household_id: str) -> JobRun | None:
        """The last run that ended, also while a new one runs. One cut off is `stopped`."""
        return self._ended.get((kind, household_id))

    def started(
        self, kind: JobKind, household_id: str, now: datetime, *, retry: bool = False
    ) -> None:
        last = self.get(kind, household_id)
        succeeded_at = last.succeeded_at if last is not None else None
        tries = last.tries if last is not None and retry else 0
        self._running.add((kind, household_id))
        self._save(JobRun(kind, household_id, now, None, succeeded_at, None, tries))

    def finished(self, kind: JobKind, household_id: str, now: datetime, result: str) -> None:
        run = replace(self._runs[kind, household_id], finished_at=now, result=result)
        if result in _WORKED:
            run = replace(run, succeeded_at=now, tries=0)
        else:
            run = replace(run, tries=run.tries + 1)
        self._ended[kind, household_id] = run  # Before it stops running: a page reads both.
        self._running.discard((kind, household_id))
        self._save(run)

    def _save(self, run: JobRun) -> None:
        self._runs[run.kind, run.household_id] = run
        row = tuple(
            value.astimezone(UTC).isoformat(timespec="microseconds")
            if isinstance(value, datetime)
            else value
            for value in astuple(run)
        )
        try:
            with self._directory.transaction() as connection:
                connection.exec_driver_sql(
                    "INSERT OR REPLACE INTO job (kind, household_id, started_at, finished_at, "
                    "succeeded_at, result, tries) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    row,
                )
        except Exception as error:
            logger.warning("Job not saved: %s", type(error).__name__)
