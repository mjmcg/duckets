import errno
import logging
import os
import shutil
import threading
import zipfile
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from duckets.auth.directory import UserDirectory
from duckets.backups import archive, check, databases
from duckets.backups.archive import ACCOUNTS, Why, write_archive
from duckets.backups.check import check_backups
from duckets.backups.full import make_full_backup, write_full_backup
from duckets.backups.state import forget_folder, read_state, save_bad
from duckets.households.errors import HouseholdBusy
from duckets.households.registry import HouseholdRegistry
from duckets.settings import Settings
from tests.conftest import write_key_file

NOW = datetime(2027, 1, 4, 3, tzinfo=UTC)
OLD_MARKS = {"duckets-full-20261201T030000Z-daily.zip": "damaged"}


@pytest.fixture(scope="module")
def made_once(tmp_path_factory):
    """A data folder with an accounts file and two households. Each test gets a copy."""
    root = tmp_path_factory.mktemp("install")
    settings = Settings(data_dir=root / "data", key_file=write_key_file(root / "server.key"))
    with (
        closing(HouseholdRegistry(settings)) as registry,
        closing(UserDirectory(settings)) as directory,
    ):
        directory.create_user("admin@example.test", "Alex Marmoset")
        ids = [registry.create("Marmoset Family"), registry.create("Second household")]
    return settings, ids


@pytest.fixture
def install(made_once, settings, tmp_path):
    """An install that's running, with a backup folder that's set and an old mark."""
    original, (first, second) = made_once
    shutil.copytree(original.data_dir, settings.data_dir)
    settings.key_file = original.key_file
    folder = settings.backup_dir = tmp_path / "nas"
    folder.mkdir()
    with (
        closing(HouseholdRegistry(settings)) as registry,
        closing(UserDirectory(settings)) as directory,
    ):
        with directory.transaction() as connection:
            save_bad(connection, OLD_MARKS)
        yield SimpleNamespace(
            settings=settings,
            folder=folder,
            registry=registry,
            directory=directory,
            first=first,
            second=second,
        )


def _make(install, days_ago=0, why=Why.DAILY):
    with install.registry.maintaining():
        now = NOW - timedelta(days=days_ago)
        return make_full_backup(install.registry, install.directory, why, now=now)


def _check(install, stop=None):
    return check_backups(install.registry, install.directory, stop or threading.Event())


def _marks(install):
    with install.directory.read() as connection:
        return read_state(connection).bad


def _change_byte(path, position):
    contents = bytearray(path.read_bytes())
    contents[position] ^= 1
    path.write_bytes(contents)


def _rebuild(backup, id_, change, tmp_path):
    """Write the backup again around one changed database, with every checksum right."""
    files = {}
    for each in (ACCOUNTS, *backup.manifest.households):
        files[each] = tmp_path / f"{each}.sqlite3"
        archive.extract(backup, each, files[each])
    change(files[id_])
    backup.path.unlink()
    return write_archive(backup.path.parent, backup.manifest, files)


def test_sound_backups_are_ok(install, caplog):
    _make(install)
    _make(install, 1, Why.HAND)
    install.settings.backup_dir = None  # One in the default folder too.
    _make(install, 2)
    install.settings.backup_dir = install.folder
    caplog.set_level(logging.DEBUG, logger="duckets")

    assert _check(install) == "ok"

    assert _marks(install) == {}
    assert caplog.records == []


def test_no_backups_is_ok(install):
    assert _check(install) == "ok"


@pytest.mark.parametrize("which", ["household", ACCOUNTS])
@pytest.mark.parametrize("how", ["changed-in-the-zip", "rebuilt", "not-a-zip"])
def test_check_finds_a_damaged_backup(how, which, install, tmp_path):
    _make(install, 1)
    bad = _make(install)
    id_ = ACCOUNTS if which == ACCOUNTS else install.second
    if how == "changed-in-the-zip":
        with zipfile.ZipFile(bad.path) as written:
            offset = written.getinfo(archive._entry_name(id_)).header_offset
        _change_byte(bad.path, offset + 1000)
    elif how == "rebuilt":
        # Past the first page, so the accounts file still opens: that's damage, not another key.
        _rebuild(bad, id_, lambda path: _change_byte(path, 4096 + 1000), tmp_path)
    else:
        bad.path.write_bytes(b"not a ZIP")

    assert _check(install) == "damage_found"

    assert _marks(install) == {bad.name: "damaged"}


