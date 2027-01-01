"""The jobs Duckets runs by itself: how each one's latest run went."""

from __future__ import annotations

import logging
from dataclasses import astuple, dataclass, replace
from datetime import UTC, datetime
from enum import StrEnum

from duckets.auth.directory import UserDirectory

_WORKED = ("ok", "damage_found")  # A check that finds damage has done its work.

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

    def get(self, kind: JobKind, household_id: str) -> JobRun | None:
        return self._runs.get((kind, household_id))

    def started(
        self, kind: JobKind, household_id: str, now: datetime, *, retry: bool = False
    ) -> None:
        last = self.get(kind, household_id)
        succeeded_at = last.succeeded_at if last is not None else None
        tries = last.tries if last is not None and retry else 0
        self._save(JobRun(kind, household_id, now, None, succeeded_at, None, tries))

    def finished(self, kind: JobKind, household_id: str, now: datetime, result: str) -> None:
        run = replace(self._runs[kind, household_id], finished_at=now, result=result)
        if result in _WORKED:
            run = replace(run, succeeded_at=now, tries=0)
        else:
            run = replace(run, tries=run.tries + 1)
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
