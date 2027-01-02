import asyncio
import logging
import os
import threading
import time
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from duckets import app as app_module
from duckets import jobs as jobs_module
from duckets.app import create_app
from duckets.auth.directory import UserDirectory
from duckets.backups.archive import ACCOUNTS, Manifest, Why, list_backups, write_archive
from duckets.backups.full import BackupFailed, make_full_backup
from duckets.households.errors import HouseholdBusy, HouseholdUnavailable
from duckets.households.registry import HouseholdRegistry
from duckets.households.settings import set_quicken_path
from duckets.importers.pipeline import ReadResult
from duckets.jobs import (
    Due,
    JobKind,
    JobRun,
    JobStore,
    backup_due,
    check_due,
    daily_backup,
    prices_due,
    quicken_due,
)
from duckets.prices.service import PriceRefresh
from duckets.settings import Settings
from tests.conftest import write_key_file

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


def test_ended_stays_while_a_new_run_goes(directory):
    jobs = JobStore(directory)
    other = JobKind.CHECK, ""
    assert jobs.ended(JobKind.BACKUP, "") is None
    jobs.started(JobKind.BACKUP, "", NOW)
    assert jobs.is_running(JobKind.BACKUP, "")
    assert not jobs.is_running(*other)
    assert jobs.ended(JobKind.BACKUP, "") is None

    jobs.finished(JobKind.BACKUP, "", NOW + MINUTE, "no_space")
    assert not jobs.is_running(JobKind.BACKUP, "")
    first = jobs.ended(JobKind.BACKUP, "")
    assert first == jobs.get(JobKind.BACKUP, "")
    assert (first.result, first.tries) == ("no_space", 1)

    jobs.started(JobKind.BACKUP, "", NOW + 5 * MINUTE, retry=True)
    assert jobs.is_running(JobKind.BACKUP, "")
    assert jobs.ended(JobKind.BACKUP, "") == first
    assert jobs.get(JobKind.BACKUP, "").result is None

    jobs.finished(JobKind.BACKUP, "", NOW + 6 * MINUTE, "ok")
    assert jobs.ended(JobKind.BACKUP, "").result == "ok"
    assert not jobs.is_running(JobKind.BACKUP, "")
    assert jobs.ended(*other) is None


def test_a_run_cut_off_is_stopped(directory):
    """What the timer goes by stays as it was saved: with no end and no result."""
    before = JobStore(directory)
    before.started(JobKind.BACKUP, "", NOW)
    before.finished(JobKind.BACKUP, "", NOW + MINUTE, "ok")
    before.started(JobKind.BACKUP, "", NOW + 5 * MINUTE)
    before.started(JobKind.CHECK, "", NOW)
    before.finished(JobKind.CHECK, "", NOW + MINUTE, "busy")

    jobs = JobStore(directory)

    assert not jobs.is_running(JobKind.BACKUP, "")
    cut_off = jobs.ended(JobKind.BACKUP, "")
    assert (cut_off.result, cut_off.finished_at) == ("stopped", None)
    assert cut_off.succeeded_at == NOW + MINUTE
    assert jobs.get(JobKind.BACKUP, "").result is None
    assert jobs.ended(JobKind.CHECK, "") == jobs.get(JobKind.CHECK, "")
    assert jobs.ended(JobKind.CHECK, "").result == "busy"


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


@pytest.fixture
def registry(settings):
    with closing(HouseholdRegistry(settings)) as registry:
        yield registry


def _old_backups(settings, count=12):
    """A daily backup a day up to yesterday, with nothing in them. More than are kept."""
    folder = settings.backup_folder
    folder.mkdir(parents=True, exist_ok=True)
    yesterday = datetime.now(UTC).replace(microsecond=0) - timedelta(days=1)
    for days in range(count):
        made_at = yesterday - timedelta(days=days)
        write_archive(folder, Manifest(made_at, Why.DAILY, "0.1.0", (), {ACCOUNTS: "missing"}), {})
    return sorted(os.listdir(folder))


def test_old_backups_go_after_a_new_one(registry, directory, settings):
    with directory.transaction() as connection:
        connection.exec_driver_sql("UPDATE backup_state SET keep_daily = 3, keep_weekly = 0")
    old = _old_backups(settings)

    assert daily_backup(registry, directory) == "ok"

    left = sorted(os.listdir(settings.backup_folder))
    assert left[:2] == old[-2:]
    assert len(left) == 3


