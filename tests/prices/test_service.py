from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select

from duckets.models.employer import AwardTranche, Employer, EquityAward
from duckets.models.household import Account, Person
from duckets.models.portfolio import HoldingSnapshot, Price, Security
from duckets.prices import service
from duckets.prices.provider import Quote
from duckets.prices.service import PricePoint, PriceRefresh, current_price, refresh_prices
from duckets.settings import Settings

FRIDAY = date(2026, 6, 5)
SATURDAY = date(2026, 6, 6)
MONDAY = date(2026, 6, 8)


class FakeRegistry:
    def __init__(self, *, latest: Quote | None = None, history: tuple[Quote, ...] = ()):
        self.quote = latest
        self.quotes = history
        self.latest_requests: list[str] = []
        self.history_requests: list[tuple[str, date, date]] = []

    def latest(self, symbol: str) -> Quote | None:
        self.latest_requests.append(symbol)
        return self.quote

    def history(self, symbol: str, start: date, end: date) -> list[Quote]:
        self.history_requests.append((symbol, start, end))
        return list(self.quotes)


def _account(session, name="Test account", *, included=True, closed=False):
    account = Account(
        name=name,
        account_type="brokerage",
        tracking_mode="holdings",
        is_included=included,
        is_closed=closed,
        source="manual",
    )
    session.add(account)
    session.flush()
    return account


def _security(session, symbol, *, quote_symbol=None):
    security = Security(
        name="Test fund",
        symbol=symbol,
        quote_symbol=quote_symbol,
        security_type="etf",
        source="manual",
    )
    session.add(security)
    session.flush()
    return security


def _hold(session, account, security, day=FRIDAY, origin="quicken", quantity="2"):
    session.add(
        HoldingSnapshot(
            account_id=account.id,
            security_id=security.id if security is not None else None,
            date=day,
            quantity=Decimal(quantity),
            origin=origin,
        )
    )


def _price(session, security, day, provider):
    price = Price(security_id=security.id, date=day, provider=provider, close=Decimal("10"))
    session.add(price)
    return price


@pytest.fixture
def held_security(session):
    security = _security(session, "vti")
    _hold(session, _account(session), security)
    return security


def test_disabled_makes_no_request():
    class Untouchable:
        def __getattribute__(self, name):
            raise AssertionError(f"disabled refresh accessed {name}")

    assert refresh_prices(Untouchable(), Untouchable(), MONDAY, enabled=False) == PriceRefresh(
        0, [], True
    )


def test_fetches_held_symbols_only(session):
    open_account = _account(session)
    other_account = _account(session, "Other test account")
    excluded = _account(session, "Excluded test account", included=False)
    closed = _account(session, "Closed test account", closed=True)
    overridden = _security(session, "vti", quote_symbol="fund")
    shorted = _security(session, "abc")
    older_origin = _security(session, "cf")
    shared = _security(session, "shared")
    same_quote_symbol = _security(session, "fund")
    sold = _security(session, "sold")
    old = _security(session, "old")
    excluded_only = _security(session, "excluded")
    closed_only = _security(session, "closed")
    symbol_less = _security(session, None)

    _hold(session, open_account, shorted, MONDAY, "engine", "-2")
    _hold(session, open_account, shared, MONDAY, "engine")
    _hold(session, open_account, sold, FRIDAY, "engine")
    _hold(session, open_account, sold, MONDAY, "engine", "0.00")
    _hold(session, open_account, old, FRIDAY, "engine")
    _hold(session, open_account, None, MONDAY, "engine")
    _hold(session, open_account, older_origin, FRIDAY, "snapshot")
    _hold(session, open_account, overridden)
    _hold(session, other_account, shared, MONDAY)
    _hold(session, other_account, same_quote_symbol, MONDAY)
    _hold(session, other_account, symbol_less, MONDAY)
    _hold(session, excluded, excluded_only, MONDAY)
    _hold(session, closed, closed_only, MONDAY)

    registry = FakeRegistry()
    result = refresh_prices(session, registry, MONDAY, enabled=True)
    assert registry.latest_requests == ["fund", "abc", "cf", "shared", "fund"]
    assert result.failed == ["abc", "cf", "fund", "shared"]
    assert result.asked == 4  # Two securities share a symbol, so it counts once.
    assert result.fetched == 0
    assert result.skipped_disabled is False
    assert registry.history_requests == []


