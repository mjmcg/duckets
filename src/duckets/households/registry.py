"""Open and lifecycle-manage each household's database."""

from __future__ import annotations

import errno
import logging
import os
import secrets
import stat
import threading
import unicodedata
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from weakref import WeakSet

from alembic.script import ScriptDirectory
from sqlalchemy import Engine, event, text
from sqlalchemy.orm import Session, sessionmaker

from duckets.db.engine import (
    alembic_config,
    make_engine,
    migrate,
    open_existing_engine,
    open_readonly_engine,
    session_factory,
)
from duckets.households.errors import (
    HouseholdBusy,
    HouseholdNameTaken,
    HouseholdUnavailable,
    ReadOnlyRegistry,
    UnknownHousehold,
)
from duckets.households.owner import OwnerLock
from duckets.households.store import (
    HouseholdEntry,
    HouseholdList,
    ensure_private_dirs,
    household_name_key,
    valid_id,
)
from duckets.models import Household
from duckets.settings import Settings

logger = logging.getLogger("duckets")


@dataclass
class OpenHousehold:
    id: str
    engine: Engine
    factory: sessionmaker[Session]
    _file_identity: tuple[int, int] = field(repr=False)
    write_lock: threading.Lock
    _retirement: threading.Event = field(repr=False)
    _read_only: bool = field(default=False, repr=False)

    @contextmanager
    def writing(self, timeout: float | None = None) -> Iterator[None]:
        """Run one writer gate; never call registry.close() inside this context."""
        if self._read_only:
            raise ReadOnlyRegistry()
        acquired = (
            self.write_lock.acquire()
            if timeout is None
            else self.write_lock.acquire(timeout=timeout)
        )
        if not acquired:
            raise HouseholdBusy("Household is busy.")
        try:
            if self._retirement.is_set():
                raise HouseholdUnavailable("Household is unavailable.")
            yield
        finally:
            self.write_lock.release()

    def _retire(self) -> None:
        self._retirement.set()