@pytest.mark.parametrize(
    "code",
    ["folder_missing", "folder_empty", "folder_unusable", "no_space", "copy_failed", "busy", None],
)
def test_nothing_is_deleted_when_the_backup_fails(code, registry, directory, settings, monkeypatch):
    old = _old_backups(settings)
    error = {"busy": HouseholdBusy(), None: RuntimeError()}.get(code, BackupFailed(code))

    def fail(*_args, **_kwargs):
        raise error

    monkeypatch.setattr(jobs_module, "make_full_backup", fail)

    if code is None:
        with pytest.raises(RuntimeError):
            daily_backup(registry, directory)
    else:
        assert daily_backup(registry, directory) == code
    assert sorted(os.listdir(settings.backup_folder)) == old


@pytest.mark.parametrize("problem", ["one-file", "marks"])
def test_a_failed_deletion_still_counts_as_a_backup(
    problem, registry, directory, settings, monkeypatch, caplog
):
    with directory.transaction() as connection:
        connection.exec_driver_sql("UPDATE backup_state SET keep_daily = 1, keep_weekly = 0")
    old = _old_backups(settings)
    unlink = Path.unlink

    def fail(path, *args, **kwargs):
        if path.name == old[5]:
            raise PermissionError("synthetic Marmoset")
        unlink(path, *args, **kwargs)

    if problem == "one-file":
        monkeypatch.setattr(Path, "unlink", fail)
    else:
        with directory.transaction() as connection:
            connection.exec_driver_sql("UPDATE backup_state SET bad = 'not JSON'")

    assert daily_backup(registry, directory) == "ok"

    left = sorted(os.listdir(settings.backup_folder))
    assert left[:-1] == ([old[5]] if problem == "one-file" else old)
    [record] = caplog.records
    kind = "PermissionError" if problem == "one-file" else "JSONDecodeError"
    assert record.getMessage() == f"Old backup not deleted: {kind}"


@pytest.fixture
def duckets(settings, tmp_path, monkeypatch):
    """Runs Duckets' loop with a fast tick and a clock that only moves when it's told to."""
    clock = [datetime(2027, 1, 5, 12).astimezone(UTC)]  # Noon for this computer.
    looks, steps = [], []

    class Clock(datetime):
        @classmethod
        def now(cls, _tz=None):
            return clock[0]

    real = app_module.backup_due

    def look(*args, **kwargs):
        if looks and steps:
            clock[0] += steps.pop(0)
        looks.append(clock[0])
        run, _now, *rest = args
        return real(run, clock[0], *rest, **kwargs)

    monkeypatch.setattr(app_module, "datetime", Clock)
    monkeypatch.setattr(app_module, "TICK_SECONDS", 0.01)
    monkeypatch.setattr(app_module, "backup_due", look)

    def run(*minutes, setup=None):
        """Start it, look once and then again after each of these waits, and stop it."""
        app = create_app(settings, web_dist=tmp_path / "dist")
        if setup is not None:
            setup(app)
        looks.clear()
        steps[:] = [minute * MINUTE for minute in minutes]

        async def live():
            async with app.router.lifespan_context(app):
                deadline = time.monotonic() + 10
                while len(looks) < len(minutes) + 3:
                    assert time.monotonic() < deadline
                    await asyncio.sleep(0.01)

        asyncio.run(live())
        with closing(UserDirectory(settings)) as directory:
            return JobStore(directory)

    return SimpleNamespace(run=run, clock=clock)


def test_daily_backup_job(duckets, settings, caplog):
    caplog.set_level(logging.INFO, logger="duckets")

    jobs = duckets.run(1, 1, 60, 200)

    [made] = list_backups(settings)
    assert made.why is Why.DAILY
    assert made.manifest.problems == {}
    run = jobs.get(JobKind.BACKUP, "")
    assert (run.result, run.tries) == ("ok", 0)
    assert run.succeeded_at == run.finished_at
    assert jobs.get(JobKind.CHECK, "").result == "ok"
    # The check goes first, but on the first look there was no backup to check.
    messages = [record.getMessage() for record in caplog.records if "ob " in record.getMessage()]
    assert messages == ["Job backup: ok", "Job check: ok"]

    duckets.clock[0] += timedelta(days=1)
    jobs = duckets.run(1)
    assert jobs.get(JobKind.BACKUP, "").succeeded_at == duckets.clock[0] - MINUTE
    [kept] = list_backups(settings)  # Both were made on one real day, and the newest is kept.
    assert kept.path != made.path


