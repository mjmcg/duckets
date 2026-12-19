from datetime import UTC, date, datetime
from decimal import Decimal

import pytest
from sqlalchemy import select

from duckets.models import Account, EngineRun, HoldingSnapshot, Lot, ReconciliationRow, Security

AS_OF = date(2026, 1, 2)
OLDER = date(2026, 1, 1)


def _account(session, name, tracking_mode="transactions"):
    account = Account(
        name=name, account_type="brokerage", tracking_mode=tracking_mode, source="manual"
    )
    session.add(account)
    session.flush()
    return account


@pytest.fixture
def account(session):
    return _account(session, "Test brokerage")


@pytest.fixture
def securities(session):
    securities = [
        Security(name=symbol, symbol=symbol, security_type="etf", source="manual")
        for symbol in ("vti", "abc", "fund", "cf")
    ]
    session.add_all(securities)
    session.flush()
    return securities


def _run(session, as_of=AS_OF):
    run = EngineRun(started_at=datetime(2026, 1, 2, tzinfo=UTC), as_of=as_of, status="ok")
    session.add(run)
    session.flush()
    return run


@pytest.fixture
def engine_run(session):
    return _run(session)


def _holding(session, account, security, origin, units, cost=None, *, day=AS_OF):
    holding = HoldingSnapshot(
        account_id=account.id,
        security_id=security.id if security is not None else None,
        date=day,
        origin=origin,
        quantity=Decimal(units),
        cost_basis=Decimal(cost) if cost is not None else None,
    )
    session.add(holding)
    return holding


def test_match(session, account, securities, engine_run):
    from duckets.portfolio.numbers import reconcile

    vti, abc, *_ = securities
    _holding(session, account, vti, "quicken", "10", "100")
    _holding(session, account, vti, "engine", "10", "100")
    _holding(session, account, abc, "quicken", "20")
    _holding(session, account, abc, "engine", "20", "50")

    row, cost_missing = reconcile(session, engine_run)

    assert (row.engine_run_id, row.account_id, row.security_id) == (
        engine_run.id,
        account.id,
        vti.id,
    )
    assert (row.quicken_units, row.engine_units) == (Decimal("10"), Decimal("10"))
    assert (row.quicken_cost, row.engine_cost) == (Decimal("100"), Decimal("100"))
    assert row.status == "match"
    assert (cost_missing.quicken_cost, cost_missing.engine_cost, cost_missing.status) == (
        None,
        Decimal("50"),
        "match",
    )


def test_reconcile_skips_an_excluded_accounts_snapshot(session, securities, engine_run):
    from duckets.portfolio.numbers import reconcile

    excluded = _account(session, "Excluded", tracking_mode="transactions")
    excluded.is_included = False
    (security, *_) = securities
    _holding(session, excluded, security, "quicken", "10")
    _holding(session, excluded, security, "engine", "9")

    assert reconcile(session, engine_run) == []


@pytest.mark.parametrize(
    ("units", "cost"),
    [("10.000000001", "100.004"), ("10.000001", "100.01")],
    ids=["below-tolerances", "at-tolerances"],
)
def test_tiny_differences_match(session, account, securities, engine_run, units, cost):
    from duckets.portfolio.numbers import reconcile

    vti = securities[0]
    _holding(session, account, vti, "quicken", "10", "100")
    _holding(session, account, vti, "engine", units, cost)

    (row,) = reconcile(session, engine_run)
    assert row.status == "match"
    assert (row.engine_units, row.engine_cost) == (Decimal(units), Decimal(cost))


def test_units_differ(session, account, securities, engine_run):
    from duckets.portfolio.numbers import reconcile

    vti = securities[0]
    _holding(session, account, vti, "quicken", "-10", "100")
    _holding(session, account, vti, "engine", "-10.0000011", "200")

    (row,) = reconcile(session, engine_run)
    assert row.status == "units_differ"


def test_cost_differ(session, account, securities, engine_run):
    from duckets.portfolio.numbers import reconcile

    vti = securities[0]
    _holding(session, account, vti, "quicken", "10", "100")
    _holding(session, account, vti, "engine", "10", "99.989")

    (row,) = reconcile(session, engine_run)
    assert row.status == "cost_differ"


