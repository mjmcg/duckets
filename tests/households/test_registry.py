import errno
import gc
import hashlib
import logging
import os
import shutil
import stat
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from datetime import date
from types import SimpleNamespace

import pytest
from alembic import command
from sqlalchemy import select
from sqlalchemy.exc import OperationalError
from sqlalchemy.pool import NullPool

from duckets.backups import databases, update
from duckets.backups.archive import Why, list_backups
from duckets.db import engine as engine_module
from duckets.db import make_engine
from duckets.db.engine import alembic_config, connect_encrypted
from duckets.households import errors as household_errors
from duckets.households import registry as registry_module
from duckets.households.owner import DataFolderBusy, OwnerLock
from duckets.households.registry import (
    HouseholdBusy,
    HouseholdRegistry,
    HouseholdUnavailable,
    ReadOnlyRegistry,
    UnknownHousehold,
)
from duckets.households.store import HouseholdEntry, HouseholdList, valid_id
from duckets.keys import load_server_key
from duckets.models import Household, Person
from tests.backups.test_update import VERSION, ask, ask_backup, make_older
from tests.households.test_store import HIDDEN, MARKED_NAMES, ONLY_MARKS


def _row(opened):
    with opened.factory() as session:
        return session.scalar(select(Household).where(Household.id == 1))


def _digest(path):
    return hashlib.sha256(path.read_bytes()).digest()


def _remove(registry, household_id):
    with registry.holding(household_id):
        return registry.remove(household_id)


def _household_key(settings, household_id):
    return load_server_key(settings).for_household(household_id)


def _connect_household(settings, household_id, path):
    return connect_encrypted(str(path), _household_key(settings, household_id))


def _copy_for(settings, source_id, listed_id, destination):
    """Copy a household's file, encrypted for the listed household, so only its ID is wrong."""
    working = settings.data_dir / "copy.sqlite3"
    shutil.copyfile(settings.households_dir / f"{source_id}.sqlite3", working)
    with closing(_connect_household(settings, source_id, working)) as connection:
        connection.execute(f"PRAGMA rekey = \"x'{_household_key(settings, listed_id).hex()}'\"")
    with closing(_connect_household(settings, listed_id, working)) as connection:
        assert connection.execute("SELECT uid FROM household").fetchall() == [(source_id,)]
    shutil.copyfile(working, destination)
    working.unlink()


def test_create_makes_a_migrated_file_named_by_id(settings):
    registry = HouseholdRegistry(settings)
    name = "Example household"
    try:
        household_id = registry.create(name)
        path = settings.households_dir / f"{household_id}.sqlite3"
        opened = registry.open(household_id)

        row = _row(opened)
        assert (path.exists(), row.name, row.uid) == (True, name, household_id)
        with opened.engine.connect() as conn:
            assert conn.exec_driver_sql("SELECT version_num FROM alembic_version").scalar_one() == (
                "0014"
            )
        assert household_id in registry.ids()
        assert all(name not in file.name for file in settings.data_dir.rglob("*"))
    finally:
        registry.close()


def test_create_validates_generated_id_before_reading_list(settings, monkeypatch):
    registry = HouseholdRegistry(settings)
    try:
        monkeypatch.setattr(registry_module.secrets, "token_hex", lambda _size: "not-an-id")

        def fail_read():
            raise AssertionError("household list was read before id validation")

        monkeypatch.setattr(registry._households, "entries", fail_read)

        with pytest.raises(RuntimeError, match="^household id generator failed$"):
            registry.create("Example household")

        assert settings.data_dir.exists()
        assert not settings.list_path.exists()
        assert not settings.households_dir.exists()
    finally:
        registry.close()


@pytest.mark.parametrize(
    "name",
    [
        *("", "   ", "x" * 101, "bad\nname", "\u200b", "\ud800"),
        *(f"Sam{char}ple" for char in HIDDEN),
        *ONLY_MARKS,
    ],
)
def test_create_refuses_bad_names(settings, name):
    registry = HouseholdRegistry(settings)
    try:
        with pytest.raises(ValueError, match=r"^household name must be 1 to 100 characters$"):
            registry.create(name)

        assert settings.data_dir.exists()
        assert not settings.list_path.exists()
        assert not settings.households_dir.exists()
    finally:
        registry.close()


def test_create_keeps_names_with_variation_marks(settings):
    registry = HouseholdRegistry(settings)
    try:
        for name in MARKED_NAMES:
            registry.create(f" {name} ")
        assert [entry.name for entry in registry.households()] == list(MARKED_NAMES)
    finally:
        registry.close()


def test_a_household_with_an_old_name_still_opens(settings):
    registry = HouseholdRegistry(settings)
    try:
        old_id = registry.create("Sample")
    finally:
        registry.close()
    old_name = "Sam\u3164ple"
    saved = settings.list_path.read_text(encoding="utf-8")
    settings.list_path.write_text(saved.replace("Sample", old_name), encoding="utf-8")

    registry = HouseholdRegistry(settings)
    try:
        assert _row(registry.open(old_id)).uid == old_id
        other_id = registry.create("Another household")
        assert [entry.name for entry in registry.households()] == [old_name, "Another household"]
        _remove(registry, other_id)
        assert [entry.name for entry in registry.households()] == [old_name]
        assert _row(registry.open(old_id)).uid == old_id
    finally:
        registry.close()


def test_household_names_are_unique(settings):
    registry = HouseholdRegistry(settings)
    try:
        household_id = registry.create("Smith")
        before = set(settings.data_dir.rglob("*"))
        duplicate_error = getattr(household_errors, "HouseholdNameTaken", ValueError)

        for name in (" smith ", "SMITH"):
            with pytest.raises(
                duplicate_error,
                match="^A household with that name already exists\\.$",
            ):
                registry.create(name)

        assert [entry.id for entry in registry.households()] == [household_id]
        assert set(settings.data_dir.rglob("*")) == before
        assert registry.create("Smith 2") != household_id
    finally:
        registry.close()


@pytest.mark.parametrize(
    ("name", "listed", "refusal"),
    [
        ("", True, ValueError),
        ("x" * 101, True, ValueError),
        ("bad\nname", True, ValueError),
        (" ANOTHER household ", True, household_errors.HouseholdNameTaken),
        ("Renamed household", False, UnknownHousehold),
    ],
    ids=["empty", "too-long", "control-character", "taken", "not-listed"],
)
def test_rename_refuses(settings, name, listed, refusal):
    with closing(HouseholdRegistry(settings)) as registry:
        household_id = registry.create("Example household")
        registry.create("Another household")
        before, saved = settings.list_path.read_bytes(), []

        with pytest.raises(refusal):
            registry.rename(household_id if listed else "0123456789abcdef", name, saved.append)

        assert (settings.list_path.read_bytes(), saved) == (before, [])


@pytest.mark.parametrize(
    ("old", "new"), [("Smith", "SMITH"), ("caf\u00e9", "cafe\u0301")], ids=["capitals", "unicode"]
)
def test_rename_to_other_capitals(settings, old, new):
    with closing(HouseholdRegistry(settings)) as registry:
        household_id, saved = registry.create(old), []

        assert registry.rename(household_id, f" {new} ", saved.append) == new

        assert saved == [new]
        assert [entry.name for entry in registry.households()] == [new]


@pytest.mark.parametrize("other", ["rename", "create"])
def test_two_renames_to_one_name_at_once(settings, other):
    with closing(HouseholdRegistry(settings)) as registry:
        ids = [registry.create("First household"), registry.create("Second household")]
        together = threading.Barrier(2)

        def name_it(act, *args):
            together.wait(2)
            try:
                # Long enough for the other to look at the list too, if nothing stops it.
                act(*args, lambda _given: time.sleep(0.1))
                return "won"
            except household_errors.HouseholdNameTaken:
                return "taken"

        rename = (registry.rename, ids[0], "Example household")
        rival = (
            (registry.rename, ids[1], "EXAMPLE household")
            if other == "rename"
            else (registry.create, "EXAMPLE household")
        )
        with ThreadPoolExecutor(max_workers=2) as executor:
            outcomes = [executor.submit(name_it, *asked) for asked in (rename, rival)]
            assert sorted(outcome.result(timeout=5) for outcome in outcomes) == ["taken", "won"]

        names = [entry.name.casefold() for entry in registry.households()]
        assert names.count("example household") == 1


def test_a_rename_that_fails_leaves_the_list(settings, monkeypatch, caplog):
    with closing(HouseholdRegistry(settings)) as registry:
        household_id = registry.create("Example household")
        before, saved = settings.list_path.read_bytes(), []

        def fail(*_args):
            raise PermissionError(errno.EACCES, "synthetic", str(settings.data_dir))

        def refuse(_name):
            raise ZeroDivisionError

        with pytest.raises(ZeroDivisionError):
            registry.rename(household_id, "Renamed household", refuse)
        with monkeypatch.context() as patch:
            patch.setattr("duckets.households.store.os.replace", fail)
            with pytest.raises(HouseholdUnavailable) as raised:
                registry.rename(household_id, "Renamed household", saved.append)

        assert saved == ["Renamed household"]  # Inside first, then the list.
        assert raised.value.__cause__ is raised.value.__context__ is None
        assert caplog.messages == ["Household rename failed: PermissionError"]
        assert settings.list_path.read_bytes() == before
        assert registry.rename(household_id, "Renamed household", saved.append)  # No lock is held.
    with closing(HouseholdRegistry(settings, read_only=True)) as reader:
        with pytest.raises(ReadOnlyRegistry):
            reader.rename(household_id, "Example household", saved.append)


def test_create_failure_lists_nothing(settings, monkeypatch):
    name = "Private Example Household"

    def fail(_engine):
        raise RuntimeError(f"synthetic migration failure for {name}")

    monkeypatch.setattr(registry_module, "migrate", fail)
    registry = HouseholdRegistry(settings)
    try:
        with pytest.raises(HouseholdUnavailable) as exc_info:
            registry.create(name)

        assert name not in str(exc_info.value)
        assert exc_info.value.__cause__ is None
        assert exc_info.value.__context__ is None
        assert registry.ids() == []
        assert not settings.list_path.exists()
        assert list(settings.households_dir.glob("*.sqlite3")) == []
    finally:
        registry.close()


@pytest.mark.skipif(os.name == "nt", reason="POSIX file modes")
def test_create_file_setup_failure_removes_file(settings, monkeypatch):
    registry = HouseholdRegistry(settings)

    def fail_chmod(_path, _mode, **_kwargs):
        raise PermissionError(errno.EACCES, "synthetic chmod failure", str(settings.data_dir))

    monkeypatch.setattr(registry_module.os, "chmod", fail_chmod)
    try:
        with pytest.raises(
            HouseholdUnavailable,
            match="^Household is unavailable\\.$",
        ) as exc_info:
            registry.create("Example household")

        assert str(settings.data_dir) not in str(exc_info.value)
        assert exc_info.value.__cause__ is None
        assert exc_info.value.__context__ is None
        assert registry.ids() == []
        assert list(settings.households_dir.glob("*.sqlite3")) == []
    finally:
        registry.close()


def test_create_disposal_failure_still_removes_file(settings, monkeypatch):
    real_make_engine = registry_module.make_engine

    def make_engine_with_failing_disposal(path, key):
        engine = real_make_engine(path, key)

        def fail_dispose(*_args, **_kwargs):
            raise OSError("synthetic disposal failure")

        monkeypatch.setattr(engine, "dispose", fail_dispose)
        return engine

    monkeypatch.setattr(registry_module, "make_engine", make_engine_with_failing_disposal)
    registry = HouseholdRegistry(settings)
    try:
        with pytest.raises(HouseholdUnavailable):
            registry.create("Example household")

        assert registry.ids() == []
        assert list(settings.households_dir.glob("*.sqlite3")) == []
    finally:
        registry.close()


def _filled_person():
    return Person(household_id=1, name="Filled Person", birth_date=date(1970, 1, 1))


def test_create_fills_before_listing(settings):
    registry = HouseholdRegistry(settings)
    seen = []

    def fill(session):
        # Asking the registry here would wait forever: create holds its lock.
        seen.append(HouseholdList(settings).entries())
        household = session.get(Household, 1)
        seen.append((household.name, valid_id(household.uid)))
        session.add(_filled_person())

    try:
        household_id = registry.create("Example household", fill)

        assert seen == [[], ("Example household", True)]
        assert registry.ids() == [household_id]
        with registry.open(household_id).factory() as session:
            assert session.scalars(select(Person.name)).all() == ["Filled Person"]
    finally:
        registry.close()


