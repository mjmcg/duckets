"""The ZIP a Full backup is: its name and manifest, and how one is written, read and listed.

Reading trusts nothing in the file: anyone who can write to the backup folder can put one there.
"""

from __future__ import annotations

import errno
import json
import logging
import os
import re
import shutil
import stat
import struct
import zipfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import BinaryIO

from duckets.households.store import _unique_object, valid_id
from duckets.settings import Settings

ACCOUNTS = "accounts"
_MANIFEST = "manifest.json"
_KEYS = {"format", "duckets", "made_at", "why", "households", "problems"}
_FORMAT = 1
_TIME = "%Y%m%dT%H%M%SZ"
_PIECE = 1024 * 1024
_MAX_MANIFEST_BYTES = 64 * 1024
_MAX_ENTRIES = 1000
_MAX_DIRECTORY_BYTES = _MAX_ENTRIES * 128  # Ours take at most 109 bytes an entry.
_END = struct.Struct("<4s4H2LH")
_END_64 = struct.Struct("<4sQ2H2L4Q")
_LOCATOR_64 = struct.Struct("<4sLQL")
logger = logging.getLogger("duckets")


class Why(StrEnum):
    DAILY = "daily"
    HAND = "hand"
    UPDATE = "update"
    RESTORE = "restore"
    DELETE = "delete"


_NAME = re.compile(rf"duckets-full-([0-9]{{8}}T[0-9]{{6}}Z)-({'|'.join(Why)})\.zip")


class UnreadableBackup(Exception):
    """The file isn't a whole backup that Duckets made."""


@dataclass(frozen=True)
class Manifest:
    """Not encrypted, so it holds ids, times and codes only."""

    made_at: datetime  # UTC, in whole seconds.
    why: Why
    duckets: str
    households: tuple[str, ...]
    problems: dict[str, str]  # What's left out: an id, or ACCOUNTS, to "damaged" or "missing".


@dataclass(frozen=True)
class Backup:
    path: Path
    made_at: datetime
    why: Why
    manifest: Manifest | None  # None: the file can't be read.

    @property
    def name(self) -> str:
        return self.path.name

    def good_for(self, id_: str) -> bool:
        """Whether it has a clean copy of this household, or of the accounts file."""
        if self.manifest is None or id_ in self.manifest.problems:
            return False
        return id_ == ACCOUNTS or id_ in self.manifest.households


def backup_name(made_at: datetime, why: Why) -> str:
    return f"duckets-full-{made_at.strftime(_TIME)}-{why}.zip"


def write_archive(folder: Path, manifest: Manifest, files: dict[str, Path]) -> Backup:
    """Write a backup under a temporary name, and give it its own once it reads back whole."""
    path = folder / backup_name(manifest.made_at, manifest.why)
    part = path.with_name(f"{path.name}.part")
    new_file = _new_file(part)
    try:
        with new_file as stream:
            with zipfile.ZipFile(stream, "w", zipfile.ZIP_STORED) as archive:
                archive.writestr(_entry(_MANIFEST, manifest), _manifest_bytes(manifest))
                for id_, file in files.items():
                    entry = _entry(_entry_name(id_), manifest)
                    entry.file_size = file.stat().st_size  # Past 2 GB it needs a longer header.
                    with file.open("rb") as source, archive.open(entry, "w") as target:
                        shutil.copyfileobj(source, target, _PIECE)
            stream.flush()
            os.fsync(stream.fileno())
        if _distrusting(_read, part, path.name, whole=True) != manifest:
            raise UnreadableBackup
        os.replace(part, path)
    except BaseException:
        with suppress(OSError):  # A full disk needs the room back now, not at the next backup.
            part.unlink()
        raise
    _sync_folder(folder)
    return Backup(path, manifest.made_at, manifest.why, manifest)


def read_backup(path: Path) -> Backup:
    """Check a backup's shape and read its manifest, not the databases in it.

    An `OSError` other than "not found" goes through: a share that drops out isn't a bad backup.
    """
    manifest = _distrusting(_read, path, path.name)
    return Backup(path, manifest.made_at, manifest.why, manifest)