def test_another_key_is_not_damage(install):
    """An accounts file that opens with no key of ours, in a ZIP that's whole."""
    good = _make(install, 1)
    settings = Settings(data_dir=install.settings.data_dir.parent / "other")
    with (
        closing(HouseholdRegistry(settings)) as registry,
        closing(UserDirectory(settings)),
        registry.maintaining(),
    ):
        ids = [registry.create("Another household")]
        other = write_full_backup(
            settings,
            registry.server_key,
            ids,
            Why.DAILY,
            folder=install.folder,
            hold=registry.holding,
            now=NOW,
        )

    assert _check(install) == "ok"
    assert _marks(install) == {other.name: "other_key"}

    with zipfile.ZipFile(other.path) as written:
        offset = written.getinfo(archive._entry_name(ids[0])).header_offset
    _change_byte(other.path, offset + 1000)
    assert _check(install) == "damage_found"
    assert _marks(install) == {other.name: "damaged"}
    assert good.path.exists()


@pytest.mark.parametrize(
    ("in_set", "in_default"),
    [
        ("good", "damaged"),
        ("good", "other_key"),
        ("other_key", "good"),
        ("other_key", "damaged"),
        ("damaged", "good"),
        ("damaged", "other_key"),
        ("damaged", "damaged"),
    ],
)
def test_a_name_in_both_folders_has_the_set_ones_mark(in_set, in_default, install, tmp_path):
    """That's the file the name stands for: the one that's listed, sent, restored and deleted."""
    made = _make(install)
    folders = [install.folder, install.settings.default_backup_folder]
    folders[1].mkdir()
    shutil.copy2(made.path, folders[1])
    for folder, state in zip(folders, (in_set, in_default), strict=True):
        copy = replace(made, path=folder / made.name)
        if state == "damaged":
            copy.path.write_bytes(b"not a ZIP")
        elif state == "other_key":  # In the first page, so the accounts file opens with no key.
            _rebuild(copy, ACCOUNTS, lambda path: _change_byte(path, 1000), tmp_path)

    assert _check(install) == ("damage_found" if in_set == "damaged" else "ok")

    assert _marks(install) == ({} if in_set == "good" else {made.name: in_set})


@pytest.mark.parametrize("set_one", ["comes", "goes"])
def test_the_mark_is_of_the_file_that_is_there_at_the_end(set_one, install, monkeypatch):
    """A good file in the set folder, and a damaged one of its name in the default folder."""
    made = _make(install)
    _make(install, 1)
    default = install.settings.default_backup_folder
    default.mkdir()
    (default / made.name).write_bytes(b"not a ZIP")
    aside = made.path.with_name("aside")
    if set_one == "comes":  # Too late to be checked, so nothing is known about it.
        made.path.rename(aside)
    real = check._problem

    def problem(backup, *args):
        found = real(backup, *args)
        if backup.path.parent == default:  # The last one of this name.
            made.path.unlink() if set_one == "goes" else aside.rename(made.path)
        return found

    monkeypatch.setattr(check, "_problem", problem)

    assert _check(install) == ("ok" if set_one == "comes" else "damage_found")

    assert _marks(install) == ({} if set_one == "comes" else {made.name: "damaged"})


def test_one_folder_reached_by_two_paths(install, tmp_path):
    install.settings.backup_dir = None
    good, bad = _make(install), _make(install, 1)
    bad.path.write_bytes(b"not a ZIP")
    install.settings.backup_dir = tmp_path / "link"
    install.settings.backup_dir.symlink_to(install.settings.default_backup_folder)

    assert _check(install) == "damage_found"

    assert _marks(install) == {bad.name: "damaged"}
    assert good.path.exists()


def test_a_household_left_out_is_not_damage(install):
    """The backup says so itself."""
    _change_byte(install.settings.households_dir / f"{install.first}.sqlite3", 4096 + 1000)
    assert _make(install).manifest.problems == {install.first: "damaged"}

    assert _check(install) == "ok"
    assert _marks(install) == {}