@pytest.mark.parametrize(
    ("failure", "raised"),
    [(RuntimeError, HouseholdUnavailable), (KeyboardInterrupt, KeyboardInterrupt)],
)
def test_create_fill_failure_leaves_nothing(settings, failure, raised):
    registry = HouseholdRegistry(settings)
    filled = []

    def fill(session):
        session.add(_filled_person())
        session.flush()
        filled.append(session.scalars(select(Person.name)).one())
        raise failure("synthetic fill failure")

    try:
        with pytest.raises(raised):
            registry.create("Example household", fill)

        assert filled == ["Filled Person"]
        assert registry.ids() == []
        assert list(settings.households_dir.iterdir()) == []
        assert registry.create("Example household") in registry.ids()
    finally:
        registry.close()


def _after_the_list_is_written(monkeypatch, failure):
    """Let the list's real write finish, then raise."""
    real_write = HouseholdList._write

    def write_then_fail(household_list, entries):
        real_write(household_list, entries)
        raise failure

    monkeypatch.setattr(HouseholdList, "_write", write_then_fail)


def test_create_interrupted_after_listing_keeps_the_file(settings, monkeypatch):
    registry = HouseholdRegistry(settings)
    try:
        with monkeypatch.context() as patch:
            _after_the_list_is_written(patch, KeyboardInterrupt())
            with pytest.raises(KeyboardInterrupt):
                registry.create("Example household")

        [household_id] = registry.ids()
        assert (settings.households_dir / f"{household_id}.sqlite3").is_file()
        assert _row(registry.open(household_id)).name == "Example household"
    finally:
        registry.close()


def test_create_returns_the_id_when_an_error_follows_the_listing(settings, monkeypatch):
    registry = HouseholdRegistry(settings)
    try:
        with monkeypatch.context() as patch:
            _after_the_list_is_written(patch, OSError("synthetic failure after listing"))
            household_id = registry.create("Example household")

        assert registry.ids() == [household_id]
        assert _row(registry.open(household_id)).name == "Example household"
    finally:
        registry.close()


def test_create_keeps_the_file_when_the_list_goes_missing_after_the_save(settings, monkeypatch):
    registry = HouseholdRegistry(settings)
    real_write = HouseholdList._write

    def write_then_lose_the_list(household_list, entries):
        real_write(household_list, entries)
        settings.list_path.unlink()

    monkeypatch.setattr(HouseholdList, "_write", write_then_lose_the_list)
    try:
        household_id = registry.create("Example household")

        assert (settings.households_dir / f"{household_id}.sqlite3").is_file()
    finally:
        registry.close()


@pytest.mark.parametrize(
    ("failure", "raised"),
    [(OSError, HouseholdUnavailable), (KeyboardInterrupt, KeyboardInterrupt)],
)
def test_create_keeps_the_file_when_the_list_cannot_be_read(settings, monkeypatch, failure, raised):
    registry = HouseholdRegistry(settings)

    def damage_the_list(_household_list, _entries):
        settings.list_path.write_text("{", encoding="utf-8")
        raise failure("synthetic list failure")

    monkeypatch.setattr(HouseholdList, "_write", damage_the_list)
    try:
        with pytest.raises(raised):
            registry.create("Example household")

        assert len(list(settings.households_dir.glob("*.sqlite3"))) == 1
    finally:
        registry.close()


@pytest.mark.skipif(os.name == "nt", reason="POSIX file modes")
def test_new_data_dir_is_private(settings, tmp_path):
    private_settings = settings.model_copy(update={"data_dir": tmp_path / "new-data"})
    registry = HouseholdRegistry(private_settings)
    try:
        registry.create("Example household")

        assert stat.S_IMODE(private_settings.data_dir.stat().st_mode) == 0o700
        assert stat.S_IMODE(private_settings.households_dir.stat().st_mode) == 0o700
    finally:
        registry.close()


def test_second_writer_registry_is_refused(settings):
    first = HouseholdRegistry(settings)
    try:
        with pytest.raises(
            DataFolderBusy,
            match="^Duckets is already running on this data folder\\.$",
        ):
            HouseholdRegistry(settings)
    finally:
        first.close()

    second = HouseholdRegistry(settings)
    second.close()


def test_writer_init_releases_owner_after_interrupt(settings, monkeypatch):
    def interrupt(_registry):
        raise KeyboardInterrupt("synthetic setup interrupt")

    with monkeypatch.context() as patch:
        patch.setattr(HouseholdRegistry, "_check_households_dir", interrupt)
        with pytest.raises(KeyboardInterrupt, match="^synthetic setup interrupt$"):
            HouseholdRegistry(settings)

    recovered = HouseholdRegistry(settings)
    recovered.close()


def test_reader_works_beside_a_writer(settings, monkeypatch):
    writer = HouseholdRegistry(settings)
    first_reader_handle = None
    second_reader_handle = None
    reader = None
    try:
        household_id = writer.create("Reader household")
        path = settings.households_dir / f"{household_id}.sqlite3"
        before = _digest(path)
        list_before = _digest(settings.list_path)
        files_before = set(settings.data_dir.rglob("*"))
        real_migrate = registry_module.migrate
        migration_calls = []

        def observe_migrate(engine):
            migration_calls.append(engine)
            return real_migrate(engine)

        monkeypatch.setattr(registry_module, "migrate", observe_migrate)
        reader = HouseholdRegistry(settings, read_only=True)
        first_reader_handle = reader.open(household_id)
        second_reader_handle = reader.open(household_id)

        assert second_reader_handle is not first_reader_handle
        assert _row(first_reader_handle).name == "Reader household"
        assert _row(second_reader_handle).uid == household_id
        assert migration_calls == []
        assert _digest(path) == before
        with pytest.raises(OperationalError):
            with first_reader_handle.engine.begin() as connection:
                connection.exec_driver_sql(
                    "UPDATE household SET name = 'Unsafe reader write' WHERE id = 1"
                )
        with pytest.raises(
            ReadOnlyRegistry,
            match="^This Duckets is read-only while another one runs\\.$",
        ):
            reader.create("No write")
        with pytest.raises(
            ReadOnlyRegistry,
            match="^This Duckets is read-only while another one runs\\.$",
        ):
            reader.remove(household_id)
        with pytest.raises(
            ReadOnlyRegistry,
            match="^This Duckets is read-only while another one runs\\.$",
        ):
            with first_reader_handle.writing():
                pass
        assert _digest(path) == before
        assert _digest(settings.list_path) == list_before
        assert set(settings.data_dir.rglob("*")) == files_before
        assert reader.ids() == [household_id]
    finally:
        if first_reader_handle is not None:
            first_reader_handle.engine.dispose()
        if second_reader_handle is not None:
            second_reader_handle.engine.dispose()
        if reader is not None:
            reader.close()
        writer.close()


def test_reader_refuses_an_old_database(settings):
    writer = HouseholdRegistry(settings)
    reader = None
    try:
        household_id = writer.create("Older database")
        path = settings.households_dir / f"{household_id}.sqlite3"
        with _connect_household(settings, household_id, path) as connection:
            connection.execute("UPDATE alembic_version SET version_num = '0008'")
        before = _digest(path)
        reader = HouseholdRegistry(settings, read_only=True)

        with pytest.raises(HouseholdUnavailable):
            reader.open(household_id)

        assert _digest(path) == before
    finally:
        if reader is not None:
            reader.close()
        writer.close()


def test_reader_refuses_non_regular_database_before_opening(settings, monkeypatch):
    writer = HouseholdRegistry(settings)
    reader = None
    try:
        household_id = writer.create("Rollback household")
        path = settings.households_dir / f"{household_id}.sqlite3"
        aside = settings.data_dir / "household.sqlite3.aside"
        path.rename(aside)
        path.mkdir()
        opened_paths = []
        real_open = type(path).open

        def observe_open(value, *args, **kwargs):
            if value == path:
                opened_paths.append(value)
            return real_open(value, *args, **kwargs)

        monkeypatch.setattr(type(path), "open", observe_open)
        reader = HouseholdRegistry(settings, read_only=True)

        with pytest.raises(HouseholdUnavailable):
            reader.open(household_id)

        assert opened_paths == []
    finally:
        if reader is not None:
            reader.close()
        writer.close()


def test_reader_guard_refuses_revision_change_on_returned_handle(settings):
    writer = HouseholdRegistry(settings)
    reader = None
    reader_handle = None
    try:
        household_id = writer.create("Current household")
        path = settings.households_dir / f"{household_id}.sqlite3"
        reader = HouseholdRegistry(settings, read_only=True)
        reader_handle = reader.open(household_id)
        with _connect_household(settings, household_id, path) as connection:
            connection.execute("UPDATE alembic_version SET version_num = '0008'")

        with pytest.raises(HouseholdUnavailable):
            with reader_handle.factory() as session:
                session.get(Household, 1)
    finally:
        if reader_handle is not None:
            reader_handle.engine.dispose()
        if reader is not None:
            reader.close()
        writer.close()


def test_reader_guard_refuses_multiple_revision_rows_on_returned_handle(settings):
    writer = HouseholdRegistry(settings)
    reader = None
    reader_handle = None
    try:
        household_id = writer.create("Current household")
        path = settings.households_dir / f"{household_id}.sqlite3"
        reader = HouseholdRegistry(settings, read_only=True)
        reader_handle = reader.open(household_id)
        with _connect_household(settings, household_id, path) as connection:
            connection.execute("DROP TABLE alembic_version")
            connection.execute("CREATE TABLE alembic_version (version_num VARCHAR(32))")
            connection.executemany(
                "INSERT INTO alembic_version (version_num) VALUES (?)",
                [("0014",), ("0014",)],
            )

        with pytest.raises(HouseholdUnavailable):
            with reader_handle.factory() as session:
                session.get(Household, 1)
    finally:
        if reader_handle is not None:
            reader_handle.engine.dispose()
        if reader is not None:
            reader.close()
        writer.close()


def test_reader_handle_refuses_file_replacement(settings):
    writer = HouseholdRegistry(settings)
    reader = None
    reader_handle = None
    try:
        household_id = writer.create("Current household")
        path = settings.households_dir / f"{household_id}.sqlite3"
        replacement = settings.data_dir / "replacement.sqlite3"
        reader = HouseholdRegistry(settings, read_only=True)
        reader_handle = reader.open(household_id)
        shutil.copyfile(path, replacement)
        os.replace(replacement, path)

        with pytest.raises(HouseholdUnavailable):
            with reader_handle.factory() as session:
                session.get(Household, 1)
    finally:
        if reader_handle is not None:
            reader_handle.engine.dispose()
        if reader is not None:
            reader.close()
        writer.close()


def test_reader_handle_refuses_new_sessions_after_close(settings):
    writer = HouseholdRegistry(settings)
    reader = HouseholdRegistry(settings, read_only=True)
    reader_handle = None
    try:
        household_id = writer.create("Current household")
        reader_handle = reader.open(household_id)
        reader.close()

        with pytest.raises(HouseholdUnavailable):
            with reader_handle.factory() as session:
                session.get(Household, 1)
    finally:
        if reader_handle is not None:
            reader_handle.engine.dispose()
        reader.close()
        writer.close()


def test_reader_handle_observes_unlisting_on_next_open(settings):
    writer = HouseholdRegistry(settings)
    reader = HouseholdRegistry(settings, read_only=True)
    reader_handle = None
    try:
        household_id = writer.create("Current household")
        reader_handle = reader.open(household_id)
        _remove(writer, household_id)

        with pytest.raises(HouseholdUnavailable):  # Its file is gone.
            _row(reader_handle)
        with pytest.raises(UnknownHousehold):
            reader.open(household_id)
    finally:
        if reader_handle is not None:
            reader_handle.engine.dispose()
        reader.close()
        writer.close()


def test_reader_retirement_tracking_does_not_hold_collected_handles(settings):
    writer = HouseholdRegistry(settings)
    reader = HouseholdRegistry(settings, read_only=True)
    try:
        household_id = writer.create("Current household")
        for _index in range(3):
            reader.open(household_id)
        gc.collect()

        assert len(reader._reader_retirements) == 0
    finally:
        reader.close()
        writer.close()


