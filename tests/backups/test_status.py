import logging
import os
import threading
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from duckets.auth.directory import UserDirectory
from duckets.backups import archive, status
from duckets.backups.archive import ACCOUNTS, Backup, Manifest, Why, backup_name, write_archive
from duckets.backups.state import BackupState, remember_folder, save_bad
from duckets.backups.status import BackupWarning, Look, backup_warning, look
from duckets.jobs import JobKind, JobRun, JobStore

NOW = datetime(2027, 1, 20, 12, tzinfo=UTC)
DAY = timedelta(days=1)
SECOND = timedelta(seconds=1)
HOUSE = "a" * 16

posix = pytest.mark.skipif(os.name == "nt", reason="POSIX files and permissions")


@pytest.fixture
def directory(settings):
    with closing(UserDirectory(settings)) as directory:
        yield directory


def _write(folder, days_ago=0, why=Why.DAILY):
    """A real backup with nothing in it: nobody here looks at what's inside."""
    folder.mkdir(exist_ok=True)
    made_at = NOW - days_ago * DAY
    return write_archive(folder, Manifest(made_at, why, "0.1.0", (), {ACCOUNTS: "missing"}), {})


def _look(settings, directory):
    with directory.read() as connection:
        return look(settings, connection)


@pytest.fixture
def nas(settings, directory, tmp_path):
    """A set folder with two backups, used last time, and one more in the default folder."""
    nas = settings.backup_dir = tmp_path / "nas"
    _write(nas, 3)
    _write(nas, 1)
    _write(settings.default_backup_folder, 2)
    with directory.transaction() as connection:
        remember_folder(connection, nas)
    return nas


def _days_ago(seen):
    return [(NOW - backup.made_at) / DAY for backup in seen.backups]


@pytest.mark.parametrize("state", ["there", "missing", "a-file", "not-readable", "empty"])
def test_look(state, nas, settings, directory):
    files = list(nas.iterdir())
    if state in ("missing", "a-file", "empty"):
        for file in files:
            file.unlink()
    if state in ("missing", "a-file"):
        nas.rmdir()
    if state == "a-file":
        nas.write_bytes(b"a file")
    if state == "not-readable":
        if os.name == "nt" or os.geteuid() == 0:
            pytest.skip("needs POSIX permissions")
        nas.chmod(0)
    try:
        seen = _look(settings, directory)
    finally:
        if state == "not-readable":
            nas.chmod(0o700)

    problem = {
        "there": None,
        "missing": "folder_missing",
        "empty": "folder_empty",
    }.get(state, "folder_unusable")
    assert seen.problem == problem
    # Newest first, and whatever's wrong with the set folder, the default one's are still there.
    assert _days_ago(seen) == ([1, 2, 3] if state == "there" else [2])
    assert nas.exists() == (state != "missing")


def test_look_at_a_default_folder_never_made(settings, directory):
    assert _look(settings, directory) == Look([], None)
    assert not settings.default_backup_folder.exists()


def test_look_at_a_new_set_folder_with_nothing_in_it(settings, directory, tmp_path):
    """Nothing was there last time either, so its drive isn't away."""
    settings.backup_dir = tmp_path / "nas"
    settings.backup_dir.mkdir()

    assert _look(settings, directory) == Look([], None)


def test_look_at_a_default_folder_that_cannot_be_listed(settings, directory):
    settings.default_backup_folder.write_bytes(b"a file")

    assert _look(settings, directory) == Look([], "folder_unusable")


@pytest.mark.parametrize("error", [PermissionError("synthetic"), OSError("synthetic")])
def test_one_file_that_cannot_be_read_is_still_listed(nas, settings, directory, monkeypatch, error):
    [_oldest, newest] = sorted(path.name for path in nas.iterdir())
    real = archive.read_backup

    def read(path):
        if path.name == newest:
            raise error
        return real(path)

    monkeypatch.setattr(status, "read_backup", read)

    seen = _look(settings, directory)

    assert seen.problem is None
    assert [(backup.name == newest, backup.manifest is None) for backup in seen.backups] == [
        (True, True),
        (False, False),
        (False, False),
    ]
    assert (seen.backups[0].made_at, seen.backups[0].why) == (NOW - DAY, Why.DAILY)


def test_one_that_is_not_a_backup_inside_is_listed_and_one_gone_by_then_is_not(
    nas, settings, directory, monkeypatch
):
    oldest, newest = sorted(nas.iterdir())
    newest.write_bytes(b"not a ZIP")
    real = archive.read_backup

    def read(path):
        oldest.unlink(missing_ok=True)
        return real(path)

    monkeypatch.setattr(status, "read_backup", read)

    seen = _look(settings, directory)

    assert _days_ago(seen) == [1, 2]
    assert seen.backups[0].manifest is None
    assert seen.problem is None


