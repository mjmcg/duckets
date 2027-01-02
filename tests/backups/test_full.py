import errno
import logging
import os
import shutil
import sqlite3
import stat
import time
import zipfile
from collections import namedtuple
from contextlib import closing, contextmanager, nullcontext
from datetime import UTC, date, datetime, timedelta
from functools import partial
from types import SimpleNamespace

import pytest

from duckets.auth.directory import UserDirectory
from duckets.backups import archive, databases, full
from duckets.backups.archive import ACCOUNTS, UnreadableBackup, Why, extract, read_backup
from duckets.backups.databases import DamagedDatabase
from duckets.backups.full import BackupFailed, make_full_backup, write_full_backup
from duckets.backups.state import read_state
from duckets.db.engine import connect_encrypted
from duckets.households.errors import HouseholdBusy
from duckets.households.registry import HouseholdRegistry
from duckets.households.settings import set_finnhub_api_key
from duckets.households.store import HouseholdList
from duckets.models.household import Person
from duckets.settings import Settings
from tests.conftest import write_key_file

NOW = datetime(2027, 1, 2, 3, 4, 5, 678, tzinfo=UTC)
NAME = "duckets-full-20270102T030405Z-hand.zip"
EMAIL = "admin@example.test"
PRICE_KEY = "marigold"
Usage = namedtuple("Usage", "total used free")

posix = pytest.mark.skipif(os.name == "nt", reason="POSIX files and permissions")


@pytest.fixture(scope="module")
def made_once(tmp_path_factory):
    """A data folder with an accounts file and two households. Each test gets a copy."""
    root = tmp_path_factory.mktemp("install")
    settings = Settings(data_dir=root / "data", key_file=write_key_file(root / "server.key"))

    def fill(session):
        born = date(1980, 1, 1)
        session.add(Person(household_id=1, name="Alex Marmoset", birth_date=born))
        set_finnhub_api_key(session, PRICE_KEY)

    with (
        closing(HouseholdRegistry(settings)) as registry,
        closing(UserDirectory(settings)) as directory,
    ):
        directory.create_user(EMAIL, "Alex Marmoset", "Old-uncommon-secret-57391!")
        first = registry.create("Marmoset Family", fill)
        second = registry.create("Second household")
    return settings, first, second


@pytest.fixture
def install(made_once, settings, tmp_path):
    """An install that's running, and a folder for its backups."""
    original, first, second = made_once
    shutil.copytree(original.data_dir, settings.data_dir)
    settings.key_file = original.key_file
    folder = settings.backup_dir = tmp_path / "nas"
    folder.mkdir()
    with (
        closing(HouseholdRegistry(settings)) as registry,
        closing(UserDirectory(settings)) as directory,
    ):
        yield SimpleNamespace(
            settings=settings,
            folder=folder,
            registry=registry,
            directory=directory,
            first=first,
            second=second,
        )


def _make(install, why=Why.HAND, now=NOW, **kwargs):
    with install.registry.maintaining():
        return make_full_backup(install.registry, install.directory, why, now=now, **kwargs)


def _household_file(install, id_):
    return install.settings.households_dir / f"{id_}.sqlite3"


def _rows(backup, id_, key, query, target):
    extract(backup, id_, target)
    with closing(connect_encrypted(str(target), key)) as connection:
        return connection.execute(query).fetchall()


def _change_a_byte(path):
    data = bytearray(path.read_bytes())
    data[-2000] ^= 1
    path.write_bytes(data)
    return bytes(data)


def _refused(install, code, why=Why.HAND, folder=None):
    """It fails with this code and nothing else, and leaves nothing behind."""
    with pytest.raises(BackupFailed) as raised:
        _make(install, why)
    assert raised.value.code == code
    assert raised.value.args == (code,)
    assert raised.value.__cause__ is raised.value.__context__ is None
    assert list(install.settings.work_dir.glob("*")) == []  # It may not have been made yet.
    folder = folder or install.folder
    assert not folder.is_dir() or os.listdir(folder) == []


