"""Open and lifecycle-manage each household's database."""

from __future__ import annotations

import errno
import logging
import os
import secrets
import shutil
import stat
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext, suppress
from dataclasses import dataclass, field
from pathlib import Path
from weakref import WeakSet

from alembic.script import ScriptDirectory
from sqlalchemy import Engine, event
from sqlalchemy.orm import Session, sessionmaker

from duckets.db.engine import (
    MIGRATIONS,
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
    MaintenanceBusy,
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
    valid_name,
)
from duckets.keys import ServerKey, load_server_key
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
    _replaced: bool = field(default=False, repr=False)  # By a restore: opening it again works.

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
            if self._replaced:
                raise HouseholdBusy("Household is busy.")
            if self._retirement.is_set():
                raise HouseholdUnavailable("Household is unavailable.")
            yield
        finally:
            self.write_lock.release()

    def _retire(self) -> None:
        self._retirement.set()


class HouseholdRegistry:
    """Every household's database, and the locks around them.

    Locks are always taken in this order: `maintaining`, `changing_admins`, a household's own
    (`holding` or `writing`), then the registry's.
    """

    # `duckets.backups` imports this package, so import from it inside functions only.

    def __init__(self, settings: Settings, *, read_only: bool = False):
        self._key = load_server_key(settings)  # First: a refused key must change nothing.
        self.settings = settings
        self._households = HouseholdList(settings)
        self._maintenance_lock = threading.Lock()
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
            from duckets.backups.update import back_up_before_update

            owner = OwnerLock.acquire(settings)
            try:
                self._check_households_dir()
                self._tighten_writer_folder_modes()
                # Every way in makes a registry first.
                self._backed_up = back_up_before_update(settings, self._key)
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

    @property
    def server_key(self) -> ServerKey:
        return self._key

    @contextmanager
    def maintaining(self, timeout: float = 30) -> Iterator[None]:
        """Run one backup, check, restore or delete at a time. It makes its own working folder.

        Never call registry.close() inside this context: it waits for it to end.
        """
        self._require_writable()
        if not self._maintenance_lock.acquire(timeout=timeout):
            raise MaintenanceBusy("Duckets is busy.")
        try:
            with self._state_changed:
                self._wait_for_close()
            self._remove_work_dir()
            yield
        finally:
            self._maintenance_lock.release()

    @contextmanager
    def holding(self, household_id: str, timeout: float = 30) -> Iterator[None]:
        """Keep every writer out of a household, open or not, even one that can't be opened."""
        self._require_writable()
        if not valid_id(household_id):
            raise UnknownHousehold("Unknown household.")
        deadline = time.monotonic() + timeout
        while True:
            with self._state_changed:
                self._wait_for_close()
                write_lock = self._write_locks.setdefault(household_id, threading.Lock())
            if not write_lock.acquire(timeout=max(0, deadline - time.monotonic())):
                raise HouseholdBusy("Household is busy.")
            try:
                with self._state_changed:
                    self._wait_for_close()
                    # remove() drops a household's lock, and the next caller then makes a new one.
                    current = self._write_locks.get(household_id) is write_lock
                if current:
                    yield
                    return
            finally:
                write_lock.release()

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

    def create(self, name: str, fill: Callable[[Session], object] | None = None) -> str:
        """Make a household, fill it, then list it.

        `fill` gets the new household's session before its one commit. It must never call this
        registry, whose lock is held meanwhile.
        """
        try:
            return self._create(name, fill)
        except OSError as error:
            failure_type = type(error).__name__
        logger.warning("Household creation failed: %s", failure_type)
        raise HouseholdUnavailable("Household is unavailable.") from None

    def _create(self, name: str, fill: Callable[[Session], object] | None) -> str:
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
            is_listed = None
            failure_type = None
            try:
                file_descriptor = descriptor
                descriptor = None
                os.close(file_descriptor)
                if os.name != "nt":
                    path.chmod(0o600)
                try:
                    engine = make_engine(path, self._key.for_household(household_id))
                    migrate(engine)
                    factory = session_factory(engine)
                    with factory() as session:
                        household = session.get(Household, 1)
                        if household is None:
                            raise RuntimeError("household migration did not create its row")
                        household.name = name
                        household.uid = household_id
                        if fill is not None:
                            fill(session)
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
                    is_listed = True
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
                # Not set, it may still be listed: a Ctrl-C can come right after the list's write.
                # So ask the list, and keep the file if it can't be read.
                if is_listed is None:
                    with suppress(Exception):
                        listed_ids = {entry.id for entry in self._households.entries()}
                        is_listed = household_id in listed_ids
                        if not is_listed:
                            path.unlink(missing_ok=True)
            if failure_type is None or is_listed:
                return household_id
            logger.warning("Household creation failed: %s", failure_type)
            raise HouseholdUnavailable("Household is unavailable.") from None

    def rename(self, household_id: str, name: str, save: Callable[[str], object]) -> str:
        """Name a household: inside it, which is `save`'s, then in the list. Gives the name.

        The caller is its writer, and commits what `save` did only after this: an error means the
        list is as it was. `save` must never call this registry, whose lock is held meanwhile.
        """
        try:
            with self._state_changed:
                self._wait_for_close()
                self._require_writable()
                name = self._valid_name(name)
                others = {entry.id: entry.name for entry in self._households.entries()}
                if others.pop(household_id, None) is None:
                    raise UnknownHousehold("Unknown household.")
                if household_name_key(name) in map(household_name_key, others.values()):
                    raise HouseholdNameTaken()
                save(name)
                self._households.rename(household_id, name)
                return name
        except OSError as error:
            failure_type = type(error).__name__
        logger.warning("Household rename failed: %s", failure_type)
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
                engine = open_existing_engine(path, self._key.for_household(household_id))
                self._check_file_household_id(engine, household_id)
                self._guard_household_id(
                    engine,
                    household_id,
                    path,
                    file_identity,
                    retirement,
                )
                self._check_backed_up(path, household_id)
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

    def remove(self, household_id: str) -> bool:
        """Take a household off the list and delete its file. Gives whether the file is gone.

        The caller is in `holding`. An error means nothing has changed: once it's off the list, a
        failure is only logged. One that isn't listed, or has no file, isn't an error.
        """
        with self._state_changed:
            self._wait_for_close()
            self._require_writable()
            if not valid_id(household_id):
                raise UnknownHousehold("Unknown household.")
            self._households.remove(household_id)
            self._gone.add(household_id)  # Opened or not, `create` mustn't use its id again.
            self._write_locks.pop(household_id, None)
            opened = self._open.get(household_id)
            if opened is not None:
                self._retire_cached(household_id, opened)
            path = self.settings.households_dir / f"{household_id}.sqlite3"
            try:
                self._check_households_dir()  # So nothing is deleted through a link.
                path.with_name(f"{path.name}-journal").unlink(missing_ok=True)
                path.unlink(missing_ok=True)
                return True
            except Exception as error:
                logger.warning("Household file not deleted: %s", type(error).__name__)
                return False

    def replace_file(self, household_id: str, prepared: Path, name: str) -> None:
        """Swap a household's file for `prepared`, and list it as `name` if it isn't listed.

        The caller is in `holding`, and opens the household after. An error means the old file is
        still in place: once it's replaced, a failure is only logged, and `open` shows it.
        """
        with self._state_changed:
            self._wait_for_close()
            self._require_writable()
            entry = HouseholdEntry(household_id, f"households/{household_id}.sqlite3", name)
            entries = self._households.entries()
            listed = any(existing.id == household_id for existing in entries)
            if not listed:
                self._households._check_entry(entry)
                key = household_name_key(name)
                if any(household_name_key(existing.name) == key for existing in entries):
                    raise HouseholdNameTaken()
            self._check_households_dir()
            ensure_private_dirs(self.settings)
            path = self.settings.data_dir / entry.file
            self._check_database_path(path, allow_missing=True)
            with prepared.open("rb+") as file:  # All of it is on the disk before it's in place.
                os.fsync(file.fileno())

            opened = self._open.pop(household_id, None)
            if opened is not None:
                opened._replaced = True
                opened._retire()
                try:
                    opened.engine.dispose()
                except Exception as error:
                    logger.warning("Household disposal failed: %s", type(error).__name__)
            # SQLite would play the old file's journal into the new one.
            path.with_name(f"{path.name}-journal").unlink(missing_ok=True)
            os.replace(prepared, path)

            self._gone.discard(household_id)
            if os.name != "nt":
                try:
                    folder = os.open(path.parent, os.O_RDONLY)
                    try:
                        os.fsync(folder)
                    finally:
                        os.close(folder)
                except OSError as error:
                    logger.warning("Household folder sync failed: %s", type(error).__name__)
            if not listed:
                try:
                    self._households.add(entry)
                except Exception as error:
                    logger.warning("Restored household not listed: %s", type(error).__name__)

    def ids(self) -> list[str]:
        with self._state_changed:
            self._wait_for_close()
            return [entry.id for entry in self._households.entries()]

    def households(self) -> list[HouseholdEntry]:
        with self._state_changed:
            self._wait_for_close()
            return self._households.entries()

    def close(self) -> None:
        """Drain handles, then finish the registry.

        Never call this from writing(), holding() or maintaining().
        """
        # First, so a backup under way can still open and hold households until it's done.
        with nullcontext() if self._read_only else self._maintenance_lock:
            self._close()

    def _close(self) -> None:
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
                    except (HouseholdBusy, HouseholdUnavailable) as caught:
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
            engine = open_readonly_engine(path, self._key.for_household(household_id))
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

    def _remove_work_dir(self) -> None:
        """Whatever is in it was left by a crash: everyone who uses it is in `maintaining`."""
        try:
            with suppress(FileNotFoundError):
                shutil.rmtree(self.settings.work_dir)  # It refuses a link: only our own files go.
            return
        except OSError as error:
            failure_type = type(error).__name__
        logger.warning("Working folder unavailable: %s", failure_type)
        raise HouseholdUnavailable("Household is unavailable.")

    def _check_backed_up(self, path: Path, household_id: str) -> None:
        """Refuse to update a household that couldn't be read at the start, so has no backup."""
        from duckets.backups.databases import DatabaseVersion, database_version

        if household_id in self._backed_up:
            return
        version = database_version(path, self._key.for_household(household_id), MIGRATIONS)
        if version is DatabaseVersion.OLDER:
            logger.warning(
                "Household not updated: it has no backup from before the update. "
                "Restart Duckets to make one."
            )
            raise HouseholdUnavailable("Household is unavailable.")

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
        name = value.strip() if isinstance(value, str) else value
        if not valid_name(name):
            raise ValueError("household name must be 1 to 100 characters")
        return name


def _clean_os_error(error: OSError) -> OSError:
    number = error.errno if error.errno is not None else errno.EIO
    return OSError(number, os.strerror(number))