@pytest.mark.parametrize("leaves", ["nothing", "its-empty-folder"])
def test_a_drive_that_goes_away_during_the_look_is_noticed(
    leaves, nas, settings, directory, monkeypatch
):
    """Its files look deleted one by one, which must not pass for a folder with no backups."""
    real = archive.read_backup

    def read(path):
        if nas.exists():
            for file in nas.iterdir():
                file.unlink()
            if leaves == "nothing":
                nas.rmdir()
        return real(path)

    monkeypatch.setattr(status, "read_backup", read)

    seen = _look(settings, directory)

    assert seen.problem == ("folder_missing" if leaves == "nothing" else "folder_empty")
    assert _days_ago(seen) == [2]


@posix
def test_a_folder_reached_by_two_paths_is_listed_once(settings, directory, tmp_path):
    _write(settings.default_backup_folder, 1)
    settings.backup_dir = tmp_path / "link"
    settings.backup_dir.symlink_to(settings.default_backup_folder)

    assert _days_ago(_look(settings, directory)) == [1]


def test_one_name_in_both_folders_is_listed_once(nas, settings, directory):
    _write(settings.default_backup_folder, 1)

    seen = _look(settings, directory)

    assert _days_ago(seen) == [1, 2, 3]
    assert seen.backups[0].path.parent == nas


def _backup(age, *, incomplete=False, readable=True, why=Why.DAILY):
    made_at = NOW - age
    manifest = Manifest(made_at, why, "0.1.0", (HOUSE,), {HOUSE: "damaged"} if incomplete else {})
    return Backup(
        Path("/nas", backup_name(made_at, why)), made_at, why, manifest if readable else None
    )


def _daily(result, worked=None):
    """The last daily run that ended, and how long before now one last worked."""
    worked_at = None if worked is None else NOW - worked
    return JobRun(JobKind.BACKUP, "", NOW, NOW, worked_at, result, 1)


NONE, FAILED = None, "no_space"
GOOD, OLD = _backup(DAY), _backup(3 * DAY + SECOND)
BY_HAND = _backup(DAY, why=Why.HAND)
AHEAD = _backup(-DAY - SECOND)


@pytest.mark.parametrize(
    ("backups", "problem", "damaged", "daily", "expected"),
    [
        # No backup yet.
        ([], NONE, [], NONE, None),
        ([], NONE, [], _daily(FAILED), "none_yet"),
        ([], NONE, [], _daily("stopped"), None),
        ([], "folder_missing", [], _daily("folder_missing"), "none_yet"),
        ([_backup(DAY, readable=False)], NONE, [], _daily(FAILED), "none_yet"),
        ([AHEAD], NONE, [], _daily(FAILED), "none_yet"),
        ([BY_HAND], NONE, [], _daily(FAILED), None),
        # No backup for 3 days.
        ([GOOD], NONE, [], _daily(FAILED, DAY), None),
        ([_backup(3 * DAY)], NONE, [], _daily(FAILED, 3 * DAY), None),
        ([OLD], NONE, [], _daily(FAILED, 3 * DAY), "no_backup"),
        ([OLD], NONE, [], _daily("busy", 3 * DAY), "no_backup"),
        ([OLD], NONE, [], _daily("failed"), "no_backup"),
        ([OLD], NONE, [], _daily("ok", 3 * DAY), None),
        ([OLD], NONE, [], _daily("stopped", 3 * DAY), None),
        ([OLD], NONE, [], NONE, None),
        ([BY_HAND, _backup(8 * DAY)], NONE, [], _daily(FAILED, 8 * DAY), None),
        ([_backup(DAY, readable=False), OLD], NONE, [], _daily(FAILED, DAY), "no_backup"),
        ([AHEAD, OLD], NONE, [], _daily(FAILED, DAY), "no_backup"),
        ([_backup(-DAY), OLD], NONE, [], _daily(FAILED, 8 * DAY), None),
        # When the folder can't tell, the last daily one that worked does.
        ([], NONE, [], _daily(FAILED, 3 * DAY), None),
        ([], NONE, [], _daily(FAILED, 3 * DAY + SECOND), "no_backup"),
        *[
            (backups, problem, [], _daily(problem, worked), expected)
            for problem in ("folder_missing", "folder_unusable", "folder_empty")
            for backups, worked, expected in [
                ([], 3 * DAY, None),
                ([], 3 * DAY + SECOND, "no_backup"),
                ([OLD], DAY, None),  # From before the folder was changed.
                ([GOOD], 8 * DAY, "no_backup"),
                ([OLD], None, "none_yet"),
            ]
        ],
        ([], "folder_missing", [], _daily("ok", 8 * DAY), None),
        # Incomplete.
        ([_backup(n * DAY, incomplete=True) for n in range(3)], NONE, [], NONE, None),
        (
            [*(_backup(n * DAY, incomplete=True) for n in range(3)), _backup(3 * DAY)],
            NONE,
            [],
            _daily("household_damaged", 3 * DAY),
            None,
        ),
        (
            [*(_backup(n * DAY, incomplete=True) for n in range(3)), OLD],
            NONE,
            [],
            _daily("household_damaged", 3 * DAY),
            "incomplete",
        ),
        (
            [_backup(SECOND, incomplete=True), _backup(3 * DAY, incomplete=True)],
            NONE,
            [],
            _daily("household_damaged"),
            None,
        ),
        (
            [_backup(SECOND, incomplete=True), _backup(3 * DAY + SECOND, incomplete=True)],
            NONE,
            [],
            _daily("household_damaged"),
            "incomplete",
        ),
        ([BY_HAND, *[_backup(n * DAY, incomplete=True) for n in (2, 9)]], NONE, [], NONE, None),
        # An old one in the default folder says nothing about the folder that's away.
        ([_backup(9 * DAY, incomplete=True)], "folder_missing", [], _daily("ok", DAY), None),
        # Damaged.
        ([GOOD, OLD], NONE, [OLD], _daily("ok", DAY), "damaged"),
        ([GOOD], NONE, [OLD], _daily("ok", DAY), None),
        ([GOOD], "folder_missing", [OLD], _daily("ok", DAY), "damaged"),
        ([], "folder_unusable", [OLD], NONE, "damaged"),
        ([], "folder_empty", [OLD], NONE, None),
        ([], "folder_missing", [], NONE, None),
        # A damaged one isn't a backup.
        ([GOOD], NONE, [GOOD], _daily(FAILED, 8 * DAY), "no_backup"),
        ([GOOD], NONE, [GOOD], _daily(FAILED), "none_yet"),
        # Two at once: the first of them.
        ([OLD, _backup(9 * DAY)], NONE, [_backup(9 * DAY)], _daily(FAILED, 3 * DAY), "no_backup"),
        (
            [_backup(SECOND, incomplete=True), OLD, _backup(9 * DAY)],
            NONE,
            [_backup(9 * DAY)],
            _daily("household_damaged", 3 * DAY),
            "incomplete",
        ),
    ],
)
def test_backup_warning(backups, problem, damaged, daily, expected):
    state = BackupState(7, 3, None, {backup.name: "damaged" for backup in damaged})

    assert backup_warning(Look(backups, problem), state, daily, NOW) == expected