def test_full_backup_holds_everything(install, tmp_path):
    made = _make(install)

    assert made.path == install.folder / NAME
    assert read_backup(made.path) == made
    assert made.manifest.made_at == NOW.replace(microsecond=0)
    assert made.manifest.households == (install.first, install.second)
    assert made.manifest.problems == {}

    key = install.registry.server_key
    first = key.for_household(install.first)
    query = "SELECT h.name, p.name FROM household AS h JOIN person AS p ON p.household_id = h.id"
    assert _rows(made, install.first, first, query, tmp_path / "1") == [
        ("Marmoset Family", "Alex Marmoset")
    ]
    query = "SELECT finnhub_api_key FROM household"
    assert _rows(made, install.first, first, query, tmp_path / "2") == [(PRICE_KEY,)]
    query = "SELECT name FROM household"
    second = key.for_household(install.second)
    assert _rows(made, install.second, second, query, tmp_path / "3") == [("Second household",)]
    query = "SELECT email FROM user"
    assert _rows(made, ACCOUNTS, key.for_accounts(), query, tmp_path / "4") == [(EMAIL,)]


def test_no_name_or_path_in_the_file(install, caplog):
    caplog.set_level(logging.DEBUG)

    written = _make(install).path.read_bytes()

    folders = str(install.folder), str(install.settings.data_dir)
    for private in ("Marmoset", EMAIL, PRICE_KEY, *folders):
        assert private.encode() not in written
        assert private not in caplog.text


@pytest.mark.parametrize("which", ["household", ACCOUNTS])
@pytest.mark.parametrize("kind", ["changed", "not-encrypted", "not-encrypted-and-changed"])
def test_a_damaged_file_stays_out_and_is_marked(which, kind, install, tmp_path, monkeypatch):
    """One that isn't encrypted could be read by anyone, and damage can hide that it isn't."""
    id_, file = ACCOUNTS, install.settings.install_db_path
    if which == "household":
        id_, file = install.first, _household_file(install, install.first)
    if kind == "changed":
        text = _change_a_byte(file)[-100:]
    else:
        text = b"Marmoset savings"
        file.unlink()
        with closing(sqlite3.connect(file)) as connection, connection:
            connection.execute("CREATE TABLE note (words TEXT)")
            connection.execute("INSERT INTO note VALUES ('Marmoset savings')")
        if kind == "not-encrypted-and-changed":
            file.write_bytes(b"X" + file.read_bytes()[1:])
    contents = file.read_bytes()
    assert text in contents
    working = {}
    real = full.write_archive

    def look_then_write(folder, manifest, files):
        for path in install.settings.work_dir.rglob("*.sqlite3"):
            working[path.stem] = path.read_bytes()
        return real(folder, manifest, files)

    monkeypatch.setattr(full, "write_archive", look_then_write)
    made = write_full_backup(
        install.settings,
        install.registry.server_key,
        [install.first, install.second],
        Why.DAILY,
        folder=install.folder,
        hold=install.registry.holding,
    )

    assert text not in made.path.read_bytes()
    assert working[install.second]
    assert not any(text in copy for copy in working.values())
    assert made.manifest.problems == {id_: "damaged"}
    assert read_backup(made.path) == made
    with zipfile.ZipFile(made.path) as written:
        assert len(written.namelist()) == 3  # The manifest and the two that are fine.
    with pytest.raises(UnreadableBackup):
        extract(made, id_, tmp_path / "damaged")
    key = install.registry.server_key.for_household(install.second)
    query = "SELECT name FROM household"
    assert _rows(made, install.second, key, query, tmp_path / "2") == [("Second household",)]
    assert file.read_bytes() == contents


@pytest.mark.parametrize("kind", ["gone", "link", "pipe"])
def test_a_missing_household_file_is_marked(kind, install, tmp_path):
    file = _household_file(install, install.first)
    elsewhere = file.rename(tmp_path / "elsewhere.sqlite3")
    if kind != "gone" and os.name == "nt":
        pytest.skip("POSIX files")
    if kind == "link":
        file.symlink_to(elsewhere)
    elif kind == "pipe":
        os.mkfifo(file)

    made = _make(install)

    assert made.manifest.households == (install.first, install.second)
    assert made.manifest.problems == {install.first: "missing"}
    assert read_backup(made.path) == made


def test_a_missing_accounts_file_is_marked(settings, tmp_path):
    with closing(HouseholdRegistry(settings)) as registry, registry.maintaining():
        made = write_full_backup(
            settings, registry.server_key, [], Why.HAND, folder=tmp_path, hold=registry.holding
        )

    assert made.manifest.problems == {ACCOUNTS: "missing"}
    assert not settings.install_db_path.exists()


