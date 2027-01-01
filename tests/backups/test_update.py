import json
import os
import shutil
import stat
import subprocess
import sys
import time
import zipfile
from contextlib import closing, nullcontext
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from alembic import command
from alembic.config import Config

from duckets.auth.directory import INSTALL_MIGRATIONS, UserDirectory
from duckets.backups import archive, databases, update
from duckets.backups.archive import (
    ACCOUNTS,
    Manifest,
    Why,
    extract,
    list_backups,
    write_archive,
)
from duckets.backups.full import write_full_backup
from duckets.backups.state import remember_folder
from duckets.backups.update import back_up_before_update
from duckets.db.engine import MIGRATIONS, connect_encrypted, open_existing_engine
from duckets.households.errors import HouseholdUnavailable, UpdateBackupFailed
from duckets.households.owner import OwnerLock
from duckets.households.registry import HouseholdRegistry
from duckets.keys import ServerKey, load_server_key
from duckets.models.household import Person
from duckets.settings import Settings
from tests.conftest import write_key_file
from tests.test_keys import snapshot

OLDER = {ACCOUNTS: "i0006", "household": "0013"}

posix = pytest.mark.skipif(os.name == "nt", reason="POSIX files and permissions")


def file_and_key(settings, id_):
    key = load_server_key(settings)
    if id_ == ACCOUNTS:
        return settings.install_db_path, key.for_accounts()
    return settings.households_dir / f"{id_}.sqlite3", key.for_household(id_)


def make_older(settings, id_):
    """Take a file one migration back, as an older Duckets left it a minute ago."""
    path, key = file_and_key(settings, id_)
    config = Config()
    migrations = INSTALL_MIGRATIONS if id_ == ACCOUNTS else MIGRATIONS
    config.set_main_option("script_location", str(migrations))
    engine = open_existing_engine(path, key)
    with engine.begin() as connection:
        config.attributes["connection"] = connection
        command.downgrade(config, OLDER.get(id_, OLDER["household"]))
    engine.dispose()
    change_time(path, time.time() - 60)
    return path


def change_time(path, when):
    os.utime(path, (when, when))


def ask(settings, id_, query, path=None):
    """Ask the live file, or a copy of it at `path`."""
    live, key = file_and_key(settings, id_)
    with closing(connect_encrypted(str(path or live), key)) as connection:
        return connection.execute(query).fetchall()


def ask_backup(settings, backup, id_, query):
    """Ask the copy in a backup."""
    target = settings.data_dir.parent / f"{backup.name}-{id_}"
    extract(backup, id_, target)
    try:
        return ask(settings, id_, query, target)
    finally:
        target.unlink()


VERSION = "SELECT version_num FROM alembic_version"
NOT_BACKED_UP = (
    "Duckets needs to update your data, and couldn't back it up first, so nothing was changed. "
    "Check the backup folder and the free space, then try again."
)


@pytest.fixture(scope="module")
def made_once(tmp_path_factory):
    """A data folder with an accounts file and two households. Each test gets a copy."""
    root = tmp_path_factory.mktemp("install")
    settings = Settings(data_dir=root / "data", key_file=write_key_file(root / "server.key"))

    def fill(session):
        session.add(Person(household_id=1, name="Alex Marmoset", birth_date=date(1980, 1, 1)))

    with (
        closing(HouseholdRegistry(settings)) as registry,
        closing(UserDirectory(settings)) as directory,
    ):
        directory.create_user("admin@example.test", "Alex Marmoset", "Old-uncommon-secret-57391!")
        first = registry.create("Marmoset Family", fill)
        second = registry.create("Second household")
    return settings, first, second


@pytest.fixture
def install(made_once, settings, tmp_path):
    """An install that isn't running, and a folder for its backups."""
    original, first, second = made_once
    shutil.copytree(original.data_dir, settings.data_dir)
    settings.key_file = original.key_file
    folder = settings.backup_dir = tmp_path / "nas"
    folder.mkdir()
    return SimpleNamespace(
        settings=settings,
        key=load_server_key(settings),
        folder=folder,
        first=first,
        second=second,
    )


