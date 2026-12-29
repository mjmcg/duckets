import ast
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from duckets.dev.demo import DEMO_TODAY, DemoIds
from duckets.models import (
    Account,
    AccountSource,
    Bucket,
    EngineRun,
    HoldingSnapshot,
    Price,
    Security,
)
from duckets.portfolio.runner import run_engine
from duckets.services.common import Note, Origin
from duckets.services.valuation import AccountValue, latest_engine_run, source_values, value_account


@pytest.fixture
def demo_run(session: Session, demo: DemoIds) -> EngineRun:
    run = latest_engine_run(session)
    assert run is not None
    return run


def _security_id(session: Session, symbol: str) -> int:
    return session.scalars(select(Security.id).where(Security.symbol == symbol)).one()


def _split_account(
    balances: tuple[str | None, ...], days: tuple[date, ...] | None = None
) -> Account:
    bucket = Bucket(key="taxable")
    sources = [
        AccountSource(
            id=index,
            account_id=1,
            kind="whole",
            bucket=bucket,
            balance=Decimal(balance) if balance is not None else None,
            as_of=day,
        )
        for index, (balance, day) in enumerate(
            zip(balances, days or (DEMO_TODAY,) * len(balances), strict=True), start=1
        )
    ]
    return Account(id=1, sources=list(reversed(sources)))


def _account_value(total: str) -> AccountValue:
    return AccountValue(1, Decimal(total), (), Decimal(total), "snapshot", ())


def test_demo_joint_brokerage_value(session: Session, demo: DemoIds, demo_run: EngineRun):
    value = value_account(session, demo.joint_brokerage, demo_run, DEMO_TODAY)

    assert value.total == Decimal("30000")
    assert value.cash == Decimal("5000")
    assert value.units_origin == "snapshot"
    assert value.notes == ()
    (holding,) = value.holdings
    assert holding.security_id == _security_id(session, "VTI")
    assert holding.units == Decimal("100")
    assert holding.price == Decimal("250")
    assert holding.price_origin == Origin("manual", DEMO_TODAY)
    assert holding.market_value == Decimal("25000")
    assert holding.cost_basis == Decimal("20000")


def test_missing_price_valued_at_cost(session: Session, demo: DemoIds, demo_run: EngineRun):
    acme_id = _security_id(session, "ACME")
    session.execute(delete(Price).where(Price.security_id == acme_id))

    value = value_account(session, demo.alex_brokerage, demo_run, DEMO_TODAY)

    assert value.total == Decimal("5000")
    (holding,) = value.holdings
    assert holding.security_id == acme_id
    assert holding.price is None
    assert holding.price_origin is None
    assert holding.notes == value.notes == (Note("MISSING_QUOTE", "valued at its cost"),)


def test_no_price_no_cost_is_zero_with_note(session: Session):
    # An excluded account has snapshot holdings but no engine-derived cost fallback.
    account = Account(
        name="Test holdings",
        tracking_mode="holdings",
        account_type="CHECKING",
        is_included=False,
        source="manual",
    )
    security = Security(symbol="cf", name="Test fund", security_type="stock", source="manual")
    session.add_all((account, security))
    session.flush()
    session.add(
        HoldingSnapshot(
            account_id=account.id,
            security_id=security.id,
            date=DEMO_TODAY,
            origin="snapshot",
            quantity=Decimal("10"),
        )
    )
    assert run_engine(session, DEMO_TODAY, "America/New_York").status == "ok"
    run = latest_engine_run(session)
    assert run is not None

    value = value_account(session, account.id, run, DEMO_TODAY)

    (holding,) = value.holdings
    assert holding.cost_basis is None
    assert holding.market_value == value.total == Decimal("0")
    assert holding.notes == (Note("MISSING_QUOTE", "not valued: no price or cost"),)


