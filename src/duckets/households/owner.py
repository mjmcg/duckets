"""Own one Duckets data folder and identify folders managed by sync tools."""

from __future__ import annotations

import errno
import logging
import os
import sys
from pathlib import Path

from duckets.settings import Settings

if os.name == "nt":
    import msvcrt
else:
    import fcntl

_BUSY_MESSAGE = "Duckets is already running on this data folder."
logger = logging.getLogger("duckets")


class DataFolderBusy(Exception):
    """Another Duckets process owns this data folder."""

    def __init__(self) -> None:
        super().__init__(_BUSY_MESSAGE)


class OwnerLock:
    """An operating-system lock held for the life of one data-folder owner."""

    def __init__(self, descriptor: int, process_id: int) -> None:
        self._descriptor: int | None = descriptor
        self._process_id = process_id

    @classmethod
    def acquire(cls, settings: Settings) -> OwnerLock:
        try:
            settings.data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            flags = os.O_RDWR | os.O_CREAT
            if os.name != "nt":
                flags |= getattr(os, "O_NOFOLLOW", 0)
            descriptor = os.open(settings.data_dir / "duckets.lock", flags, 0o600)
        except OSError as error:
            raise _clean_os_error(error) from None

        lock_taken = False
        try:
            if os.name == "nt":
                try:
                    os.lseek(descriptor, 0, os.SEEK_SET)
                except OSError as error:
                    raise _clean_os_error(error) from None
                lock_taken = True
                try:
                    msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)
                except OSError as error:
                    if error.errno in _windows_lock_busy_errors():
                        lock_taken = False
                        raise DataFolderBusy() from None
                    raise _clean_os_error(error) from None
            else:
                lock_taken = True
                try:
                    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    lock_taken = False
                    raise DataFolderBusy() from None
                except OSError as error:
                    raise _clean_os_error(error) from None
            return cls(descriptor, os.getpid())
        except BaseException:
            try:
                _close_acquired_descriptor(descriptor, lock_taken=lock_taken)
            except BaseException as error:
                logger.warning("Owner lock cleanup failed: %s", type(error).__name__)
            raise

    def release(self) -> None:
        descriptor = self._descriptor
        if descriptor is None:
            return
        self._descriptor = None

        error: BaseException | None = None
        try:
            if os.getpid() == self._process_id:
                if os.name == "nt":
                    os.lseek(descriptor, 0, os.SEEK_SET)
                    msvcrt.locking(descriptor, msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(descriptor, fcntl.LOCK_UN)
        except BaseException as caught:
            error = caught
        finally:
            try:
                os.close(descriptor)
            except BaseException as caught:
                if error is None:
                    error = caught
        if error is not None:
            raise error


def _close_acquired_descriptor(descriptor: int, *, lock_taken: bool) -> None:
    error: BaseException | None = None
    if lock_taken:
        try:
            if os.name == "nt":
                os.lseek(descriptor, 0, os.SEEK_SET)
                msvcrt.locking(descriptor, msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(descriptor, fcntl.LOCK_UN)
        except BaseException as caught:
            error = caught
    try:
        os.close(descriptor)
    except BaseException as caught:
        if error is None:
            error = caught
    if error is not None:
        raise error


def synced_folder(path: Path, home: Path | None = None) -> str | None:
    """Name a known sync tool that contains path, without returning the path."""
    resolved_path = Path(path).resolve()
    resolved_home = (Path.home() if home is None else Path(home)).resolve()
    relative = _relative_parts(resolved_path, resolved_home)

    if relative is not None:
        if _starts_with(resolved_path, resolved_home / "Library" / "Mobile Documents"):
            return "iCloud Drive"
        if _starts_with(resolved_path, resolved_home / "Library" / "CloudStorage"):
            return "a cloud storage folder"
        first = relative[0] if relative else ""
        if _same_part(first, "Dropbox"):
            return "Dropbox"
        one_drive = first.casefold()
        if one_drive == "onedrive" or one_drive.startswith("onedrive - "):
            return "OneDrive"
        if _same_part(first, "Google Drive") or _same_part(first, "My Drive"):
            return "Google Drive"
        if sys.platform == "darwin" and (
            _starts_with(resolved_path, resolved_home / "Desktop")
            or _starts_with(resolved_path, resolved_home / "Documents")
        ):
            return "iCloud Desktop and Documents"

    for ancestor in _marker_ancestors(resolved_path, resolved_home):
        if _entry_exists(ancestor / ".stfolder"):
            return "Syncthing"
        if _entry_exists(ancestor / ".dropbox"):
            return "Dropbox"
    return None


def _clean_os_error(error: OSError) -> OSError:
    number = error.errno if error.errno is not None else errno.EIO
    return OSError(number, os.strerror(number))


def _windows_lock_busy_errors() -> set[int]:
    values = {errno.EACCES}
    for name in ("EDEADLOCK", "EDEADLK"):
        value = getattr(errno, name, None)
        if isinstance(value, int):
            values.add(value)
    return values


def _normal_part(value: str) -> str:
    if os.name == "nt" or sys.platform == "darwin":
        return value.casefold()
    return value


def _same_part(left: str, right: str) -> bool:
    return _normal_part(left) == _normal_part(right)


def _relative_parts(path: Path, parent: Path) -> tuple[str, ...] | None:
    path_parts = tuple(_normal_part(part) for part in path.parts)
    parent_parts = tuple(_normal_part(part) for part in parent.parts)
    if len(path_parts) < len(parent_parts) or path_parts[: len(parent_parts)] != parent_parts:
        return None
    return path.parts[len(parent_parts) :]


def _starts_with(path: Path, parent: Path) -> bool:
    return _relative_parts(path, parent) is not None


def _marker_ancestors(path: Path, home: Path) -> tuple[Path, ...]:
    stop = home if _relative_parts(path, home) is not None else None
    ancestors = []
    for ancestor in (path, *path.parents):
        if stop is not None and _relative_parts(ancestor, stop) == ():
            break
        if ancestor.parent == ancestor:
            break
        ancestors.append(ancestor)
    return tuple(ancestors)


def _entry_exists(path: Path) -> bool:
    try:
        return path.exists()
    except OSError as error:
        logger.warning("Sync-folder marker check failed: %s", type(error).__name__)
        return False
