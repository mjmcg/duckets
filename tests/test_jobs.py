from contextlib import closing
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from duckets.auth.directory import UserDirectory
from duckets.jobs import (
    Due,
    JobKind,
    JobRun,
    JobStore,
    backup_due,
    check_due,
    prices_due,
    quicken_due,
)

NOW = datetime(2027, 1, 4, 3, 0, 0, 5, tzinfo=UTC)
MINUTE = timedelta(minutes=1)
HOUSE = "a" * 16
NEW_YORK = ZoneInfo("America/New_York")
HELSINKI = ZoneInfo("Europe/Helsinki")
USUAL, AGAIN = Due.USUAL, Due.AGAIN


def _at(text, zone=NEW_YORK, *, second=False):
    """A local time, as UTC. `second`: the later of two, on the night the clocks go back."""
    when = datetime.fromisoformat(f"2027-{text}")
    return when.replace(tzinfo=zone, fold=int(second)).astimezone(UTC)


def _run(finished, result="ok", tries=0, succeeded=None, zone=NEW_YORK):
    """A run that ended at `finished`, or that a crash left running if that's None."""
    ended = finished and _at(finished, zone)
    worked = succeeded and _at(succeeded, zone)
    if result == "ok":
        worked = ended
    started = (ended or _at("01-05 03:00", zone)) - MINUTE
    return JobRun(JobKind.BACKUP, "", started, ended, worked, result, tries)


YESTERDAY = "01-04 03:01"


@pytest.mark.parametrize(
    ("now", "run", "first", "expected"),
    [
        # Its usual time.
        ("01-05 02:59", _run(YESTERDAY), False, None),
        ("01-05 03:00", _run(YESTERDAY), False, USUAL),
        ("01-05 02:59", _run("01-04 23:59"), False, None),
        ("01-05 03:00", _run("01-04 23:59"), False, USUAL),
        ("01-05 03:00", _run("01-05 00:01"), False, None),
        ("01-05 23:59", _run("01-05 03:01"), False, None),
        ("01-05 02:59", None, False, None),
        ("01-05 03:00", None, False, USUAL),
        # Starting Duckets.
        ("01-05 01:00", _run(YESTERDAY), True, USUAL),
        ("01-05 01:00", None, True, USUAL),
        ("01-05 01:30", _run("01-05 01:00"), True, None),
        ("01-05 03:00", _run("01-05 01:00"), False, None),
        # Trying again, and starting the count again.
        ("01-05 03:09", _run("01-05 03:05", "busy", 1, YESTERDAY), False, None),
        ("01-05 03:10", _run("01-05 03:05", "busy", 1, YESTERDAY), False, AGAIN),
        ("01-05 03:19", _run("01-05 03:05", "busy", 2, YESTERDAY), False, None),
        ("01-05 03:20", _run("01-05 03:05", "busy", 2, YESTERDAY), False, AGAIN),
        ("01-05 04:04", _run("01-05 03:05", "busy", 3, YESTERDAY), False, None),
        ("01-05 04:05", _run("01-05 03:05", "busy", 3, YESTERDAY), False, AGAIN),
        ("01-05 23:59", _run("01-05 03:05", "busy", 4, YESTERDAY), False, None),
        ("01-05 03:06", _run("01-05 03:05", "busy", 1, YESTERDAY), True, USUAL),
        ("01-05 03:06", _run("01-05 03:05", "busy", 4, YESTERDAY), True, USUAL),
        ("01-06 02:59", _run("01-05 04:25", "busy", 4, YESTERDAY), False, None),
        ("01-06 03:00", _run("01-05 04:25", "busy", 4, YESTERDAY), False, USUAL),
        ("01-06 03:06", _run("01-06 03:01", "busy", 1, YESTERDAY), False, AGAIN),
        ("01-05 03:00", _run("01-05 02:58", "busy", 1, YESTERDAY), False, USUAL),
        ("01-05 00:04", _run("01-04 23:59", "busy", 1), False, AGAIN),
        # A damaged household: not again that day.
        ("01-05 03:06", _run("01-05 03:01", "household_damaged", 1, YESTERDAY), False, None),
        ("01-05 09:00", _run("01-05 03:01", "household_damaged", 1, YESTERDAY), True, None),
        ("01-05 03:00", _run("01-05 01:00", "household_damaged", 1, YESTERDAY), False, None),
        ("01-06 02:59", _run("01-05 03:01", "household_damaged", 1, YESTERDAY), False, None),
        ("01-06 03:00", _run("01-05 03:01", "household_damaged", 1, YESTERDAY), False, USUAL),
        # Left running by a crash.
        ("01-05 03:05", _run(None, None, 0, YESTERDAY), False, USUAL),
        ("01-05 01:00", _run(None, None, 2, YESTERDAY), True, USUAL),
        ("01-05 02:00", _run(None, None, 2, YESTERDAY), False, None),
        # Saved while the clock was wrong.
        ("01-05 03:00", _run("01-05 03:01"), False, USUAL),
        ("01-05 03:00", _run("02-05 03:01"), False, USUAL),
        ("01-05 03:00", _run("02-05 03:01", "busy", 4), False, USUAL),
        ("01-05 03:00", _run("02-05 03:01", "household_damaged", 1), False, USUAL),
        ("01-05 02:59", _run("02-05 03:01"), False, None),
    ],
)
def test_backup_due(now, run, first, expected):
    due = backup_due(run, _at(now), lambda at: at.astimezone(NEW_YORK), first=first)

    assert due is expected


