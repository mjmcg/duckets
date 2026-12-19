import errno
import logging
import os
import signal
import stat
import sys
from multiprocessing import get_context
from types import SimpleNamespace

import pytest

from duckets.households import owner as owner_module
from duckets.households.owner import DataFolderBusy, OwnerLock, synced_folder


def _hold_owner(settings, connection):
    owner = OwnerLock.acquire(settings)
    try:
        connection.send(True)
        connection.recv()
    finally:
        owner.release()
        connection.close()


def _stop_child(process, connection):
    if process.is_alive():
        connection.send(True)
    process.join(5)
    if process.is_alive():
        process.kill()
        process.join(5)
    connection.close()


def _release_owner(owner):
    owner.release()


def test_second_owner_in_one_process_is_refused(settings):
    first = OwnerLock.acquire(settings)
    try:
        with pytest.raises(
            DataFolderBusy,
            match="^Duckets is already running on this data folder\\.$",
        ):
            OwnerLock.acquire(settings)
    finally:
        first.release()
        first.release()

    OwnerLock.acquire(settings).release()


@pytest.mark.skipif(os.name == "nt", reason="POSIX process lock")
def test_child_release_does_not_unlock_its_parent(settings):
    owner = OwnerLock.acquire(settings)
    context = get_context("fork")
    process = context.Process(target=_release_owner, args=(owner,))
    process.start()
    process.join(5)
    try:
        assert process.exitcode == 0
        with pytest.raises(DataFolderBusy):
            OwnerLock.acquire(settings)
    finally:
        if process.is_alive():
            process.kill()
            process.join(5)
        owner.release()


@pytest.mark.skipif(os.name == "nt", reason="POSIX process lock")
def test_owner_held_by_another_process_is_refused(settings):
    context = get_context("spawn")
    connection, child_connection = context.Pipe()
    process = context.Process(target=_hold_owner, args=(settings, child_connection))
    process.start()
    child_connection.close()
    try:
        assert connection.poll(5)
        assert connection.recv() is True
        with pytest.raises(
            DataFolderBusy,
            match="^Duckets is already running on this data folder\\.$",
        ):
            OwnerLock.acquire(settings)
        connection.send(True)
        process.join(5)
        assert process.exitcode == 0
    finally:
        _stop_child(process, connection)


@pytest.mark.skipif(os.name == "nt", reason="POSIX process lock")
def test_owner_released_when_its_process_dies(settings):
    context = get_context("spawn")
    connection, child_connection = context.Pipe()
    process = context.Process(target=_hold_owner, args=(settings, child_connection))
    process.start()
    child_connection.close()
    try:
        assert connection.poll(5)
        assert connection.recv() is True
        os.kill(process.pid, signal.SIGKILL)
        process.join(5)
        assert process.exitcode == -signal.SIGKILL

        OwnerLock.acquire(settings).release()
    finally:
        if process.is_alive():
            process.kill()
            process.join(5)
        connection.close()


@pytest.mark.skipif(os.name == "nt", reason="POSIX process lock")
def test_owner_acquire_releases_after_post_lock_interrupt(settings, monkeypatch):
    def interrupt(*_args, **_kwargs):
        raise KeyboardInterrupt("synthetic post-lock interrupt")

    with monkeypatch.context() as patch:
        patch.setattr(owner_module.os, "getpid", interrupt)
        with pytest.raises(KeyboardInterrupt, match="^synthetic post-lock interrupt$"):
            OwnerLock.acquire(settings)

    OwnerLock.acquire(settings).release()


@pytest.mark.skipif(os.name == "nt", reason="POSIX file lock")
def test_release_closes_after_interrupted_unlock(settings, monkeypatch):
    owner = OwnerLock.acquire(settings)
    real_flock = owner_module.fcntl.flock

    def interrupt(descriptor, operation):
        if operation == owner_module.fcntl.LOCK_UN:
            raise KeyboardInterrupt("synthetic unlock interrupt")
        return real_flock(descriptor, operation)

    with monkeypatch.context() as patch:
        patch.setattr(owner_module.fcntl, "flock", interrupt)
        with pytest.raises(KeyboardInterrupt, match="^synthetic unlock interrupt$"):
            owner.release()

    OwnerLock.acquire(settings).release()


@pytest.mark.skipif(os.name == "nt", reason="POSIX file modes")
def test_lock_file_is_private(settings):
    lock = OwnerLock.acquire(settings)
    try:
        assert stat.S_IMODE((settings.data_dir / "duckets.lock").stat().st_mode) == 0o600
    finally:
        lock.release()

    assert (settings.data_dir / "duckets.lock").exists()


def test_windows_lock_contention_requires_a_busy_errno(settings, monkeypatch):
    lock_path = settings.data_dir / "duckets.lock"

    def fail_locking(*_args):
        raise BlockingIOError(errno.EIO, "synthetic locking failure", str(lock_path))

    monkeypatch.setattr(owner_module.os, "name", "nt")
    monkeypatch.setattr(
        owner_module,
        "msvcrt",
        SimpleNamespace(LK_NBLCK=1, locking=fail_locking),
        raising=False,
    )

    with pytest.raises(OSError) as exc_info:
        OwnerLock.acquire(settings)

    assert not isinstance(exc_info.value, DataFolderBusy)
    assert str(lock_path) not in str(exc_info.value)