def test_marks_of_deleted_files_drop_out(install):
    bad = _make(install)
    _make(install, 1)
    bad.path.write_bytes(b"not a ZIP")
    _check(install)
    assert _marks(install) == {bad.name: "damaged"}
    bad.path.unlink()

    assert _check(install) == "ok"
    assert _marks(install) == {}


def test_a_backup_deleted_meanwhile_is_skipped(install, monkeypatch):
    _make(install)
    second = _make(install, 1)
    third = _make(install, 2)
    real = check.extract

    def delete_others(*args):
        second.path.unlink(missing_ok=True)
        real(*args)

    monkeypatch.setattr(check, "extract", delete_others)
    third.path.write_bytes(b"not a ZIP")

    assert _check(install) == "damage_found"
    assert _marks(install) == {third.name: "damaged"}


def test_the_check_forgets_one_deleted_meanwhile(install, monkeypatch):
    """Found damaged, then deleted by hand while the next one is checked: its mark is gone too."""
    deleted = _make(install)
    other = _make(install, 1)
    for backup in (deleted, other):
        backup.path.write_bytes(b"not a ZIP")
    real, checked = check._problem, []

    def delete_the_first(backup, *args):
        checked.append(backup.name)
        if backup.name == other.name:
            deleted.path.unlink()
        return real(backup, *args)

    monkeypatch.setattr(check, "_problem", delete_the_first)

    assert _check(install) == "damage_found"
    assert checked == [deleted.name, other.name]
    assert _marks(install) == {other.name: "damaged"}


def test_the_marks_are_saved_while_nobody_can_delete(install, monkeypatch):
    """A delete between the last look and the save would bring its mark back."""
    _make(install).path.write_bytes(b"not a ZIP")
    real, held = check.save_bad, []

    def save(*args):
        held.append(install.registry._maintenance_lock.locked())
        real(*args)

    monkeypatch.setattr(check, "save_bad", save)

    assert _check(install) == "damage_found"
    assert held == [True]


@pytest.mark.parametrize("when", ["before", "part-way"])
def test_missing_folder_keeps_the_marks(when, install, monkeypatch):
    install.settings.backup_dir = None
    _make(install, 5)  # In the default folder, which is still there.
    install.settings.backup_dir = install.folder
    _make(install)
    _make(install, 1)
    if when == "before":
        shutil.rmtree(install.folder)
    real = check.extract

    def disconnect(*args):
        real(*args)
        shutil.rmtree(install.folder, ignore_errors=True)

    monkeypatch.setattr(check, "extract", disconnect)

    assert _check(install) == "folder_missing"
    assert _marks(install) == OLD_MARKS
    assert not install.folder.exists()


@pytest.mark.parametrize("when", ["before", "part-way"])
def test_a_suddenly_empty_folder_keeps_the_marks(when, install, monkeypatch):
    """A drive that isn't mounted can leave its folder there, with nothing in it."""
    install.settings.backup_dir = None
    _make(install, 5)  # In the default folder, which still has its own.
    install.settings.backup_dir = install.folder
    _make(install)
    _make(install, 1)

    def disconnect():
        for file in install.folder.iterdir():
            file.unlink()

    if when == "before":
        disconnect()
    real = check.extract

    def extract(*args):
        real(*args)
        disconnect()

    monkeypatch.setattr(check, "extract", extract)

    assert _check(install) == "folder_empty"
    assert _marks(install) == OLD_MARKS


def test_a_folder_emptied_by_a_delete_is_ok(install):
    _make(install).path.unlink()
    with install.directory.transaction() as connection:
        forget_folder(connection)

    assert _check(install) == "ok"
    assert _marks(install) == {}


