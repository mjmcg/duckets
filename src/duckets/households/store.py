"""The install-wide list of household database files."""

from __future__ import annotations

import json
import logging
import os
import re
import tempfile
import unicodedata
from dataclasses import dataclass, replace
from pathlib import Path

from duckets.settings import Settings

HOUSEHOLD_ID = re.compile(r"[0-9a-f]{16}")
# Line and paragraph separators, and characters that draw nothing or only a blank.
HIDDEN = re.compile(
    "[\u2028\u2029\u034f\u115f\u1160\u17b4\u17b5\u2065\u2800\u3164\uffa0\ufff0-\ufff8"
    "\U000e0000-\U000e00ff\U000e01f0-\U000e0fff]"
)
# They pick how the character before them is drawn, as in an emoji, and draw nothing alone.
VARIATION_MARKS = re.compile("[\u180b-\u180d\u180f\ufe00-\ufe0f\U000e0100-\U000e01ef]")
_LIST_MESSAGE = "The household list can't be read."
logger = logging.getLogger("duckets")


def ensure_private_dirs(settings: Settings) -> None:
    settings.data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    settings.households_dir.mkdir(exist_ok=True, mode=0o700)


def valid_id(value: object) -> bool:
    return isinstance(value, str) and HOUSEHOLD_ID.fullmatch(value) is not None


def valid_name(value: object) -> bool:
    """Whether a new name can be read as it's written, with nothing hidden in it."""
    return (
        valid_listed_name(value)
        and HIDDEN.search(value) is None
        and VARIATION_MARKS.sub("", value).strip() != ""
    )


def valid_listed_name(value: object) -> bool:
    """The looser rule for a name already in the list, so an older name still opens."""
    return (
        isinstance(value, str)
        and value == value.strip()
        and 1 <= len(value) <= 100
        and not any(unicodedata.category(char) in {"Cc", "Cf", "Cs"} for char in value)
    )


def household_name_key(value: str) -> str:
    return unicodedata.normalize("NFC", unicodedata.normalize("NFC", value).casefold())


@dataclass(frozen=True)
class HouseholdEntry:
    id: str
    file: str
    name: str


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
        key = household_name_key(entry.name)
        if any(household_name_key(existing.name) == key for existing in entries):
            raise ValueError("household name is already listed")
        self._write([*entries, entry])

    def rename(self, household_id: str, name: str) -> None:
        """The registry has checked that it's listed, and that the name is valid and free."""
        self._write(
            [
                replace(entry, name=name) if entry.id == household_id else entry
                for entry in self.entries()
            ]
        )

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
            or not valid_listed_name(entry.name)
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
        seen_names = set()
        for value in payload["households"]:
            if (
                not isinstance(value, dict)
                or set(value) != {"id", "file", "name"}
                or not isinstance(value["id"], str)
                or not isinstance(value["file"], str)
                or not valid_listed_name(value["name"])
                or not valid_id(value["id"])
                or value["file"] != f"households/{value['id']}.sqlite3"
                or value["id"] in seen
            ):
                raise HouseholdListError(_LIST_MESSAGE) from None
            key = household_name_key(value["name"])
            if key in seen_names:
                raise HouseholdListError(_LIST_MESSAGE) from None
            entry = HouseholdEntry(id=value["id"], file=value["file"], name=value["name"])
            entries.append(entry)
            seen.add(entry.id)
            seen_names.add(key)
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
                        "households": [
                            {"id": entry.id, "file": entry.file, "name": entry.name}
                            for entry in entries
                        ],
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
