"""Column types. Money and quantities are exact decimals, stored as text; floats are refused."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

from sqlalchemy import DateTime, String
from sqlalchemy.types import TypeDecorator


class _Exact(TypeDecorator):
    impl = String
    cache_ok = True

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        if isinstance(value, float):
            raise TypeError(f"{type(self).__name__} refuses float {value!r}; use Decimal")
        if isinstance(value, int) and not isinstance(value, bool):
            value = Decimal(value)
        if not isinstance(value, Decimal):
            raise TypeError(f"{type(self).__name__} needs a Decimal, got {type(value).__name__}")
        if not value.is_finite():
            raise ValueError(f"{type(self).__name__} refuses {value}")
        return format(value, "f")

    def process_result_value(self, value, dialect):
        return None if value is None else Decimal(value)


class Money(_Exact):
    """An amount of money, exact."""

    cache_ok = True


class Quantity(_Exact):
    """A number of units or a share fraction, exact."""

    cache_ok = True


class UtcDateTime(TypeDecorator):
    """A timezone-aware datetime, stored in UTC."""

    impl = DateTime
    cache_ok = True

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        if value.tzinfo is None:
            raise ValueError("UtcDateTime needs a timezone-aware datetime")
        return value.astimezone(UTC).replace(tzinfo=None)

    def process_result_value(self, value, dialect):
        return None if value is None else value.replace(tzinfo=UTC)


def utcnow() -> datetime:
    return datetime.now(UTC)