def list_backups(settings: Settings) -> list[Backup]:
    """Every backup in the set folder and the default one, newest first by the time in its name."""
    folders = [settings.backup_folder, settings.default_backup_folder]
    with suppress(FileNotFoundError):
        # The same path first: `samefile` can't tell before the folder is made.
        if folders[0] == folders[1] or folders[0].samefile(folders[1]):
            folders.pop()
    backups = []
    for path in (path for folder in folders for path in backup_files(folder)):
        try:
            backups.append(read_backup(path))
        except UnreadableBackup:
            made_at, why = _name_parts(path.name)
            backups.append(Backup(path, made_at, why, None))
    return sorted(backups, key=lambda backup: (backup.made_at, backup.name), reverse=True)


def extract(backup: Backup, id_: str, target: Path) -> None:
    """Copy one database out to a new file. The backup is checked again: it may have changed."""
    new_file = _new_file(target)
    try:
        with new_file as stream:
            _distrusting(_extract, backup.path, id_, stream)
    except BaseException:
        with suppress(OSError):  # Part of a database must never pass for a whole one.
            target.unlink()
        raise


def backup_files(folder: Path) -> list[Path]:
    """The files in a folder with a backup's name, readable or not. Links don't count."""
    return _files_named(folder, "")


def backup_paths(settings: Settings, name: str) -> list[Path]:
    """Every backup of this name, the set folder's first. The name never becomes a path."""
    folders = (settings.backup_folder, settings.default_backup_folder)
    return [path for folder in folders for path in backup_files(folder) if path.name == name]


def find_backup(settings: Settings, name: str) -> Path | None:
    return next(iter(backup_paths(settings, name)), None)


def delete_leftovers(folder: Path) -> None:
    """Delete backups that a crash left half written."""
    with suppress(OSError):
        for path in _files_named(folder, ".part"):
            with suppress(OSError):
                path.unlink()


def _files_named(folder: Path, ending: str) -> list[Path]:
    try:
        with os.scandir(folder) as entries:
            return [
                Path(entry.path)
                for entry in entries
                if entry.name.endswith(ending)
                and _name_parts(entry.name.removesuffix(ending)) is not None
                and entry.is_file(follow_symlinks=False)
            ]
    except FileNotFoundError:
        return []


def _name_parts(name: str) -> tuple[datetime, Why] | None:
    match = _NAME.fullmatch(name)
    if match is None:
        return None
    try:
        made_at = datetime.strptime(match[1], _TIME).replace(tzinfo=UTC)
    except ValueError:  # Month 13, say.
        return None
    return made_at, Why(match[2])


def _entry_name(id_: str) -> str:
    return "install.sqlite3" if id_ == ACCOUNTS else f"households/{id_}.sqlite3"


def _entry(name: str, manifest: Manifest) -> zipfile.ZipInfo:
    return zipfile.ZipInfo(name, manifest.made_at.timetuple()[:6])


def _new_file(path: Path) -> BinaryIO:
    return open(path, "xb", opener=lambda name, flags: os.open(name, flags, 0o600))


def _manifest_bytes(manifest: Manifest) -> bytes:
    return json.dumps(
        {
            "format": _FORMAT,
            "duckets": manifest.duckets,
            "made_at": manifest.made_at.strftime(_TIME),
            "why": manifest.why,
            "households": manifest.households,
            "problems": manifest.problems,
        }
    ).encode()


