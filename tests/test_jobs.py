from contextlib import closing
from datetime import UTC, datetime, timedelta

import pytest

from duckets.auth.directory import UserDirectory
from duckets.jobs import JobKind, JobRun, JobStore

NOW = datetime(2027, 1, 4, 3, 0, 0, 5, tzinfo=UTC)
MINUTE = timedelta(minutes=1)
HOUSE = "a" * 16


@pytest.fixture
def directory(settings):
    with closing(UserDirectory(settings)) as directory:
        yield directory


def test_job_store(directory):
    jobs = JobStore(directory)
    assert jobs.get(JobKind.BACKUP, "") is None

    def run(minute, result, *, retry=False, kind=JobKind.BACKUP, household_id=""):
        """Run a job for a minute, and give it as saved: while it runs, then after it."""
        started = NOW + minute * MINUTE
        jobs.started(kind, household_id, started, retry=retry)
        during = JobStore(directory).get(kind, household_id)
        jobs.finished(kind, household_id, started + MINUTE, result)
        after = JobStore(directory).get(kind, household_id)
        assert after == jobs.get(kind, household_id)
        return during, after

    def saved(started, finished, succeeded, result, tries):
        times = [None if n is None else NOW + n * MINUTE for n in (started, finished, succeeded)]
        return JobRun(JobKind.BACKUP, "", *times, result, tries)

    assert run(0, "ok") == (saved(0, None, None, None, 0), saved(0, 1, 1, "ok", 0))
    assert run(10, "no_space") == (saved(10, None, 1, None, 0), saved(10, 11, 1, "no_space", 1))
    assert run(20, "busy", retry=True) == (
        saved(20, None, 1, None, 1),
        saved(20, 21, 1, "busy", 2),
    )
    assert run(30, "busy") == (saved(30, None, 1, None, 0), saved(30, 31, 1, "busy", 1))
    assert run(40, "ok", retry=True) == (saved(40, None, 1, None, 1), saved(40, 41, 41, "ok", 0))

    _during, check = run(50, "damage_found", kind=JobKind.CHECK)
    assert (check.succeeded_at, check.tries) == (NOW + 51 * MINUTE, 0)
    _during, quicken = run(60, "locked", kind=JobKind.QUICKEN, household_id=HOUSE)
    assert (quicken.succeeded_at, quicken.tries) == (None, 1)
    assert jobs.get(JobKind.QUICKEN, "") is None
    assert jobs.get(JobKind.BACKUP, "") == saved(40, 41, 41, "ok", 0)


def test_a_result_that_cannot_be_saved_is_remembered(directory, monkeypatch, caplog):
    jobs = JobStore(directory)

    def fail():
        raise OSError("synthetic Marmoset")

    monkeypatch.setattr(directory, "transaction", fail)
    jobs.started(JobKind.BACKUP, "", NOW)
    jobs.finished(JobKind.BACKUP, "", NOW + MINUTE, "ok")

    assert jobs.get(JobKind.BACKUP, "").succeeded_at == NOW + MINUTE
    assert JobStore(directory).get(JobKind.BACKUP, "") is None
    assert [record.getMessage() for record in caplog.records] == ["Job not saved: OSError"] * 2