@pytest.mark.parametrize(
    ("zone", "now", "second", "run", "expected"),
    [
        # 2:00 becomes 3:00.
        (NEW_YORK, "03-14 01:59", False, _run("03-13 03:01"), None),
        (NEW_YORK, "03-14 03:00", False, _run("03-13 03:01"), USUAL),
        # 2:00 becomes 1:00.
        (NEW_YORK, "11-07 01:30", False, _run("11-06 03:01"), None),
        (NEW_YORK, "11-07 01:30", True, _run("11-06 03:01"), None),
        (NEW_YORK, "11-07 03:00", False, _run("11-06 03:01"), USUAL),
        (NEW_YORK, "11-07 01:04", True, _run("11-07 01:59", "busy", 1), AGAIN),
        # 3:00 becomes 4:00, and there's no 3:00.
        (HELSINKI, "03-28 04:00", False, _run("03-27 03:01", zone=HELSINKI), USUAL),
        # 4:00 becomes 3:00, and there are two.
        (HELSINKI, "10-31 03:00", True, _run("10-31 03:01", zone=HELSINKI), None),
        (HELSINKI, "10-31 03:00", True, _run("10-31 03:01", "busy", 4, zone=HELSINKI), None),
    ],
)
def test_backup_due_the_night_the_clocks_change(zone, now, second, run, expected):
    due = backup_due(
        run, _at(now, zone, second=second), lambda at: at.astimezone(zone), first=False
    )

    assert due is expected


WEEK_AGO = "01-04 09:00"


@pytest.mark.parametrize(
    ("now", "run", "first", "expected"),
    [
        ("01-05 01:00", None, False, USUAL),
        ("01-11 08:59", _run(WEEK_AGO), False, None),
        ("01-11 08:59", _run(WEEK_AGO), True, None),
        ("01-11 09:00", _run(WEEK_AGO), False, USUAL),
        ("01-11 08:59", _run(WEEK_AGO, "damage_found", 0, WEEK_AGO), False, None),
        ("01-11 09:00", _run(WEEK_AGO, "damage_found", 0, WEEK_AGO), False, USUAL),
        ("01-11 09:04", _run("01-11 09:00", "busy", 1, WEEK_AGO), False, None),
        ("01-11 09:05", _run("01-11 09:00", "busy", 1, WEEK_AGO), False, AGAIN),
        ("01-11 09:14", _run("01-11 09:00", "busy", 2), False, None),
        ("01-11 09:15", _run("01-11 09:00", "busy", 2), False, AGAIN),
        ("01-11 09:59", _run("01-11 09:00", "busy", 3), False, None),
        ("01-11 10:00", _run("01-11 09:00", "busy", 3), False, AGAIN),
        ("01-11 23:59", _run("01-11 09:00", "busy", 4), False, None),
        ("01-12 00:00", _run("01-11 09:00", "busy", 4), False, USUAL),
        ("01-11 09:01", _run("01-11 09:00", "busy", 4), True, USUAL),
        ("01-11 09:01", _run("01-11 09:00", "stopped", 1), True, USUAL),
        ("01-11 09:01", _run(None, None, 0, WEEK_AGO), False, USUAL),
        ("01-11 08:59", _run(None, None, 0, WEEK_AGO), False, None),
        ("01-11 09:00", _run("02-11 09:00"), False, USUAL),
        ("01-11 09:00", _run("02-11 09:00", "busy", 4), False, USUAL),
    ],
)
def test_check_due(now, run, first, expected):
    due = check_due(run, _at(now), lambda at: at.astimezone(NEW_YORK), first=first)

    assert due is expected


@pytest.mark.parametrize(
    ("now", "run", "first", "expected"),
    [
        ("01-05 01:00", None, True, USUAL),
        ("01-05 01:00", _run("01-05 00:59"), True, USUAL),
        ("01-05 01:00", _run("01-05 00:59", "locked", 4), True, USUAL),
        ("01-05 01:00", None, False, None),
        ("01-06 01:00", _run("01-05 01:00"), False, None),
        ("01-05 01:04", _run("01-05 01:00", "locked", 1), False, None),
        ("01-05 01:05", _run("01-05 01:00", "locked", 1), False, AGAIN),
        ("01-05 01:14", _run("01-05 01:00", "locked", 2), False, None),
        ("01-05 01:15", _run("01-05 01:00", "locked", 2), False, AGAIN),
        ("01-05 01:59", _run("01-05 01:00", "locked", 3), False, None),
        ("01-05 02:00", _run("01-05 01:00", "locked", 3), False, AGAIN),
        ("01-09 01:00", _run("01-05 01:00", "locked", 4), False, None),
        ("01-05 01:00", _run(None, None, 1), False, None),
        ("01-05 01:00", _run("01-06 01:00", "locked", 1), False, None),
    ],
)
def test_quicken_due(now, run, first, expected):
    assert quicken_due(run, _at(now), first=first) is expected


@pytest.mark.parametrize(
    ("last_pass", "market_open", "expected"),
    [
        (None, False, True),
        (None, True, True),
        ("01-05 09:45:01", True, False),
        ("01-05 09:45", True, True),
        ("01-05 09:45", False, False),
        ("01-04 09:45", False, False),
        ("01-06 09:45", True, True),
        ("01-06 09:45", False, False),
    ],
)
def test_prices_due(last_pass, market_open, expected):
    """A failed run waits for the next pass like any other: how it went isn't even asked."""
    last = last_pass and _at(last_pass)

    assert prices_due(last, _at("01-05 10:00"), 15 * MINUTE, market_open) is expected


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
