import hashlib
import logging
import os
import shutil
import stat
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager

import pytest
from alembic import command
from sqlalchemy import select
from sqlalchemy.pool import NullPool

from duckets.db import make_engine
from duckets.db.engine import alembic_config
from duckets.households import registry as registry_module
from duckets.households.registry import (
    HouseholdBusy,
    HouseholdRegistry,
    HouseholdUnavailable,
    UnknownHousehold,
)
from duckets.households.store import HouseholdList
from duckets.models import Household


def _row(opened):
    with opened.factory() as session:
        return session.scalar(select(Household).where(Household.id == 1))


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
                "0009"
            )
        assert household_id in registry.ids()
        assert name not in settings.list_path.read_text(encoding="utf-8")
        assert all(name not in file.name for file in settings.data_dir.rglob("*"))
    finally:
        registry.close()


def test_create_validates_generated_id_before_reading_list(settings, monkeypatch):
    registry = HouseholdRegistry(settings)
    monkeypatch.setattr(registry_module.secrets, "token_hex", lambda _size: "not-an-id")

    def fail_read():
        raise AssertionError("household list was read before id validation")

    monkeypatch.setattr(registry._households, "entries", fail_read)

    with pytest.raises(RuntimeError, match="^household id generator failed$"):
        registry.create("Example household")

    assert not settings.data_dir.exists()


@pytest.mark.parametrize("name", ["", "   ", "x" * 101, "bad\nname", "\u200b"])
def test_create_refuses_bad_names(settings, name):
    registry = HouseholdRegistry(settings)

    with pytest.raises(ValueError, match=r"^household name must be 1 to 100 characters$"):
        registry.create(name)

    assert not settings.data_dir.exists()


def test_create_failure_lists_nothing(settings, monkeypatch):
    name = "Private Example Household"

    def fail(_engine):
        raise RuntimeError(f"synthetic migration failure for {name}")

    monkeypatch.setattr(registry_module, "migrate", fail)
    registry = HouseholdRegistry(settings)

    with pytest.raises(HouseholdUnavailable) as exc_info:
        registry.create(name)

    assert name not in str(exc_info.value)
    assert exc_info.value.__cause__ is None
    assert exc_info.value.__context__ is None
    assert registry.ids() == []
    assert not settings.list_path.exists()
    assert list(settings.households_dir.glob("*.sqlite3")) == []


@pytest.mark.skipif(os.name == "nt", reason="POSIX file modes")
def test_create_file_setup_failure_removes_file(settings, monkeypatch):
    def fail_chmod(_path, _mode, **_kwargs):
        raise OSError("synthetic chmod failure")

    monkeypatch.setattr(registry_module.os, "chmod", fail_chmod)
    registry = HouseholdRegistry(settings)

    with pytest.raises(OSError, match="^synthetic chmod failure$"):
        registry.create("Example household")

    assert registry.ids() == []
    assert list(settings.households_dir.glob("*.sqlite3")) == []


def test_create_disposal_failure_still_removes_file(settings, monkeypatch):
    real_make_engine = registry_module.make_engine

    def make_engine_with_failing_disposal(path):
        engine = real_make_engine(path)

        def fail_dispose(*_args, **_kwargs):
            raise OSError("synthetic disposal failure")

        monkeypatch.setattr(engine, "dispose", fail_dispose)
        return engine

    monkeypatch.setattr(registry_module, "make_engine", make_engine_with_failing_disposal)
    registry = HouseholdRegistry(settings)

    with pytest.raises(HouseholdUnavailable):
        registry.create("Example household")

    assert registry.ids() == []
    assert list(settings.households_dir.glob("*.sqlite3")) == []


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


def test_registry_opens_each_once(settings, monkeypatch):
    real_open_existing = registry_module.open_existing_engine
    engines = []

    def record_engine(path):
        engine = real_open_existing(path)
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
    before = list(settings.data_dir.rglob("*")) if settings.data_dir.exists() else []

    with pytest.raises(UnknownHousehold):
        registry.open(household_id)

    after = list(settings.data_dir.rglob("*")) if settings.data_dir.exists() else []
    assert after == before