def test_account_notes_keep_first_of_each_code(session: Session):
    account = Account(
        name="Test holdings",
        tracking_mode="holdings",
        account_type="BROKERAGENORMAL",
        is_included=False,
        source="manual",
    )
    cf = Security(symbol="cf", name="Test fund", security_type="stock", source="manual")
    abc = Security(symbol="abc", name="Test stock", security_type="stock", source="manual")
    session.add_all((account, cf, abc))
    session.flush()
    for security_id, price_day in ((cf.id, date(2026, 6, 5)), (abc.id, date(2026, 6, 4))):
        session.add_all(
            (
                HoldingSnapshot(
                    account_id=account.id,
                    security_id=security_id,
                    date=DEMO_TODAY,
                    origin="snapshot",
                    quantity=Decimal("10"),
                ),
                Price(
                    security_id=security_id,
                    date=price_day,
                    provider="manual",
                    close=Decimal("20"),
                ),
            )
        )
    assert run_engine(session, DEMO_TODAY, "America/New_York").status == "ok"
    run = latest_engine_run(session)
    assert run is not None

    value = value_account(session, account.id, run, DEMO_TODAY)

    first_note = Note("STALE_PRICE", "last price from 2026-06-05")
    assert [(holding.security_id, holding.notes) for holding in value.holdings] == [
        (cf.id, (first_note,)),
        (abc.id, (Note("STALE_PRICE", "last price from 2026-06-04"),)),
    ]
    assert value.notes == (first_note,)


def test_account_with_no_rows(session: Session):
    account = Account(
        name="Empty holdings",
        tracking_mode="holdings",
        account_type="BROKERAGENORMAL",
        is_included=True,
        source="manual",
    )
    session.add(account)
    assert run_engine(session, DEMO_TODAY, "America/New_York").status == "ok"
    run = latest_engine_run(session)
    assert run is not None

    value = value_account(session, account.id, run, DEMO_TODAY)

    assert value.cash == Decimal("0")
    assert value.holdings == ()
    assert value.total == Decimal("0")
    assert value.units_origin == "none"
    assert value.notes == ()


@pytest.mark.parametrize(
    ("today", "price_day", "notes"),
    [
        (DEMO_TODAY, date(2026, 6, 5), (Note("STALE_PRICE", "last price from 2026-06-05"),)),
        (date(2026, 6, 14), date(2026, 6, 12), ()),
        (
            date(2026, 6, 14),
            date(2026, 6, 11),
            (Note("STALE_PRICE", "last price from 2026-06-11"),),
        ),
    ],
)
def test_stale_price_noted(
    session: Session,
    demo: DemoIds,
    demo_run: EngineRun,
    today: date,
    price_day: date,
    notes: tuple[Note, ...],
):
    price = session.scalars(select(Price).where(Price.security_id == _security_id(session, "VTI")))
    price.one().date = price_day

    value = value_account(session, demo.joint_brokerage, demo_run, today)

    (holding,) = value.holdings
    assert holding.notes == value.notes == notes
    assert holding.price_origin == Origin("manual", price_day)
    assert holding.market_value == Decimal("25000")


def test_closed_account_is_worth_nothing_today(
    session: Session, demo: DemoIds, demo_run: EngineRun
):
    # $5,000 and 100 shares are still in it, at a price old enough for a note.
    price = session.scalars(select(Price).where(Price.security_id == _security_id(session, "VTI")))
    price.one().date = date(2026, 6, 5)
    assert value_account(session, demo.joint_brokerage, demo_run, DEMO_TODAY).notes
    session.get_one(Account, demo.joint_brokerage).is_closed = True

    value = value_account(session, demo.joint_brokerage, demo_run, DEMO_TODAY)

    nothing = Decimal("0")
    assert value == AccountValue(demo.joint_brokerage, nothing, (), nothing, "none", ())


def test_market_value_and_total_keep_every_decimal_digit(
    session: Session, demo: DemoIds, demo_run: EngineRun
):
    vti_id = _security_id(session, "VTI")
    quantity_and_close = Decimal("10000000000.0000000001")
    session.scalars(
        select(Price).where(Price.security_id == vti_id)
    ).one().close = quantity_and_close
    for row in session.scalars(
        select(HoldingSnapshot).where(
            HoldingSnapshot.account_id == demo.joint_brokerage,
            HoldingSnapshot.origin == "snapshot",
        )
    ):
        row.quantity = Decimal("0.01") if row.security_id is None else quantity_and_close

    value = value_account(session, demo.joint_brokerage, demo_run, DEMO_TODAY)

    (holding,) = value.holdings
    assert holding.market_value == Decimal("100000000000000000002.00000000000000000001")
    assert value.total == Decimal("100000000000000000002.01000000000000000001")


def test_liability_total_negative(session: Session, demo: DemoIds, demo_run: EngineRun):
    value = value_account(session, demo.credit_card, demo_run, DEMO_TODAY)

    assert value.total == Decimal("-2000")


