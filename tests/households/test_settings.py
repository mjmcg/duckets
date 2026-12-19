from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest

from duckets.households.errors import HouseholdUnavailable
from duckets.households.registry import HouseholdRegistry
from duckets.households.settings import (
    household_today,
    read_settings,
    set_finnhub_api_key,
    set_quicken_path,
    set_time_zone,
)
from duckets.models.household import Household
from duckets.settings import Settings


def test_read_settings_defaults(session):
    current = read_settings(session)

    assert current.time_zone == "America/New_York"
    assert current.quicken_path is None
    assert current.finnhub_api_key is None
    assert current.concentration_threshold == Decimal("0.10")


def test_read_settings_refuses_missing_household(session):
    session.delete(session.get(Household, 1))
    session.flush()

    with pytest.raises(HouseholdUnavailable, match=r"^Household is unavailable\.$"):
        read_settings(session)


@pytest.mark.parametrize("zone", ["Mars/Base", "../etc", "a" * 300])
def test_set_time_zone_refuses_unknown(session, zone):
    with pytest.raises(ValueError, match="^unknown time zone$"):
        set_time_zone(session, zone)


def test_today_follows_household_time_zone(settings):
    registry = HouseholdRegistry(settings)
    try:
        east = registry.open(registry.create("East"))
        west = registry.open(registry.create("West"))
        for household, zone in (
            (east, "Pacific/Kiritimati"),
            (west, "Pacific/Pago_Pago"),
        ):
            with household.writing(), household.factory() as session:
                set_time_zone(session, zone)
                session.commit()

        now = datetime(2026, 6, 15, 12, tzinfo=UTC)
        with east.factory() as session:
            assert household_today(session, now).isoformat() == "2026-06-16"
        with west.factory() as session:
            assert household_today(session, now).isoformat() == "2026-06-15"
        with pytest.raises(ValueError, match="^now must be aware$"):
            with east.factory() as session:
                household_today(session, datetime(2026, 6, 15, 12))
    finally:
        registry.close()


def test_today_rejects_unknown_stored_zone(session):
    household = session.get(Household, 1)
    household.time_zone = "Mars/Base"
    session.flush()

    with pytest.raises(HouseholdUnavailable, match=r"^Household is unavailable\.$"):
        household_today(session, datetime(2026, 6, 15, 12, tzinfo=UTC))


def _absolute_path_with_length(tmp_path, length):
    anchor = Path(tmp_path.anchor)
    path = anchor / ("x" * (length - len(str(anchor))))
    assert path.is_absolute()
    assert len(str(path)) == length
    return path


def test_set_quicken_path_expands_and_limits(session, tmp_path):
    path = Path("~/x.quicken")
    set_quicken_path(session, path)
    assert read_settings(session).quicken_path == path.expanduser()

    set_quicken_path(session, None)
    assert read_settings(session).quicken_path is None

    accepted = _absolute_path_with_length(tmp_path, 1024)
    set_quicken_path(session, accepted)
    assert read_settings(session).quicken_path == accepted

    with pytest.raises(ValueError, match="^Quicken path is too long$"):
        set_quicken_path(session, _absolute_path_with_length(tmp_path, 1025))
    assert read_settings(session).quicken_path == accepted

    with pytest.raises(ValueError, match="^Quicken path must be absolute$"):
        set_quicken_path(session, Path("relative.quicken"))


def test_set_price_key_strips_and_limits(session):
    set_finnhub_api_key(session, "  made-up-key  ")
    assert read_settings(session).finnhub_api_key == "made-up-key"

    set_finnhub_api_key(session, "  ")
    assert read_settings(session).finnhub_api_key is None

    with pytest.raises(ValueError, match="^price key is too long$"):
        set_finnhub_api_key(session, "x" * 201)


def test_settings_repr_hides_key_and_path(session, tmp_path):
    key = "made-up-finnhub-key"
    path = tmp_path / "household.quicken"
    set_finnhub_api_key(session, key)
    set_quicken_path(session, path)

    shown = repr(read_settings(session))

    assert key not in shown
    assert str(path) not in shown


def test_install_settings_have_no_household_fields(monkeypatch):
    monkeypatch.setenv("DUCKETS_TIMEZONE", "Pacific/Kiritimati")
    monkeypatch.setenv("DUCKETS_QUICKEN_PATH", "/made-up/household.quicken")
    monkeypatch.setenv("DUCKETS_FINNHUB_API_KEY", "made-up-key")

    settings = Settings()

    assert not hasattr(settings, "timezone")
    assert not hasattr(settings, "quicken_path")
    assert not hasattr(settings, "finnhub_api_key")