def test_a_file_s_private_number_is_never_asked_for(session):
    from duckets.importers.snapshot import TEMPLATE_HEADER, commit_snapshot, parse_snapshot

    ordinary = ["600.HK", "7203", "BRK.B", "VTI"]
    private = ["12345", "12345678", "1234-5678", "12 34 56", "FUND123456", "ABC-98765"]
    lines = "".join(f"Example Plan,{name},1,,,2026-06-05,,,\n" for name in ordinary + private)
    file, errors = parse_snapshot(f"{TEMPLATE_HEADER}\n{lines}")
    assert errors == []
    commit_snapshot(session, file, file_label="example.csv")
    start = date(2026, 6, 1)
    for security in session.scalars(select(Security)):
        _price(session, security, start, "manual")  # So past prices are asked for too.
    registry = FakeRegistry()

    result = refresh_prices(session, registry, MONDAY, enabled=True)

    assert sorted(registry.latest_requests) == ordinary
    assert sorted(symbol for symbol, _start, _end in registry.history_requests) == ordinary
    assert (result.failed, result.asked) == (ordinary, len(ordinary))
    status = service.price_status(session, MONDAY, enabled=True)
    assert (status.securities, status.not_current) == (len(ordinary), tuple(ordinary))
    # The holdings stay.
    assert len(session.scalars(select(HoldingSnapshot)).all()) == len(ordinary + private)


def test_a_private_number_from_quicken_or_an_award_is_never_asked_for(session):
    account = _account(session)
    _hold(session, account, _security(session, "vti", quote_symbol="12345678"))
    _hold(session, account, _security(session, "12345678", quote_symbol="fund"))
    person = Person(
        household_id=1,
        name="Synthetic person",
        birth_date=date(1980, 1, 2),
        planned_retirement=None,
    )
    session.add(person)
    for symbol, quote_symbol in [("87654321", None), ("acme", "87654321"), ("cf", None)]:
        employer = Employer(
            name=f"Synthetic employer {symbol} {quote_symbol}",
            security_id=_security(session, symbol, quote_symbol=quote_symbol).id,
        )
        session.add(employer)
        session.flush()
        session.add(
            EquityAward(
                person_id=person.id,
                employer_id=employer.id,
                award_type="rsu",
                grant_date=date(2025, 1, 2),
                units=Decimal("10"),
                strike=None,
                expires=None,
                notes=None,
                source="manual",
            )
        )
    session.commit()
    registry = FakeRegistry()

    result = refresh_prices(session, registry, MONDAY, enabled=True)

    assert sorted(registry.latest_requests) == ["cf", "fund"]
    assert (result.failed, result.asked) == (["cf", "fund"], 2)
    assert service.price_status(session, MONDAY, enabled=True).securities == 2
    # Nor does it come back as a symbol that got no price when there's nobody to ask.
    assert refresh_prices(session, None, MONDAY, enabled=True).failed == ["cf", "fund"]


def test_latest_stored_on_the_quotes_day(session, held_security):
    session.commit()
    registry = FakeRegistry(latest=Quote("vti", FRIDAY, Decimal("10"), "yahoo"))

    refreshed = refresh_prices(session, registry, SATURDAY, enabled=True)
    assert refreshed == PriceRefresh(1, [], False, asked=1)
    assert not session.new
    (price,) = session.scalars(select(Price))
    assert (price.security_id, price.date, price.provider, price.close) == (
        held_security.id,
        FRIDAY,
        "yahoo",
        Decimal("10"),
    )
    assert price.fetched_at is not None and price.fetched_at.tzinfo == UTC
    session.rollback()
    assert session.scalars(select(Price)).first() is None


def test_unchanged_close_is_not_counted(session, held_security, monkeypatch):
    first = datetime(2026, 6, 6, 12, 0, tzinfo=UTC)
    second = datetime(2026, 6, 6, 12, 15, tzinfo=UTC)
    times = iter((first, second))
    monkeypatch.setattr("duckets.prices.service.utcnow", lambda: next(times))
    registry = FakeRegistry(latest=Quote("vti", FRIDAY, Decimal("10"), "yahoo"))

    assert refresh_prices(session, registry, SATURDAY, enabled=True).fetched == 1
    assert session.scalars(select(Price.fetched_at)).one() == first

    assert refresh_prices(session, registry, SATURDAY, enabled=True).fetched == 0
    assert session.scalars(select(Price.fetched_at)).one() == second


def test_first_refresh_with_nothing_stored_fetches_no_history(session, held_security):
    registry = FakeRegistry(latest=Quote("vti", FRIDAY, Decimal("10"), "yahoo"))

    refreshed = refresh_prices(session, registry, MONDAY, enabled=True)
    assert refreshed == PriceRefresh(1, [], False, asked=1)
    assert registry.history_requests == []
    assert current_price(session, held_security.id, MONDAY) == PricePoint(
        held_security.id, Decimal("10"), FRIDAY, "yahoo", True
    )