@pytest.fixture
def backups_by_the_clock(duckets, monkeypatch):
    """Date backups by the fixture's clock. By the real one they'd soon be days ahead of it."""
    real = jobs_module.make_full_backup

    def make(*args):
        return real(*args, now=duckets.clock[0])

    monkeypatch.setattr(jobs_module, "make_full_backup", make)
    return make


def test_the_warning_follows_each_job(
    duckets, backups_by_the_clock, settings, tmp_path, monkeypatch
):
    apps = []

    def warning():
        return apps[-1].state.backup_warning.current(duckets.clock[0])

    folder = settings.backup_dir = tmp_path / "nas"
    duckets.run(setup=apps.append)
    assert warning() == "none_yet"  # Not known at the first look: only the backup's end says so.

    folder.mkdir()
    duckets.run(setup=apps.append)
    assert warning() is None
    assert [backup.why for backup in apps[-1].state.backup_warning.seen.backups] == [Why.DAILY]

    def make_a_bad_one(*args):
        made = backups_by_the_clock(*args)
        made.path.write_bytes(b"not a ZIP")
        return made

    monkeypatch.setattr(jobs_module, "make_full_backup", make_a_bad_one)
    for file in folder.iterdir():
        file.unlink()
    with closing(UserDirectory(settings)) as directory, directory.transaction() as connection:
        connection.exec_driver_sql("DELETE FROM job")
        connection.exec_driver_sql("UPDATE backup_state SET last_folder = NULL")
    jobs = duckets.run(1, setup=apps.append)
    assert jobs.get(JobKind.BACKUP, "").result == "ok"
    assert jobs.get(JobKind.CHECK, "").result == "damage_found"
    assert warning() == "damaged"


def test_the_first_look_comes_before_the_jobs(duckets, settings, tmp_path, monkeypatch):
    """A read of Quicken can take minutes, and the warning is wanted from the start."""
    _old_backups(settings, 1)
    order = []

    def note(name, real):
        def noted(*args, **kwargs):
            order.append(name)
            return real(*args, **kwargs)

        return noted

    for job in ("read_quicken_now", "refresh_prices_now", "check_backups", "daily_backup"):
        monkeypatch.setattr(app_module, job, note(job, getattr(app_module, job)))

    def setup(app):
        _with_quicken([], tmp_path)(app)
        warning = app.state.backup_warning
        monkeypatch.setattr(warning, "refresh", note("look", warning.refresh))

    duckets.run(setup=setup)

    assert order[:7] == [
        *("look", "read_quicken_now", "refresh_prices_now"),
        *("check_backups", "look", "daily_backup", "look"),
    ]


def test_the_backups_of_an_old_install_stay(duckets, settings, tmp_path):
    """A new install with a new key, given the folder an old one backed up to."""
    folder = settings.backup_dir = tmp_path / "nas"
    folder.mkdir()
    old = Settings(
        data_dir=tmp_path / "old",
        key_file=write_key_file(tmp_path / "old.key"),
        backup_dir=folder,
    )
    with (
        closing(HouseholdRegistry(old)) as registry,
        closing(UserDirectory(old)) as directory,
        registry.maintaining(),
    ):
        registry.create("Marmoset Family")
        for days, why in ((1, Why.DAILY), (40, Why.UPDATE)):
            made_at = datetime.now(UTC) - timedelta(days=days)
            make_full_backup(registry, directory, why, now=made_at)
    before = set(os.listdir(folder))

    assert duckets.run(1).get(JobKind.BACKUP, "").result == "ok"

    after = set(os.listdir(folder))
    assert before - after == set()
    assert len(after - before) == 1


def test_a_store_that_cannot_save_does_not_repeat_the_job(duckets, settings, monkeypatch, caplog):
    made = []

    def count(*args):
        made.append(daily_backup(*args))
        return made[-1]

    monkeypatch.setattr(app_module, "daily_backup", count)

    def setup(app):
        def fail():
            raise OSError("synthetic Marmoset")

        app.state.directory.transaction = fail

    jobs = duckets.run(1, 1, 1, setup=setup)

    assert made == ["ok"]  # Not only the files: of two made in one day, the older is deleted.
    assert len(list_backups(settings)) == 1
    assert jobs.get(JobKind.BACKUP, "") is None
    assert "Job not saved: OSError" in caplog.text
    assert "Marmoset" not in caplog.text


