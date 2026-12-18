"""The install-wide list of household database files."""

from __future__ import annotations

import json
import logging
import os
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path

from duckets.settings import Settings

HOUSEHOLD_ID = re.compile(r"[0-9a-f]{16}")
_LIST_MESSAGE = "The household list can't be read."
logger = logging.getLogger("duckets")


def ensure_private_dirs(settings: Settings) -> None:
    settings.data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    settings.households_dir.mkdir(exist_ok=True, mode=0o700)


def valid_id(value: object) -> bool:
    return isinstance(value, str) and HOUSEHOLD_ID.fullmatch(value) is not None


@dataclass(frozen=True)
class HouseholdEntry:
    id: str
    file: str


class HouseholdListError(Exception):
    """The household list is not the supported version-1 document."""


class _DuplicateKey(ValueError):
    pass


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    value = {}
    for key, item in pairs:
        if key in value:
            raise _DuplicateKey
        value[key] = item
    return value


class HouseholdList:
    def __init__(self, settings: Settings):
        self.settings = settings

    def entries(self) -> list[HouseholdEntry]:
        try:
            raw = self.settings.list_path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return []
        except (OSError, UnicodeError):
            raw = None
        if raw is None:
            raise HouseholdListError(_LIST_MESSAGE) from None

        try:
            payload = json.loads(raw, object_pairs_hook=_unique_object)
        except (ValueError, RecursionError):
            payload = None
        if payload is None:
            raise HouseholdListError(_LIST_MESSAGE) from None

        return self._parse(payload)

    def get(self, household_id: str) -> HouseholdEntry | None:
        if not valid_id(household_id):
            raise ValueError("invalid household id")
        return next((entry for entry in self.entries() if entry.id == household_id), None)

    def add(self, entry: HouseholdEntry) -> None:
        self._check_entry(entry)
        entries = self.entries()
        if any(existing.id == entry.id for existing in entries):
            raise ValueError("household is already listed")
        self._write([*entries, entry])

    def remove(self, household_id: str) -> None:
        if not valid_id(household_id):
            raise ValueError("invalid household id")
        entries = self.entries()
        remaining = [entry for entry in entries if entry.id != household_id]
        if len(remaining) != len(entries):
            self._write(remaining)

    @staticmethod
    def _check_entry(entry: HouseholdEntry) -> None:
        if (
            not isinstance(entry, HouseholdEntry)
            or not valid_id(entry.id)
            or entry.file != f"households/{entry.id}.sqlite3"
        ):
            raise ValueError("invalid household entry")

    @staticmethod
    def _parse(payload: object) -> list[HouseholdEntry]:
        if (
            not isinstance(payload, dict)
            or set(payload) != {"version", "households"}
            or type(payload["version"]) is not int
            or payload["version"] != 1
            or not isinstance(payload["households"], list)
        ):
            raise HouseholdListError(_LIST_MESSAGE) from None

        entries = []
        seen = set()
        for value in payload["households"]:
            if (
                not isinstance(value, dict)
                or set(value) != {"id", "file"}
                or not isinstance(value["id"], str)
                or not isinstance(value["file"], str)
                or not valid_id(value["id"])
                or value["file"] != f"households/{value['id']}.sqlite3"
                or value["id"] in seen
            ):
                raise HouseholdListError(_LIST_MESSAGE) from None
            entry = HouseholdEntry(id=value["id"], file=value["file"])
            entries.append(entry)
            seen.add(entry.id)
        return entries

    def _write(self, entries: list[HouseholdEntry]) -> None:
        if not self.settings.list_path.exists():
            ensure_private_dirs(self.settings)
        fd, name = tempfile.mkstemp(dir=self.settings.data_dir)
        temporary = Path(name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(
                    {
                        "version": 1,
                        "households": [{"id": entry.id, "file": entry.file} for entry in entries],
                    },
                    stream,
                    separators=(",", ":"),
                )
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.settings.list_path)
            if os.name != "nt":
                try:
                    directory = os.open(self.settings.data_dir, os.O_RDONLY)
                    try:
                        os.fsync(directory)
                    finally:
                        os.close(directory)
                except OSError as error:
                    logger.warning(
                        "Household list directory sync failed: %s",
                        type(error).__name__,
                    )
        finally:
            temporary.unlink(missing_ok=True)
