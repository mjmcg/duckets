"""The server key: the one secret every database's own key is worked out from.

Duckets reads it from a file it never makes, changes or copies.
"""

from __future__ import annotations

import base64
import os
import stat
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path

from cryptography.hazmat.primitives.hashes import SHA256
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from sqlcipher3 import dbapi2 as sqlcipher

from duckets.db.engine import connect_encrypted
from duckets.settings import Settings, _work_tree_root

_KEY_BYTES = 32
_MAX_FILE_BYTES = 1024
_PLAIN_HEADER = b"SQLite format 3\x00"

_NOT_SET = (
    "Duckets needs a server key. The README says how to make one; then set DUCKETS_KEY_FILE "
    "to its file."
)
_UNREADABLE = "The server key file can't be read (DUCKETS_KEY_FILE)."
_INVALID = "The server key file doesn't hold a valid key."
_INSIDE = (
    "The server key file is inside the data folder, the backup folder or Duckets' own source "
    "folder. Keep it somewhere else, so a copy of any of them never includes the key."
)
_PLAIN = (
    "This data folder was made before Duckets encrypted its files. Start with a new data folder."
)
_WRONG_KEY = (
    "The server key doesn't open the accounts file. Either it isn't the key this data was made "
    "with, or the file is damaged."
)
_CANNOT_OPEN = "The accounts file can't be opened right now. Try again."


class ServerKeyError(Exception):
    """Duckets can't start with this server key. The message is fixed text, with no path."""


@dataclass(frozen=True)
class ServerKey:
    _secret: bytes = field(repr=False)

    # These labels can never change: existing files would stop opening.
    def for_household(self, household_id: str) -> bytes:
        return self._derive(b"duckets/v1/household/" + household_id.encode("ascii"))

    def for_accounts(self) -> bytes:
        return self._derive(b"duckets/v1/accounts")

    def _derive(self, info: bytes) -> bytes:
        return HKDF(algorithm=SHA256(), length=_KEY_BYTES, salt=None, info=info).derive(
            self._secret
        )


def load_server_key(settings: Settings) -> ServerKey:
    """Read the server key and check it opens this install, or raise ServerKeyError.

    Nothing is created or changed. Each error is raised outside its `except` block, so the
    first error, which may hold a path or a key, isn't kept in `__context__`.
    """
    if settings.key_file is None:
        raise ServerKeyError(_NOT_SET)
    key = ServerKey(_read_secret(settings.key_file, settings.data_dir, settings.backup_folder))
    problem = _accounts_file_problem(settings.install_db_path, key)
    if problem is not None:
        raise ServerKeyError(problem)
    return key


def _read_secret(key_file: Path, data_dir: Path, backup_folder: Path) -> bytes:
    contents = None
    inside = False
    with suppress(OSError, RuntimeError, ValueError):
        key_file = key_file.expanduser()
        path = key_file.resolve(strict=True)
        given = Path(os.path.abspath(key_file))  # To compare only: tidied, it can lead elsewhere.
        # O_NONBLOCK: opening a named pipe would otherwise wait forever.
        descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
        try:
            if stat.S_ISREG(os.fstat(descriptor).st_mode):
                inside = (
                    _is_inside(path, data_dir)
                    or _is_inside(path, _work_tree_root())
                    # As text: starting must never wait for a backup folder that's asleep.
                    or given.is_relative_to(backup_folder)
                    or path.is_relative_to(backup_folder)
                )
                contents = os.read(descriptor, _MAX_FILE_BYTES + 1)  # One more shows it's too long.
        finally:
            os.close(descriptor)
    if contents is None:
        raise ServerKeyError(_UNREADABLE)
    if inside:
        raise ServerKeyError(_INSIDE)

    secret = b""
    with suppress(ValueError):
        secret = base64.b64decode(contents.strip(), validate=True)
    if len(contents) > _MAX_FILE_BYTES or len(secret) != _KEY_BYTES:
        raise ServerKeyError(_INVALID)
    return secret


def _is_inside(path: Path, folder: Path | None) -> bool:
    if folder is None or not folder.exists():
        return False
    return any(parent.samefile(folder) for parent in path.parents)


def _accounts_file_problem(path: Path, key: ServerKey) -> str | None:
    try:
        # A link or a folder is never Duckets' own file, and a named pipe would never open.
        if not stat.S_ISREG(path.lstat().st_mode):
            return _CANNOT_OPEN
        with path.open("rb") as file:
            header = file.read(len(_PLAIN_HEADER))
    except FileNotFoundError:
        return None
    except OSError:
        return _CANNOT_OPEN
    if not header:
        return None
    if header == _PLAIN_HEADER:
        return _PLAIN

    connection = None
    try:
        # Read/write, because read-only can't recover the file after a crash.
        connection = connect_encrypted(
            f"{path.absolute().as_uri()}?mode=rw", key.for_accounts(), uri=True
        )
        connection.execute("SELECT count(*) FROM sqlite_master").fetchone()
    except sqlcipher.OperationalError:
        return _CANNOT_OPEN
    except sqlcipher.DatabaseError:
        return _WRONG_KEY
    finally:
        if connection is not None:
            connection.close()
    return None