@pytest.mark.parametrize(
    ("quicken_units", "engine_units", "engine_cost", "status"),
    [
        ("0", "0.0000010000000000000000000000000001", "100", "only_in_engine"),
        ("10", "10.0000010000000000000000000000000001", "100", "units_differ"),
        ("10", "10", "100.010000000000000000000000000001", "cost_differ"),
    ],
    ids=["zero-threshold", "units-tolerance", "cost-tolerance"],
)
def test_reconcile_preserves_exact_decimal_boundaries(
    session, account, securities, engine_run, quicken_units, engine_units, engine_cost, status
):
    from duckets.portfolio.numbers import reconcile

    vti = securities[0]
    _holding(session, account, vti, "quicken", quicken_units, "100")
    _holding(session, account, vti, "engine", engine_units, engine_cost)
    session.flush()
    session.expire_all()

    assert [row.status for row in reconcile(session, engine_run)] == [status]


@pytest.mark.parametrize(
    "engine_units",
    [None, "0.0000000001", "-0.000001"],
    ids=["missing", "tiny", "negative-at-tolerance"],
)
def test_only_in_quicken(session, account, securities, engine_run, engine_units):
    from duckets.portfolio.numbers import reconcile

    vti = securities[0]
    _holding(session, account, vti, "quicken", "10", "100")
    if engine_units is not None:
        _holding(session, account, vti, "engine", engine_units, "50")

    (row,) = reconcile(session, engine_run)
    assert row.status == "only_in_quicken"
    assert (row.engine_units, row.engine_cost) == (
        (None, None) if engine_units is None else (Decimal(engine_units), Decimal("50"))
    )


def test_only_in_engine(session, account, securities, engine_run):
    from duckets.portfolio.numbers import reconcile

    vti, abc, fund, cf = securities
    _holding(session, account, vti, "engine", "10", "50")
    _holding(session, account, abc, "quicken", "0.000001", "20")
    _holding(session, account, abc, "engine", "10", "60")
    _holding(session, account, fund, "quicken", "-0.000001")
    _holding(session, account, fund, "engine", "0")
    _holding(session, account, cf, "engine", "0.000001")

    rows = reconcile(session, engine_run)
    assert [(row.security_id, row.status, row.quicken_units, row.quicken_cost) for row in rows] == [
        (vti.id, "only_in_engine", None, None),
        (abc.id, "only_in_engine", Decimal("0.000001"), Decimal("20")),
    ]


def test_cash_row(session, account, securities, engine_run):
    from duckets.portfolio.numbers import reconcile

    vti = securities[0]
    _holding(session, account, vti, "quicken", "10")
    _holding(session, account, vti, "engine", "10")
    _holding(session, account, None, "quicken", "20", "20")
    _holding(session, account, None, "engine", "20", "50")

    cash, security = reconcile(session, engine_run)
    assert (cash.security_id, cash.quicken_units, cash.engine_units, cash.status) == (
        None,
        Decimal("20"),
        Decimal("20"),
        "match",
    )
    assert (cash.quicken_cost, cash.engine_cost) == (Decimal("20"), Decimal("50"))
    assert security.security_id == vti.id


def test_holdings_accounts_skipped(session, securities, engine_run):
    from duckets.portfolio.numbers import reconcile

    holdings = _account(session, "Test holdings", "holdings")
    engine_only = _account(session, "Test engine")
    vti = securities[0]
    _holding(session, holdings, vti, "quicken", "10")
    _holding(session, holdings, vti, "engine", "20")
    _holding(session, engine_only, vti, "engine", "20")

    assert reconcile(session, engine_run) == []