@pytest.mark.parametrize("which", ["household", ACCOUNTS])
@pytest.mark.parametrize(
    "state",
    [
        "older",
        "current",
        "unknown-version",
        "no-version",
        "empty",
        "damaged",
        "wrong-key",
        "locked",
        "link",
        "folder",
        "missing",
    ],
)
def test_out_of_date(state, which, install, tmp_path, monkeypatch):
    """Only a file that Duckets is about to update. Nothing else may make or stop a start."""
    id_ = ACCOUNTS if which == ACCOUNTS else install.first
    path, file_key = file_and_key(install.settings, id_)
    key, blocker = install.key, None
    if state != "current":
        make_older(install.settings, id_)
    changes = {
        "unknown-version": "UPDATE alembic_version SET version_num = '9999'",
        "no-version": "DROP TABLE alembic_version",
    }
    if state in changes:
        with closing(connect_encrypted(str(path), file_key)) as connection, connection:
            connection.execute(changes[state])
    elif state == "empty":
        path.write_bytes(b"")
    elif state == "damaged":
        contents = bytearray(path.read_bytes())
        contents[2000] ^= 1  # On the first page, which everything else is found from.
        path.write_bytes(contents)
    elif state == "wrong-key":
        key = ServerKey(os.urandom(32))
    elif state == "locked":
        monkeypatch.setattr(databases, "WAIT_SECONDS", 0.1)
        blocker = connect_encrypted(str(path), file_key, isolation_level=None)
        blocker.execute("BEGIN EXCLUSIVE")
    elif state in ("link", "folder", "missing"):
        elsewhere = path.rename(tmp_path / "elsewhere.sqlite3")
        if state == "link":
            path.symlink_to(elsewhere)
        elif state == "folder":
            path.mkdir()

    try:
        back_up_before_update(install.settings, key)
    finally:
        if blocker is not None:
            blocker.close()

    if state == "older":
        [made] = list_backups(install.settings)
        assert made.why is Why.UPDATE
    else:
        assert os.listdir(install.folder) == []
        assert not install.settings.default_backup_folder.exists()
        assert not install.settings.work_dir.exists()


@pytest.mark.parametrize(
    "module", ["duckets.backups.update", "duckets.app", "duckets.auth.directory"]
)
def test_each_module_can_be_the_first_one_imported(module):
    """`registry.py` and `update.py` need each other's packages."""
    result = subprocess.run(
        [sys.executable, "-c", f"import {module}"], capture_output=True, text=True, check=False
    )

    assert (result.returncode, result.stderr) == (0, "")


def test_every_household_goes_in_when_one_is_out_of_date(install):
    make_older(install.settings, install.second)

    back_up_before_update(install.settings, install.key)

    [made] = list_backups(install.settings)
    assert made.path.parent == install.folder
    assert made.manifest.households == (install.first, install.second)
    assert made.manifest.problems == {}
    versions = {
        id_: ask_backup(install.settings, made, id_, VERSION)
        for id_ in (ACCOUNTS, install.first, install.second)
    }
    assert versions == {
        ACCOUNTS: [("i0008",)],
        install.first: [("0014",)],
        install.second: [("0013",)],
    }


def test_nothing_out_of_date_leaves_the_folder_alone(install, tmp_path, monkeypatch):
    """It can be a share that's asleep, or away: then Duckets must still start at once."""
    share = tmp_path / "share"
    install.settings.backup_dir = share / "Backup"

    def refusing(real):
        def call(path, *args, **kwargs):
            if isinstance(path, (str, os.PathLike)) and Path(path).is_relative_to(share):
                raise AssertionError("the backup folder was touched")
            return real(path, *args, **kwargs)

        return call

    def refuse(*_args, **_kwargs):
        raise AssertionError("the backup folder was asked about")

    before = snapshot(install.settings.data_dir)
    with monkeypatch.context() as patch:
        for name in ("stat", "lstat", "scandir", "mkdir", "open"):
            patch.setattr(os, name, refusing(getattr(os, name)))
        patch.setattr(update, "backup_files", refuse, raising=False)
        HouseholdRegistry(install.settings).close()

    assert snapshot(install.settings.data_dir) == before


def test_a_failed_update_does_not_add_backups(install, monkeypatch):
    settings = install.settings
    make_older(settings, install.first)

    def fail(_engine):
        raise RuntimeError("synthetic")

    monkeypatch.setattr("duckets.households.registry.migrate", fail)
    for _restart in range(3):
        with closing(HouseholdRegistry(settings)) as registry:
            with pytest.raises(HouseholdUnavailable):
                registry.open(install.first)

    [made] = list_backups(settings)
    assert ask_backup(settings, made, install.first, VERSION) == [("0013",)]


