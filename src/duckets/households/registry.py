"""Open and lifecycle-manage each household's database."""

from __future__ import annotations

import logging
import os
import secrets
import threading
import unicodedata
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from sqlalchemy import Engine, event
from sqlalchemy.orm import Session, sessionmaker

from duckets.db.engine import make_engine, migrate, open_existing_engine, session_factory
from duckets.households.store import HouseholdEntry, HouseholdList, ensure_private_dirs, valid_id
from duckets.models import Household
from duckets.settings import Settings

logger = logging.getLogger("duckets")


class UnknownHousehold(Exception):
    """The id is invalid or is not in the install's household list."""


class HouseholdUnavailable(Exception):
    """The listed household database could not be opened."""


class HouseholdBusy(Exception):
    """A household's write lock could not be acquired."""


@dataclass
class OpenHousehold:
    id: str
    engine: Engine
    factory: sessionmaker[Session]
    _file_identity: tuple[int, int] = field(repr=False)
    write_lock: threading.Lock
    _retired: bool = field(default=False, init=False, repr=False)

    @contextmanager
    def writing(self, timeout: float | None = None) -> Iterator[None]:
        acquired = (
            self.write_lock.acquire()
            if timeout is None
            else self.write_lock.acquire(timeout=timeout)
        )
        if not acquired:
            raise HouseholdBusy("Household is busy.")
        try:
            if self._retired:
                raise HouseholdUnavailable("Household is unavailable.")
            yield
        finally:
            self.write_lock.release()

    def _retire(self) -> None:
        self._retired = True