@pytest.mark.parametrize(
    "number",
    [
        errno.EACCES,
        *([errno.EDEADLK] if hasattr(errno, "EDEADLK") else []),
    ],
)
def test_windows_busy_errno_is_data_folder_busy(settings, monkeypatch, number):
    lock_path = settings.data_dir / "duckets.lock"

    def fail_locking(*_args):
        raise OSError(number, "synthetic locking contention", str(lock_path))

    monkeypatch.setattr(owner_module.os, "name", "nt")
    monkeypatch.setattr(
        owner_module,
        "msvcrt",
        SimpleNamespace(LK_NBLCK=1, locking=fail_locking),
        raising=False,
    )

    with pytest.raises(
        DataFolderBusy,
        match="^Duckets is already running on this data folder\\.$",
    ):
        OwnerLock.acquire(settings)


@pytest.mark.parametrize(
    ("relative", "expected"),
    [
        ("Library/Mobile Documents/com~apple~CloudDocs/duckets", "iCloud Drive"),
        ("Library/CloudStorage/Dropbox/duckets", "a cloud storage folder"),
        ("Dropbox/duckets", "Dropbox"),
        ("OneDrive/duckets", "OneDrive"),
        ("OneDrive - Personal/duckets", "OneDrive"),
        ("Google Drive/duckets", "Google Drive"),
        ("My Drive/duckets", "Google Drive"),
        pytest.param(
            "Desktop/duckets",
            "iCloud Desktop and Documents",
            marks=pytest.mark.skipif(sys.platform != "darwin", reason="macOS path"),
        ),
        pytest.param(
            "Documents/duckets",
            "iCloud Desktop and Documents",
            marks=pytest.mark.skipif(sys.platform != "darwin", reason="macOS path"),
        ),
    ],
)
def test_synced_folder_known_locations(tmp_path, relative, expected):
    home = tmp_path / "home"
    path = home / relative
    path.mkdir(parents=True)

    assert synced_folder(path, home) == expected


@pytest.mark.parametrize(
    ("marker", "expected"),
    [
        (".stfolder", "Syncthing"),
        (".dropbox", "Dropbox"),
    ],
)
def test_synced_folder_marker_ancestors(tmp_path, marker, expected):
    home = tmp_path / "home"
    path = home / "plain" / "nested"
    path.mkdir(parents=True)
    (home / "plain" / marker).touch()

    assert synced_folder(path, home) == expected


def test_synced_folder_matches_macos_paths_case_insensitively(tmp_path):
    if sys.platform != "darwin":
        pytest.skip("macOS path")
    home = tmp_path / "home"
    path = home / "LIBRARY" / "mobile documents" / "duckets"
    path.mkdir(parents=True)

    assert synced_folder(path, home) == "iCloud Drive"


def test_synced_folder_matches_onedrive_paths_on_linux(tmp_path, monkeypatch):
    monkeypatch.setattr(owner_module.sys, "platform", "linux")
    home = tmp_path / "home"
    path = home / "onedrive - Example" / "duckets"
    path.mkdir(parents=True)

    assert synced_folder(path, home) == "OneDrive"


@pytest.mark.parametrize(
    "relative",
    [
        "Library/Application Support/duckets",
        "Downloads/duckets",
        "OneDrive Personal/duckets",
        "OneDriveBackup/duckets",
    ],
)
def test_synced_folder_ignores_unsynced_home_paths(tmp_path, relative):
    home = tmp_path / "home"
    path = home / relative
    path.mkdir(parents=True)

    assert synced_folder(path, home) is None


@pytest.mark.parametrize("marker", [".stfolder", ".dropbox"])
def test_synced_folder_ignores_sync_markers_on_home(tmp_path, marker):
    home = tmp_path / "home"
    path = home / "Library" / "Application Support" / "duckets"
    path.mkdir(parents=True)
    (home / marker).touch()

    assert synced_folder(path, home) is None


def test_synced_folder_logs_marker_errors_without_a_path(tmp_path, monkeypatch, caplog):
    home = tmp_path / "home"
    path = home / "plain" / "duckets"
    path.mkdir(parents=True)
    real_exists = type(path).exists

    def fail_syncthing_check(value):
        if value.name == ".stfolder":
            raise PermissionError(errno.EACCES, "synthetic marker failure", str(value))
        return real_exists(value)

    monkeypatch.setattr(type(path), "exists", fail_syncthing_check)
    with caplog.at_level(logging.WARNING, logger="duckets"):
        assert synced_folder(path, home) is None

    assert "PermissionError" in caplog.text
    assert str(path) not in caplog.text


def test_synced_folder_ignores_an_unsynced_path_outside_home(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    path = tmp_path / "outside" / "duckets"
    path.mkdir(parents=True)

    assert synced_folder(path, home) is None