def test_remove_keeps_the_file(settings):
    registry = HouseholdRegistry(settings)
    household_id = registry.create("Example household")
    path = settings.households_dir / f"{household_id}.sqlite3"
    registry.open(household_id)
    try:
        registry.remove(household_id)

        assert path.exists()
        assert household_id not in registry.ids()
        with pytest.raises(UnknownHousehold):
            registry.open(household_id)
    finally:
        registry.close()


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
        registry.remove(household_id)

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
            registry.remove(household_id)

        assert registry.open(household_id) is opened
        with opened.writing():
            assert _row(opened).uid == household_id
        assert registry._write_locks[household_id] is opened.write_lock
    finally:
        registry.close()


def test_removed_handle_cannot_write_again(settings):
    registry = HouseholdRegistry(settings)
    household_id = registry.create("Example household")
    opened = registry.open(household_id)
    try:
        registry.remove(household_id)

        with pytest.raises(HouseholdUnavailable):
            with opened.writing():
                pass
    finally:
        registry.close()


def test_cached_open_still_requires_a_listed_household(settings):
    registry = HouseholdRegistry(settings)
    household_id = registry.create("Example household")
    opened = registry.open(household_id)
    HouseholdList(settings).remove(household_id)
    try:
        with pytest.raises(UnknownHousehold):
            registry.open(household_id)
        assert opened.id == household_id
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
    second_path = settings.households_dir / f"{second_id}.sqlite3"
    shutil.copyfile(second_path, first_path)

    def read_from_first():
        with first.factory() as session:
            return session.get(Household, 1).uid

    try:
        with ThreadPoolExecutor(max_workers=1) as executor:
            with pytest.raises(HouseholdUnavailable):
                executor.submit(read_from_first).result(timeout=1)
    finally:
        registry.close()


def test_in_place_overwrite_is_refused(settings):
    registry = HouseholdRegistry(settings)
    first_id = registry.create("First household")
    second_id = registry.create("Second household")
    first_path = settings.households_dir / f"{first_id}.sqlite3"
    second_path = settings.households_dir / f"{second_id}.sqlite3"
    opened = registry.open(first_id)
    assert _row(opened).uid == first_id
    inode = first_path.stat().st_ino
    shutil.copyfile(second_path, first_path)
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
        shutil.copyfile(settings.households_dir / f"{other_id}.sqlite3", path)
    else:
        legacy_path = settings.data_dir / "legacy-0008.sqlite3"
        engine = make_engine(legacy_path)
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
    shutil.copyfile(settings.households_dir / f"{other_id}.sqlite3", path)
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


def test_open_notices_missing_file(settings):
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
        reopened = registry.open(household_id)
        assert reopened is not opened
        assert _row(reopened).uid == household_id
    finally:
        if not path.exists() and aside.exists():
            aside.rename(path)
        registry.close()


def test_open_reopens_replaced_file(settings):
    registry = HouseholdRegistry(settings)
    household_id = registry.create("Original household")
    path = settings.households_dir / f"{household_id}.sqlite3"
    older = settings.data_dir / "older-household.sqlite3"
    opened = registry.open(household_id)
    shutil.copyfile(path, older)
    with opened.factory() as session:
        session.get(Household, 1).name = "New value"
        session.commit()
    os.replace(older, path)

    try:
        reopened = registry.open(household_id)

        assert reopened is not opened
        assert _row(reopened).name == "Original household"
        with pytest.raises(HouseholdUnavailable):
            with opened.writing():
                pass
    finally:
        registry.close()


def test_reopen_shares_the_write_lock(settings):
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
        with ThreadPoolExecutor(max_workers=1) as executor:
            writer = executor.submit(hold_writer)
            try:
                assert holding.wait(1)
                os.replace(replacement, path)
                reopened = registry.open(household_id)

                assert reopened is not opened
                with pytest.raises(HouseholdBusy):
                    with reopened.writing(timeout=0.1):
                        pass
            finally:
                release.set()
                writer.result(timeout=1)
    finally:
        release.set()
        registry.close()