def test_upserts_and_backfills_gaps(session, held_security):
    start = date(2026, 6, 1)
    tuesday = date(2026, 6, 2)
    wednesday = date(2026, 6, 3)
    thursday = date(2026, 6, 4)
    _price(session, held_security, start, "quicken")
    _price(session, held_security, wednesday, "snapshot")
    registry = FakeRegistry(
        latest=Quote("vti", MONDAY, Decimal("10"), "yahoo"),
        history=(
            Quote("vti", tuesday, Decimal("10"), "finnhub"),
            Quote("vti", wednesday, Decimal("10"), "finnhub"),
            Quote("vti", thursday, Decimal("10"), "finnhub"),
            Quote("vti", FRIDAY, Decimal("10"), "finnhub"),
        ),
    )

    refreshed = refresh_prices(session, registry, MONDAY, enabled=True)
    assert refreshed == PriceRefresh(5, [], False, asked=1)
    assert registry.history_requests == [("vti", tuesday, FRIDAY)]
    first = session.scalars(select(Price).where(Price.date == MONDAY)).one()
    first_id = first.id

    registry.quote = Quote("vti", MONDAY, Decimal("20"), "yahoo")
    refreshed = refresh_prices(session, registry, MONDAY, enabled=True)
    assert refreshed == PriceRefresh(1, [], False, asked=1)
    assert registry.history_requests == [("vti", tuesday, FRIDAY)]
    rows = {(row.date, row.provider): (row.id, row.close) for row in session.scalars(select(Price))}
    assert set(rows) == {
        (start, "quicken"),
        (tuesday, "finnhub"),
        (wednesday, "snapshot"),
        (wednesday, "finnhub"),
        (thursday, "finnhub"),
        (FRIDAY, "finnhub"),
        (MONDAY, "yahoo"),
    }
    assert rows[MONDAY, "yahoo"] == (first_id, Decimal("20"))


def test_no_history_call_when_nothing_is_missing(session, held_security):
    thursday = date(2026, 6, 4)
    sunday = date(2026, 6, 7)
    _price(session, held_security, date(2026, 5, 29), "quicken")
    _price(session, held_security, thursday, "quicken")
    _price(session, held_security, FRIDAY, "snapshot")
    registry = FakeRegistry()

    refresh_prices(session, registry, sunday, enabled=True, history_from=SATURDAY)
    refresh_prices(session, registry, sunday, enabled=True, history_from=thursday)

    assert registry.latest_requests == ["vti", "vti"]
    assert registry.history_requests == []


def test_falls_back_to_stored_price_and_flags_stale(session, held_security):
    _price(session, held_security, FRIDAY, "quicken")
    registry = FakeRegistry()

    assert refresh_prices(session, registry, MONDAY, enabled=True) == PriceRefresh(
        0, ["vti"], False, asked=1
    )
    assert registry.history_requests == [("vti", MONDAY, MONDAY)]
    assert current_price(session, held_security.id, MONDAY) == PricePoint(
        held_security.id, Decimal("10"), FRIDAY, "quicken", True
    )


def test_precedence_on_same_day(session, held_security):
    security_id = held_security.id
    assert current_price(session, security_id, SATURDAY) is None
    thursday = date(2026, 6, 4)
    _price(session, held_security, thursday, "yahoo")
    expected_order = ("yahoo", "finnhub", "quicken", "snapshot", "manual", "abc", "xyz")
    rows = {
        provider: _price(session, held_security, FRIDAY, provider)
        for provider in reversed(expected_order)
    }
    session.flush()
    for provider in expected_order:
        assert current_price(session, security_id, SATURDAY) == PricePoint(
            security_id, Decimal("10"), FRIDAY, provider, False
        )
        session.delete(rows[provider])
    assert current_price(session, security_id, SATURDAY) == PricePoint(
        security_id, Decimal("10"), thursday, "yahoo", True
    )


def test_a_price_dated_after_today_is_ignored(session, held_security):
    _price(session, held_security, FRIDAY, "quicken")
    _price(session, held_security, date(2026, 6, 9), "yahoo")

    assert current_price(session, held_security.id, MONDAY) == PricePoint(
        held_security.id, Decimal("10"), FRIDAY, "quicken", True
    )


