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

from sqlalchemy import Engine, event
from sqlalchemy.orm import Session, sessionmaker

from duckets.db.engine import make_engine, migrate, open_existing_engine, session_factory
from duckets.households.store import HouseholdEntry, HouseholdList, valid_id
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
    write_lock: threading.Lock = field(default_factory=threading.Lock)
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

    def create(self, name: str) -> str:
        name = self._valid_name(name)
        with self._state_changed:
            self._wait_for_close()
            listed = {entry.id for entry in self._households.entries()}
            while True:
                household_id = secrets.token_hex(8)
                if not valid_id(household_id):
                    raise RuntimeError("household id generator failed")
                if household_id in listed:
                    continue
                path = self.settings.households_dir / f"{household_id}.sqlite3"
                self.settings.households_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
                try:
                    descriptor: int | None = os.open(
                        path,
                        os.O_CREAT | os.O_EXCL | os.O_WRONLY,
                        0o600,
                    )
                except FileExistsError:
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
                    os.close(descriptor)
                if engine is not None:
                    engine.dispose()
                if not listed_household:
                    path.unlink(missing_ok=True)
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
            if opened is not None:
                return opened

            engine = None
            try:
                engine = open_existing_engine(self.settings.data_dir / entry.file)
                migrate(engine)
                factory = session_factory(engine)
                with factory() as session:
                    household = session.get(Household, 1)
                    if household is None or household.uid != household_id:
                        raise HouseholdUnavailable("Household is unavailable.")
                self._guard_household_id(engine, household_id)
                engine.dispose()
                opened = OpenHousehold(
                    id=household_id,
                    engine=engine,
                    factory=factory,
                )
            except Exception as error:
                if engine is not None:
                    engine.dispose()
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
                opened = self._open.get(household_id)
                if opened is None:
                    self._households.remove(household_id)
                    return
            try:
                with opened.writing(timeout=30):
                    with self._state_changed:
                        if self._open.get(household_id) is not opened:
                            continue
                        opened.engine.dispose()
                        self._households.remove(household_id)
                        self._open.pop(household_id)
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
        while self._closing:
            self._state_changed.wait()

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
