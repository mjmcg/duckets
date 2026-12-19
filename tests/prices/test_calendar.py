from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

import pytest

from duckets.prices.calendar import is_trading_day, last_trading_day, market_open


def test_last_trading_day_cases():
    cases = [
        (date(2026, 6, 8), date(2026, 6, 8)),
        (date(2026, 6, 7), date(2026, 6, 5)),
        (date(2026, 7, 4), date(2026, 7, 2)),
        (date(2026, 4, 3), date(2026, 4, 2)),
        (date(2027, 1, 1), date(2026, 12, 31)),
        (date(2026, 1, 19), date(2026, 1, 16)),
        (date(2026, 2, 16), date(2026, 2, 13)),
        (date(2026, 5, 25), date(2026, 5, 22)),
        (date(2026, 9, 7), date(2026, 9, 4)),
        (date(2026, 11, 26), date(2026, 11, 25)),
        (date(2022, 12, 26), date(2022, 12, 23)),
    ]
    for on, expected in cases:
        assert last_trading_day(on) == expected


def test_new_year_on_saturday_not_observed():
    assert is_trading_day(date(2021, 12, 31))


def test_juneteenth_from_2022():
    assert is_trading_day(date(2021, 6, 18))
    assert not is_trading_day(date(2022, 6, 20))


def test_market_open_hours():
    eastern = ZoneInfo("America/New_York")
    assert not market_open(datetime(2026, 6, 8, 9, 29, tzinfo=eastern))
    assert market_open(datetime(2026, 6, 8, 9, 30, tzinfo=eastern))
    assert market_open(datetime(2026, 6, 8, 15, 59, tzinfo=eastern))
    assert not market_open(datetime(2026, 6, 8, 16, 0, tzinfo=eastern))
    assert not market_open(datetime(2026, 6, 6, 10, 0, tzinfo=eastern))
    assert not market_open(datetime(2026, 4, 3, 10, 0, tzinfo=eastern))
    assert market_open(datetime(2026, 6, 8, 13, 30, tzinfo=UTC))
    assert not market_open(datetime(2026, 1, 5, 13, 30, tzinfo=UTC))
    assert market_open(datetime(2026, 1, 5, 14, 30, tzinfo=UTC))
    with pytest.raises(ValueError):
        market_open(datetime(2026, 6, 8, 10, 0))