def test_household_errors_are_imported_from_a_neutral_module(tmp_path):
    from duckets.households import (
        HouseholdBusy,
        HouseholdUnavailable,
        ReadOnlyRegistry,
        UnknownHousehold,
    )
    from duckets.households.errors import HouseholdBusy as ErrorsHouseholdBusy
    from duckets.households.errors import HouseholdUnavailable as ErrorsHouseholdUnavailable
    from duckets.households.errors import ReadOnlyRegistry as ErrorsReadOnlyRegistry
    from duckets.households.errors import UnknownHousehold as ErrorsUnknownHousehold
    from duckets.households.registry import HouseholdBusy as RegistryHouseholdBusy
    from duckets.households.registry import HouseholdUnavailable as RegistryHouseholdUnavailable
    from duckets.households.registry import ReadOnlyRegistry as RegistryReadOnlyRegistry
    from duckets.households.registry import UnknownHousehold as RegistryUnknownHousehold

    assert (
        ErrorsHouseholdBusy,
        ErrorsHouseholdUnavailable,
        ErrorsReadOnlyRegistry,
        ErrorsUnknownHousehold,
    ) == (
        HouseholdBusy,
        HouseholdUnavailable,
        ReadOnlyRegistry,
        UnknownHousehold,
    )
    assert (
        ErrorsHouseholdBusy,
        ErrorsHouseholdUnavailable,
        ErrorsReadOnlyRegistry,
        ErrorsUnknownHousehold,
    ) == (
        RegistryHouseholdBusy,
        RegistryHouseholdUnavailable,
        RegistryReadOnlyRegistry,
        RegistryUnknownHousehold,
    )
    database = tmp_path / "missing.sqlite3"
    with pytest.raises(ErrorsHouseholdUnavailable):
        engine_module._connect_existing(f"{database.as_uri()}?mode=rw", os.urandom(32))
    assert not database.exists()


def test_readonly_connections_keep_the_five_second_timeout(settings, monkeypatch):
    writer = HouseholdRegistry(settings)
    reader = None
    reader_handle = None
    timeouts = []
    real_connect = engine_module.sqlcipher.connect

    def observe_connect(database, *args, **kwargs):
        if database.endswith(f"{household_id}.sqlite3?mode=ro"):
            timeouts.append(kwargs.get("timeout"))
        return real_connect(database, *args, **kwargs)

    try:
        household_id = writer.create("Current household")
        monkeypatch.setattr(engine_module.sqlcipher, "connect", observe_connect)
        reader = HouseholdRegistry(settings, read_only=True)
        reader_handle = reader.open(household_id)

        assert timeouts
        assert set(timeouts) == {5}
    finally:
        if reader_handle is not None:
            reader_handle.engine.dispose()
        if reader is not None:
            reader.close()
        writer.close()


def test_registry_opens_each_once(settings, monkeypatch):
    real_open_existing = registry_module.open_existing_engine
    engines = []

    def record_engine(path, key):
        engine = real_open_existing(path, key)
        engines.append(engine)
        return engine

    monkeypatch.setattr(registry_module, "open_existing_engine", record_engine)
    registry = HouseholdRegistry(settings)
    household_id = registry.create("Example household")
    barrier = threading.Barrier(20)

    def open_together():
        barrier.wait()
        return registry.open(household_id)

    try:
        with ThreadPoolExecutor(max_workers=20) as executor:
            opened = list(executor.map(lambda _index: open_together(), range(20)))
        assert all(item is opened[0] for item in opened)
        assert len(engines) == 1
        assert len({id(item.engine) for item in opened}) == 1
    finally:
        registry.close()


def test_concurrent_creates_keep_every_listing(settings):
    registry = HouseholdRegistry(settings)
    barrier = threading.Barrier(12)

    def create_one(index):
        barrier.wait()
        return registry.create(f"Example household {index}")

    try:
        with ThreadPoolExecutor(max_workers=12) as executor:
            created = list(executor.map(create_one, range(12)))

        assert len(set(created)) == 12
        assert set(registry.ids()) == set(created)
        assert len(list(settings.households_dir.glob("*.sqlite3"))) == 12
    finally:
        registry.close()


def test_ids_keep_list_order(settings, monkeypatch):
    household_ids = iter(["fedcba9876543210", "0123456789abcdef"])
    monkeypatch.setattr(
        registry_module.secrets,
        "token_hex",
        lambda _size: next(household_ids),
    )
    registry = HouseholdRegistry(settings)
    try:
        first = registry.create("First household")
        second = registry.create("Second household")

        assert registry.ids() == [first, second]
    finally:
        registry.close()


def test_cached_engine_uses_fresh_connections(settings):
    registry = HouseholdRegistry(settings)
    household_id = registry.create("Example household")
    opened = registry.open(household_id)

    assert isinstance(opened.engine.pool, NullPool)

    def read_uid(_index):
        with opened.factory() as session:
            return session.get(Household, 1).uid

    try:
        with ThreadPoolExecutor(max_workers=8) as executor:
            assert list(executor.map(read_uid, range(24))) == [household_id] * 24
    finally:
        registry.close()


def test_create_uses_literal_question_mark_in_database_path(settings, tmp_path):
    literal_settings = settings.model_copy(update={"data_dir": tmp_path / "data?household"})
    registry = HouseholdRegistry(literal_settings)
    try:
        household_id = registry.create("Example household")
        path = literal_settings.households_dir / f"{household_id}.sqlite3"

        assert path.exists()
        assert _row(registry.open(household_id)).uid == household_id
        assert not (tmp_path / "data").exists()
    finally:
        registry.close()


@pytest.mark.parametrize(
    "household_id",
    [
        "../x",
        "0123456789ABCDEF",
        "0123456789abcde",
        "0123456789abcdef0",
        "0123456789abcde\n",
        "0123456789abcdef",
    ],
)
def test_registry_refuses_bad_ids(settings, household_id):
    registry = HouseholdRegistry(settings)
    try:
        before = list(settings.data_dir.rglob("*"))

        with pytest.raises(UnknownHousehold):
            registry.open(household_id)

        assert list(settings.data_dir.rglob("*")) == before
    finally:
        registry.close()


def test_remove_deletes_the_file_and_its_journal(settings):
    registry = HouseholdRegistry(settings)
    household_id = registry.create("Example household")
    other_id = registry.create("Another household")
    path = settings.households_dir / f"{household_id}.sqlite3"
    other = settings.households_dir / f"{other_id}.sqlite3"
    before = _digest(other)
    registry.open(household_id)
    path.with_name(f"{path.name}-journal").write_bytes(b"left by a crash")
    try:
        assert _remove(registry, household_id) is True

        assert list(settings.households_dir.iterdir()) == [other]
        assert _digest(other) == before
        assert registry.ids() == [other_id]
        with pytest.raises(UnknownHousehold):
            registry.open(household_id)
        assert _row(registry.open(other_id)).uid == other_id
    finally:
        registry.close()


