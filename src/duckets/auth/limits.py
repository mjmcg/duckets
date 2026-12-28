"""In-memory sign-in limits, reset when the install restarts."""

from __future__ import annotations

import math
import threading
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from duckets.auth.directory import MAX_EMAIL_LENGTH

SIGN_IN_CONCURRENCY = 2
_WINDOW = timedelta(minutes=15)
_LOCKOUT = timedelta(minutes=15)
_TRIES_BEFORE_A_WAIT = 5
_WAIT = timedelta(minutes=5)
_OVERSIZED_EMAIL_KEY = "<oversized>"
_PASSKEY_OPTIONS_LIMIT = 20
_PASSKEY_OPTIONS_LOCK = threading.Lock()


class TooManyAttempts(Exception):
    def __init__(self, retry_after_s: int):
        self.retry_after_s = retry_after_s
        super().__init__()


@dataclass
class _EmailFailures:
    count: int
    started_at: datetime
    blocked_until: datetime | None = None


@dataclass
class _AddressFailures:
    failed_at: deque[datetime] = field(default_factory=lambda: deque(maxlen=20))
    blocked_until: datetime | None = None


class PasskeyOptionsLimiter:
    def __init__(self) -> None:
        self._addresses: dict[str, deque[datetime]] = {}
        self._lock = threading.Lock()

    def admit(self, address: str, now: datetime) -> None:
        with self._lock:
            cutoff = now - _WINDOW
            for key, admitted_at in list(self._addresses.items()):
                while admitted_at and admitted_at[0] <= cutoff:
                    admitted_at.popleft()
                if not admitted_at:
                    del self._addresses[key]
            admitted_at = self._addresses.setdefault(address, deque())
            if len(admitted_at) >= _PASSKEY_OPTIONS_LIMIT:
                retry_after = math.ceil((admitted_at[0] + _WINDOW - now).total_seconds())
                raise TooManyAttempts(max(1, retry_after))
            admitted_at.append(now)


class SignInLimiter:
    """Waits for a typed name and for an address; a name of None counts only the address."""

    def __init__(self) -> None:
        self._emails: dict[str, _EmailFailures] = {}
        self._addresses: dict[str, _AddressFailures] = {}
        self._lock = threading.Lock()

    def check(self, email_key: str | None, address: str, now: datetime) -> None:
        if email_key is not None and len(email_key) > MAX_EMAIL_LENGTH:
            email_key = _OVERSIZED_EMAIL_KEY
        with self._lock:
            self._purge(now)
            email = self._emails.get(email_key)
            address_entry = self._addresses.get(address)
            deadlines = [
                deadline
                for deadline in (
                    email.blocked_until if email is not None else None,
                    address_entry.blocked_until if address_entry is not None else None,
                )
                if deadline is not None and deadline > now
            ]
            if deadlines:
                seconds = math.ceil(max((deadline - now).total_seconds() for deadline in deadlines))
                raise TooManyAttempts(max(1, seconds))

    def failed(self, email_key: str | None, address: str, now: datetime) -> None:
        if email_key is not None and len(email_key) > MAX_EMAIL_LENGTH:
            email_key = _OVERSIZED_EMAIL_KEY
        with self._lock:
            self._purge(now)
            if email_key is not None:
                email = self._emails.setdefault(email_key, _EmailFailures(0, now))
                email.count += 1
                if email.count >= _TRIES_BEFORE_A_WAIT:
                    email.count = 0
                    email.blocked_until = now + _WAIT

            address_entry = self._addresses.get(address)
            if address_entry is None:
                address_entry = _AddressFailures()
                self._addresses[address] = address_entry
            address_entry.failed_at.append(now)
            if len(address_entry.failed_at) >= 20:
                address_entry.blocked_until = now + _LOCKOUT

    def succeeded(self, email_key: str) -> None:
        with self._lock:
            self._emails.pop(email_key, None)

    def _purge(self, now: datetime) -> None:
        for key, entry in list(self._emails.items()):
            if now >= entry.started_at + _WINDOW and (
                entry.blocked_until is None or now >= entry.blocked_until
            ):
                del self._emails[key]
        for key, entry in list(self._addresses.items()):
            cutoff = now - _WINDOW
            while entry.failed_at and entry.failed_at[0] <= cutoff:
                entry.failed_at.popleft()
            if entry.blocked_until is not None and now >= entry.blocked_until:
                entry.blocked_until = None
            if not entry.failed_at and entry.blocked_until is None:
                del self._addresses[key]


def passkey_options_limiter(app: object) -> PasskeyOptionsLimiter:
    with _PASSKEY_OPTIONS_LOCK:
        state = app.state
        limiter = getattr(state, "passkey_options_limiter", None)
        if limiter is None:
            limiter = PasskeyOptionsLimiter()
            state.passkey_options_limiter = limiter
        return limiter
