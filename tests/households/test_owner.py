import os
import signal
import stat
import sys
from multiprocessing import get_context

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


@pytest.mark.skipif(os.name == "nt", reason="POSIX file modes")
def test_lock_file_is_private(settings):
    lock = OwnerLock.acquire(settings)
    try:
        assert stat.S_IMODE((settings.data_dir / "duckets.lock").stat().st_mode) == 0o600
    finally:
        lock.release()

    assert (settings.data_dir / "duckets.lock").exists()


@pytest.mark.parametrize(
    ("relative", "expected"),
    [
        ("Library/Mobile Documents/com~apple~CloudDocs/duckets", "iCloud Drive"),
        ("Library/CloudStorage/Dropbox/duckets", "a cloud storage folder"),
        ("Dropbox/duckets", "Dropbox"),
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


def test_synced_folder_ignores_an_unsynced_path_outside_home(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    path = tmp_path / "outside" / "duckets"
    path.mkdir(parents=True)

    assert synced_folder(path, home) is None