@pytest.mark.parametrize("which", ["journal", "file"])
def test_a_file_that_cannot_be_deleted_is_only_logged(settings, monkeypatch, caplog, which):
    with closing(HouseholdRegistry(settings)) as registry:
        household_id = registry.create("Example household")
        opened = registry.open(household_id)
        path = settings.households_dir / f"{household_id}.sqlite3"
        refused = path if which == "file" else path.with_name(f"{path.name}-journal")
        real = type(path).unlink

        def refuse(asked, **kwargs):
            if asked == refused:
                raise PermissionError(errno.EACCES, "synthetic", str(asked))
            real(asked, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(type(path), "unlink", refuse)
            assert _remove(registry, household_id) is False

        assert caplog.messages == ["Household file not deleted: PermissionError"]
        assert registry.ids() == []
        assert path.exists()
        with pytest.raises(UnknownHousehold):
            registry.open(household_id)
        with pytest.raises(HouseholdUnavailable), opened.writing(timeout=0.1):
            pass

        assert _remove(registry, household_id) is True  # Trying again finishes it.
        assert not path.exists()


@pytest.mark.skipif(os.name == "nt", reason="POSIX links")
@pytest.mark.parametrize("linked", ["folder", "file"])
def test_remove_deletes_nothing_through_a_link(settings, tmp_path, caplog, linked):
    with closing(HouseholdRegistry(settings)) as registry:
        household_id = registry.create("Example household")
        path = settings.households_dir / f"{household_id}.sqlite3"
        ours = settings.households_dir if linked == "folder" else path
        outside = ours.rename(tmp_path / "outside")
        ours.symlink_to(outside, target_is_directory=linked == "folder")

        removed = _remove(registry, household_id)

        assert registry.ids() == []
        if linked == "folder":
            assert removed is False
            assert caplog.messages == ["Household file not deleted: HouseholdUnavailable"]
            assert (outside / path.name).is_file()
        else:  # Only the link goes.
            assert removed is True
            assert not path.is_symlink()
            assert outside.is_file()


@pytest.mark.parametrize("state", ["damaged", "missing", "gone"])
def test_remove_of_an_unavailable_household(settings, state):
    with closing(HouseholdRegistry(settings)) as registry:
        household_id = registry.create("Example household")
        path = settings.households_dir / f"{household_id}.sqlite3"
        if state == "damaged":
            path.write_bytes(b"broken")
        elif state == "missing":
            path.unlink()
        else:
            registry.open(household_id)
            by_hand = settings.data_dir / "by-hand.sqlite3"
            shutil.copyfile(path, by_hand)
            os.replace(by_hand, path)
        with pytest.raises(HouseholdUnavailable):
            registry.open(household_id)

        assert _remove(registry, household_id) is True

        assert registry.ids() == []
        assert not path.exists()


@pytest.mark.parametrize("file_there", [True, False])
def test_remove_what_is_not_listed(settings, file_there):
    with closing(HouseholdRegistry(settings)) as registry:
        household_id = registry.create("Example household")
        other_id = registry.create("Another household")
        path = settings.households_dir / f"{household_id}.sqlite3"
        HouseholdList(settings).remove(household_id)
        if not file_there:
            path.unlink()

        assert _remove(registry, household_id) is True

        assert not path.exists()
        assert registry.ids() == [other_id]
        assert _row(registry.open(other_id)).uid == other_id


def test_a_reader_during_a_removal(settings):
    """A read under way finishes or is refused, and nothing makes the file again."""
    with closing(HouseholdRegistry(settings)) as registry:
        household_id = registry.create("Example household", _add_person)
        old = registry.open(household_id)

        with old.factory() as under_way, old.factory() as not_begun:
            assert under_way.scalar(select(Household.name)) == "Example household"
            assert _remove(registry, household_id) is True

            assert under_way.scalar(select(Person.name)) == "Example household"
            with pytest.raises(HouseholdUnavailable):
                not_begun.scalar(select(Person.name))
            under_way.commit()
            with pytest.raises(HouseholdUnavailable):
                under_way.scalar(select(Person.name))

        assert list(settings.households_dir.iterdir()) == []


def test_remove_unlists_when_households_dir_is_broken(settings):
    registry = HouseholdRegistry(settings)
    household_id = registry.create("Example household")
    database = settings.households_dir / f"{household_id}.sqlite3"
    backup = settings.data_dir / "backed-up-household.sqlite3"
    database.rename(backup)
    settings.households_dir.rmdir()
    marker = b"database directory is temporarily unavailable"
    settings.households_dir.write_bytes(marker)
    try:
        assert _remove(registry, household_id) is False

        assert household_id not in registry.ids()
        assert backup.exists()
        assert settings.households_dir.read_bytes() == marker
    finally:
        registry.close()


def test_remove_failure_keeps_cached_handle(settings, monkeypatch):
    registry = HouseholdRegistry(settings)
    household_id = registry.create("Example household")
    opened = registry.open(household_id)

    def fail_remove(_household_id):
        raise OSError("synthetic list failure")

    monkeypatch.setattr(registry._households, "remove", fail_remove)
    try:
        with pytest.raises(OSError, match="^synthetic list failure$"):
            _remove(registry, household_id)

        assert registry.open(household_id) is opened
        with opened.writing():
            assert _row(opened).uid == household_id
        assert registry._write_locks[household_id] is opened.write_lock
    finally:
        registry.close()


def test_remove_succeeds_when_dispose_fails(settings, monkeypatch, caplog):
    registry = HouseholdRegistry(settings)
    household_id = registry.create("Example household")
    opened = registry.open(household_id)
    database = settings.households_dir / f"{household_id}.sqlite3"
    dispose_calls = 0

    def fail_dispose(*_args, **_kwargs):
        nonlocal dispose_calls
        dispose_calls += 1
        assert opened._retirement.is_set()
        assert household_id not in registry._write_locks
        raise OSError(errno.EIO, "synthetic disposal failure", str(database))

    monkeypatch.setattr(opened.engine, "dispose", fail_dispose)
    try:
        with caplog.at_level(logging.WARNING, logger="duckets"):
            _remove(registry, household_id)

        assert dispose_calls == 1
        assert household_id not in registry.ids()
        assert household_id not in registry._write_locks
        assert household_id not in registry._open
        assert caplog.messages == ["Household disposal failed: OSError"]
        assert str(database) not in caplog.text
        with pytest.raises(HouseholdUnavailable):
            with opened.factory() as session:
                session.get(Household, 1)
    finally:
        registry.close()


def test_removed_handle_cannot_write_again(settings):
    registry = HouseholdRegistry(settings)
    household_id = registry.create("Example household")
    opened = registry.open(household_id)
    try:
        _remove(registry, household_id)

        with pytest.raises(HouseholdUnavailable):
            with opened.writing():
                pass
    finally:
        registry.close()


@pytest.mark.parametrize("retirement", ["remove", "close", "replace"])
def test_retired_handle_refuses_new_sessions(settings, retirement):
    registry = HouseholdRegistry(settings)
    household_id = registry.create("Example household")
    path = settings.households_dir / f"{household_id}.sqlite3"
    opened = registry.open(household_id)
    try:
        if retirement == "remove":
            _remove(registry, household_id)
        elif retirement == "close":
            registry.close()
        else:
            replacement = settings.data_dir / "replacement-household.sqlite3"
            shutil.copyfile(path, replacement)
            os.replace(replacement, path)
            with pytest.raises(HouseholdUnavailable):
                registry.open(household_id)

        with pytest.raises(HouseholdUnavailable):
            with opened.factory() as session:
                session.get(Household, 1)
    finally:
        registry.close()


@pytest.mark.parametrize("read_only", [False, True])
def test_checkout_stat_error_refuses_only_that_session(settings, monkeypatch, read_only):
    writer = HouseholdRegistry(settings)
    owner = None
    opened = None
    try:
        household_id = writer.create("Current household")
        owner = HouseholdRegistry(settings, read_only=True) if read_only else writer
        opened = owner.open(household_id)
        real_identity = HouseholdRegistry._file_identity
        failed = False

        def fail_once(path):
            nonlocal failed
            if not failed:
                failed = True
                raise OSError(errno.EIO, "synthetic checkout stat failure", str(path))
            return real_identity(path)

        monkeypatch.setattr(
            HouseholdRegistry,
            "_file_identity",
            staticmethod(fail_once),
        )

        with pytest.raises(HouseholdUnavailable):
            _row(opened)

        assert _row(opened).uid == household_id
        assert household_id not in owner._gone
    finally:
        if opened is not None:
            opened.engine.dispose()
        if owner is not None and owner is not writer:
            owner.close()
        writer.close()


@pytest.mark.parametrize("read_only", [False, True])
def test_checkout_of_missing_file_is_unavailable(settings, read_only):
    writer = HouseholdRegistry(settings)
    owner = None
    opened = None
    fresh = None
    aside = None
    try:
        household_id = writer.create("Current household")
        path = settings.households_dir / f"{household_id}.sqlite3"
        owner = HouseholdRegistry(settings, read_only=True) if read_only else writer
        opened = owner.open(household_id)
        aside = settings.data_dir / "household.sqlite3.aside"
        path.rename(aside)

        with pytest.raises(HouseholdUnavailable):
            _row(opened)

        assert not path.exists()
        assert household_id not in owner._gone
        aside.rename(path)
        aside = None
        owner.close()
        owner = None

        fresh = (
            HouseholdRegistry(settings, read_only=True)
            if read_only
            else HouseholdRegistry(settings)
        )
        assert _row(fresh.open(household_id)).uid == household_id
    finally:
        if aside is not None and aside.exists() and not path.exists():
            aside.rename(path)
        if opened is not None:
            opened.engine.dispose()
        if fresh is not None:
            fresh.close()
        if owner is not None:
            owner.close()
        writer.close()


def test_cached_open_still_requires_a_listed_household(settings):
    registry = HouseholdRegistry(settings)
    household_id = registry.create("Example household")
    opened = registry.open(household_id)
    store = HouseholdList(settings)
    store.remove(household_id)
    try:
        with pytest.raises(UnknownHousehold):
            registry.open(household_id)
        with pytest.raises(HouseholdUnavailable):
            with opened.writing():
                pass
        assert household_id not in registry._open
        assert household_id in registry._gone

        store.add(
            HouseholdEntry(
                id=household_id,
                file=f"households/{household_id}.sqlite3",
                name="Restored household",
            )
        )
        with pytest.raises(HouseholdUnavailable):
            registry.open(household_id)
    finally:
        registry.close()


def test_failed_migration_stops_only_that_household(settings):
    registry = HouseholdRegistry(settings)
    broken_id = registry.create("Broken household")
    good_id = registry.create("Good household")
    broken_path = settings.households_dir / f"{broken_id}.sqlite3"
    broken_path.write_bytes(b"not a sqlite database" * 8)
    try:
        with pytest.raises(HouseholdUnavailable):
            registry.open(broken_id)
        with pytest.raises(HouseholdUnavailable):
            registry.open(broken_id)

        assert _row(registry.open(good_id)).uid == good_id
    finally:
        registry.close()


def test_cached_open_rechecks_file_identity(settings):
    registry = HouseholdRegistry(settings)
    first_id = registry.create("First household")
    second_id = registry.create("Second household")
    first = registry.open(first_id)
    first_path = settings.households_dir / f"{first_id}.sqlite3"
    _copy_for(settings, second_id, first_id, first_path)

    def read_from_first():
        with first.factory() as session:
            return session.get(Household, 1).uid

    try:
        with ThreadPoolExecutor(max_workers=1) as executor:
            with pytest.raises(HouseholdUnavailable):
                executor.submit(read_from_first).result(timeout=1)
    finally:
        registry.close()


def test_transient_cached_stat_error_does_not_retire(settings, monkeypatch):
    registry = HouseholdRegistry(settings)
    household_id = registry.create("Example household")
    opened = registry.open(household_id)
    path = settings.households_dir / f"{household_id}.sqlite3"
    real_identity = registry._file_identity
    failed = False

    def fail_once(value):
        nonlocal failed
        if not failed:
            failed = True
            raise OSError(errno.EIO, "synthetic stat failure", str(value))
        return real_identity(value)

    try:
        with monkeypatch.context() as patch:
            patch.setattr(registry, "_file_identity", fail_once)
            with pytest.raises(HouseholdUnavailable):
                registry.open(household_id)

        assert registry.open(household_id) is opened
        assert _row(opened).uid == household_id
        assert household_id not in registry._gone
        assert path.exists()
    finally:
        registry.close()


def test_in_place_overwrite_is_refused(settings):
    registry = HouseholdRegistry(settings)
    first_id = registry.create("First household")
    second_id = registry.create("Second household")
    first_path = settings.households_dir / f"{first_id}.sqlite3"
    opened = registry.open(first_id)
    assert _row(opened).uid == first_id
    inode = first_path.stat().st_ino
    _copy_for(settings, second_id, first_id, first_path)
    assert first_path.stat().st_ino == inode

    try:
        with pytest.raises(HouseholdUnavailable):
            with opened.factory() as session:
                session.get(Household, 1)
    finally:
        registry.close()


@pytest.mark.parametrize("file_state", ["empty", "another-household", "revision-0008"])
def test_refused_open_leaves_file_unchanged(settings, file_state):
    registry = HouseholdRegistry(settings)
    household_id = registry.create("Listed household")
    path = settings.households_dir / f"{household_id}.sqlite3"

    if file_state == "empty":
        path.write_bytes(b"")
    elif file_state == "another-household":
        other_id = registry.create("Other household")
        _copy_for(settings, other_id, household_id, path)
    else:
        legacy_path = settings.data_dir / "legacy-0008.sqlite3"
        engine = make_engine(legacy_path, _household_key(settings, household_id))
        try:
            with engine.begin() as conn:
                cfg = alembic_config()
                cfg.attributes["connection"] = conn
                command.upgrade(cfg, "0008")
        finally:
            engine.dispose()
        shutil.copyfile(legacy_path, path)

    before = hashlib.sha256(path.read_bytes()).digest()
    try:
        with pytest.raises(HouseholdUnavailable):
            registry.open(household_id)
        assert hashlib.sha256(path.read_bytes()).digest() == before
    finally:
        registry.close()


def test_preflight_restores_writes_before_migration(settings, monkeypatch):
    registry = HouseholdRegistry(settings)
    household_id = registry.create("Example household")
    real_migrate = registry_module.migrate

    def migrate_then_write(engine):
        real_migrate(engine)
        with engine.begin() as connection:
            connection.exec_driver_sql("CREATE TABLE future_table (id INTEGER)")

    monkeypatch.setattr(registry_module, "migrate", migrate_then_write)
    try:
        opened = registry.open(household_id)

        with opened.engine.connect() as connection:
            table = connection.exec_driver_sql(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'future_table'"
            ).scalar_one_or_none()
        assert table == "future_table"
    finally:
        registry.close()


def test_preflight_refuses_wrong_uid_before_migration(settings, monkeypatch):
    registry = HouseholdRegistry(settings)
    household_id = registry.create("Listed household")
    other_id = registry.create("Other household")
    path = settings.households_dir / f"{household_id}.sqlite3"
    _copy_for(settings, other_id, household_id, path)
    before = hashlib.sha256(path.read_bytes()).digest()
    real_migrate = registry_module.migrate
    migration_calls = []

    def migrate_then_write(engine):
        migration_calls.append(engine)
        real_migrate(engine)
        with engine.begin() as connection:
            connection.exec_driver_sql("CREATE TABLE future_table (id INTEGER)")

    monkeypatch.setattr(registry_module, "migrate", migrate_then_write)
    try:
        with pytest.raises(HouseholdUnavailable):
            registry.open(household_id)

        assert migration_calls == []
        assert hashlib.sha256(path.read_bytes()).digest() == before
    finally:
        registry.close()


def test_guard_checks_the_migration_connection(settings, monkeypatch):
    registry = HouseholdRegistry(settings)
    household_id = registry.create("Listed household")
    other_id = registry.create("Other household")
    path = settings.households_dir / f"{household_id}.sqlite3"
    replacement = settings.data_dir / "replacement.sqlite3"
    _copy_for(settings, other_id, household_id, replacement)
    replacement_digest = _digest(replacement)
    real_migrate = registry_module.migrate
    upgrade_calls = []
    real_upgrade = command.upgrade

    def observe_upgrade(*args, **kwargs):
        upgrade_calls.append((args, kwargs))
        return real_upgrade(*args, **kwargs)

    def replace_then_migrate(engine):
        os.replace(replacement, path)
        real_migrate(engine)

    monkeypatch.setattr(command, "upgrade", observe_upgrade)
    monkeypatch.setattr(registry_module, "migrate", replace_then_migrate)
    try:
        with pytest.raises(HouseholdUnavailable):
            registry.open(household_id)

        assert upgrade_calls == []
        assert _digest(path) == replacement_digest
    finally:
        registry.close()


def test_missing_cached_file_stays_unavailable(settings):
    registry = HouseholdRegistry(settings)
    household_id = registry.create("Example household")
    path = settings.households_dir / f"{household_id}.sqlite3"
    aside = settings.data_dir / "household.sqlite3.aside"
    opened = registry.open(household_id)
    path.rename(aside)
    try:
        with pytest.raises(HouseholdUnavailable):
            registry.open(household_id)
        with pytest.raises(HouseholdUnavailable):
            with opened.writing():
                pass

        aside.rename(path)
        with pytest.raises(HouseholdUnavailable):
            registry.open(household_id)
    finally:
        if not path.exists() and aside.exists():
            aside.rename(path)
        registry.close()

    fresh = HouseholdRegistry(settings)
    try:
        reopened = fresh.open(household_id)
        assert reopened is not opened
        assert _row(reopened).uid == household_id
    finally:
        fresh.close()


@pytest.mark.parametrize("state", ["gone", "never-opened"])
def test_create_skips_gone_household_ids(settings, monkeypatch, state):
    registry = HouseholdRegistry(settings)
    household_id = registry.create("Gone household")
    path = settings.households_dir / f"{household_id}.sqlite3"
    try:
        if state == "gone":
            registry.open(household_id)
            path.unlink()
            with pytest.raises(HouseholdUnavailable):
                registry.open(household_id)
        _remove(registry, household_id)
        replacements = iter([household_id, "abcdef0123456789"])
        monkeypatch.setattr(registry_module.secrets, "token_hex", lambda _size: next(replacements))

        assert registry.create("New household") == "abcdef0123456789"
    finally:
        registry.close()


def test_replaced_file_stays_unavailable(settings):
    registry = HouseholdRegistry(settings)
    household_id = registry.create("Original household")
    path = settings.households_dir / f"{household_id}.sqlite3"
    original = settings.data_dir / "original-household.sqlite3"
    replacement = settings.data_dir / "replacement-household.sqlite3"
    opened = registry.open(household_id)
    shutil.copyfile(path, original)
    shutil.copyfile(path, replacement)
    replacement.chmod(0o666)
    with opened.factory() as session:
        session.get(Household, 1).name = "New value"
        session.commit()
    os.replace(replacement, path)

    try:
        with pytest.raises(HouseholdUnavailable):
            registry.open(household_id)
        assert stat.S_IMODE(path.stat().st_mode) == 0o666
        os.replace(original, path)
        with pytest.raises(HouseholdUnavailable):
            registry.open(household_id)

        with pytest.raises(HouseholdUnavailable):
            with opened.writing():
                pass
    finally:
        if not path.exists() and original.exists():
            os.replace(original, path)
        registry.close()

    fresh = HouseholdRegistry(settings)
    try:
        reopened = fresh.open(household_id)
        assert reopened is not opened
        assert _row(reopened).name == "Original household"
    finally:
        fresh.close()


@pytest.mark.skipif(os.name == "nt", reason="POSIX file modes")
def test_cached_chmod_failure_does_not_retire_same_file(settings, monkeypatch):
    registry = HouseholdRegistry(settings)
    household_id = registry.create("Example household")
    opened = registry.open(household_id)
    database = settings.households_dir / f"{household_id}.sqlite3"
    database.chmod(0o666)

    def fail_chmod(*_args, **_kwargs):
        raise OSError("synthetic chmod failure")

    try:
        with monkeypatch.context() as patch:
            patch.setattr(registry_module.os, "chmod", fail_chmod)
            with pytest.raises(HouseholdUnavailable):
                registry.open(household_id)

        assert registry.open(household_id) is opened
    finally:
        registry.close()


def test_remove_waits_for_writer_after_replacement(settings):
    registry = HouseholdRegistry(settings)
    household_id = registry.create("Original household")
    path = settings.households_dir / f"{household_id}.sqlite3"
    replacement = settings.data_dir / "replacement-household.sqlite3"
    opened = registry.open(household_id)
    shutil.copyfile(path, replacement)
    holding = threading.Event()
    release = threading.Event()

    def hold_writer():
        with opened.writing():
            holding.set()
            assert release.wait(2)

    try:
        with ThreadPoolExecutor(max_workers=2) as executor:
            writer = executor.submit(hold_writer)
            try:
                assert holding.wait(1)
                os.replace(replacement, path)
                with pytest.raises(HouseholdUnavailable):
                    registry.open(household_id)
                removal = executor.submit(_remove, registry, household_id)

                with pytest.raises(TimeoutError):
                    removal.result(timeout=0.1)
            finally:
                release.set()
                writer.result(timeout=1)
            removal.result(timeout=1)
        assert household_id not in registry.ids()
        assert not path.exists()
    finally:
        release.set()
        registry.close()


def test_remove_waits_for_writer_after_cache_retirement(settings):
    registry = HouseholdRegistry(settings)
    household_id = registry.create("Original household")
    path = settings.households_dir / f"{household_id}.sqlite3"
    aside = settings.data_dir / "household.sqlite3.aside"
    opened = registry.open(household_id)
    holding = threading.Event()
    release = threading.Event()

    def hold_writer():
        with opened.writing():
            holding.set()
            assert release.wait(2)

    try:
        with ThreadPoolExecutor(max_workers=2) as executor:
            writer = executor.submit(hold_writer)
            try:
                assert holding.wait(1)
                path.rename(aside)
                with pytest.raises(HouseholdUnavailable):
                    registry.open(household_id)
                aside.rename(path)
                removal = executor.submit(_remove, registry, household_id)

                with pytest.raises(TimeoutError):
                    removal.result(timeout=0.1)
            finally:
                release.set()
                writer.result(timeout=1)
            removal.result(timeout=1)
        assert household_id not in registry.ids()
        assert not path.exists()
    finally:
        release.set()
        if not path.exists() and aside.exists():
            aside.rename(path)
        registry.close()


def test_remove_waits_for_writer_after_unlisted_retirement(settings):
    registry = HouseholdRegistry(settings)
    household_id = registry.create("Original household")
    opened = registry.open(household_id)
    holding = threading.Event()
    release = threading.Event()

    def hold_writer():
        with opened.writing():
            holding.set()
            assert release.wait(2)

    try:
        with ThreadPoolExecutor(max_workers=2) as executor:
            writer = executor.submit(hold_writer)
            try:
                assert holding.wait(1)
                HouseholdList(settings).remove(household_id)
                with pytest.raises(UnknownHousehold):
                    registry.open(household_id)
                removal = executor.submit(_remove, registry, household_id)

                with pytest.raises(TimeoutError):
                    removal.result(timeout=0.1)
            finally:
                release.set()
                writer.result(timeout=1)
            removal.result(timeout=1)

        assert household_id not in registry.ids()
        assert household_id not in registry._write_locks
    finally:
        release.set()
        registry.close()


def test_remove_survives_open_during_wait(settings):
    registry = HouseholdRegistry(settings)
    household_id = registry.create("Example household")
    path = settings.households_dir / f"{household_id}.sqlite3"
    aside = settings.data_dir / "household.sqlite3.aside"
    opened = registry.open(household_id)
    holding = threading.Event()
    release = threading.Event()

    class ObservedLock:
        def __init__(self):
            self._lock = threading.Lock()
            self.removal_waiting = threading.Event()
            self.remove_acquisitions = 0

        def acquire(self, *args, **kwargs):
            if "timeout" in kwargs:  # Only `holding` has one here.
                self.remove_acquisitions += 1
                self.removal_waiting.set()
            return self._lock.acquire(*args, **kwargs)

        def release(self):
            self._lock.release()

    gate = ObservedLock()
    opened.write_lock = gate
    registry._write_locks[household_id] = gate

    def hold_writer():
        with opened.writing():
            holding.set()
            assert release.wait(2)

    try:
        with ThreadPoolExecutor(max_workers=2) as executor:
            writer = executor.submit(hold_writer)
            try:
                assert holding.wait(1)
                path.rename(aside)
                with pytest.raises(HouseholdUnavailable):
                    registry.open(household_id)
                assert registry._open.get(household_id) is None
                aside.rename(path)
                removal = executor.submit(_remove, registry, household_id)
                assert gate.removal_waiting.wait(1)
                with pytest.raises(HouseholdUnavailable):
                    registry.open(household_id)
                with pytest.raises(TimeoutError):
                    removal.result(timeout=0.1)
            finally:
                release.set()
                writer.result(timeout=1)
            removal.result(timeout=1)

        assert gate.remove_acquisitions == 1
        assert household_id not in registry.ids()
        assert household_id not in registry._write_locks
    finally:
        release.set()
        if not path.exists() and aside.exists():
            aside.rename(path)
        registry.close()


def test_missing_file_is_unavailable_and_not_recreated(settings):
    registry = HouseholdRegistry(settings)
    household_id = registry.create("Missing household")
    path = settings.households_dir / f"{household_id}.sqlite3"
    path.unlink()
    try:
        with pytest.raises(HouseholdUnavailable):
            registry.open(household_id)
        assert not path.exists()
    finally:
        registry.close()


def test_open_refuses_another_households_file(settings):
    registry = HouseholdRegistry(settings)
    first_id = registry.create("First household")
    second_id = registry.create("Second household")
    first_path = settings.households_dir / f"{first_id}.sqlite3"
    _copy_for(settings, second_id, first_id, first_path)
    try:
        with pytest.raises(HouseholdUnavailable):
            registry.open(first_id)
        assert _row(registry.open(second_id)).uid == second_id
    finally:
        registry.close()


@pytest.mark.parametrize("household_id", ["../x", "0123456789ABCDEF", "0123456789abcde\n"])
def test_remove_refuses_bad_ids_without_reading_list(settings, household_id):
    registry = HouseholdRegistry(settings)
    try:
        with pytest.raises(UnknownHousehold):
            registry.remove(household_id)

        assert settings.data_dir.exists()
        assert not settings.list_path.exists()
        assert not settings.households_dir.exists()
    finally:
        registry.close()


def test_writing_times_out(settings):
    registry = HouseholdRegistry(settings)
    household_id = registry.create("Example household")
    opened = registry.open(household_id)
    holding = threading.Event()
    release = threading.Event()

    def hold_writer():
        with opened.writing():
            holding.set()
            release.wait()

    try:
        with ThreadPoolExecutor(max_workers=1) as executor:
            writer = executor.submit(hold_writer)
            try:
                assert holding.wait(1)
                with pytest.raises(HouseholdBusy):
                    with opened.writing(timeout=0.1):
                        pass
            finally:
                release.set()
            writer.result(timeout=1)
    finally:
        release.set()
        registry.close()


def test_remove_waits_for_writer(settings):
    registry = HouseholdRegistry(settings)
    household_id = registry.create("Example household")
    opened = registry.open(household_id)
    path = settings.households_dir / f"{household_id}.sqlite3"
    holding = threading.Event()
    release = threading.Event()

    def hold_writer():
        with opened.writing():
            holding.set()
            release.wait()

    try:
        with ThreadPoolExecutor(max_workers=2) as executor:
            writer = executor.submit(hold_writer)
            try:
                assert holding.wait(1)
                removal = executor.submit(_remove, registry, household_id)
                assert not removal.done()
            finally:
                release.set()
            writer.result(timeout=1)
            removal.result(timeout=1)
        assert not path.exists()
        assert household_id not in registry.ids()
    finally:
        release.set()
        registry.close()


def test_remove_does_not_hold_registry_lock_while_waiting(settings):
    registry = HouseholdRegistry(settings)
    household_id = registry.create("Example household")
    opened = registry.open(household_id)
    holding = threading.Event()
    waiting = threading.Event()
    release = threading.Event()

    class ObservedLock:
        def __init__(self, lock):
            self._lock = lock

        def acquire(self, *args, **kwargs):
            if "timeout" in kwargs:  # Only `holding` has one here.
                waiting.set()
            return self._lock.acquire(*args, **kwargs)

        def release(self):
            self._lock.release()

    gate = ObservedLock(opened.write_lock)
    opened.write_lock = gate
    registry._write_locks[household_id] = gate

    def hold_writer():
        with opened.writing():
            holding.set()
            release.wait()

    try:
        with ThreadPoolExecutor(max_workers=3) as executor:
            writer = executor.submit(hold_writer)
            try:
                assert holding.wait(1)
                removal = executor.submit(_remove, registry, household_id)
                assert waiting.wait(1)
                listed = executor.submit(registry.ids)
                assert listed.result(timeout=0.5) == [household_id]
            finally:
                release.set()
            writer.result(timeout=1)
            removal.result(timeout=1)
    finally:
        release.set()
        registry.close()


def test_remove_and_close_keep_write_lock_table_accurate(settings):
    registry = HouseholdRegistry(settings)
    first_id = registry.create("First household")
    second_id = registry.create("Second household")
    registry.open(first_id)
    registry.open(second_id)
    try:
        _remove(registry, first_id)
        assert set(registry._write_locks) == {second_id}

        _remove(registry, second_id)
        assert registry._write_locks == {}
        registry.close()
    finally:
        registry.close()


def test_close_waits_for_writer(settings):
    registry = HouseholdRegistry(settings)
    household_id = registry.create("Example household")
    opened = registry.open(household_id)
    holding = threading.Event()
    release = threading.Event()
    closed = threading.Event()

    def hold_writer():
        with opened.writing():
            holding.set()
            release.wait()

    def close_registry():
        registry.close()
        closed.set()

    try:
        with ThreadPoolExecutor(max_workers=2) as executor:
            writer = executor.submit(hold_writer)
            try:
                assert holding.wait(1)
                closing = executor.submit(close_registry)
                assert not closed.wait(0.1)
            finally:
                release.set()
            writer.result(timeout=1)
            closing.result(timeout=1)
    finally:
        release.set()
        registry.close()


def test_close_defers_interrupt_until_writer_drains(settings, monkeypatch):
    registry = HouseholdRegistry(settings)
    household_id = registry.create("Example household")
    opened = registry.open(household_id)
    original_writing = opened.writing
    holding = threading.Event()
    release = threading.Event()
    interrupted = threading.Event()

    def hold_writer():
        with original_writing():
            holding.set()
            assert release.wait(2)

    @contextmanager
    def interrupt_once(timeout=None):
        if not interrupted.is_set():
            interrupted.set()
            raise KeyboardInterrupt("synthetic shutdown interrupt")
        with original_writing(timeout=timeout):
            yield

    monkeypatch.setattr(opened, "writing", interrupt_once)
    with ThreadPoolExecutor(max_workers=2) as executor:
        writer = executor.submit(hold_writer)
        try:
            assert holding.wait(1)
            closing = executor.submit(registry.close)
            assert interrupted.wait(1)
            contender = None
            try:
                with pytest.raises(DataFolderBusy):
                    contender = OwnerLock.acquire(settings)
            finally:
                if contender is not None:
                    contender.release()
                release.set()
            writer.result(timeout=1)
            with pytest.raises(KeyboardInterrupt, match="synthetic shutdown interrupt"):
                closing.result(timeout=1)
        finally:
            release.set()
    registry.close()


def test_close_waits_for_writer_on_evicted_handle(settings):
    registry = HouseholdRegistry(settings)
    household_id = registry.create("Example household")
    path = settings.households_dir / f"{household_id}.sqlite3"
    aside = settings.data_dir / "household.sqlite3.aside"
    opened = registry.open(household_id)
    holding = threading.Event()
    release = threading.Event()

    def hold_writer():
        with opened.writing():
            holding.set()
            release.wait()

    try:
        with ThreadPoolExecutor(max_workers=2) as executor:
            writer = executor.submit(hold_writer)
            try:
                assert holding.wait(1)
                path.rename(aside)
                with pytest.raises(HouseholdUnavailable):
                    registry.open(household_id)
                closing = executor.submit(registry.close)
                with pytest.raises(TimeoutError):
                    closing.result(timeout=0.1)
            finally:
                release.set()
            writer.result(timeout=1)
            closing.result(timeout=1)
    finally:
        release.set()
        if not path.exists() and aside.exists():
            aside.rename(path)
        registry.close()


def test_close_does_not_deadlock_writer_that_opens(settings, monkeypatch):
    registry = HouseholdRegistry(settings)
    first_id = registry.create("First household")
    second_id = registry.create("Second household")
    opened = registry.open(first_id)
    holding = threading.Event()
    release = threading.Event()
    close_waiting = threading.Event()
    errors = []
    close_thread = None

    original_writing = opened.writing

    def writer():
        try:
            with original_writing():
                holding.set()
                assert release.wait(2)
                with pytest.raises(HouseholdUnavailable):
                    registry.open(second_id)
        except BaseException as error:
            errors.append(error)

    writer_thread = threading.Thread(target=writer, daemon=True)
    writer_thread.start()
    try:
        assert holding.wait(1)

        @contextmanager
        def observe_close_wait(timeout=None):
            close_waiting.set()
            with original_writing(timeout=timeout):
                yield

        monkeypatch.setattr(opened, "writing", observe_close_wait)
        close_thread = threading.Thread(target=registry.close, daemon=True)
        close_thread.start()
        assert close_waiting.wait(1)
        release.set()
        writer_thread.join(2)
        close_thread.join(2)

        assert errors == []
        assert not writer_thread.is_alive()
        assert not close_thread.is_alive()
    finally:
        release.set()
        writer_thread.join(2)
        if close_thread is not None:
            close_thread.join(2)
        if close_thread is None or not close_thread.is_alive():
            registry.close()


@pytest.mark.skipif(os.name == "nt", reason="POSIX symlinks and file modes")
def test_symlinked_households_dir_is_refused(settings):
    first = HouseholdRegistry(settings)
    household_id = first.create("Example household")
    first.close()
    aside = settings.data_dir / "households-real"
    settings.households_dir.rename(aside)
    settings.households_dir.symlink_to(aside, target_is_directory=True)
    try:
        with pytest.raises(HouseholdUnavailable):
            HouseholdRegistry(settings)

        settings.households_dir.unlink()
        aside.rename(settings.households_dir)
        recovered = HouseholdRegistry(settings)
        try:
            assert _row(recovered.open(household_id)).uid == household_id
        finally:
            recovered.close()
    finally:
        if settings.households_dir.is_symlink():
            settings.households_dir.unlink()
        if not settings.households_dir.exists() and aside.exists():
            aside.rename(settings.households_dir)


@pytest.mark.skipif(os.name == "nt", reason="POSIX symlinks")
def test_symlinked_households_dir_after_construction_is_refused(settings):
    registry = HouseholdRegistry(settings)
    household_id = registry.create("Example household")
    aside = settings.data_dir / "households-real"
    settings.households_dir.rename(aside)
    settings.households_dir.symlink_to(aside, target_is_directory=True)
    try:
        with pytest.raises(HouseholdUnavailable):
            registry.create("Blocked household")
        with pytest.raises(HouseholdUnavailable):
            registry.open(household_id)
        assert len(list(aside.glob("*.sqlite3"))) == 1

        settings.households_dir.unlink()
        aside.rename(settings.households_dir)
        assert _row(registry.open(household_id)).uid == household_id
    finally:
        if settings.households_dir.is_symlink():
            settings.households_dir.unlink()
        if not settings.households_dir.exists() and aside.exists():
            aside.rename(settings.households_dir)
        registry.close()


def test_windows_reparse_point_households_dir_is_refused(settings, monkeypatch):
    settings.data_dir.mkdir()
    settings.households_dir.mkdir()
    info = settings.households_dir.lstat()
    real_lstat = type(settings.households_dir).lstat

    def reparse_lstat(path):
        if path == settings.households_dir:
            return SimpleNamespace(
                st_mode=info.st_mode,
                st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT,
            )
        return real_lstat(path)

    monkeypatch.setattr(type(settings.households_dir), "lstat", reparse_lstat)
    registry = None
    try:
        with pytest.raises(HouseholdUnavailable):
            registry = HouseholdRegistry(settings)
    finally:
        if registry is not None:
            registry.close()
        monkeypatch.undo()

    recovered = HouseholdRegistry(settings)
    recovered.close()


@pytest.mark.skipif(os.name == "nt", reason="POSIX symlinks")
def test_open_refuses_database_symlink_outside_households_dir(settings, tmp_path):
    registry = HouseholdRegistry(settings)
    household_id = registry.create("Example household")
    path = settings.households_dir / f"{household_id}.sqlite3"
    outside = tmp_path / "outside.sqlite3"
    path.rename(outside)
    path.symlink_to(outside)
    try:
        with pytest.raises(HouseholdUnavailable):
            registry.open(household_id)
    finally:
        registry.close()


@pytest.mark.skipif(os.name == "nt", reason="POSIX symlinks")
@pytest.mark.parametrize("read_only", [False, True])
def test_open_refuses_database_entry_symlink_inside_households_dir(settings, read_only):
    writer = HouseholdRegistry(settings)
    owner = None
    try:
        household_id = writer.create("Example household")
        path = settings.households_dir / f"{household_id}.sqlite3"
        backup = settings.households_dir / "backup.sqlite3"
        path.rename(backup)
        path.symlink_to(backup.name)
        before = _digest(backup)
        owner = HouseholdRegistry(settings, read_only=True) if read_only else writer

        with pytest.raises(HouseholdUnavailable):
            owner.open(household_id)

        assert _digest(backup) == before
    finally:
        if owner is not None and owner is not writer:
            owner.close()
        writer.close()


@pytest.mark.parametrize("read_only", [False, True])
def test_open_refuses_reparse_point_database_entry(settings, monkeypatch, read_only):
    writer = HouseholdRegistry(settings)
    owner = None
    try:
        household_id = writer.create("Example household")
        path = settings.households_dir / f"{household_id}.sqlite3"
        info = path.lstat()
        real_lstat = type(path).lstat

        def reparse_lstat(value):
            if value == path:
                return SimpleNamespace(
                    st_mode=info.st_mode,
                    st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT,
                )
            return real_lstat(value)

        monkeypatch.setattr(type(path), "lstat", reparse_lstat)
        before = _digest(path)
        owner = HouseholdRegistry(settings, read_only=True) if read_only else writer

        with pytest.raises(HouseholdUnavailable):
            owner.open(household_id)

        assert _digest(path) == before
    finally:
        if owner is not None and owner is not writer:
            owner.close()
        writer.close()


@pytest.mark.skipif(os.name == "nt", reason="POSIX file modes")
def test_writer_tightens_wide_modes(settings):
    settings.data_dir.mkdir(parents=True)
    settings.households_dir.mkdir()
    settings.data_dir.chmod(0o750)
    settings.households_dir.chmod(0o750)

    registry = HouseholdRegistry(settings)
    try:
        lock = settings.data_dir / "duckets.lock"
        assert stat.S_IMODE(settings.data_dir.stat().st_mode) == 0o700
        assert stat.S_IMODE(settings.households_dir.stat().st_mode) == 0o700
        assert stat.S_IMODE(lock.stat().st_mode) == 0o600

        household_id = registry.create("Example household")
        database = settings.households_dir / f"{household_id}.sqlite3"
        database.chmod(0o640)
        registry.open(household_id)

        assert stat.S_IMODE(database.stat().st_mode) == 0o600
    finally:
        registry.close()


@pytest.mark.skipif(os.name == "nt", reason="POSIX file modes")
@pytest.mark.parametrize(
    ("initial", "expected"),
    [
        (0o440, 0o400),
        (0o550, 0o500),
    ],
)
def test_tighten_mode_preserves_owner_bits(tmp_path, initial, expected):
    path = tmp_path / "made-up-mode"
    path.touch(mode=initial)
    path.chmod(initial)

    HouseholdRegistry._tighten_mode(path)

    assert stat.S_IMODE(path.stat().st_mode) == expected


@pytest.mark.skipif(os.name == "nt", reason="POSIX file modes")
def test_writer_leaves_narrower_folder_modes_alone(settings):
    settings.data_dir.mkdir(parents=True)
    settings.households_dir.mkdir()
    lock = settings.data_dir / "duckets.lock"
    lock.touch(mode=0o600)
    settings.data_dir.chmod(0o500)
    settings.households_dir.chmod(0o500)

    registry = HouseholdRegistry(settings)
    try:
        assert stat.S_IMODE(settings.data_dir.stat().st_mode) == 0o500
        assert stat.S_IMODE(settings.households_dir.stat().st_mode) == 0o500
    finally:
        registry.close()
        settings.data_dir.chmod(0o700)
        settings.households_dir.chmod(0o700)


@pytest.mark.skipif(os.name == "nt", reason="POSIX file modes")
def test_reader_logs_wide_modes_once_without_changing_them(settings, caplog):
    writer = HouseholdRegistry(settings)
    reader_handle = None
    reader = None
    try:
        household_id = writer.create("Example household")
        database = settings.households_dir / f"{household_id}.sqlite3"
        settings.data_dir.chmod(0o755)
        settings.households_dir.chmod(0o755)
        database.chmod(0o644)
        modes = (
            stat.S_IMODE(settings.data_dir.stat().st_mode),
            stat.S_IMODE(settings.households_dir.stat().st_mode),
            stat.S_IMODE(database.stat().st_mode),
        )
        reader = HouseholdRegistry(settings, read_only=True)

        with caplog.at_level(logging.WARNING, logger="duckets"):
            reader_handle = reader.open(household_id)

        assert (
            caplog.messages.count("Household folder or file permissions are wider than owner-only.")
            == 1
        )
        assert (
            stat.S_IMODE(settings.data_dir.stat().st_mode),
            stat.S_IMODE(settings.households_dir.stat().st_mode),
            stat.S_IMODE(database.stat().st_mode),
        ) == modes
    finally:
        if reader_handle is not None:
            reader_handle.engine.dispose()
        if reader is not None:
            reader.close()
        writer.close()


@pytest.mark.skipif(os.name == "nt", reason="POSIX file modes")
def test_file_modes(settings):
    registry = HouseholdRegistry(settings)
    household_id = registry.create("Example household")
    try:
        database = settings.households_dir / f"{household_id}.sqlite3"
        assert stat.S_IMODE(settings.households_dir.stat().st_mode) == 0o700
        assert stat.S_IMODE(settings.list_path.stat().st_mode) == 0o600
        assert stat.S_IMODE(database.stat().st_mode) == 0o600
        assert stat.S_IMODE((settings.data_dir / "duckets.lock").stat().st_mode) == 0o600
    finally:
        registry.close()


def test_open_logs_only_exception_class(settings, monkeypatch, caplog):
    registry = HouseholdRegistry(settings)
    household_id = registry.create("Example household")

    def fail(_path, _key):
        raise RuntimeError("private-name /private/path")

    monkeypatch.setattr(registry_module, "open_existing_engine", fail)
    try:
        with caplog.at_level(logging.WARNING, logger="duckets"):
            with pytest.raises(HouseholdUnavailable):
                registry.open(household_id)
        assert "RuntimeError" in caplog.text
        assert "private-name" not in caplog.text
        assert "/private/path" not in caplog.text
    finally:
        registry.close()


def test_closed_registry_refuses_every_call(settings):
    registry = HouseholdRegistry(settings)
    household_id = registry.create("Example household")
    first = registry.open(household_id)

    registry.close()
    registry.close()

    with pytest.raises(HouseholdUnavailable):
        with first.writing():
            pass
    with pytest.raises(HouseholdUnavailable):
        registry.open(household_id)
    with pytest.raises(HouseholdUnavailable):
        registry.create("Another household")
    with pytest.raises(HouseholdUnavailable):
        registry.remove(household_id)
    with pytest.raises(HouseholdUnavailable):
        registry.ids()

    fresh = HouseholdRegistry(settings)
    try:
        second = fresh.open(household_id)
        assert second is not first
        assert _row(second).uid == household_id
    finally:
        fresh.close()


@contextmanager
def _in_another_thread(enter):
    """Hold a lock from another thread, as a job does, until this block ends."""
    held, release = threading.Event(), threading.Event()

    def hold():
        with enter():
            held.set()
            assert release.wait(5)

    with ThreadPoolExecutor(max_workers=1) as executor:
        holder = executor.submit(hold)
        try:
            assert held.wait(2)
            yield
        finally:
            release.set()
        holder.result(timeout=2)


def test_maintaining_is_one_at_a_time(settings):
    with closing(HouseholdRegistry(settings)) as registry:
        with _in_another_thread(registry.maintaining):
            with pytest.raises(HouseholdBusy):
                with registry.maintaining(timeout=0.1):
                    pass
        with pytest.raises(ZeroDivisionError), registry.maintaining():
            raise ZeroDivisionError
        with registry.maintaining(timeout=0.1):
            pass


def test_maintaining_says_it_is_maintenance(settings):
    """So "another backup is running" isn't told as "someone is saving"."""
    MaintenanceBusy = household_errors.MaintenanceBusy
    with closing(HouseholdRegistry(settings)) as registry:
        household_id = registry.create("Example household")
        with _in_another_thread(registry.maintaining):
            with pytest.raises(MaintenanceBusy), registry.maintaining(timeout=0.1):
                pass
        with _in_another_thread(lambda: registry.holding(household_id)):
            with pytest.raises(HouseholdBusy) as raised:
                with registry.holding(household_id, timeout=0.1):
                    pass
    assert issubclass(MaintenanceBusy, HouseholdBusy)
    assert raised.type is HouseholdBusy


def test_a_read_only_registry_has_nothing_to_maintain(settings):
    HouseholdRegistry(settings).close()
    reader = HouseholdRegistry(settings, read_only=True)

    with pytest.raises(ReadOnlyRegistry), reader.maintaining():
        pass
    with pytest.raises(ReadOnlyRegistry), reader.holding("0123456789abcdef"):
        pass

    assert not settings.work_dir.exists()
    reader.close()
    with pytest.raises(HouseholdUnavailable):
        reader.ids()


def test_close_waits_for_maintenance(settings):
    registry = HouseholdRegistry(settings)
    household_id = registry.create("Example household")
    with ThreadPoolExecutor(max_workers=1) as executor:
        with _in_another_thread(registry.maintaining):
            closed = executor.submit(registry.close)
            with pytest.raises(TimeoutError):
                closed.result(timeout=0.1)
            # A backup under way still opens and holds households.
            assert registry.ids() == [household_id]
            with registry.open(household_id).writing(timeout=0.1):
                pass
        closed.result(timeout=2)

    with pytest.raises(HouseholdUnavailable):
        registry.ids()


def test_maintaining_after_close_is_refused(settings):
    registry = HouseholdRegistry(settings)
    household_id = registry.create("Example household")

    def maintain():
        with registry.maintaining():
            raise AssertionError("maintenance started on a closed registry")

    with ThreadPoolExecutor(max_workers=2) as executor:
        with _in_another_thread(registry.open(household_id).writing):
            closed = executor.submit(registry.close)
            deadline = time.monotonic() + 2
            while not registry._closing:
                assert time.monotonic() < deadline
                time.sleep(0.01)
            waiting = executor.submit(maintain)
            with pytest.raises(TimeoutError):
                waiting.result(timeout=0.1)
        closed.result(timeout=2)
        with pytest.raises(HouseholdUnavailable):
            waiting.result(timeout=2)

    with pytest.raises(HouseholdUnavailable), registry.maintaining():
        pass
    with pytest.raises(HouseholdUnavailable), registry.holding(household_id):
        pass


@pytest.mark.parametrize("state", ["open", "never-opened", "broken", "unlisted"])
def test_holding_blocks_writers_and_works_on_a_broken_household(settings, state):
    with closing(HouseholdRegistry(settings)) as registry:
        household_id = registry.create("Example household")
        opened = registry.open(household_id) if state == "open" else None
        if state == "broken":
            (settings.households_dir / f"{household_id}.sqlite3").write_bytes(b"broken")
            with pytest.raises(HouseholdUnavailable):
                registry.open(household_id)
        if state == "unlisted":
            HouseholdList(settings).remove(household_id)

        with _in_another_thread(lambda: registry.holding(household_id)):
            with pytest.raises(HouseholdBusy), registry.holding(household_id, timeout=0.1):
                pass
            if opened is not None:
                with pytest.raises(HouseholdBusy), opened.writing(timeout=0.1):
                    pass
            with registry.holding("0123456789abcdef", timeout=0.1):
                pass  # Another household isn't held.

        with registry.holding(household_id, timeout=0.1):
            pass
        with pytest.raises(UnknownHousehold), registry.holding("../x"):
            pass


def test_holding_waits_for_a_writer(settings):
    with closing(HouseholdRegistry(settings)) as registry:
        household_id = registry.create("Example household")
        with _in_another_thread(registry.open(household_id).writing):
            with pytest.raises(HouseholdBusy), registry.holding(household_id, timeout=0.1):
                pass


def test_holding_blocks_a_household_opened_later(settings):
    with closing(HouseholdRegistry(settings)) as registry:
        household_id = registry.create("Example household")
        with registry.holding(household_id):
            opened = registry.open(household_id)
            with pytest.raises(HouseholdBusy), opened.writing(timeout=0.1):
                pass
        with opened.writing(timeout=0.1):
            pass


def test_holding_while_the_household_is_removed(settings):
    """`remove` drops the lock, so whoever was waiting for it mustn't get in beside a new one."""
    registry = HouseholdRegistry(settings)
    household_id = registry.create("Example household")
    waiting, removed = threading.Event(), threading.Event()

    class LateLock:
        """Hands the waiting thread the lock only once the household has been removed."""

        def __init__(self):
            self._lock = threading.Lock()

        def acquire(self, *args, **kwargs):
            if threading.current_thread() is not threading.main_thread():
                waiting.set()
                assert removed.wait(2)
            return self._lock.acquire(*args, **kwargs)

        def release(self):
            self._lock.release()

    registry._write_locks[household_id] = LateLock()
    inside = threading.Event()

    def wait_for_it():
        with registry.holding(household_id):
            inside.set()

    try:
        with ThreadPoolExecutor(max_workers=1) as executor:
            waiter = executor.submit(wait_for_it)
            assert waiting.wait(2)
            _remove(registry, household_id)
            with registry.holding(household_id):
                removed.set()
                assert not inside.wait(0.2)
            waiter.result(timeout=2)
        assert inside.is_set()
    finally:
        removed.set()
        registry.close()


def test_maintaining_removes_the_working_folder(settings, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "kept").write_bytes(b"kept")
    with closing(HouseholdRegistry(settings)) as registry:
        with registry.maintaining():
            assert not settings.work_dir.exists()
            (settings.work_dir / "crashed").mkdir(parents=True)
            (settings.work_dir / "crashed" / "copy.sqlite3").write_bytes(b"left over")
            (settings.work_dir / "loose.sqlite3").write_bytes(b"left over")
            if os.name != "nt":
                (settings.work_dir / "link").symlink_to(outside, target_is_directory=True)
        with registry.maintaining():
            assert not settings.work_dir.exists()

    assert (outside / "kept").read_bytes() == b"kept"


@pytest.mark.skipif(
    not shutil.rmtree.avoids_symlink_attacks, reason="Python can't delete a folder that safely here"
)
def test_a_working_folder_swapped_for_a_link_after_the_first_look(settings, tmp_path, monkeypatch):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "kept").write_bytes(b"kept")
    settings.work_dir.mkdir(parents=True)
    swapped = []

    def swapping(look, **without_following):
        def look_then_swap(path, **kwargs):
            found = look(path, **kwargs)
            ours = (
                str(path) == str(settings.work_dir) and without_following.items() <= kwargs.items()
            )
            if ours and not swapped:
                swapped.append(path)
                settings.work_dir.rename(tmp_path / "aside")
                settings.work_dir.symlink_to(outside, target_is_directory=True)
            return found

        return look_then_swap

    outcome = "went on"
    with closing(HouseholdRegistry(settings)) as registry, monkeypatch.context() as patch:
        # Which of the two is the first look depends on Python's version.
        patch.setattr(os, "stat", swapping(os.stat, follow_symlinks=False))
        patch.setattr(os, "lstat", swapping(os.lstat))
        try:
            with registry.maintaining():
                pass
        except HouseholdUnavailable:
            outcome = "refused"

    assert swapped
    assert os.listdir(outside) == ["kept"]
    assert outcome == "refused"