def test_a_damaged_household_gives_household_damaged_and_no_retry(duckets, settings):
    def damage(app):
        path = settings.households_dir / f"{app.state.households.create('Marmoset Family')}.sqlite3"
        contents = bytearray(path.read_bytes())
        contents[5000] ^= 1
        path.write_bytes(contents)

    jobs = duckets.run(5, 15, 60, 60, setup=damage)

    [made] = list_backups(settings)
    assert list(made.manifest.problems.values()) == ["damaged"]
    run = jobs.get(JobKind.BACKUP, "")
    assert (run.result, run.succeeded_at, run.tries) == ("household_damaged", None, 1)
    assert jobs.get(JobKind.CHECK, "").result == "ok"

    duckets.run(5)
    assert len(list_backups(settings)) == 1


def test_a_failed_backup_is_tried_again_and_the_reason_is_saved(
    duckets, settings, tmp_path, caplog
):
    settings.backup_dir = tmp_path / "Marmoset nas"
    jobs = duckets.run(4, 1, 15)
    run = jobs.get(JobKind.BACKUP, "")
    assert (run.result, run.tries) == ("folder_missing", 3)
    assert "Job backup: folder_missing" in caplog.text
    assert "Marmoset" not in caplog.text
    assert not settings.backup_dir.exists()

    settings.backup_dir.mkdir()
    assert duckets.run().get(JobKind.BACKUP, "").result == "ok"


def test_closing_waits_for_a_backup_under_way(duckets, settings, tmp_path, monkeypatch):
    real = jobs_module.make_full_backup
    under_way, closing_down = threading.Event(), threading.Event()
    real_shutdown = app_module._shutdown_background

    def slow(*args):
        under_way.set()
        assert closing_down.wait(5)
        time.sleep(0.1)  # Long enough for closing to cancel the loop first.
        return real(*args)

    async def shut_down(*args):
        closing_down.set()
        await real_shutdown(*args)

    monkeypatch.setattr(jobs_module, "make_full_backup", slow)
    monkeypatch.setattr(app_module, "_shutdown_background", shut_down)
    app = create_app(settings, web_dist=tmp_path / "dist")

    async def live():
        async with app.router.lifespan_context(app):
            assert await asyncio.to_thread(under_way.wait, 5)

    asyncio.run(live())

    made = list_backups(settings)
    assert len(made) == 1
    with closing(UserDirectory(settings)) as directory:
        assert JobStore(directory).get(JobKind.BACKUP, "").result == "ok"

    monkeypatch.setattr(jobs_module, "make_full_backup", real)
    duckets.run(1)
    assert list_backups(settings) == made


def test_one_failing_job_does_not_stop_the_others(duckets, settings, tmp_path, monkeypatch, caplog):
    def fail(*_args, **_kwargs):
        raise RuntimeError("synthetic Marmoset")

    for job in ("read_quicken_now", "refresh_prices_now", "check_backups", "daily_backup"):
        monkeypatch.setattr(app_module, job, fail)
    _old_backups(settings, 1)
    ids = []

    jobs = duckets.run(5, setup=_with_quicken(ids, tmp_path))

    runs = [
        jobs.get(JobKind.QUICKEN, ids[0]),
        jobs.get(JobKind.PRICES, ids[0]),
        jobs.get(JobKind.CHECK, ""),
        jobs.get(JobKind.BACKUP, ""),
    ]
    assert [(run.result, run.tries) for run in runs] == [
        ("failed", 2),
        ("failed", 1),
        ("failed", 2),
        ("failed", 2),
    ]
    for message in ("Unexpected error: RuntimeError", "Job backup: failed", "Job check: failed"):
        assert message in caplog.text
    assert "Marmoset" not in caplog.text


def test_no_check_without_a_backup(duckets, settings, tmp_path):
    settings.backup_dir = tmp_path / "nas"

    assert duckets.run(1, 1).get(JobKind.CHECK, "") is None


