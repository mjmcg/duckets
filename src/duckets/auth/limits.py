"""In-memory sign-in limits, reset when the install restarts."""

from __future__ import annotations

import math
import threading
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from weakref import WeakKeyDictionary

from duckets.auth.directory import MAX_EMAIL_LENGTH

SIGN_IN_CONCURRENCY = 2
_WINDOW = timedelta(minutes=15)
_LOCKOUT = timedelta(minutes=15)
_OVERSIZED_EMAIL_KEY = "<oversized>"
_PASSKEY_OPTIONS_LIMITERS: WeakKeyDictionary[object, SignInLimiter] = WeakKeyDictionary()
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


class SignInLimiter:
    def __init__(self) -> None:
        self._emails: dict[str, _EmailFailures] = {}
        self._addresses: dict[str, _AddressFailures] = {}
        self._lock = threading.Lock()

    def check(self, email_key: str, address: str, now: datetime) -> None:
        if len(email_key) > MAX_EMAIL_LENGTH:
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

    def failed(self, email_key: str, address: str, now: datetime) -> None:
        if len(email_key) > MAX_EMAIL_LENGTH:
            email_key = _OVERSIZED_EMAIL_KEY
        with self._lock:
            self._purge(now)
            email = self._emails.get(email_key)
            if email is None:
                email = _EmailFailures(0, now)
                self._emails[email_key] = email
            email.count += 1
            if email.count >= 10:
                email.blocked_until = now + _LOCKOUT
            elif email.count >= 5:
                email.blocked_until = now + timedelta(seconds=2 ** (email.count - 5))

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


def passkey_options_limiter(app: object) -> SignInLimiter:
    with _PASSKEY_OPTIONS_LOCK:
        limiter = _PASSKEY_OPTIONS_LIMITERS.get(app)
        if limiter is None:
            limiter = SignInLimiter()
            _PASSKEY_OPTIONS_LIMITERS[app] = limiter
        return limiter