@pytest.mark.parametrize("problem", ["locked", "bad-copy", "bad-zip"])
def test_a_healthy_file_that_cannot_be_copied_fails(problem, install, monkeypatch):
    """The file is fine, so this must never be reported as a backup with a damaged household."""

    def refuse(error, *_args):
        raise error

    locked = nullcontext()
    if problem == "locked":
        monkeypatch.setattr(databases, "WAIT_SECONDS", 0.1)
        key = install.registry.server_key.for_household(install.second)
        path = str(_household_file(install, install.second))
        locked = closing(connect_encrypted(path, key, isolation_level=None))
    elif problem == "bad-copy":
        monkeypatch.setattr(databases, "check_database", partial(refuse, DamagedDatabase()))
    else:
        monkeypatch.setattr(full, "write_archive", lambda *_args: refuse(UnreadableBackup()))

    with locked as connection:
        if connection is not None:
            connection.execute("BEGIN EXCLUSIVE")
        _refused(install, "copy_failed")


def test_each_file_is_copied_while_its_household_is_held(install, monkeypatch):
    held, copied = [], []

    @contextmanager
    def hold(id_):
        held.append(id_)
        yield
        held.remove(id_)

    real = full.copy_database

    def copy(source, target, key):
        copied.append((source.stem, list(held)))
        real(source, target, key)

    monkeypatch.setattr(full, "copy_database", copy)
    ids = [install.first, install.second]
    key = install.registry.server_key
    with install.registry.maintaining():
        write_full_backup(
            install.settings, key, ids, Why.DAILY, folder=install.folder, hold=hold, now=NOW
        )

    assert sorted(copied) == sorted([("install", []), *((id_, [id_]) for id_ in ids)])


def test_held_and_extra_households(install, monkeypatch):
    """A restore or a delete already holds its household, which may be off the list by then."""
    registry = install.registry
    monkeypatch.setattr(registry, "holding", partial(registry.holding, timeout=0.1))
    HouseholdList(install.settings).remove(install.second)

    with registry.holding(install.first):
        with pytest.raises(HouseholdBusy):
            _make(install)
        made = _make(install, held={install.first}, extra=[install.second, install.first])

    assert made.manifest.households == (install.first, install.second)
    assert made.manifest.problems == {}


def test_a_folder_that_is_not_there(install):
    install.folder.rmdir()

    _refused(install, "folder_missing")

    assert not install.folder.exists()


def test_a_file_instead_of_a_folder(install):
    install.folder.rmdir()
    install.folder.write_bytes(b"kept")

    _refused(install, "folder_unusable")

    assert install.folder.read_bytes() == b"kept"


@posix
def test_a_folder_that_cannot_be_written_to(install):
    install.folder.chmod(0o500)
    try:
        _refused(install, "folder_unusable")
    finally:
        install.folder.chmod(0o700)


@pytest.mark.parametrize("why", [Why.DAILY, Why.HAND])
def test_the_default_folder_is_made(why, install):
    install.settings.backup_dir = None
    folder = install.settings.default_backup_folder

    made = _make(install, why)

    assert made.path.parent == folder
    if os.name != "nt":
        assert stat.S_IMODE(folder.stat().st_mode) == 0o700
        assert stat.S_IMODE(install.settings.work_dir.stat().st_mode) == 0o700
    made.path.unlink()  # It's on the data's own disk, so an empty one says nothing about a drive.
    assert _make(install, why).path == made.path


@pytest.mark.parametrize(
    ("one_disk", "work_free", "folder_free", "fits"),
    [
        (False, 1, 1, True),
        (False, 0.9, 9, False),
        (False, 9, 0.9, False),
        (True, 2, 2, True),
        (True, 1.9, 1.9, False),
    ],
)
def test_free_space(one_disk, work_free, folder_free, fits, install, monkeypatch):
    settings = install.settings
    files = [_household_file(install, id_) for id_ in (install.first, install.second)]
    total = sum(file.stat().st_size for file in [settings.install_db_path, *files])

    def usage(path):
        in_data = path.is_relative_to(settings.data_dir)
        return Usage(0, 0, int(total * (work_free if in_data else folder_free)))

    monkeypatch.setattr(full.shutil, "disk_usage", usage)
    monkeypatch.setattr(full, "same_disk", lambda *_folders: one_disk)

    if fits:
        assert _make(install).manifest.problems == {}
    else:
        _refused(install, "no_space")


@pytest.mark.parametrize(
    ("number", "code"),
    [
        (errno.ENOSPC, "no_space"),
        (errno.EDQUOT, "no_space"),
        (errno.EIO, "folder_unusable"),
    ],
)
def test_the_disk_fails_while_the_zip_is_written(number, code, install, monkeypatch):
    def fail(_descriptor):
        raise OSError(number, "synthetic", str(install.folder))

    monkeypatch.setattr(archive.os, "fsync", fail)

    _refused(install, code)