def test_older_quicken_dates_ignored(session, account, securities, engine_run):
    from duckets.portfolio.numbers import reconcile

    earlier = _account(session, "Test earlier")
    vti, abc, *_ = securities
    _holding(session, earlier, vti, "quicken", "20", day=OLDER)
    _holding(session, earlier, vti, "engine", "20")
    _holding(session, account, vti, "quicken", "50", day=OLDER)
    _holding(session, account, abc, "quicken", "50", day=OLDER)
    _holding(session, account, vti, "engine", "50", day=OLDER)
    _holding(session, account, vti, "quicken", "10")
    _holding(session, account, vti, "engine", "10")

    rows = reconcile(session, engine_run)
    assert [(row.account_id, row.security_id, row.quicken_units, row.status) for row in rows] == [
        (account.id, vti.id, Decimal("10"), "match"),
        (earlier.id, vti.id, Decimal("20"), "match"),
    ]


def test_reconcile_uses_only_engine_rows_on_as_of(session, account, securities, engine_run):
    from duckets.portfolio.numbers import reconcile

    later = date(2026, 1, 3)
    vti, abc, fund, _ = securities
    _holding(session, account, vti, "quicken", "10")
    _holding(session, account, vti, "engine", "10")
    _holding(session, account, vti, "engine", "20", day=OLDER)
    _holding(session, account, vti, "engine", "30", day=later)
    _holding(session, account, abc, "engine", "20", day=OLDER)
    _holding(session, account, fund, "engine", "30", day=later)

    rows = reconcile(session, engine_run)
    assert [(row.security_id, row.engine_units, row.status) for row in rows] == [
        (vti.id, Decimal("10"), "match"),
    ]


def test_rows_stored_and_replaced(session, account, securities, engine_run):
    from duckets.portfolio.numbers import differences, reconcile

    other_run = _run(session)
    vti, abc, *_ = securities
    _holding(session, account, abc, "quicken", "20")
    _holding(session, account, vti, "quicken", "10")
    _holding(session, account, None, "quicken", "50")
    engine_holding = _holding(session, account, vti, "engine", "20")
    reconcile(session, other_run)
    assert [row.status for row in reconcile(session, engine_run)] == [
        "only_in_quicken",
        "units_differ",
        "only_in_quicken",
    ]

    engine_holding.quantity = Decimal("10")
    rows = reconcile(session, engine_run)
    with session.no_autoflush:
        stored = session.scalars(
            select(ReconciliationRow).where(ReconciliationRow.engine_run_id == engine_run.id)
        ).all()
        assert {row.id for row in stored} == {row.id for row in rows}
        assert len(stored) == 3
        assert [row.security_id for row in differences(session, engine_run)] == [None, abc.id]
        assert [row.status for row in differences(session, other_run)] == [
            "only_in_quicken",
            "units_differ",
            "only_in_quicken",
        ]


def test_shown_units_by_account_kind(session, account, securities, engine_run):
    from duckets.portfolio.numbers import ShownHolding, shown_holdings

    quicken = account
    holdings = _account(session, "Test holdings", "holdings")
    engine = _account(session, "Test engine")
    vti, abc, *_ = securities
    _holding(session, quicken, vti, "quicken", "80", day=OLDER)
    _holding(session, quicken, vti, "quicken", "10")
    _holding(session, quicken, abc, "quicken", "-0.000001")
    _holding(session, quicken, None, "quicken", "100")
    _holding(session, quicken, vti, "snapshot", "50")
    _holding(session, quicken, abc, "engine", "50")
    _holding(session, holdings, abc, "snapshot", "80", day=OLDER)
    _holding(session, holdings, vti, "snapshot", "20")
    _holding(session, holdings, vti, "engine", "60")
    _holding(session, engine, vti, "engine", "80", day=OLDER)
    _holding(session, engine, vti, "engine", "-30")
    _holding(session, engine, vti, "snapshot", "60")

    assert shown_holdings(session, quicken.id, engine_run) == [
        ShownHolding(quicken.id, None, Decimal("100"), "quicken", None, None),
        ShownHolding(quicken.id, vti.id, Decimal("10"), "quicken", None, None),
    ]
    assert shown_holdings(session, holdings.id, engine_run) == [
        ShownHolding(holdings.id, vti.id, Decimal("20"), "snapshot", None, None),
    ]
    assert shown_holdings(session, engine.id, engine_run) == [
        ShownHolding(engine.id, vti.id, Decimal("-30"), "engine", None, None),
    ]