class HouseholdRegistry:
    def __init__(self, settings: Settings, *, read_only: bool = False):
        self.settings = settings
        self._households = HouseholdList(settings)
        self._lock = threading.Lock()
        self._admin_changes_lock = threading.Lock()
        self._state_changed = threading.Condition(self._lock)
        self._closing = False
        self._closed = False
        self._read_only = read_only
        self._gone: set[str] = set()
        self._open: dict[str, OpenHousehold] = {}
        self._write_locks: dict[str, threading.Lock] = {}
        self._reader_retirements: WeakSet[threading.Event] = WeakSet()
        self._owner: OwnerLock | None = None
        if not read_only:
            owner = OwnerLock.acquire(settings)
            try:
                self._check_households_dir()
                self._tighten_writer_folder_modes()
            except BaseException as error:
                try:
                    owner.release()
                except BaseException as release_error:
                    logger.warning(
                        "Owner lock cleanup failed: %s",
                        type(release_error).__name__,
                    )
                if isinstance(error, OSError):
                    raise _clean_os_error(error) from None
                raise
            self._owner = owner

    @contextmanager
    def changing_admins(self, timeout: float) -> Iterator[None]:
        if self._read_only:
            raise ReadOnlyRegistry()
        lock = self._admin_changes_lock
        if not lock.acquire(timeout=timeout):
            raise HouseholdBusy("Household is busy.")
        try:
            yield
        finally:
            lock.release()

    def create(
        self,
        name: str,
        *,
        creator: str = "",
        admins: Sequence[str] = (),
    ) -> str:
        try:
            return self._create(name, creator=creator, admins=admins)
        except OSError as error:
            failure_type = type(error).__name__
        logger.warning("Household creation failed: %s", failure_type)
        raise HouseholdUnavailable("Household is unavailable.") from None

    def _create(
        self,
        name: str,
        *,
        creator: str,
        admins: Sequence[str],
    ) -> str:
        with self._state_changed:
            self._wait_for_close()
            self._require_writable()
            name = self._valid_name(name)
            household_id = secrets.token_hex(8)
            if not valid_id(household_id):
                raise RuntimeError("household id generator failed")
            entries = self._households.entries()
            if any(household_name_key(entry.name) == household_name_key(name) for entry in entries):
                raise HouseholdNameTaken()
            listed = {entry.id for entry in entries}
            self._check_households_dir()
            ensure_private_dirs(self.settings)
            self._tighten_writer_folder_modes()
            while True:
                if household_id in listed or household_id in self._gone:
                    household_id = secrets.token_hex(8)
                    if not valid_id(household_id):
                        raise RuntimeError("household id generator failed")
                    continue
                path = self.settings.households_dir / f"{household_id}.sqlite3"
                self._check_database_path(path, allow_missing=True)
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
                        admin_ids = list(dict.fromkeys(admins)) or ([creator] if creator else [])
                        if not all(valid_id(user_id) for user_id in admin_ids):
                            raise ValueError("invalid Admin id")
                        now = datetime.now(UTC).isoformat(timespec="microseconds")
                        if admin_ids:
                            session.execute(
                                text(
                                    """
                                    INSERT INTO install_admin (user_id, added_at)
                                    VALUES (:user_id, :added_at)
                                    """
                                ),
                                [{"user_id": user_id, "added_at": now} for user_id in admin_ids],
                            )
                        session.commit()
                    engine.dispose()
                    engine = None
                    self._households.add(
                        HouseholdEntry(
                            id=household_id,
                            file=f"households/{household_id}.sqlite3",
                            name=name,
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
        with self._state_changed:
            self._wait_for_close()
            if not valid_id(household_id):
                raise UnknownHousehold("Unknown household.")
            entry = self._households.get(household_id)
            if entry is None:
                if not self._read_only:
                    opened = self._open.get(household_id)
                    if opened is not None:
                        self._retire_cached(household_id, opened)
                raise UnknownHousehold("Unknown household.")

            path = self.settings.data_dir / entry.file
            if self._read_only:
                return self._open_reader(path, household_id)
            if household_id in self._gone:
                raise HouseholdUnavailable("Household is unavailable.")

            opened = self._open.get(household_id)
            try:
                file_identity = self._file_identity(path)
            except OSError as error:
                if opened is not None and isinstance(error, FileNotFoundError):
                    self._retire_cached(household_id, opened)
                logger.warning("Household unavailable: %s", type(error).__name__)
                raise HouseholdUnavailable("Household is unavailable.") from None

            if opened is not None and opened._file_identity != file_identity:
                self._retire_cached(household_id, opened)
                raise HouseholdUnavailable("Household is unavailable.")
            try:
                self._check_database_path(path)
            except Exception as error:
                logger.warning("Household unavailable: %s", type(error).__name__)
                raise HouseholdUnavailable("Household is unavailable.") from None
            try:
                self._tighten_mode(path)
            except Exception as error:
                logger.warning("Household unavailable: %s", type(error).__name__)
                raise HouseholdUnavailable("Household is unavailable.") from None
            if opened is not None:
                return opened

            engine = None
            retirement = threading.Event()
            try:
                engine = open_existing_engine(path)
                self._check_file_household_id(engine, household_id)
                self._guard_household_id(
                    engine,
                    household_id,
                    path,
                    file_identity,
                    retirement,
                )
                migrate(engine)
                factory = session_factory(engine)
                with factory() as session:
                    household = session.get(Household, 1)
                    if household is None or household.uid != household_id:
                        raise HouseholdUnavailable("Household is unavailable.")
                if self._file_identity(path) != file_identity:
                    raise HouseholdUnavailable("Household is unavailable.")
                engine.dispose()
                opened = OpenHousehold(
                    id=household_id,
                    engine=engine,
                    factory=factory,
                    _file_identity=file_identity,
                    write_lock=self._write_locks.setdefault(
                        household_id,
                        threading.Lock(),
                    ),
                    _retirement=retirement,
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
        """Remove an id from the list; this is unavailable once shutdown starts."""
        with self._state_changed:
            self._wait_for_close()
            self._require_writable()
            if not valid_id(household_id):
                raise UnknownHousehold("Unknown household.")
            opened = self._open.get(household_id)
            if (
                self._households.get(household_id) is None
                and opened is None
                and household_id not in self._write_locks
                and household_id not in self._gone
            ):
                return
            write_lock = self._write_locks.setdefault(household_id, threading.Lock())

        if not write_lock.acquire(timeout=30):
            raise HouseholdBusy("Household is busy.")
        try:
            with self._state_changed:
                self._wait_for_close()
                opened = self._open.get(household_id)
                self._households.remove(household_id)
                if opened is not None:
                    self._open.pop(household_id, None)
                    opened._retire()
                self._write_locks.pop(household_id, None)
                if opened is not None:
                    try:
                        opened.engine.dispose()
                    except Exception as error:
                        logger.warning(
                            "Household disposal failed: %s",
                            type(error).__name__,
                        )
        finally:
            write_lock.release()

    def ids(self) -> list[str]:
        with self._state_changed:
            self._wait_for_close()
            return [entry.id for entry in self._households.entries()]

    def households(self) -> list[HouseholdEntry]:
        with self._state_changed:
            self._wait_for_close()
            return self._households.entries()

    def is_unlocked(self, household_id: str) -> bool:
        with self._state_changed:
            self._wait_for_close()
        return True

    def close(self) -> None:
        """Drain handles, then finish the registry; never call this from writing()."""
        with self._state_changed:
            while self._closing:
                self._state_changed.wait()
            if self._closed:
                return
            self._closing = True
            opened = list(self._open.values())
            self._open.clear()
            write_locks = list(self._write_locks.values())
            reader_retirements = list(self._reader_retirements)
            self._reader_retirements.clear()

        error: BaseException | None = None
        try:
            for household in opened:
                while True:
                    entered = False
                    try:
                        with household.writing():
                            entered = True
                            household._retire()
                            household.engine.dispose()
                    except HouseholdUnavailable as caught:
                        if error is None:
                            error = caught
                        break
                    except BaseException as caught:
                        if error is None:
                            error = caught
                        if entered:
                            break
                    else:
                        break
            for write_lock in write_locks:
                while True:
                    try:
                        write_lock.acquire()
                    except BaseException as caught:
                        if error is None:
                            error = caught
                    else:
                        try:
                            write_lock.release()
                        except BaseException as caught:
                            if error is None:
                                error = caught
                        break
        finally:
            for retirement in reader_retirements:
                retirement.set()
            if self._owner is not None:
                try:
                    self._owner.release()
                except BaseException as caught:
                    if error is None:
                        error = caught
            with self._state_changed:
                self._closing = False
                self._closed = True
                self._state_changed.notify_all()
        if error is not None:
            raise error

    def _open_reader(self, path: Path, household_id: str) -> OpenHousehold:
        """Open a fresh reader; another registry's removal is noticed by the next open."""
        engine = None
        retirement = threading.Event()
        try:
            file_identity = self._file_identity(path)
            self._check_database_path(path)
            self._warn_if_wide_modes(
                self.settings.data_dir,
                self.settings.households_dir,
                path,
            )
            engine = open_readonly_engine(path)
            self._check_file_household_id(engine, household_id)
            expected_revision = self._current_revision()
            self._guard_household_id(
                engine,
                household_id,
                path,
                file_identity,
                retirement,
                expected_revision,
            )
            self._check_current_revision(engine, expected_revision)
            factory = session_factory(engine)
            with factory() as session:
                household = session.get(Household, 1)
                if household is None or household.uid != household_id:
                    raise HouseholdUnavailable("Household is unavailable.")
            if self._file_identity(path) != file_identity:
                raise HouseholdUnavailable("Household is unavailable.")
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

        opened = OpenHousehold(
            id=household_id,
            engine=engine,
            factory=factory,
            _file_identity=file_identity,
            write_lock=threading.Lock(),
            _retirement=retirement,
            _read_only=True,
        )
        self._reader_retirements.add(retirement)
        return opened

    def _wait_for_close(self) -> None:
        if self._closing or self._closed:
            raise HouseholdUnavailable("Household is unavailable.")

    def _require_writable(self) -> None:
        if self._read_only:
            raise ReadOnlyRegistry()

    def _retire_cached(self, household_id: str, opened: OpenHousehold) -> None:
        self._gone.add(household_id)
        if self._open.get(household_id) is opened:
            self._open.pop(household_id)
        opened._retire()
        try:
            opened.engine.dispose()
        except Exception as error:
            logger.warning("Household disposal failed: %s", type(error).__name__)

    def _check_households_dir(self) -> None:
        try:
            info = self.settings.households_dir.lstat()
        except FileNotFoundError:
            return
        reparse_attributes = getattr(info, "st_file_attributes", 0)
        if stat.S_ISLNK(info.st_mode) or reparse_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise HouseholdUnavailable("Household is unavailable.")

    def _check_database_path(self, path: Path, *, allow_missing: bool = False) -> None:
        self._check_households_dir()
        try:
            info = path.lstat()
        except FileNotFoundError:
            if not allow_missing:
                raise HouseholdUnavailable("Household is unavailable.") from None
        else:
            reparse_attributes = getattr(info, "st_file_attributes", 0)
            if stat.S_ISLNK(info.st_mode) or (
                reparse_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
            ):
                raise HouseholdUnavailable("Household is unavailable.")
        try:
            households_dir = self.settings.households_dir.resolve()
            database = path.resolve()
        except (OSError, RuntimeError):
            raise HouseholdUnavailable("Household is unavailable.") from None
        if database.parent != households_dir:
            raise HouseholdUnavailable("Household is unavailable.")

    def _tighten_writer_folder_modes(self) -> None:
        if os.name == "nt":
            return
        self._tighten_mode(self.settings.data_dir)
        self._tighten_mode(self.settings.households_dir)
        self._tighten_mode(self.settings.data_dir / "duckets.lock")

    @staticmethod
    def _tighten_mode(path: Path) -> None:
        if os.name == "nt":
            return
        try:
            current = stat.S_IMODE(path.stat().st_mode)
        except FileNotFoundError:
            return
        tightened = current & ~0o077
        if tightened != current:
            os.chmod(path, tightened)

    @staticmethod
    def _warn_if_wide_modes(*paths: Path) -> None:
        if os.name == "nt":
            return
        if any(stat.S_IMODE(path.stat().st_mode) & 0o077 for path in paths):
            logger.warning("Household folder or file permissions are wider than owner-only.")

    @staticmethod
    def _current_revision() -> str:
        directory = ScriptDirectory.from_config(alembic_config())
        head = directory.get_current_head()
        if head is None:
            raise HouseholdUnavailable("Household is unavailable.")
        return head

    @staticmethod
    def _check_current_revision(engine: Engine, expected: str) -> None:
        with engine.connect() as connection:
            revisions = [
                row[0]
                for row in connection.exec_driver_sql(
                    "SELECT version_num FROM alembic_version"
                ).all()
            ]
        if revisions != [expected]:
            raise HouseholdUnavailable("Household is unavailable.")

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
    def _guard_household_id(
        engine: Engine,
        household_id: str,
        path: Path,
        file_identity: tuple[int, int],
        retirement: threading.Event,
        expected_revision: str | None = None,
    ) -> None:
        @event.listens_for(engine, "checkout")
        def check_household_id(dbapi_connection, _connection_record, _connection_proxy):
            cursor = dbapi_connection.cursor()
            failed = False
            revision_rows = None
            try:
                if retirement.is_set() or HouseholdRegistry._file_identity(path) != file_identity:
                    raise HouseholdUnavailable("Household is unavailable.")
                row = cursor.execute("SELECT uid FROM household WHERE id = 1").fetchone()
                revision_rows = (
                    cursor.execute("SELECT version_num FROM alembic_version").fetchall()
                    if expected_revision is not None
                    else None
                )
            except Exception:
                failed = True
                row = None
            finally:
                cursor.close()
            if (
                failed
                or row != (household_id,)
                or (expected_revision is not None and revision_rows != [(expected_revision,)])
            ):
                raise HouseholdUnavailable("Household is unavailable.")

    @staticmethod
    def _valid_name(value: str) -> str:
        if not isinstance(value, str):
            raise ValueError("household name must be 1 to 100 characters")
        name = value.strip()
        if not 1 <= len(name) <= 100 or any(
            unicodedata.category(char) in {"Cc", "Cf", "Cs"} for char in name
        ):
            raise ValueError("household name must be 1 to 100 characters")
        return name


def _clean_os_error(error: OSError) -> OSError:
    number = error.errno if error.errno is not None else errno.EIO
    return OSError(number, os.strerror(number))
