"""NYSE trading days and hours. Early closes and one-off closures aren't modelled."""

from calendar import MONDAY, SATURDAY, SUNDAY, THURSDAY
from datetime import date, datetime, time, timedelta
from functools import cache
from zoneinfo import ZoneInfo

_DAY = timedelta(days=1)
_NEW_YORK = ZoneInfo("America/New_York")


def _observed(day: date) -> date:
    if day.weekday() == SATURDAY:
        return day - _DAY
    if day.weekday() == SUNDAY:
        return day + _DAY
    return day


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    first = date(year, month, 1)
    return first + timedelta(days=(weekday - first.weekday()) % 7 + 7 * (n - 1))


def _easter(year: int) -> date:
    # Gregorian computus (Meeus/Jones/Butcher).
    golden = year % 19
    century, year_in_century = divmod(year, 100)
    leap_centuries, century_remainder = divmod(century, 4)
    solar = (century + 8) // 25
    lunar = (century - solar + 1) // 3
    moon = (19 * golden + century - leap_centuries - lunar + 15) % 30
    leap_years, year_remainder = divmod(year_in_century, 4)
    offset = (32 + 2 * century_remainder + 2 * leap_years - moon - year_remainder) % 7
    correction = (golden + 11 * moon + 22 * offset) // 451
    month, day = divmod(moon + offset - 7 * correction + 114, 31)
    return date(year, month, day + 1)


@cache
def _holidays(year: int) -> frozenset[date]:
    may_end = date(year, 5, 31)
    holidays = {
        _nth_weekday(year, 1, MONDAY, 3),
        _nth_weekday(year, 2, MONDAY, 3),
        _easter(year) - 2 * _DAY,
        may_end - timedelta(days=may_end.weekday()),
        _observed(date(year, 7, 4)),
        _nth_weekday(year, 9, MONDAY, 1),
        _nth_weekday(year, 11, THURSDAY, 4),
        _observed(date(year, 12, 25)),
    }
    new_year = date(year, 1, 1)
    # Saturday New Year's is not observed. Its preceding Friday is in the previous year,
    # whose holidays are computed separately.
    if new_year.weekday() != SATURDAY:
        holidays.add(_observed(new_year))
    if year >= 2022:
        holidays.add(_observed(date(year, 6, 19)))
    return frozenset(holidays)


def is_trading_day(day: date) -> bool:
    return day.weekday() < SATURDAY and day not in _holidays(day.year)


def last_trading_day(on: date) -> date:
    while not is_trading_day(on):
        on -= _DAY
    return on


def market_open(now: datetime) -> bool:
    if now.utcoffset() is None:
        raise ValueError("market_open needs a timezone-aware datetime")
    local = now.astimezone(_NEW_YORK)
    return is_trading_day(local.date()) and time(9, 30) <= local.time() < time(16)