def _with_quicken(ids, tmp_path):
    def setup(app):
        ids.append(app.state.households.create("Marmoset Family"))
        household = app.state.households.open(ids[0])
        with household.writing(), household.factory() as session:
            set_quicken_path(session, tmp_path / "Absent.quicken")
            session.commit()

    return setup


@pytest.mark.parametrize(
    ("answer", "result"),
    [
        (ReadResult(1, 1, 0, "", True), "ok"),
        (ReadResult(1, None, 0, "", False, "locked"), "locked"),
        (ReadResult(None, None, 0, "", False, "busy"), "busy"),
        (ReadResult(1, 1, 0, "", False, "not_recalculated"), "not_recalculated"),
        (RuntimeError("synthetic"), "failed"),
        (HouseholdUnavailable("synthetic"), "unavailable"),
    ],
)
def test_a_quicken_read_is_tried_three_more_times(answer, result, duckets, tmp_path, monkeypatch):
    ids, reads = [], []

    def read(*_args, **_kwargs):
        reads.append(duckets.clock[0])
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(app_module, "read_quicken_now", read)
    start = duckets.clock[0]

    jobs = duckets.run(4, 1, 15, 60, 600, setup=_with_quicken(ids, tmp_path))

    run = jobs.get(JobKind.QUICKEN, ids[0])
    minutes = [(at - start) / MINUTE for at in reads]
    assert run.result == result
    assert minutes == ([0] if result == "ok" else [0, 5, 20, 80])
    assert run.tries == (0 if result == "ok" else 4)


def test_a_household_that_cannot_be_opened(duckets, tmp_path, monkeypatch):
    """Nobody can tell if it has a Quicken file, so it's asked again. Then it has none."""
    ids = []

    def setup(app):
        ids.append(app.state.households.create("Marmoset Family"))
        real, tries = app.state.households.open, []

        def fail(household_id):
            tries.append(household_id)
            if len(tries) <= 2:  # The look for Quicken, then the one for prices.
                raise HouseholdUnavailable("synthetic")
            return real(household_id)

        monkeypatch.setattr(app.state.households, "open", fail)

    jobs = duckets.run(1, setup=setup)
    assert jobs.get(JobKind.QUICKEN, ids[0]).result == "unavailable"
    assert jobs.get(JobKind.QUICKEN, ids[0]).tries == 1
    assert jobs.get(JobKind.PRICES, ids[0]).result == "unavailable"


def test_a_household_whose_quicken_file_was_taken_away_is_left_alone(
    duckets, tmp_path, monkeypatch
):
    ids, reads = [], []

    def read(household, *_args, **_kwargs):
        reads.append(household.id)
        with household.factory() as session:
            set_quicken_path(session, None)
            session.commit()
        return ReadResult(1, None, 0, "", False, "locked")

    monkeypatch.setattr(app_module, "read_quicken_now", read)

    jobs = duckets.run(5, 15, 60, setup=_with_quicken(ids, tmp_path))

    assert reads == ids
    run = jobs.get(JobKind.QUICKEN, ids[0])
    assert (run.result, run.tries) == ("ok", 0)


@pytest.mark.parametrize(
    ("answer", "result"),
    [
        (PriceRefresh(3, [], False, 3), "ok"),
        (PriceRefresh(0, [], False, 3), "ok"),
        (PriceRefresh(2, ["abc"], False, 3), "ok"),
        (PriceRefresh(0, ["abc"], False, 1), "failed"),
        (HouseholdBusy("synthetic"), "busy"),
        (RuntimeError("synthetic"), "failed"),
    ],
)
def test_prices_wait_for_the_next_pass(answer, result, duckets, monkeypatch):
    ids, passes = [], []
    is_open = [True]

    def refresh(*_args, **_kwargs):
        passes.append(duckets.clock[0])
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(app_module, "refresh_prices_now", refresh)
    monkeypatch.setattr(app_module, "market_open", lambda _now: is_open[0])
    start = duckets.clock[0]

    jobs = duckets.run(
        5,
        9,
        1,
        setup=lambda app: ids.append(app.state.households.create("Marmoset Family")),
    )

    assert jobs.get(JobKind.PRICES, ids[0]).result == result
    assert [(at - start) / MINUTE for at in passes] == [0, 15]

    passes.clear()
    is_open[0] = False
    duckets.run(15, 15)
    assert len(passes) == 1
