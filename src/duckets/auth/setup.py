"""One-time setup code for the first user."""

from __future__ import annotations

import secrets
import sys

_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
_CODE_LENGTH = 12


class SetupCode:
    def __init__(self) -> None:
        self.active = True
        self._wrong_tries = 0
        self.code = self._new_code()

    @staticmethod
    def _new_code() -> str:
        return "".join(secrets.choice(_ALPHABET) for _attempt in range(_CODE_LENGTH))

    @property
    def formatted(self) -> str:
        return "-".join(self.code[index : index + 4] for index in range(0, _CODE_LENGTH, 4))

    @property
    def value(self) -> str:
        return self.code

    def print(self) -> None:
        print(
            f"Duckets setup code: {self.formatted} (first sign-up only)",
            file=sys.stderr,
            flush=True,
        )

    def check(self, candidate: object) -> bool:
        if not self.active or not isinstance(candidate, str):
            return False
        normalized = candidate.strip().replace(" ", "").replace("-", "")
        if (
            len(normalized) == _CODE_LENGTH
            and normalized.isascii()
            and secrets.compare_digest(normalized.upper(), self.code)
        ):
            return True
        self._wrong_tries += 1
        if self._wrong_tries == 5:
            self.code = self._new_code()
            self._wrong_tries = 0
            self.print()
        return False

    def clear(self) -> None:
        self.active = False