@pytest.mark.parametrize("damaged", [1, 4])
def test_the_last_look_does_not_grow_with_the_marks(damaged, install, monkeypatch):
    """Nobody can back up or restore while it goes on, and a share can be slow."""
    for days in range(damaged):
        _make(install, days).path.write_bytes(b"not a ZIP")
    real, looks = os.scandir, []

    def scandir(path="."):
        if path in (install.folder, install.settings.default_backup_folder):
            looks.append(path)
        return real(path)

    monkeypatch.setattr(os, "scandir", scandir)

    assert _check(install) == "damage_found"
    assert len(_marks(install)) == damaged
    # To list them, for the names still there, and whether the set one is suddenly empty.
    assert looks.count(install.folder) == 3
    assert looks.count(install.settings.default_backup_folder) == 2


@pytest.mark.parametrize(
    ("error", "code"),
    [
        (OSError(errno.EIO, "synthetic"), "folder_unusable"),
        (OSError(errno.ENOSPC, "synthetic"), "no_space"),
        (databases.sqlcipher.OperationalError("disk I/O error"), "folder_unusable"),
        (databases.sqlcipher.OperationalError("database or disk is full"), "no_space"),
    ],
)
def test_a_share_that_drops_out_is_not_damage(error, code, install, monkeypatch):
    """The first one is damaged, and the disk fails while the second is read."""
    _make(install).path.write_bytes(b"not a ZIP")
    _make(install, 1)

    def fail(*_args):
        raise error

    reads = (archive.shutil, "copyfileobj")
    monkeypatch.setattr(*(reads if isinstance(error, OSError) else (check, "check_database")), fail)

    assert _check(install) == code
    assert _marks(install) == OLD_MARKS


def test_a_folder_that_cannot_be_listed_is_not_damage(install):
    install.folder.rmdir()
    install.folder.write_bytes(b"a file")

    assert _check(install) == "folder_unusable"
    assert _marks(install) == OLD_MARKS


def test_busy_keeps_the_marks(install, monkeypatch):
    _make(install)

    def busy():
        raise HouseholdBusy("synthetic")

    monkeypatch.setattr(install.registry, "maintaining", busy)

    assert _check(install) == "busy"
    assert _marks(install) == OLD_MARKS


def test_the_check_stops_when_closing(install, monkeypatch):
    for days in range(3):
        _make(install, days).path.write_bytes(b"not a ZIP")
    sound = _make(install, 4)
    stop = threading.Event()
    checked = []
    real = check.extract

    def close(backup, *args):
        checked.append(backup.name)
        stop.set()
        real(backup, *args)

    monkeypatch.setattr(check, "extract", close)
    _make(install, -1)

    assert _check(install, stop) == "stopped"
    assert set(checked) == {"duckets-full-20270105T030000Z-daily.zip"}
    assert sound.name not in checked
    assert _marks(install) == OLD_MARKS


def test_check_leaves_no_files(install, monkeypatch):
    """And each backup's copies go in a folder of their own, encrypted and private."""
    work_dir = install.settings.work_dir
    _make(install)
    _make(install, 1)
    before = sorted(os.listdir(install.folder))
    real, folders = check.extract, []

    def look(backup, id_, target):
        real(backup, id_, target)
        assert target.parent.parent == work_dir
        assert [path.name for path in target.parent.iterdir()] == [target.name]
        assert b"SQLite format 3" not in target.read_bytes()
        folders.append(target.parent)

    monkeypatch.setattr(check, "extract", look)

    assert _check(install) == "ok"

    assert len(folders) == 6 and len(set(folders)) == 2
    assert not work_dir.exists()
    assert sorted(os.listdir(install.folder)) == before


def test_a_restore_can_start_between_two_backups(install, monkeypatch):
    """It waits for one backup, not for all of them, even when it asked while one was checked."""
    for days in range(4):
        _make(install, days)
    asked, order = threading.Event(), []
    real = check.extract

    def restore():
        asked.set()
        with install.registry.maintaining(timeout=5):
            order.append("restore")

    waiting = threading.Thread(target=restore)

    def extract(backup, *args):
        if not order:
            waiting.start()
            assert asked.wait(5)
        if order[-1:] != [backup.name]:
            order.append(backup.name)
        real(backup, *args)

    monkeypatch.setattr(check, "extract", extract)
    try:
        assert _check(install) == "ok"
    finally:
        waiting.join()

    assert len(order) == 5
    assert order[1] == "restore"