@pytest.mark.parametrize("kind", ["link", "file", "cannot-empty"])
def test_a_working_folder_that_cannot_be_used_is_refused(
    settings, tmp_path, monkeypatch, caplog, kind
):
    """Emptying it through a link would delete someone else's files."""
    outside = tmp_path / "outside"
    (outside / "folder").mkdir(parents=True)
    (outside / "folder" / "kept").write_bytes(b"kept")
    (outside / "kept").write_bytes(b"kept")
    with closing(HouseholdRegistry(settings)) as registry:
        if kind == "link":
            try:
                settings.work_dir.symlink_to(outside, target_is_directory=True)
            except OSError:
                pytest.skip("symlinks aren't available")
        elif kind == "file":
            settings.work_dir.write_bytes(b"kept")
        else:
            (settings.work_dir / "crashed").mkdir(parents=True)

            def refuse(path, *_args, **_kwargs):
                raise PermissionError(errno.EACCES, "synthetic", str(path))

            monkeypatch.setattr(registry_module.shutil, "rmtree", refuse)

        with pytest.raises(HouseholdUnavailable) as raised, registry.maintaining():
            pass

        monkeypatch.undo()
        assert raised.value.__cause__ is raised.value.__context__ is None
        assert str(settings.data_dir) not in caplog.text
        if kind == "file":
            assert settings.work_dir.read_bytes() == b"kept"
            settings.work_dir.unlink()
            with registry.maintaining(timeout=0.1):  # The lock was let go.
                pass

    assert (outside / "folder" / "kept").read_bytes() == b"kept"
    assert (outside / "kept").read_bytes() == b"kept"