@pytest.mark.parametrize(("seconds", "another"), [(-1, False), (0, True), (1, True)])
def test_a_change_since_the_backup_makes_another(seconds, another, install):
    """Names hold whole seconds, so the same second counts as since."""
    path = make_older(install.settings, install.first)
    make_older(install.settings, ACCOUNTS)  # Not changed since: the latest change decides.
    back_up_before_update(install.settings, install.key)
    [made] = list_backups(install.settings)
    change_time(path, made.made_at.timestamp() + seconds)

    back_up_before_update(install.settings, install.key)

    assert len(list_backups(install.settings)) == (2 if another else 1)


def _back_up(install, ids, now=None):
    return write_full_backup(
        install.settings,
        install.key,
        ids,
        Why.DAILY,
        folder=install.folder,
        hold=nullcontext,
        now=now,
    )


def _damage_inside(backup, id_):
    """Change one byte of a database in a backup. It still lists well."""
    with zipfile.ZipFile(backup.path) as archive:
        entry = archive.getinfo(f"households/{id_}.sqlite3")
    contents = bytearray(backup.path.read_bytes())
    contents[entry.header_offset + 2000] ^= 1
    backup.path.write_bytes(contents)


def test_any_backup_since_the_last_change_is_enough(install):
    make_older(install.settings, install.first)
    made = _back_up(install, [install.first])

    back_up_before_update(install.settings, install.key)

    assert list_backups(install.settings) == [made]
    assert os.listdir(install.settings.work_dir) == []


def test_a_backup_from_the_future_does_not_count(install):
    make_older(install.settings, install.first)
    _back_up(install, [install.first], datetime.now(UTC) + timedelta(hours=1))

    for _restart in range(2):
        back_up_before_update(install.settings, install.key)

    assert len(list_backups(install.settings)) == 2


@pytest.mark.parametrize("newer", ["future", "damaged-inside"])
def test_an_older_good_backup_counts_beside_a_newer_one_that_does_not(newer, install):
    make_older(install.settings, install.first)
    now = datetime.now(UTC)
    _back_up(install, [install.first], now - timedelta(seconds=10))
    later = now + timedelta(hours=1) if newer == "future" else now
    made = _back_up(install, [install.first], later)
    if newer == "damaged-inside":
        _damage_inside(made, install.first)

    back_up_before_update(install.settings, install.key)

    assert len(list_backups(install.settings)) == 2


@pytest.mark.parametrize(
    "problem",
    [
        "not-in-it",
        "missing-then",
        "unreadable",
        "damaged-inside",
        "another-install",
        "says-damaged",
    ],
)
def test_a_backup_without_a_good_copy_does_not_count(problem, install, tmp_path):
    settings = install.settings
    path = make_older(settings, ACCOUNTS if problem == "another-install" else install.first)
    if problem == "another-install":  # Each install's accounts file has the same name.
        other = Settings(
            data_dir=tmp_path / "other", key_file=write_key_file(tmp_path / "other.key")
        )
        UserDirectory(other).close()
        write_full_backup(
            other, load_server_key(other), [], Why.HAND, folder=install.folder, hold=nullcontext
        )
    elif problem == "says-damaged":  # The household is sound now, so it can be backed up.
        manifest = Manifest(
            datetime.now(UTC).replace(microsecond=0),
            Why.DAILY,
            "1",
            (install.first,),
            {install.first: "damaged"},
        )
        write_archive(install.folder, manifest, {ACCOUNTS: settings.install_db_path})
    elif problem == "missing-then":
        path.rename(tmp_path / "aside")
        _back_up(install, [install.first])
        (tmp_path / "aside").rename(path)
    else:
        made = _back_up(install, [install.second] if problem == "not-in-it" else [install.first])
        if problem == "unreadable":
            made.path.write_bytes(b"not a ZIP")
        elif problem == "damaged-inside":
            _damage_inside(made, install.first)
    assert len(list_backups(settings)) == 1

    for _restart in range(2):
        back_up_before_update(settings, install.key)

    assert len(list_backups(settings)) == 2
    assert os.listdir(settings.work_dir) == []