def test_one_made_with_another_key_is_no_warning_and_no_backup():
    state = BackupState(7, 3, None, {GOOD.name: "other_key"})

    assert backup_warning(Look([GOOD], None), state, _daily("ok", DAY), NOW) is None
    assert backup_warning(Look([], "folder_missing"), state, None, NOW) is None
    assert backup_warning(Look([GOOD], None), state, _daily(FAILED), NOW) == "none_yet"


@pytest.fixture
def warning(settings, directory):
    return BackupWarning(settings, directory, JobStore(directory))


def test_the_warning_is_kept_and_time_still_passes(settings, directory, monkeypatch):
    jobs = JobStore(directory)
    warning = BackupWarning(settings, directory, jobs)
    _write(settings.default_backup_folder)
    jobs.started(JobKind.BACKUP, "", NOW)
    jobs.finished(JobKind.BACKUP, "", NOW, FAILED)
    assert warning.current(NOW + 9 * DAY) is None  # Nobody has looked yet.
    assert warning.seen is None

    warning.refresh()

    monkeypatch.setattr(status, "look", None)  # From here on, nothing looks.
    assert _days_ago(warning.seen) == [0]
    assert warning.current(NOW + 3 * DAY) is None
    assert warning.current(NOW + 3 * DAY + SECOND) == "no_backup"


def test_a_look_that_fails_leaves_the_last_answer(
    warning, settings, directory, monkeypatch, caplog
):
    bad = _write(settings.default_backup_folder)
    with directory.transaction() as connection:
        save_bad(connection, {bad.name: "damaged"})
    warning.refresh()

    def fail(*_args):
        raise RuntimeError("synthetic Marmoset")

    monkeypatch.setattr(status, "look", fail)
    caplog.set_level(logging.DEBUG, logger="duckets")
    warning.refresh()

    assert warning.current(NOW) == "damaged"
    assert [record.getMessage() for record in caplog.records] == [
        "Backup folder not looked at: RuntimeError"
    ]


def test_a_slow_look_does_not_win(warning, settings, monkeypatch):
    """A second look waits for the first, so what it finds is what's kept."""
    first = _write(settings.default_backup_folder)
    real, looks = status.look, []
    looked, go_on = threading.Event(), threading.Event()

    def slow(*args):
        found = real(*args)
        looks.append(found)
        if len(looks) == 1:
            looked.set()
            assert go_on.wait(5)
        return found

    monkeypatch.setattr(status, "look", slow)
    threads = [threading.Thread(target=warning.refresh) for _ in range(2)]
    threads[0].start()
    assert looked.wait(5)
    first.path.unlink()
    threads[1].start()
    threads[1].join(0.2)  # Long enough to overtake the first one, if it could.
    go_on.set()
    for thread in threads:
        thread.join(5)

    assert len(looks) == 2
    assert warning.seen == Look([], None)