def _prepared_copy(settings, household_id, name):
    """A household's file as it is now but for the names in it, ready to be swapped in."""
    prepared = settings.data_dir / "prepared.sqlite3"
    shutil.copyfile(settings.households_dir / f"{household_id}.sqlite3", prepared)
    with closing(_connect_household(settings, household_id, prepared)) as connection, connection:
        connection.execute("UPDATE household SET name = ?", (name,))
        connection.execute("UPDATE person SET name = ?", (name,))
    return prepared


def _swap(registry, household_id, prepared, name="Example household"):
    with registry.holding(household_id, timeout=2):
        registry.replace_file(household_id, prepared, name)


def _add_person(session):
    born = date(1980, 1, 1)
    session.add(Person(household_id=1, name="Example household", birth_date=born))


def test_replace_file_while_open(settings):
    with closing(HouseholdRegistry(settings)) as registry:
        household_id = registry.create("Example household")
        prepared = _prepared_copy(settings, household_id, "Restored household")
        old = registry.open(household_id)

        _swap(registry, household_id, prepared)

        assert not prepared.exists()
        with pytest.raises(HouseholdUnavailable), old.factory() as session:
            session.get(Household, 1)
        with pytest.raises(HouseholdBusy), old.writing(timeout=0.1):
            pass
        opened = registry.open(household_id)
        assert _row(opened).name == "Restored household"
        with opened.writing(timeout=0.1), opened.factory() as session:
            _add_person(session)
            session.commit()
        # It was listed, so the list keeps its name.
        assert [entry.name for entry in registry.households()] == ["Example household"]
        assert registry.open(household_id) is opened