def test_shown_cost_prefers_quicken_lots_then_snapshot_then_engine(
    session, account, securities, engine_run
):
    from duckets.portfolio.numbers import ShownHolding, shown_holdings

    vti, abc, fund, cf = securities
    for security in (cf, fund, abc, vti, None):
        _holding(session, account, security, "quicken", "10", "110")
    _holding(session, account, vti, "snapshot", "10", "150")
    _holding(session, account, abc, "snapshot", "10", "200")
    _holding(session, account, abc, "snapshot", "10", "250", day=OLDER)
    _holding(session, account, fund, "snapshot", "10", "250", day=OLDER)
    _holding(session, account, fund, "snapshot", "10")
    _holding(session, account, abc, "engine", "10", "300")
    _holding(session, account, fund, "engine", "10", "300")
    _holding(session, account, cf, "engine", "10", "350", day=OLDER)
    _holding(session, account, None, "engine", "10", "400")
    for security, origin, open_units, cost in [
        (vti, "quicken", "2", "40"),
        (vti, "quicken", "3", "60"),
        (abc, "quicken", "0", "90"),
        (abc, "quicken", "0.000001", "90"),
        (abc, "snapshot", "5", "90"),
    ]:
        session.add(
            Lot(
                account_id=account.id,
                security_id=security.id,
                origin=origin,
                source=origin,
                acquired=OLDER,
                quantity=Decimal("10"),
                open_quantity=Decimal(open_units),
                cost_basis=Decimal(cost),
            )
        )

    assert shown_holdings(session, account.id, engine_run) == [
        ShownHolding(account.id, None, Decimal("10"), "quicken", None, None),
        ShownHolding(account.id, vti.id, Decimal("10"), "quicken", Decimal("100"), "quicken"),
        ShownHolding(account.id, abc.id, Decimal("10"), "quicken", Decimal("200"), "snapshot"),
        ShownHolding(account.id, fund.id, Decimal("10"), "quicken", Decimal("300"), "engine"),
        ShownHolding(account.id, cf.id, Decimal("10"), "quicken", None, None),
    ]


def test_shown_cost_sums_quicken_lots_exactly(session, account, securities, engine_run):
    from duckets.portfolio.numbers import shown_holdings

    vti = securities[0]
    _holding(session, account, vti, "quicken", "2")
    for cost in ("100", "0.0000000000000000000000000001"):
        session.add(
            Lot(
                account_id=account.id,
                security_id=vti.id,
                origin="quicken",
                source="quicken",
                acquired=OLDER,
                quantity=Decimal("1"),
                open_quantity=Decimal("1"),
                cost_basis=Decimal(cost),
            )
        )
    session.flush()
    session.expire_all()

    (holding,) = shown_holdings(session, account.id, engine_run)
    assert holding.cost_basis == Decimal("100.0000000000000000000000000001")


@pytest.mark.parametrize("source", ["quicken", "snapshot", "engine"])
def test_shown_cost_ignores_other_accounts(session, securities, engine_run, source):
    from duckets.portfolio.numbers import shown_holdings

    account = _account(session, "Test first holdings", "holdings")
    other = _account(session, "Test second holdings", "holdings")
    vti = securities[0]
    _holding(
        session, account, vti, "snapshot", "10", "200" if source == "snapshot" else None, day=OLDER
    )
    _holding(session, other, vti, "snapshot", "20", "400")
    _holding(session, other, vti, "engine", "20", "500")
    lots = [(other, "300")]
    if source == "quicken":
        lots.append((account, "100"))
    for owner, cost in lots:
        session.add(
            Lot(
                account_id=owner.id,
                security_id=vti.id,
                origin="quicken",
                source="quicken",
                acquired=OLDER,
                quantity=Decimal("10"),
                open_quantity=Decimal("10"),
                cost_basis=Decimal(cost),
            )
        )

    (holding,) = shown_holdings(session, account.id, engine_run)
    expected = {
        "quicken": (Decimal("100"), "quicken"),
        "snapshot": (Decimal("200"), "snapshot"),
        "engine": (None, None),
    }
    assert (holding.cost_basis, holding.cost_source) == expected[source]
