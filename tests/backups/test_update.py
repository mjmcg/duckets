import os
import shutil
import subprocess
import sys
import time
from contextlib import closing
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest
from alembic import command
from alembic.config import Config

from duckets.auth.directory import INSTALL_MIGRATIONS, UserDirectory
from duckets.backups import databases
from duckets.backups.archive import ACCOUNTS, Why, extract, list_backups
from duckets.backups.update import back_up_before_update
from duckets.db.engine import MIGRATIONS, connect_encrypted, open_existing_engine
from duckets.households.registry import HouseholdRegistry
from duckets.keys import ServerKey, load_server_key
from duckets.models.household import Person
from duckets.settings import Settings
from tests.conftest import write_key_file
from tests.test_keys import snapshot

OLDER = {ACCOUNTS: "i0006", "household": "0013"}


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
        made = back_up_before_update(install.settings, key)
    finally:
        if blocker is not None:
            blocker.close()

    if state == "older":
        assert made.why is Why.UPDATE
        assert made == list_backups(install.settings)[0]
    else:
        assert made is None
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

    made = back_up_before_update(install.settings, install.key)

    assert made.path.parent == install.folder
    assert made.manifest.households == (install.first, install.second)
    assert made.manifest.problems == {}
    versions = {
        id_: ask_backup(install.settings, made, id_, VERSION)
        for id_ in (ACCOUNTS, install.first, install.second)
    }
    assert versions == {
        ACCOUNTS: [("i0007",)],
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

    before = snapshot(install.settings.data_dir)
    with monkeypatch.context() as patch:
        for name in ("stat", "lstat", "scandir", "mkdir", "open"):
            patch.setattr(os, name, refusing(getattr(os, name)))
        HouseholdRegistry(install.settings).close()

    assert snapshot(install.settings.data_dir) == before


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