def test_every_file_out_of_date_needs_a_good_copy(install):
    make_older(install.settings, install.first)
    make_older(install.settings, install.second)
    _damage_inside(_back_up(install, [install.first, install.second]), install.second)

    back_up_before_update(install.settings, install.key)

    assert len(list_backups(install.settings)) == 2


def test_a_copy_taken_out_to_be_checked_stays_encrypted_and_private(install, monkeypatch):
    make_older(install.settings, install.first)
    _back_up(install, [install.first])
    seen = []

    def look(path, key):
        private = os.name == "nt" or stat.S_IMODE(path.parent.stat().st_mode) == 0o700
        seen.append((path.parent.parent, private, path.read_bytes()[:6]))
        databases.check_database(path, key)

    monkeypatch.setattr(update, "check_database", look, raising=False)

    back_up_before_update(install.settings, install.key)

    [(folder, private, start)] = seen
    assert (folder, private) == (install.settings.work_dir, True)
    assert start != b"SQLite"
    assert os.listdir(install.settings.work_dir) == []


@pytest.mark.parametrize("problem", ["too-old", "future", "one-is-not-in-it"])
def test_nothing_is_taken_out_of_a_backup_that_cannot_count(problem, install, monkeypatch):
    make_older(install.settings, install.first)
    make_older(install.settings, install.second)
    hours = {"too-old": -1, "future": 1}.get(problem, 0)
    ids = [install.first] if problem == "one-is-not-in-it" else [install.first, install.second]
    _back_up(install, ids, datetime.now(UTC) + timedelta(hours=hours))

    def refuse(*_args):
        raise AssertionError("a copy was taken out")

    monkeypatch.setattr(update, "extract", refuse, raising=False)

    back_up_before_update(install.settings, install.key)

    assert len(list_backups(install.settings)) == 2


@pytest.mark.parametrize("marks", ["not JSON", "[]", "this one is damaged"])
def test_the_marks_of_bad_backups_are_not_read(marks, install):
    """A backup is opened to see if it's good."""
    settings = install.settings
    make_older(settings, install.first)
    made = _back_up(install, [install.first])
    _remember_the_folder(install)
    if marks == "this one is damaged":
        marks = json.dumps({made.name: "damaged"})
    with closing(UserDirectory(settings)) as directory, directory.transaction() as connection:
        connection.exec_driver_sql("UPDATE backup_state SET bad = ?", (marks,))

    back_up_before_update(settings, install.key)
    assert list_backups(settings) == [made]

    made.path.unlink()  # The folder it remembers is still read.
    back_up_before_update(settings, install.key)
    assert os.listdir(install.folder) == []
    assert len(os.listdir(settings.default_backup_folder)) == 1


@pytest.mark.parametrize("broken", ["set", "default"])
def test_one_folder_that_cannot_be_read_does_not_hide_the_other(broken, install):
    settings = install.settings
    make_older(settings, install.first)
    if broken == "set":
        install.folder.rmdir()
        install.folder.write_bytes(b"not a folder")
        good = settings.default_backup_folder
    else:
        settings.default_backup_folder.write_bytes(b"not a folder")
        good = install.folder

    for _restart in range(2):
        back_up_before_update(settings, install.key)

    assert len(os.listdir(good)) == 1