def test_401k_split_70_30(session: Session, demo: DemoIds, demo_run: EngineRun):
    account = session.get_one(Account, demo.alex_401k)
    value = value_account(session, account.id, demo_run, DEMO_TODAY)

    assert value.total == Decimal("50000")
    pre_tax, roth = source_values(account, value, DEMO_TODAY)
    assert (pre_tax.kind, pre_tax.bucket_key, pre_tax.value) == (
        "pre_tax",
        "tax_deferred",
        Decimal("35000.00"),
    )
    assert (roth.kind, roth.bucket_key, roth.value) == ("roth", "tax_free", Decimal("15000.00"))
    assert pre_tax.notes == roth.notes == ()


def test_split_parts_sum_exactly():
    account = _split_account(("1", "1", "1"))
    value = _account_value("100.01")

    parts = source_values(account, value, DEMO_TODAY)

    assert [(part.source_id, part.value) for part in parts] == [
        (1, Decimal("33.34")),
        (2, Decimal("33.34")),
        (3, Decimal("33.33")),
    ]
    assert sum(part.value for part in parts) == value.total


@pytest.mark.parametrize(
    ("total", "expected"),
    [
        ("100.05", ("50.02", "50.03")),
        ("-100.05", ("-50.02", "-50.03")),
        ("0.0100000000000000000000000000002", ("0.01", "0.0000000000000000000000000000002")),
    ],
)
def test_split_rounds_half_even_without_losing_subcent_remainder(
    total: str, expected: tuple[str, str]
):
    parts = source_values(_split_account(("1", "1")), _account_value(total), DEMO_TODAY)

    assert tuple(part.value for part in parts) == tuple(map(Decimal, expected))


def _assert_split_falls_back(balances: tuple[str | None, ...]):
    first, second = source_values(_split_account(balances), _account_value("100.01"), DEMO_TODAY)

    assert (first.source_id, first.value) == (1, Decimal("100.01"))
    assert (second.source_id, second.value) == (2, Decimal("0"))
    assert first.split_as_of is second.split_as_of is None
    assert (
        first.notes
        == second.notes
        == (
            Note("SPLIT_MISSING", "source balances missing; whole value shown in the first source"),
        )
    )


def test_split_missing_balance():
    _assert_split_falls_back(("1", None))


def test_split_zero_balances():
    _assert_split_falls_back(("0", "0"))


@pytest.mark.parametrize(("age", "is_stale"), [(91, True), (90, False)])
def test_split_older_than_90_days_is_stale(age: int, is_stale: bool):
    oldest = DEMO_TODAY - timedelta(days=age)
    account = _split_account(("1", "1"), (DEMO_TODAY, oldest))

    first, second = source_values(account, _account_value("100"), DEMO_TODAY)

    assert first.split_as_of == second.split_as_of == oldest
    expected = (
        (Note("STALE_SPLIT", f"source balances from {oldest.isoformat()}"),) if is_stale else ()
    )
    assert first.notes == second.notes == expected


def test_single_source_gets_whole_total(session: Session, demo: DemoIds, demo_run: EngineRun):
    account = session.get_one(Account, demo.checking)
    value = value_account(session, account.id, demo_run, DEMO_TODAY)

    (source,) = source_values(account, value, DEMO_TODAY)

    assert source.value == Decimal("10000")
    assert source.split_as_of is None
    assert source.notes == ()


def test_no_engine_run(session: Session):
    assert latest_engine_run(session) is None
    now = datetime(2026, 6, 15, tzinfo=UTC)
    session.add(EngineRun(as_of=DEMO_TODAY, status="failed", started_at=now))
    session.flush()
    assert latest_engine_run(session) is None

    older, newest, running = (
        EngineRun(as_of=day, status=status, started_at=now)
        for day, status in (
            (DEMO_TODAY, "ok"),
            (DEMO_TODAY - timedelta(days=1), "ok"),
            (DEMO_TODAY, "running"),
        )
    )
    session.add_all((older, newest, running))
    session.flush()
    assert latest_engine_run(session) is newest


def test_services_do_not_import_fastapi():
    services = Path(__file__).resolve().parents[2] / "src" / "duckets" / "services"
    for filename in ("common.py", "valuation.py"):
        path = services / filename
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Import):
                assert all(alias.name.split(".")[0] != "fastapi" for alias in node.names), path
            elif isinstance(node, ast.ImportFrom):
                assert (node.module or "").split(".")[0] != "fastapi", path
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                assert node.func.attr not in {"today", "commit"}, path
