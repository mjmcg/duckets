"""The backup or restore someone is doing by hand, and how the last one ended.

In memory only, so a page that lost contact can still ask. A restart forgets it.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime

from duckets.households.errors import HouseholdBusy, MaintenanceBusy


@dataclass(frozen=True)
class Doing:
    what: str  # "backup" or "restore".
    step: str  # "backing_up" or "restoring".
    household_id: str | None
    started_at: datetime


@dataclass(frozen=True)
class Ended:
    what: str
    household_id: str | None
    result: str  # A code, never a name or a path.
    ended_at: datetime


class HandWork:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._current: Doing | None = None
        self._last: Ended | None = None

    def current(self) -> Doing | None:
        return self._current

    def last(self) -> Ended | None:
        return self._last

    @contextmanager
    def doing(self, what: str, household_id: str | None = None) -> Iterator[Callable[[str], None]]:
        """Do one thing by hand. It gives a function that changes the step."""
        with self._lock:
            if self._current is not None:
                raise MaintenanceBusy("Duckets is busy.")
            self._current = Doing(what, "backing_up", household_id, datetime.now(UTC))

        def step(name: str) -> None:
            self._current = replace(self._current, step=name)

        result = "ok"
        try:
            yield step
        except BaseException as error:
            result = _result_of(error)
            raise
        finally:
            # In this order, so nobody finds it ended with no result.
            self._last = Ended(what, household_id, result, datetime.now(UTC))
            self._current = None


def _result_of(error: BaseException) -> str:
    if isinstance(error, HouseholdBusy):
        return "busy"
    # Only Duckets' own codes: SQLAlchemy's errors have a `code` too.
    ours = type(error).__module__.startswith("duckets.")
    return getattr(error, "code", "failed") if ours else "failed"