def test_replace_deletes_the_old_journal(settings):
    """SQLite would take it for the new file's own, and write old pages over the new ones."""
    with closing(HouseholdRegistry(settings)) as registry:
        household_id = registry.create("Example household")
        prepared = _prepared_copy(settings, household_id, "Restored household")
        path = settings.households_dir / f"{household_id}.sqlite3"
        journal = path.with_name(f"{path.name}-journal")
        with closing(_connect_household(settings, household_id, path)) as writer:
            writer.isolation_level = None
            writer.execute("PRAGMA cache_size = 2")  # Too small for the write: it reaches the disk.
            writer.execute("BEGIN IMMEDIATE")
            writer.execute("UPDATE household SET name = 'Unfinished'")
            writer.execute("CREATE TABLE unfinished (filler BLOB)")
            for _ in range(50):
                writer.execute("INSERT INTO unfinished VALUES (randomblob(1000))")
            crashed = path.read_bytes(), journal.read_bytes()
            writer.execute("ROLLBACK")
        path.write_bytes(crashed[0])
        journal.write_bytes(crashed[1])

        _swap(registry, household_id, prepared)

        assert not journal.exists()
        opened = registry.open(household_id)
        assert _row(opened).name == "Restored household"
        with opened.engine.connect() as connection:
            assert connection.exec_driver_sql("PRAGMA integrity_check").all() == [("ok",)]


