"""Settings stored in one household's database."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError, available_timezones

from sqlalchemy.orm import Session

from duckets.households.errors import HouseholdUnavailable
from duckets.models.household import Household


@dataclass(frozen=True)
class HouseholdSettings:
    time_zone: str
    quicken_path: Path | None = field(repr=False)
    finnhub_api_key: str | None = field(repr=False)
    concentration_threshold: Decimal


def _household(session: Session) -> Household:
    household = session.get(Household, 1)
    if household is None:
        raise HouseholdUnavailable("Household is unavailable.")
    return household


def read_settings(session: Session) -> HouseholdSettings:
    household = _household(session)
    return HouseholdSettings(
        time_zone=household.time_zone,
        quicken_path=Path(household.quicken_path) if household.quicken_path is not None else None,
        finnhub_api_key=household.finnhub_api_key,
        concentration_threshold=household.concentration_threshold,
    )


def set_time_zone(session: Session, value: str) -> None:
    if len(value) > 64 or value not in available_timezones():
        raise ValueError("unknown time zone")
    try:
        ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError):
        raise ValueError("unknown time zone") from None
    _household(session).time_zone = value


def set_quicken_path(session: Session, value: Path | None) -> None:
    stored = value.expanduser() if value is not None else None
    if stored is not None and not stored.is_absolute():
        raise ValueError("Quicken path must be absolute")
    text = str(stored) if stored is not None else None
    if text is not None and len(text) > 1024:
        raise ValueError("Quicken path is too long")
    _household(session).quicken_path = text


def set_finnhub_api_key(session: Session, value: str | None) -> None:
    stored = value.strip() or None if value is not None else None
    if stored is not None and len(stored) > 200:
        raise ValueError("price key is too long")
    _household(session).finnhub_api_key = stored


def household_today_in_zone(time_zone: str, now: datetime | None = None) -> date:
    now = now or datetime.now(UTC)
    if now.utcoffset() is None:
        raise ValueError("now must be aware")
    try:
        zone = ZoneInfo(time_zone)
    except Exception:
        raise HouseholdUnavailable("Household is unavailable.") from None
    return now.astimezone(zone).date()


def household_today(session: Session, now: datetime | None = None) -> date:
    now = now or datetime.now(UTC)
    if now.utcoffset() is None:
        raise ValueError("now must be aware")
    try:
        return household_today_in_zone(read_settings(session).time_zone, now)
    except Exception:
        raise HouseholdUnavailable("Household is unavailable.") from None