def test_an_award_with_unreleased_units_still_adds_its_employers_stock(session):
    award_security = _security(session, "acme", quote_symbol="ACME")
    unused_security = _security(session, "unused")
    employer = Employer(name="Synthetic employer", security_id=award_security.id)
    unused_employer = Employer(name="No awards yet", security_id=unused_security.id)
    person = Person(
        household_id=1,
        name="Synthetic person",
        birth_date=date(1980, 1, 2),
        planned_retirement=None,
    )
    session.add_all((employer, unused_employer, person))
    session.flush()
    session.add(
        EquityAward(
            person_id=person.id,
            employer_id=employer.id,
            award_type="rsu",
            grant_date=date(2025, 1, 2),
            units=Decimal("10"),
            strike=None,
            expires=None,
            notes=None,
            source="manual",
        )
    )
    session.commit()
    registry = FakeRegistry(
        latest=Quote("ACME", MONDAY, Decimal("12.5"), "yahoo"),
    )

    refreshed = refresh_prices(session, registry, MONDAY, enabled=True)
    assert refreshed == PriceRefresh(1, [], False, asked=1)
    assert registry.latest_requests == ["ACME"]
    status = service.price_status(session, MONDAY, enabled=True)
    assert status.enabled is True
    assert (status.securities, status.current, status.not_current) == (1, 1, ())


def test_fully_released_awards_do_not_add_their_employers_stock(session):
    security = _security(session, "acme", quote_symbol="ACME")
    employer = Employer(name="Synthetic employer", security_id=security.id)
    person = Person(
        household_id=1,
        name="Synthetic person",
        birth_date=date(1980, 1, 2),
        planned_retirement=None,
    )
    session.add_all((employer, person))
    session.flush()
    session.add(
        EquityAward(
            person_id=person.id,
            employer_id=employer.id,
            award_type="rsu",
            grant_date=date(2025, 1, 2),
            units=Decimal("10"),
            strike=None,
            expires=None,
            notes=None,
            source="manual",
            tranches=[
                AwardTranche(
                    vest_date=date(2025, 2, 1),
                    units=Decimal("4"),
                    status="released",
                ),
                AwardTranche(
                    vest_date=date(2025, 3, 1),
                    units=Decimal("3"),
                    status="exercised",
                ),
                AwardTranche(
                    vest_date=date(2025, 4, 1),
                    units=Decimal("3"),
                    status="forfeited",
                ),
            ],
        )
    )
    session.commit()
    registry = FakeRegistry()

    assert refresh_prices(session, registry, MONDAY, enabled=True) == PriceRefresh(0, [], False)
    assert registry.latest_requests == []
    assert service.price_status(session, MONDAY, enabled=True).securities == 0


def test_an_expired_award_does_not_add_its_employers_stock(session):
    security = _security(session, "acme", quote_symbol="ACME")
    employer = Employer(name="Synthetic employer", security_id=security.id)
    person = Person(
        household_id=1,
        name="Synthetic person",
        birth_date=date(1980, 1, 2),
        planned_retirement=None,
    )
    session.add_all((employer, person))
    session.flush()
    session.add(
        EquityAward(
            person_id=person.id,
            employer_id=employer.id,
            award_type="option",
            grant_date=date(1990, 1, 2),
            units=Decimal("10"),
            strike=Decimal("1"),
            expires=date(2000, 1, 2),
            notes=None,
            source="manual",
        )
    )
    session.commit()
    registry = FakeRegistry()

    assert refresh_prices(session, registry, MONDAY, enabled=True).failed == []
    assert registry.latest_requests == []


@pytest.mark.parametrize(
    ("award_units", "tranche_units", "requested"),
    [
        ("1", "0.99999999999999999999999999999", True),
        ("1.0000000000000000000000000001", "1.0000000000000000000000000001", False),
    ],
)
def test_award_remainder_rounding_matches_valuation(session, award_units, tranche_units, requested):
    security = _security(session, "acme", quote_symbol="ACME")
    employer = Employer(name="Synthetic employer", security_id=security.id)
    person = Person(
        household_id=1,
        name="Synthetic person",
        birth_date=date(1980, 1, 2),
        planned_retirement=None,
    )
    session.add_all((employer, person))
    session.flush()
    session.add(
        EquityAward(
            person_id=person.id,
            employer_id=employer.id,
            award_type="rsu",
            grant_date=date(2025, 1, 2),
            units=Decimal(award_units),
            strike=None,
            expires=None,
            notes=None,
            source="manual",
            tranches=[
                AwardTranche(
                    vest_date=date(2025, 2, 1),
                    units=Decimal(tranche_units),
                    status="released",
                )
            ],
        )
    )
    session.commit()
    registry = FakeRegistry()

    refresh_prices(session, registry, MONDAY, enabled=True)

    assert registry.latest_requests == (["ACME"] if requested else [])