def test_a_waiting_writer_is_told_to_try_again(settings):
    with closing(HouseholdRegistry(settings)) as registry:
        household_id = registry.create("Example household")
        prepared = _prepared_copy(settings, household_id, "Restored household")
        old = registry.open(household_id)

        def write():
            with old.writing(timeout=5):
                raise AssertionError("wrote to the old file")

        with ThreadPoolExecutor(max_workers=1) as executor:
            with registry.holding(household_id):
                waiting = executor.submit(write)
                with pytest.raises(TimeoutError):
                    waiting.result(timeout=0.1)
                registry.replace_file(household_id, prepared, "Example household")
            with pytest.raises(HouseholdBusy):
                waiting.result(timeout=2)


def test_a_read_under_way_finishes_or_is_refused(settings):
    with closing(HouseholdRegistry(settings)) as registry:
        household_id = registry.create("Example household", _add_person)
        prepared = _prepared_copy(settings, household_id, "Restored household")
        old = registry.open(household_id)

        with old.factory() as under_way, old.factory() as not_begun:
            assert under_way.scalar(select(Household.name)) == "Example household"
            _swap(registry, household_id, prepared)
            registry.open(household_id)

            assert under_way.scalar(select(Person.name)) == "Example household"
            with pytest.raises(HouseholdUnavailable):
                not_begun.scalar(select(Person.name))
            under_way.commit()
            with pytest.raises(HouseholdUnavailable):
                under_way.scalar(select(Person.name))

        with registry.open(household_id).factory() as session:
            assert session.scalar(select(Person.name)) == "Restored household"


def test_replace_lists_a_household_that_was_not(settings):
    with closing(HouseholdRegistry(settings)) as registry:
        household_id = registry.create("Example household")
        other = registry.create("Another household")
        prepared = _prepared_copy(settings, household_id, "Restored household")
        HouseholdList(settings).remove(household_id)
        path = settings.households_dir / f"{household_id}.sqlite3"
        before = _digest(path)

        with pytest.raises(household_errors.HouseholdNameTaken):
            _swap(registry, household_id, prepared, "ANOTHER household")
        with pytest.raises(ValueError):
            _swap(registry, household_id, prepared, " ")
        assert (_digest(path), registry.ids()) == (before, [other])

        path.unlink()  # It comes back with or without its old file.
        _swap(registry, household_id, prepared, "Restored household")

        assert [(entry.id, entry.name) for entry in registry.households()] == [
            (other, "Another household"),
            (household_id, "Restored household"),
        ]
        assert _row(registry.open(household_id)).name == "Restored household"


def test_replace_failure_keeps_the_old_file(settings, monkeypatch):
    with closing(HouseholdRegistry(settings)) as registry:
        household_id = registry.create("Example household")
        prepared = _prepared_copy(settings, household_id, "Restored household")
        path = settings.households_dir / f"{household_id}.sqlite3"
        before = _digest(path)
        registry.open(household_id)

        def fail(*_args):
            raise PermissionError(errno.EACCES, "synthetic")

        with monkeypatch.context() as patch:
            patch.setattr(registry_module.os, "replace", fail)
            with pytest.raises(PermissionError):
                _swap(registry, household_id, prepared)

        assert _digest(path) == before
        opened = registry.open(household_id)
        assert _row(opened).name == "Example household"
        with opened.writing(timeout=0.1):
            pass


def test_replace_that_cannot_be_listed_has_still_happened(settings, monkeypatch, caplog):
    """An error from `replace_file` always means the old file is still there."""
    with closing(HouseholdRegistry(settings)) as registry:
        household_id = registry.create("Example household")
        prepared = _prepared_copy(settings, household_id, "Restored household")
        HouseholdList(settings).remove(household_id)

        def fail(_list, _entry):
            raise OSError(errno.EIO, "synthetic", str(settings.data_dir))

        with monkeypatch.context() as patch:
            patch.setattr(HouseholdList, "add", fail)
            _swap(registry, household_id, prepared, "Restored household")

        assert not prepared.exists()
        with pytest.raises(UnknownHousehold):
            registry.open(household_id)
        assert caplog.messages == ["Restored household not listed: OSError"]


def test_replace_brings_back_an_unavailable_household(settings):
    with closing(HouseholdRegistry(settings)) as registry:
        household_id = registry.create("Example household")
        prepared = _prepared_copy(settings, household_id, "Restored household")
        path = settings.households_dir / f"{household_id}.sqlite3"
        by_hand = settings.data_dir / "by-hand.sqlite3"
        registry.open(household_id)
        shutil.copyfile(path, by_hand)
        os.replace(by_hand, path)
        with pytest.raises(HouseholdUnavailable):
            registry.open(household_id)

        _swap(registry, household_id, prepared)

        assert _row(registry.open(household_id)).name == "Restored household"


@pytest.mark.skipif(os.name == "nt", reason="POSIX links")
def test_replace_refuses_a_link(settings, tmp_path):
    with closing(HouseholdRegistry(settings)) as registry:
        household_id = registry.create("Example household")
        prepared = _prepared_copy(settings, household_id, "Restored household")
        path = settings.households_dir / f"{household_id}.sqlite3"
        outside = path.rename(tmp_path / "outside.sqlite3")
        path.symlink_to(outside)

        with pytest.raises(HouseholdUnavailable):
            _swap(registry, household_id, prepared)

        assert path.is_symlink()
        assert prepared.exists()

    with pytest.raises(HouseholdUnavailable):
        registry.replace_file(household_id, prepared, "Example household")
    with closing(HouseholdRegistry(settings, read_only=True)) as reader:
        with pytest.raises(ReadOnlyRegistry):
            reader.replace_file(household_id, prepared, "Example household")


def test_close_goes_on_past_a_busy_household(settings, monkeypatch):
    """A handle whose file was swapped says it's busy for good, so trying it again never ends."""
    registry = HouseholdRegistry(settings)
    opened = registry.open(registry.create("Example household"))
    writing, asked = opened.writing, []

    @contextmanager
    def busy(timeout=None):
        asked.append(timeout)
        if len(asked) < 4:  # Then it stops, so that a close that asks again fails this test.
            raise HouseholdBusy("Household is busy.")
        with writing(timeout):
            yield

    monkeypatch.setattr(opened, "writing", busy)

    with pytest.raises(HouseholdBusy):
        registry.close()

    assert asked == [None]
    OwnerLock.acquire(settings).release()


def test_the_registry_gives_the_server_key(settings):
    with closing(HouseholdRegistry(settings)) as registry:
        assert registry.server_key == load_server_key(settings)


def _older_household(settings):
    with closing(HouseholdRegistry(settings)) as registry:
        household_id = registry.create(
            "Example household", lambda session: session.add(_filled_person())
        )
    return household_id, make_older(settings, household_id)


def test_registry_backs_up_before_an_update(settings):
    household_id, path = _older_household(settings)
    before = path.read_bytes()
    query = "SELECT v.version_num, p.name FROM alembic_version AS v, person AS p"

    with closing(HouseholdRegistry(settings)) as registry:
        [made] = list_backups(settings)
        assert made.why is Why.UPDATE
        assert ask_backup(settings, made, household_id, query) == [("0013", "Filled Person")]
        assert path.read_bytes() == before

        registry.open(household_id)
        assert ask(settings, household_id, query) == [("0014", "Filled Person")]

    assert list_backups(settings) == [made]
    assert ask_backup(settings, made, household_id, query) == [("0013", "Filled Person")]


NOT_BACKED_UP = (
    "Household not updated: it has no backup from before the update. Restart Duckets to make one."
)


@pytest.mark.parametrize("problem", ["locked", "list-unreadable"])
def test_a_household_missed_at_the_start_is_not_updated_later(
    problem, settings, monkeypatch, caplog
):
    with closing(HouseholdRegistry(settings)) as registry:
        other_id = registry.create("Other household")
    household_id, path = _older_household(settings)
    before, listed = path.read_bytes(), settings.list_path.read_bytes()
    monkeypatch.setattr("duckets.backups.databases.WAIT_SECONDS", 0.1)
    with closing(_connect_household(settings, household_id, path)) as blocker:
        if problem == "locked":
            blocker.execute("BEGIN EXCLUSIVE")
        else:
            settings.list_path.write_text("not a list", encoding="utf-8")
        registry = HouseholdRegistry(settings)
    settings.list_path.write_bytes(listed)

    with closing(registry):
        assert list_backups(settings) == []
        for _try in range(2):
            with pytest.raises(HouseholdUnavailable):
                registry.open(household_id)
        assert path.read_bytes() == before
        lines = [record.getMessage() for record in caplog.records]
        assert lines == [NOT_BACKED_UP, "Household unavailable: HouseholdUnavailable"] * 2
        assert _row(registry.open(other_id)).uid == other_id

    with closing(HouseholdRegistry(settings)) as registry:
        [made] = list_backups(settings)
        assert ask_backup(settings, made, household_id, VERSION) == [("0013",)]
        registry.open(household_id)
        assert ask(settings, household_id, VERSION) == [("0014",)]


def test_a_household_that_was_gone_during_the_backup_is_not_updated(settings, monkeypatch):
    household_id, path = _older_household(settings)
    aside = settings.data_dir / "aside"
    real = update.write_full_backup

    def write(*args, **kwargs):
        path.rename(aside)
        try:
            return real(*args, **kwargs)
        finally:
            aside.rename(path)

    monkeypatch.setattr(update, "write_full_backup", write)

    with closing(HouseholdRegistry(settings)) as registry:
        [made] = list_backups(settings)
        assert made.manifest.problems[household_id] == "missing"
        with pytest.raises(HouseholdUnavailable):
            registry.open(household_id)

    assert ask(settings, household_id, VERSION) == [("0013",)]


def test_an_up_to_date_file_opens_even_if_the_start_missed_it(settings):
    """What counts is the file's own version, as when a backup of it is put back meanwhile."""
    with closing(HouseholdRegistry(settings)) as registry:
        household_id = registry.create("Example household")
    path = settings.households_dir / f"{household_id}.sqlite3"
    aside = path.rename(settings.data_dir / "aside")

    with closing(HouseholdRegistry(settings)) as registry:
        aside.rename(path)
        assert _row(registry.open(household_id)).uid == household_id


def test_a_households_version_is_checked_only_when_it_is_first_opened(settings, monkeypatch):
    checked = []
    real = databases.database_version

    def check(path, *args):
        checked.append(path)
        return real(path, *args)

    monkeypatch.setattr(databases, "database_version", check)
    with closing(HouseholdRegistry(settings)) as registry:
        household_id = registry.create("Example household")
        assert checked == []
        for _request in range(3):
            registry.open(household_id)

    assert checked == [settings.households_dir / f"{household_id}.sqlite3"]


def test_a_read_only_registry_never_backs_up(settings):
    household_id, path = _older_household(settings)
    before = path.read_bytes()

    with closing(HouseholdRegistry(settings, read_only=True)) as registry:
        assert registry.ids() == [household_id]
        with pytest.raises(HouseholdUnavailable):
            registry.open(household_id)

    assert path.read_bytes() == before
    assert not settings.default_backup_folder.exists()


def test_the_folder_is_ours_before_the_backup(settings, monkeypatch):
    """Another Duckets could be writing to it until the lock is taken."""
    seen = []

    def look(given, key):
        with pytest.raises(DataFolderBusy):
            OwnerLock.acquire(given)
        mode = stat.S_IMODE(given.data_dir.stat().st_mode)
        seen.append((given, key, os.name == "nt" or mode == 0o700))

    settings.data_dir.mkdir(mode=0o755)
    monkeypatch.setattr("duckets.backups.update.back_up_before_update", look)

    HouseholdRegistry(settings).close()

    assert seen == [(settings, load_server_key(settings), True)]