class HouseholdRegistry:
    def __init__(self, settings: Settings):
        self.settings = settings
        self._households = HouseholdList(settings)
        self._lock = threading.Lock()
        self._state_changed = threading.Condition(self._lock)
        self._closing = False
        self._open: dict[str, OpenHousehold] = {}
        self._write_locks: dict[str, threading.Lock] = {}

    def create(self, name: str) -> str:
        name = self._valid_name(name)
        with self._state_changed:
            self._wait_for_close()
            household_id = secrets.token_hex(8)
            if not valid_id(household_id):
                raise RuntimeError("household id generator failed")
            listed = {entry.id for entry in self._households.entries()}
            ensure_private_dirs(self.settings)
            while True:
                if household_id in listed:
                    household_id = secrets.token_hex(8)
                    if not valid_id(household_id):
                        raise RuntimeError("household id generator failed")
                    continue
                path = self.settings.households_dir / f"{household_id}.sqlite3"
                try:
                    descriptor: int | None = os.open(
                        path,
                        os.O_CREAT | os.O_EXCL | os.O_WRONLY,
                        0o600,
                    )
                except FileExistsError:
                    household_id = secrets.token_hex(8)
                    if not valid_id(household_id):
                        raise RuntimeError("household id generator failed") from None
                    continue
                break

            engine = None
            listed_household = False
            failure_type = None
            try:
                file_descriptor = descriptor
                descriptor = None
                os.close(file_descriptor)
                if os.name != "nt":
                    path.chmod(0o600)
                try:
                    engine = make_engine(path)
                    migrate(engine)
                    factory = session_factory(engine)
                    with factory() as session:
                        household = session.get(Household, 1)
                        if household is None:
                            raise RuntimeError("household migration did not create its row")
                        household.name = name
                        household.uid = household_id
                        session.commit()
                    engine.dispose()
                    engine = None
                    self._households.add(
                        HouseholdEntry(
                            id=household_id,
                            file=f"households/{household_id}.sqlite3",
                        )
                    )
                    listed_household = True
                    return household_id
                except Exception as error:
                    failure_type = type(error).__name__
            finally:
                if descriptor is not None:
                    try:
                        os.close(descriptor)
                    except Exception as error:
                        if failure_type is None:
                            failure_type = type(error).__name__
                if engine is not None:
                    try:
                        engine.dispose()
                    except Exception as error:
                        if failure_type is None:
                            failure_type = type(error).__name__
                if not listed_household:
                    try:
                        path.unlink(missing_ok=True)
                    except Exception as error:
                        if failure_type is None:
                            failure_type = type(error).__name__
            if failure_type is not None:
                logger.warning("Household creation failed: %s", failure_type)
                raise HouseholdUnavailable("Household is unavailable.") from None

    def open(self, household_id: str) -> OpenHousehold:
        if not valid_id(household_id):
            raise UnknownHousehold("Unknown household.")

        with self._state_changed:
            self._wait_for_close()
            entry = self._households.get(household_id)
            if entry is None:
                raise UnknownHousehold("Unknown household.")

            opened = self._open.get(household_id)
            write_lock = self._write_locks.setdefault(household_id, threading.Lock())
            path = self.settings.data_dir / entry.file
            try:
                file_identity = self._file_identity(path)
            except OSError as error:
                if opened is not None:
                    self._retire_cached(household_id, opened)
                logger.warning("Household unavailable: %s", type(error).__name__)
                raise HouseholdUnavailable("Household is unavailable.") from None
            if opened is not None:
                if opened._file_identity == file_identity:
                    return opened
                self._retire_cached(household_id, opened)

            engine = None
            try:
                engine = open_existing_engine(path)
                self._check_file_household_id(engine, household_id)
                migrate(engine)
                factory = session_factory(engine)
                with factory() as session:
                    household = session.get(Household, 1)
                    if household is None or household.uid != household_id:
                        raise HouseholdUnavailable("Household is unavailable.")
                if self._file_identity(path) != file_identity:
                    raise HouseholdUnavailable("Household is unavailable.")
                self._guard_household_id(engine, household_id)
                engine.dispose()
                opened = OpenHousehold(
                    id=household_id,
                    engine=engine,
                    factory=factory,
                    _file_identity=file_identity,
                    write_lock=write_lock,
                )
            except Exception as error:
                if engine is not None:
                    try:
                        engine.dispose()
                    except Exception as disposal_error:
                        logger.warning(
                            "Household disposal failed: %s",
                            type(disposal_error).__name__,
                        )
                logger.warning("Household unavailable: %s", type(error).__name__)
                raise HouseholdUnavailable("Household is unavailable.") from None

            self._open[household_id] = opened
            return opened

    def remove(self, household_id: str) -> None:
        if not valid_id(household_id):
            raise UnknownHousehold("Unknown household.")

        while True:
            with self._state_changed:
                self._wait_for_close()
                write_lock = self._write_locks.setdefault(household_id, threading.Lock())
                opened = self._open.get(household_id)
            if opened is None:
                if not write_lock.acquire(timeout=30):
                    raise HouseholdBusy("Household is busy.")
                try:
                    with self._state_changed:
                        self._wait_for_close()
                        if self._open.get(household_id) is not None:
                            continue
                        self._households.remove(household_id)
                        self._open.pop(household_id, None)
                        self._write_locks.pop(household_id, None)
                        return
                finally:
                    write_lock.release()
            try:
                with opened.writing(timeout=30):
                    with self._state_changed:
                        self._wait_for_close()
                        if self._open.get(household_id) is not opened:
                            continue
                        opened.engine.dispose()
                        self._households.remove(household_id)
                        self._open.pop(household_id)
                        self._write_locks.pop(household_id, None)
                        opened._retire()
                        return
            except HouseholdUnavailable:
                continue

    def ids(self) -> list[str]:
        with self._lock:
            return [entry.id for entry in self._households.entries()]

    def is_unlocked(self, household_id: str) -> bool:
        return True

    def close(self) -> None:
        with self._state_changed:
            while self._closing:
                self._state_changed.wait()
            self._closing = True
            opened = list(self._open.values())
            self._open.clear()

        error = None
        try:
            for household in opened:
                try:
                    with household.writing():
                        household._retire()
                        household.engine.dispose()
                except Exception as caught:
                    if error is None:
                        error = caught
        finally:
            with self._state_changed:
                self._closing = False
                self._state_changed.notify_all()
        if error is not None:
            raise error

    def _wait_for_close(self) -> None:
        if self._closing:
            raise HouseholdUnavailable("Household is unavailable.")

    def _retire_cached(self, household_id: str, opened: OpenHousehold) -> None:
        if self._open.get(household_id) is opened:
            self._open.pop(household_id)
        opened._retire()
        try:
            opened.engine.dispose()
        except Exception as error:
            logger.warning("Household disposal failed: %s", type(error).__name__)
            raise HouseholdUnavailable("Household is unavailable.") from None

    @staticmethod
    def _file_identity(path: Path) -> tuple[int, int]:
        info = path.stat()
        return info.st_dev, info.st_ino

    @staticmethod
    def _check_file_household_id(engine: Engine, household_id: str) -> None:
        with engine.connect() as conn:
            driver = conn.connection.driver_connection
            # Ruling 28 accepts SQLite's own hot-journal recovery here. Query-only mode blocks
            # Duckets writes; it is not a promise that SQLite cannot perform recovery writes.
            driver.execute("PRAGMA query_only=ON")
            try:
                row = conn.exec_driver_sql("SELECT uid FROM household WHERE id = 1").one_or_none()
                if row is None or row[0] != household_id:
                    raise HouseholdUnavailable("Household is unavailable.")
            finally:
                driver.execute("PRAGMA query_only=OFF")

    @staticmethod
    def _guard_household_id(engine: Engine, household_id: str) -> None:
        @event.listens_for(engine, "checkout")
        def check_household_id(dbapi_connection, _connection_record, _connection_proxy):
            cursor = dbapi_connection.cursor()
            failed = False
            try:
                row = cursor.execute("SELECT uid FROM household WHERE id = 1").fetchone()
            except Exception:
                failed = True
                row = None
            finally:
                cursor.close()
            if failed or row != (household_id,):
                raise HouseholdUnavailable("Household is unavailable.")

    @staticmethod
    def _valid_name(value: str) -> str:
        if not isinstance(value, str):
            raise ValueError("household name must be 1 to 100 characters")
        name = value.strip()
        if not 1 <= len(name) <= 100 or any(
            unicodedata.category(char) in {"Cc", "Cf"} for char in name
        ):
            raise ValueError("household name must be 1 to 100 characters")
        return name