def test_remove_waits_for_writer_after_reopen(settings):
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
                registry.open(household_id)
                removal = executor.submit(registry.remove, household_id)

                with pytest.raises(TimeoutError):
                    removal.result(timeout=0.1)
            finally:
                release.set()
                writer.result(timeout=1)
            removal.result(timeout=1)
        assert household_id not in registry.ids()
        assert path.exists()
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
                removal = executor.submit(registry.remove, household_id)

                with pytest.raises(TimeoutError):
                    removal.result(timeout=0.1)
            finally:
                release.set()
                writer.result(timeout=1)
            removal.result(timeout=1)
        assert household_id not in registry.ids()
        assert path.exists()
    finally:
        release.set()
        if not path.exists() and aside.exists():
            aside.rename(path)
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
            if kwargs.get("timeout") == 30:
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
                removal = executor.submit(registry.remove, household_id)
                assert gate.removal_waiting.wait(1)
                reopened = registry.open(household_id)
                assert reopened is not opened
                with pytest.raises(TimeoutError):
                    removal.result(timeout=0.1)
            finally:
                release.set()
                writer.result(timeout=1)
            removal.result(timeout=1)

        assert gate.remove_acquisitions == 1
        assert household_id not in registry.ids()
        assert household_id not in registry._write_locks
        with pytest.raises(HouseholdUnavailable):
            with reopened.writing():
                pass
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
    second_path = settings.households_dir / f"{second_id}.sqlite3"
    shutil.copyfile(second_path, first_path)
    try:
        with pytest.raises(HouseholdUnavailable):
            registry.open(first_id)
        assert _row(registry.open(second_id)).uid == second_id
    finally:
        registry.close()


@pytest.mark.parametrize("household_id", ["../x", "0123456789ABCDEF", "0123456789abcde\n"])
def test_remove_refuses_bad_ids_without_reading_list(settings, household_id):
    registry = HouseholdRegistry(settings)

    with pytest.raises(UnknownHousehold):
        registry.remove(household_id)

    assert not settings.data_dir.exists()


def test_remove_unlisted_household_does_not_make_gate(settings):
    registry = HouseholdRegistry(settings)

    class RejectGateCreation(dict):
        def setdefault(self, _key, _default):
            raise AssertionError("remove made a gate for an unlisted id")

    registry._write_locks = RejectGateCreation()
    try:
        registry.remove("0123456789abcdef")
        assert registry._write_locks == {}
        assert not settings.data_dir.exists()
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
                removal = executor.submit(registry.remove, household_id)
                assert not removal.done()
            finally:
                release.set()
            writer.result(timeout=1)
            removal.result(timeout=1)
        assert path.exists()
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
            if kwargs.get("timeout") == 30:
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
                removal = executor.submit(registry.remove, household_id)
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
        registry.remove(first_id)
        assert set(registry._write_locks) == {second_id}

        registry.close()
        assert set(registry._write_locks) == {second_id}

        registry.remove(second_id)
        assert registry._write_locks == {}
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
        registry.close()


@pytest.mark.skipif(os.name == "nt", reason="POSIX file modes")
def test_file_modes(settings):
    registry = HouseholdRegistry(settings)
    household_id = registry.create("Example household")
    try:
        database = settings.households_dir / f"{household_id}.sqlite3"
        assert stat.S_IMODE(settings.households_dir.stat().st_mode) == 0o700
        assert stat.S_IMODE(settings.list_path.stat().st_mode) == 0o600
        assert stat.S_IMODE(database.stat().st_mode) == 0o600
    finally:
        registry.close()


def test_is_unlocked_always_true(settings):
    registry = HouseholdRegistry(settings)
    try:
        household_id = registry.create("Example household")
        assert registry.is_unlocked(household_id) is True
        assert registry.is_unlocked("0000000000000000") is True
    finally:
        registry.close()


def test_open_logs_only_exception_class(settings, monkeypatch, caplog):
    registry = HouseholdRegistry(settings)
    household_id = registry.create("Example household")

    def fail(_path):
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


def test_close_allows_household_to_reopen(settings):
    registry = HouseholdRegistry(settings)
    household_id = registry.create("Example household")
    first = registry.open(household_id)

    registry.close()

    with pytest.raises(HouseholdUnavailable):
        with first.writing():
            pass
    second = registry.open(household_id)
    assert second is not first
    assert _row(second).uid == household_id
    registry.close()