def test_award_expiry_uses_the_callers_household_day(session, monkeypatch):
    security = _security(session, "acme", quote_symbol="ACME")
    employer = Employer(name="Synthetic employer", security_id=security.id)
    person = Person(
        household_id=1,
        name="Synthetic person",
        birth_date=date(1980, 1, 2),
        planned_retirement=None,
    )
    session.add_all((employer, person))
    session.flush()
    session.add(
        EquityAward(
            person_id=person.id,
            employer_id=employer.id,
            award_type="option",
            grant_date=date(2025, 1, 2),
            units=Decimal("10"),
            strike=Decimal("1"),
            expires=MONDAY,
            notes=None,
            source="manual",
        )
    )
    session.commit()
    tomorrow = MONDAY + timedelta(days=1)
    monkeypatch.setattr(service, "household_today", lambda _session: tomorrow, raising=False)
    registry = FakeRegistry(latest=Quote("ACME", MONDAY, Decimal("12.5"), "yahoo"))

    assert refresh_prices(session, registry, MONDAY, enabled=True).fetched == 1
    assert registry.latest_requests == ["ACME"]
    assert service.price_status(session, MONDAY, enabled=True).securities == 1
    assert refresh_prices(session, registry, tomorrow, enabled=True).fetched == 0
    assert registry.latest_requests == ["ACME"]
    assert service.price_status(session, tomorrow, enabled=True).securities == 0


def test_no_registry_fails_every_symbol(session, held_security):
    account = _account(session)
    _hold(session, account, _security(session, None, quote_symbol="abc"))
    _hold(session, account, _security(session, held_security.symbol))

    assert refresh_prices(session, None, MONDAY, enabled=True) == PriceRefresh(
        0, ["abc", "vti"], False, asked=2
    )
    assert session.scalars(select(Price)).first() is None


def test_settings_defaults_and_env(monkeypatch, tmp_path):
    monkeypatch.delenv("DUCKETS_PRICES_ENABLED", raising=False)
    defaults = Settings(data_dir=tmp_path)
    assert defaults.prices_enabled is True

    monkeypatch.setenv("DUCKETS_PRICES_ENABLED", "false")
    assert Settings(data_dir=tmp_path).prices_enabled is False


def test_price_status_current_and_stale(session, held_security):
    account = _account(session)
    missing = _security(session, "fund", quote_symbol="abc")
    current = _security(session, "cf")
    _hold(session, account, missing)
    _hold(session, account, current)
    _price(session, held_security, FRIDAY, "quicken")
    _price(session, current, MONDAY, "manual")
    session.commit()

    assert service.price_status(session, MONDAY, enabled=True) == service.PriceStatus(
        True, None, 3, 1, ("abc", "vti")
    )


def test_price_status_missing_price(session, held_security):
    _hold(session, _account(session), _security(session, "vti"))
    session.commit()

    assert service.price_status(session, MONDAY, enabled=True) == service.PriceStatus(
        True, None, 2, 0, ("vti",)
    )


@pytest.mark.parametrize(("earlier", "later"), [("yahoo", "finnhub"), ("finnhub", "yahoo")])
def test_price_status_last_refreshed(session, held_security, earlier, later):
    latest = datetime(2026, 6, 8, 16, tzinfo=UTC)
    _price(session, held_security, MONDAY, earlier).fetched_at = latest.replace(hour=12)
    _price(session, held_security, FRIDAY, later).fetched_at = latest
    for provider in ("manual", "quicken", "snapshot"):
        _price(session, held_security, MONDAY, provider).fetched_at = latest.replace(hour=18)
    session.commit()

    assert service.price_status(session, MONDAY, enabled=True) == service.PriceStatus(
        True, latest, 1, 1, ()
    )


def test_price_status_disabled_still_counts(session, held_security):
    missing = _security(session, "abc")
    _hold(session, _account(session), missing)
    refreshed = datetime(2026, 6, 8, 16, tzinfo=UTC)
    _price(session, held_security, MONDAY, "yahoo").fetched_at = refreshed
    session.commit()
    pending = _price(session, missing, MONDAY, "manual")

    assert service.price_status(session, MONDAY, enabled=False) == service.PriceStatus(
        False, refreshed, 2, 1, ("abc",)
    )
    assert pending in session.new
