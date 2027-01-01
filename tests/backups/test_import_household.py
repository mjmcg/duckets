"""Bring a Household backup into another install. Every hostile file here is a good one, changed."""

import logging
import shutil
import sqlite3
from contextlib import closing
from types import SimpleNamespace

import pytest

from duckets.auth.directory import UserDirectory
from duckets.backups import importing
from duckets.backups.household import copy_rows, make_household_backup
from duckets.backups.importing import import_household, needs_passphrase
from duckets.db.engine import engine_on, migrate
from duckets.dev.demo import DEMO_TODAY
from duckets.households.registry import HouseholdRegistry
from duckets.services.standing import where_you_stand
from duckets.settings import Settings
from tests.backups import test_household_backup as scene
from tests.backups.test_household_backup import BOTH, PASSPHRASE, _stored
from tests.backups.test_restore_household import (
    EDITOR,
    EDITOR_EMAIL,
    SECOND_NAME,
    _can_open,
    _join,
    _links,
)
from tests.conftest import write_key_file

NAME = "Marmoset Family"
made_once = scene.made_once


@pytest.fixture(scope="module")
def taken_out(made_once):
    """The full household as a Household backup, plain and encrypted, and what's in it."""
    settings, id_ = made_once
    with closing(HouseholdRegistry(settings)) as registry:
        files = {
            phrase: make_household_backup(registry, id_, phrase) for phrase in (None, PASSPHRASE)
        }
        with closing(scene._source(registry, id_)) as source:
            rows = _stored(source)
        with registry.open(id_).factory() as session:
            standing = where_you_stand(session, DEMO_TODAY)
    assert standing.net_worth != 0
    return SimpleNamespace(files=files, rows=rows, standing=standing)


@pytest.fixture(scope="module")
def there_once(tmp_path_factory):
    """Another install, with its own key, an Admin, and a household with an Editor."""
    root = tmp_path_factory.mktemp("there")
    settings = Settings(data_dir=root / "data", key_file=write_key_file(root / "server.key"))
    with (
        closing(HouseholdRegistry(settings)) as registry,
        closing(UserDirectory(settings)) as directory,
    ):
        there = SimpleNamespace(
            settings=settings,
            registry=registry,
            directory=directory,
            admin=directory.create_user("admin@example.test", "Admin"),
            first=registry.create(SECOND_NAME),
        )
        there.editor = _join(there, EDITOR_EMAIL, EDITOR)
    return there


@pytest.fixture
def there(there_once, tmp_path):
    settings = Settings(data_dir=tmp_path / "there", key_file=there_once.settings.key_file)
    shutil.copytree(there_once.settings.data_dir, settings.data_dir)
    with (
        closing(HouseholdRegistry(settings)) as registry,
        closing(UserDirectory(settings)) as directory,
    ):
        running = {"settings": settings, "registry": registry, "directory": directory}
        yield SimpleNamespace(**{**vars(there_once), **running})


def _ask(there, id_, query):
    with closing(scene._source(there.registry, id_)) as connection, connection:
        return connection.execute(query).fetchall()


def _files(there):
    """Every file in the data folder, and the households that are listed."""
    folder = there.settings.data_dir
    files = {path: path.read_bytes() for path in folder.rglob("*") if path.is_file()}
    return files, there.registry.households()


def _is_whole(there, made, taken_out):
    with closing(scene._source(there.registry, made.id)) as household:
        assert _stored(household) == {
            **taken_out.rows,
            "household": [(1, made.name, *row[2:]) for row in taken_out.rows["household"]],
        }
    with there.registry.open(made.id).factory() as session:
        assert where_you_stand(session, DEMO_TODAY) == taken_out.standing
    return True


LOGGED = "SELECT action, actor_kind, detail FROM security_event"


# There and back


@BOTH
def test_a_household_comes_back_whole(passphrase, taken_out, there, caplog):
    caplog.set_level(logging.DEBUG)
    data = taken_out.files[passphrase]
    assert needs_passphrase(data) is (passphrase is not None)

    made = import_household(there.registry, data, passphrase=passphrase)

    assert made.name == NAME
    assert made in there.registry.households()
    assert _is_whole(there, made, taken_out)
    assert _ask(there, made.id, "SELECT uid FROM household") == [(made.id,)]
    detail = "not_encrypted" if passphrase is None else "encrypted"
    assert _ask(there, made.id, LOGGED) == [("household_imported", "maintenance", detail)]
    assert _can_open(there, there.admin, made.id)
    assert not _can_open(there, there.editor, made.id)
    assert _links(there, made.id) == set()
    assert list(there.settings.work_dir.iterdir()) == []
    for private in (NAME, PASSPHRASE, str(there.settings.data_dir), made.id):
        assert private not in caplog.text


def test_a_passphrase_for_a_plain_file_is_ignored(taken_out, there):
    made = import_household(there.registry, taken_out.files[None], passphrase=PASSPHRASE)

    assert _ask(there, made.id, LOGGED) == [("household_imported", "maintenance", "not_encrypted")]


def test_importing_twice_makes_two(taken_out, there):
    first = import_household(there.registry, taken_out.files[None])
    second = import_household(there.registry, taken_out.files[None], name="Third household")

    assert first.id != second.id
    assert second.name == "Third household"
    assert [entry.name for entry in there.registry.households()] == [
        SECOND_NAME,
        NAME,
        "Third household",
    ]
    assert _is_whole(there, first, taken_out)
    assert _is_whole(there, second, taken_out)


@BOTH
def test_the_other_households_are_untouched(passphrase, taken_out, there):
    before, listed = _files(there)
    before.pop(there.settings.list_path)

    made = import_household(there.registry, taken_out.files[passphrase], passphrase=passphrase)

    after, listed_after = _files(there)
    after.pop(there.settings.list_path)
    assert after.pop(there.settings.households_dir / f"{made.id}.sqlite3")
    assert after == before
    assert listed_after == [*listed, made]
    assert _can_open(there, there.editor)


def test_the_new_id_is_never_one_that_is_there(taken_out, there, monkeypatch):
    """Or the import would replace that household."""
    left = there.settings.households_dir / f"{'a' * 16}.sqlite3"
    left.write_bytes(b"left by a failed delete")
    before = _files(there)[0]
    ids = iter([there.first, "a" * 16, "b" * 16])
    monkeypatch.setattr(importing.secrets, "token_hex", lambda _size: next(ids))

    made = import_household(there.registry, taken_out.files[None])

    assert made.id == "b" * 16
    after = _files(there)[0]
    for path in (left, there.settings.households_dir / f"{there.first}.sqlite3"):
        assert after[path] == before[path]


def _at_version(version, rows_of=None):
    """A plain file made by an older Duckets, empty or with another file's rows."""
    with (
        closing(sqlite3.connect(":memory:", isolation_level=None)) as source,
        closing(sqlite3.connect(":memory:", isolation_level=None)) as older,
    ):
        migrate(engine_on(older), version)
        if rows_of is not None:
            source.deserialize(rows_of)
            source.execute("BEGIN")
            copy_rows(source, older)
        return older.serialize()


def test_an_older_file_is_brought_up_to_date(taken_out, there):
    older = _at_version("0013", taken_out.files[None])

    made = import_household(there.registry, older)

    assert _is_whole(there, made, taken_out)
    versions = _ask(there, made.id, "SELECT version_num FROM alembic_version")
    assert versions == _ask(there, there.first, "SELECT version_num FROM alembic_version")
    assert versions != [("0013",)]
