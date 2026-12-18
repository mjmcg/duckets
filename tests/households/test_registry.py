import logging
import os
import shutil
import stat
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager

import pytest
from sqlalchemy import select
from sqlalchemy.pool import QueuePool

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


def test_cached_engine_uses_a_cross_thread_pool(settings):
    registry = HouseholdRegistry(settings)
    household_id = registry.create("Example household")
    opened = registry.open(household_id)

    assert isinstance(opened.engine.pool, QueuePool)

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
            assert holding.wait(1)
            with pytest.raises(HouseholdBusy):
                with opened.writing(timeout=0.1):
                    pass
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
            assert holding.wait(1)
            removal = executor.submit(registry.remove, household_id)
            try:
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


def test_remove_does_not_hold_registry_lock_while_waiting(settings, monkeypatch):
    registry = HouseholdRegistry(settings)
    household_id = registry.create("Example household")
    opened = registry.open(household_id)
    holding = threading.Event()
    waiting = threading.Event()
    release = threading.Event()

    def hold_writer():
        with opened.writing():
            holding.set()
            release.wait()

    original_writing = opened.writing

    @contextmanager
    def observe_wait(timeout=None):
        waiting.set()
        with original_writing(timeout=timeout):
            yield

    try:
        with ThreadPoolExecutor(max_workers=3) as executor:
            writer = executor.submit(hold_writer)
            assert holding.wait(1)
            monkeypatch.setattr(opened, "writing", observe_wait)
            removal = executor.submit(registry.remove, household_id)
            assert waiting.wait(1)
            listed = executor.submit(registry.ids)
            try:
                assert listed.result(timeout=0.5) == [household_id]
            finally:
                release.set()
            writer.result(timeout=1)
            removal.result(timeout=1)
            listed.result(timeout=1)
    finally:
        release.set()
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
            assert holding.wait(1)
            closing = executor.submit(close_registry)
            try:
                assert not closed.wait(0.1)
            finally:
                release.set()
            writer.result(timeout=1)
            closing.result(timeout=1)
    finally:
        release.set()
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