def test_the_disk_fills_up_while_copying(install, monkeypatch):
    """SQLite says so in words only. A copy that may not grow gets the same error."""
    real = connect_encrypted

    def small(database, key, **kwargs):
        connection = real(database, key, **kwargs)
        if "/work/" in database:
            connection.execute("PRAGMA max_page_count = 2")
        return connection

    monkeypatch.setattr(databases, "connect_encrypted", small)

    _refused(install, "no_space")


def test_a_folder_that_is_suddenly_empty(install, tmp_path):
    """A share that isn't connected often leaves an empty folder where it was."""
    made = _make(install, Why.DAILY)
    with install.directory.read() as connection:
        assert read_state(connection).last_folder == str(install.folder)
    made.path.unlink()

    for why in (Why.DAILY, Why.UPDATE, Why.RESTORE, Why.DELETE):
        _refused(install, "folder_empty", why)

    another = install.settings.backup_dir = tmp_path / "another"
    another.mkdir()
    assert _make(install, Why.DAILY).path.parent == another

    install.settings.backup_dir = install.folder
    assert _make(install, Why.DAILY).path.parent == install.folder
    made.path.unlink()
    assert _make(install, Why.HAND).path.parent == install.folder


def test_a_folder_that_went_away_is_missing_not_empty(install):
    _make(install, Why.DAILY).path.unlink()
    install.folder.rmdir()

    _refused(install, "folder_missing", Why.DAILY)


def test_working_files_are_removed(install, monkeypatch):
    """Each failure's own test looks too, in `_refused`."""
    _make(install)
    assert os.listdir(install.settings.work_dir) == []

    monkeypatch.setattr(full, "copy_database", lambda *_args: 1 / 0)
    with pytest.raises(ZeroDivisionError):
        _make(install)
    assert os.listdir(install.settings.work_dir) == []


def test_working_files_that_cannot_be_removed_are_logged(install, monkeypatch, caplog):
    def refuse(path, *_args, **_kwargs):
        raise PermissionError(errno.EACCES, "synthetic", str(path))

    with monkeypatch.context() as patch:
        patch.setattr(os, "rmdir", refuse)
        made = _make(install)

    assert read_backup(made.path) == made
    [record] = caplog.records
    assert record.getMessage() == "Backup working files not removed: PermissionError"


def test_a_backup_counts_even_if_its_folder_cannot_be_remembered(install, monkeypatch, caplog):
    def fail(_connection, folder):
        raise OSError(errno.EIO, "synthetic", str(folder))

    monkeypatch.setattr(full, "remember_folder", fail)

    made = _make(install)

    assert read_backup(made.path) == made
    [record] = caplog.records
    assert record.getMessage() == "Backup folder not remembered: OSError"


def test_same_second_gets_the_next_name(install):
    default = install.settings.default_backup_folder
    default.mkdir()
    (default / NAME.replace("05Z", "06Z")).write_bytes(b"kept")

    made = [_make(install) for _ in range(3)]

    assert [backup.made_at.second for backup in made] == [5, 7, 8]
    assert [read_backup(backup.path) for backup in made] == made


def test_the_next_backup_deletes_what_a_crash_left(install):
    default = install.settings.default_backup_folder
    default.mkdir()
    for folder in (install.folder, default):
        (folder / f"{NAME}.part").write_bytes(b"half")
        (folder / "notes.zip.part").write_bytes(b"kept")

    _make(install)

    assert sorted(os.listdir(install.folder)) == [NAME, "notes.zip.part"]
    assert os.listdir(default) == ["notes.zip.part"]


def test_backup_speed(install):
    """About a second for a household this size; a person waits for it when they save."""
    key = install.registry.server_key.for_household(install.first)
    path = str(_household_file(install, install.first))
    day = date(1950, 1, 1)
    with closing(connect_encrypted(path, key)) as connection, connection:
        connection.executemany(
            "INSERT INTO security (id, name, imported_name, security_type, currency, source)"
            " VALUES (?, 'fund', 'fund', 'stock', 'USD', 'manual')",
            [(number,) for number in range(1, 11)],
        )
        connection.executemany(
            "INSERT INTO price (security_id, date, close, provider) VALUES (?, ?, 100, 'manual')",
            (
                (number, str(day + timedelta(days=days)))
                for number in range(1, 11)
                for days in range(15_000)
            ),
        )

    started = time.monotonic()
    made = _make(install)

    assert time.monotonic() - started < 10
    assert made.manifest.problems == {}