def _sync_folder(folder: Path) -> None:
    if os.name == "nt":
        return
    try:
        descriptor = os.open(folder, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    except OSError as error:
        logger.warning("Backup folder sync failed: %s", type(error).__name__)


def _distrusting[**P, T](read: Callable[P, T], *args: P.args, **kwargs: P.kwargs) -> T:
    """Run one read of a file from outside: whatever goes wrong but the disk, it's no backup."""
    try:
        return read(*args, **kwargs)
    except FileNotFoundError:
        pass
    except OSError:
        raise
    except Exception:  # A crafted ZIP can raise nearly anything. Raised again below, on its own.
        pass
    raise UnreadableBackup


def _read(path: Path, name: str, *, whole: bool = False) -> Manifest:
    with _opened(path, name) as (archive, manifest):
        if whole and archive.testzip() is not None:
            raise UnreadableBackup
        return manifest


def _extract(path: Path, id_: str, stream: BinaryIO) -> None:
    with _opened(path, path.name) as (archive, _manifest):
        with archive.open(_entry_name(id_)) as source:
            shutil.copyfileobj(source, stream, _PIECE)


@contextmanager
def _opened(path: Path, name: str) -> Iterator[tuple[zipfile.ZipFile, Manifest]]:
    """Open a file as the backup `name`, once everything but the databases has been checked."""
    parts = _name_parts(name)
    if parts is None:
        raise UnreadableBackup
    with _open_regular_file(path) as file:
        size = _check_end(file)
        with zipfile.ZipFile(file) as archive:
            _check_entries(archive, size)
            manifest = _parse_manifest(archive.read(_MANIFEST), *parts)
            ids = {ACCOUNTS, *manifest.households}
            present = ids - manifest.problems.keys()
            if set(archive.namelist()) != {_MANIFEST, *map(_entry_name, present)}:
                raise UnreadableBackup
            yield archive, manifest


def _open_regular_file(path: Path) -> BinaryIO:
    """Look before opening it, and again after: the path could hold something else by then."""
    if not stat.S_ISREG(path.lstat().st_mode):
        raise UnreadableBackup
    # A link isn't followed, and a named pipe would otherwise wait forever.
    extra = getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        file = open(path, "rb", opener=lambda name, flags: os.open(name, flags | extra))
    except OSError as error:
        if error.errno == errno.ELOOP:  # A link.
            raise UnreadableBackup from None
        raise
    if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
        file.close()
        raise UnreadableBackup
    return file


def _check_end(file: BinaryIO) -> int:
    """Check the ZIP's end record and give the file's size.

    `zipfile` reads as many entries as that record says there are, before anyone can look.
    """
    size = file.seek(0, os.SEEK_END)
    longest = _END_64.size + _LOCATOR_64.size + _END.size
    file.seek(max(0, size - longest))
    tail = file.read(longest)
    end = tail[-_END.size :]
    signature, _disk, _start, _here, count, length, offset, comment = _END.unpack(end)
    if signature != b"PK\x05\x06" or comment or count > _MAX_ENTRIES:
        raise UnreadableBackup
    directory_end = size - _END.size
    locator = tail[-_LOCATOR_64.size - _END.size : -_END.size]
    if locator.startswith(b"PK\x06\x07"):
        # Past 2 GB, `zipfile` takes its numbers from a longer record that this one points at.
        directory_end = size - longest
        if _LOCATOR_64.unpack(locator)[2] != directory_end:
            raise UnreadableBackup
        signature, *_versions, count, length, offset = _END_64.unpack(tail[: _END_64.size])
        if signature != b"PK\x06\x06" or count > _MAX_ENTRIES:
            raise UnreadableBackup
    if length > _MAX_DIRECTORY_BYTES or offset + length != directory_end:
        raise UnreadableBackup
    return size


def _check_entries(archive: zipfile.ZipFile, size: int) -> None:
    entries = archive.infolist()
    if (
        len({entry.filename for entry in entries}) != len(entries)
        or any(
            entry.filename != entry.orig_filename
            or entry.compress_type != zipfile.ZIP_STORED
            or entry.flag_bits & 1  # ZIP's own encryption.
            or entry.compress_size != entry.file_size
            or not 0 <= entry.header_offset < size
            for entry in entries
        )
        # Entries that share the same bytes could fill the disk on the way out.
        or sum(entry.file_size for entry in entries) > size
        or archive.getinfo(_MANIFEST).file_size >= _MAX_MANIFEST_BYTES
    ):
        raise UnreadableBackup


def _parse_manifest(raw: bytes, made_at: datetime, why: Why) -> Manifest:
    """Read a manifest of exactly our shape, from the file whose name has this time and reason."""
    shape = json.loads(raw, object_pairs_hook=_unique_object)
    if (
        not isinstance(shape, dict)
        or set(shape) != _KEYS
        or type(shape["format"]) is not int
        or shape["format"] != _FORMAT
        or not isinstance(shape["duckets"], str)
        or shape["made_at"] != made_at.strftime(_TIME)
        or shape["why"] != why
        or not isinstance(shape["households"], list)
        or not all(valid_id(id_) for id_ in shape["households"])
        or len(set(shape["households"])) != len(shape["households"])
        or not isinstance(shape["problems"], dict)
        or not set(shape["problems"]) <= {ACCOUNTS, *shape["households"]}
        or not all(problem in ("damaged", "missing") for problem in shape["problems"].values())
    ):
        raise UnreadableBackup
    return Manifest(made_at, why, shape["duckets"], tuple(shape["households"]), shape["problems"])