def test_one_backup_that_cannot_be_read_does_not_hide_another(install, monkeypatch):
    make_older(install.settings, install.first)
    now = datetime.now(UTC)
    _back_up(install, [install.first], now - timedelta(seconds=10))
    stuck = _back_up(install, [install.first], now)
    real = archive._read

    def read(path, *args, **kwargs):
        if path == stuck.path:
            raise OSError("synthetic")
        return real(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(archive, "_read", read)
        back_up_before_update(install.settings, install.key)

    assert len(list_backups(install.settings)) == 2


@pytest.mark.parametrize("older", [True, False])
def test_what_a_crash_left_in_the_working_folder_goes_before_a_backup(older, install):
    """Left there, it could take the room that the backup needs, at every start."""
    left = install.settings.work_dir / "left"
    left.mkdir(parents=True)
    (left / "copy.sqlite3").write_bytes(b"left by a crash")
    if older:
        make_older(install.settings, install.first)

    HouseholdRegistry(install.settings).close()

    assert os.listdir(install.settings.work_dir) == ([] if older else ["left"])


@posix
@pytest.mark.parametrize("backed_up", [False, True])
def test_a_working_folder_that_is_a_link_is_not_followed(backed_up, install, tmp_path):
    make_older(install.settings, install.first)
    if backed_up:
        _back_up(install, [install.first])
        install.settings.work_dir.rmdir()
    outside = tmp_path / "outside"
    (outside / "folder").mkdir(parents=True)
    (outside / "folder" / "kept").write_bytes(b"kept")
    install.settings.work_dir.symlink_to(outside, target_is_directory=True)
    before = snapshot(outside)

    HouseholdRegistry(install.settings).close()

    assert snapshot(outside) == before
    assert len(list_backups(install.settings)) == 1


@posix
def test_a_working_folder_that_cannot_be_cleared_does_not_stop_the_start(install):
    make_older(install.settings, install.first)
    stuck = install.settings.work_dir / "stuck"
    stuck.mkdir(parents=True)
    (stuck / "copy.sqlite3").write_bytes(b"left by a crash")
    stuck.chmod(0o500)

    try:
        HouseholdRegistry(install.settings).close()
    finally:
        stuck.chmod(0o700)

    assert len(list_backups(install.settings)) == 1


def test_a_damaged_household_does_not_stop_the_update(install):
    """It's left out of every backup, so another one wouldn't help it either."""
    settings = install.settings
    path = make_older(settings, install.first)
    contents = bytearray(path.read_bytes())
    contents[-2000] ^= 1  # On the last page: the household still says how old it is.
    path.write_bytes(contents)
    change_time(path, time.time() - 60)

    for _restart in range(2):
        HouseholdRegistry(settings).close()

    [made] = list_backups(settings)
    assert made.manifest.problems == {install.first: "damaged"}


def test_a_damaged_accounts_file_does_not_stop_the_update(install):
    """It opens, but what it knows about backups can't be read."""
    settings = install.settings
    make_older(settings, install.first)
    query = "SELECT rootpage FROM sqlite_master WHERE name = 'backup_state'"
    [(page,)] = ask(settings, ACCOUNTS, query)
    contents = bytearray(settings.install_db_path.read_bytes())
    contents[(page - 1) * 4096 + 2000] ^= 1
    settings.install_db_path.write_bytes(contents)

    HouseholdRegistry(settings).close()

    [made] = list_backups(settings)
    assert made.manifest.problems == {ACCOUNTS: "damaged"}


def _remember_the_folder(install):
    with (
        closing(UserDirectory(install.settings)) as directory,
        directory.transaction() as connection,
    ):
        remember_folder(connection, install.folder)


@pytest.mark.parametrize(
    ("problem", "code"),
    [
        ("missing", "folder_missing"),
        ("not-a-folder", "folder_unusable"),
        pytest.param("unwritable", "folder_unusable", marks=posix),
        pytest.param("unreadable", "folder_unusable", marks=posix),
        ("empty", "folder_empty"),
    ],
)
def test_update_backup_uses_the_default_folder(problem, code, install, caplog):
    settings = install.settings
    make_older(settings, install.first)
    _remember_the_folder(install)
    if problem in ("missing", "not-a-folder"):
        install.folder.rmdir()
    if problem == "not-a-folder":
        install.folder.write_bytes(b"kept")
    elif problem == "unwritable":
        _back_up(install, [install.second])  # So it isn't empty.
        install.folder.chmod(0o500)
    elif problem == "unreadable":
        install.folder.chmod(0o300)

    try:
        HouseholdRegistry(settings).close()
    finally:
        if problem in ("unwritable", "unreadable"):
            install.folder.chmod(0o700)

    [name] = os.listdir(settings.default_backup_folder)
    assert name.endswith("-update.zip")
    [record] = caplog.records
    assert (record.levelname, record.getMessage()) == (
        "WARNING",
        f"Backup folder not used ({code}): the backup before an update goes in the data folder.",
    )
    assert str(install.folder) not in caplog.text
    if problem == "missing":
        assert not install.folder.exists()
    elif problem == "not-a-folder":
        assert install.folder.read_bytes() == b"kept"


@pytest.mark.parametrize("known", ["nothing-yet", "no-table-yet"])
def test_an_empty_folder_is_used_when_no_backup_was_there(known, install, caplog):
    make_older(install.settings, install.first)
    if known == "no-table-yet":
        _remember_the_folder(install)
        make_older(install.settings, ACCOUNTS)

    back_up_before_update(install.settings, install.key)

    [made] = list_backups(install.settings)
    assert made.path.parent == install.folder
    assert caplog.records == []


def _last_folder(install):
    [(folder,)] = ask(install.settings, ACCOUNTS, "SELECT last_folder FROM backup_state")
    return folder


def _logged(install):
    query = "SELECT actor_kind, action, outcome, detail FROM security_event"
    return ask(install.settings, ACCOUNTS, query)


MADE = ("maintenance", "backup_made", "ok", "update")


def test_a_later_start_notices_that_the_folder_is_suddenly_empty(install, caplog):
    make_older(install.settings, install.first)
    HouseholdRegistry(install.settings).close()
    assert (_last_folder(install), _logged(install)) == (str(install.folder), [MADE])
    assert caplog.records == []

    [made] = list_backups(install.settings)
    made.path.unlink()  # As if its drive is away.
    HouseholdRegistry(install.settings).close()

    assert os.listdir(install.folder) == []
    assert len(os.listdir(install.settings.default_backup_folder)) == 1
    assert (_last_folder(install), _logged(install)) == (str(install.folder), [MADE, MADE])


@pytest.mark.parametrize("folder", ["away", "none-set"])
def test_the_default_folder_is_never_remembered(folder, install):
    """If it were, a set folder that's suddenly empty wouldn't be noticed any more."""
    _remember_the_folder(install)
    make_older(install.settings, install.first)
    install.folder.rmdir()
    if folder == "none-set":
        install.settings.backup_dir = None

    HouseholdRegistry(install.settings).close()

    assert len(os.listdir(install.settings.default_backup_folder)) == 1
    assert (_last_folder(install), _logged(install)) == (str(install.folder), [MADE])


def test_nothing_is_written_to_an_accounts_file_that_is_out_of_date(install, caplog):
    path = make_older(install.settings, ACCOUNTS)
    before = (path.read_bytes(), path.stat().st_mtime_ns)

    HouseholdRegistry(install.settings).close()

    assert len(list_backups(install.settings)) == 1
    assert (path.read_bytes(), path.stat().st_mtime_ns) == before
    assert caplog.records == []


def test_a_backup_that_cannot_be_logged_still_counts(install, monkeypatch, caplog):
    make_older(install.settings, install.first)

    def fail(*_args, **_kwargs):
        raise OSError("synthetic")

    monkeypatch.setattr("duckets.auth.directory.record_install", fail)

    for _restart in range(2):
        HouseholdRegistry(install.settings).close()

    assert len(list_backups(install.settings)) == 1
    assert [(record.levelname, record.getMessage()) for record in caplog.records] == [
        ("WARNING", "Backup before an update not logged: OSError")
    ]
    assert (_last_folder(install), _logged(install)) == (None, [])  # Both, or neither.


@pytest.mark.parametrize("folder", ["set", "default"])
def test_no_backup_no_update(folder, install):
    settings = install.settings
    for id_ in (ACCOUNTS, install.first):
        make_older(settings, id_)
    if folder == "set":
        install.folder.rmdir()
    else:
        settings.backup_dir = None
    settings.default_backup_folder.write_bytes(b"not a folder")
    before = snapshot(settings.data_dir)

    with pytest.raises(UpdateBackupFailed) as raised:
        HouseholdRegistry(settings)

    assert raised.value.code == "folder_unusable"
    assert raised.value.__cause__ is raised.value.__context__ is None
    assert snapshot(settings.data_dir) == before
    OwnerLock.acquire(settings).release()

    settings.default_backup_folder.unlink()
    HouseholdRegistry(settings).close()
    assert len(list_backups(settings)) == 1


def test_an_unreadable_list_still_protects_the_accounts_file(install):
    """No household can be opened then, so none can be updated."""
    settings = install.settings
    make_older(settings, install.first)
    settings.list_path.write_text("not a list", encoding="utf-8")
    HouseholdRegistry(settings).close()
    assert os.listdir(install.folder) == []

    make_older(settings, ACCOUNTS)
    HouseholdRegistry(settings).close()

    [made] = list_backups(settings)
    assert (made.manifest.households, made.manifest.problems) == ((), {})
    assert ask_backup(settings, made, ACCOUNTS, VERSION) == [("i0006",)]
