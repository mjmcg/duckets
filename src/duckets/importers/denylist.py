"""Protect imported account numbers from accidental commits."""

import os
from collections.abc import Iterable
from pathlib import Path

_ACCOUNT_NUMBERS_HEADER = "# account numbers from Quicken (added by Duckets)"


def _normalize(number: str) -> str:
    return number.replace(" ", "").replace("-", "")


def add_account_numbers(path: Path, numbers: Iterable[str | None]) -> int:
    """Append new full account numbers to an existing denylist and return their count."""
    try:
        contents = path.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        return 0

    lines = contents.splitlines()
    existing = {
        _normalize(entry) for line in lines if (entry := line.strip()) and not entry.startswith("#")
    }
    additions: list[str] = []
    for number in numbers:
        if number is None:
            continue
        entry = _normalize(number)
        if len(entry) >= 6 and entry.isascii() and entry.isdigit() and entry not in existing:
            additions.append(entry)
            existing.add(entry)

    if not additions:
        return 0

    try:
        fd = os.open(path, os.O_WRONLY | os.O_APPEND)
    except FileNotFoundError:
        return 0
    with os.fdopen(fd, "a", encoding="utf-8") as file:
        if contents and not contents.endswith("\n"):
            file.write("\n")
        if _ACCOUNT_NUMBERS_HEADER not in lines:
            file.write(f"{_ACCOUNT_NUMBERS_HEADER}\n")
        file.write("\n".join(additions) + "\n")
    return len(additions)
