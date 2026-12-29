from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_UP, Decimal, localcontext

import pytest
from sqlalchemy import delete, select

import duckets.services.details as details
from duckets.dev.demo import DEMO_TODAY
from duckets.models import (
    Account,
    AccountOwner,
    AccountSource,
    AccountValuation,
    Activity,
    Bucket,
    DeferredCompPlan,
    Employer,
    EquityAward,
    HoldingSnapshot,
    ImportRun,
    Lot,
    Price,
    RealEstate,
    RealEstateImprovement,
    ReconciliationRow,
    Security,
)
from duckets.portfolio.runner import run_engine
from duckets.services.accounts import set_concentration_threshold
from duckets.services.common import Note, Origin
from duckets.services.details import (
    BucketHolding,
    Close,
    OwnerRow,
    account_detail,
    bucket_detail,
    net_worth_history,
    security_detail,
)
from duckets.services.insights import insights
from duckets.services.rules import account_access_rule
from duckets.services.standing import award_label, where_you_stand
from duckets.services.valuation import latest_engine_run

D = Decimal
NO_RUN = Note("NO_ENGINE_RUN", "no engine run yet")
EARLY = date(2026, 1, 2)


def _security(session, symbol):
    return session.scalars(select(Security).where(Security.symbol == symbol)).one()


def _snapshot(session, account_id, security_id):
    return session.scalars(
        select(HoldingSnapshot).where(
            HoldingSnapshot.account_id == account_id,
            HoldingSnapshot.security_id == security_id,
            HoldingSnapshot.origin == "snapshot",
        )
    ).one()


def _valuation(session, account_id, day, cash, market_value):
    run = latest_engine_run(session)
    assert run is not None
    session.add(
        AccountValuation(
            engine_run_id=run.id,
            account_id=account_id,
            date=day,
            cash=D(cash),
            market_value=D(market_value),
            cost_basis=D("0"),
            status="complete",
        )
    )


def _early_valuations(session, demo):
    _valuation(session, demo.joint_brokerage, EARLY, "5000", "20000")
    _valuation(session, demo.alex_401k, EARLY, "0", "45000")


def test_account_detail_demo_401k(session, demo):
    fund = _security(session, "FUND")
    for origin, acquired, units, opened, cost in (
        ("quicken", date(2020, 1, 2), "600", "600", "24000"),
        ("snapshot", date(2021, 1, 4), "400", "400", "16000"),
        ("engine", date(2022, 1, 3), "1000", "1000", "40000"),
        ("quicken", date(2020, 2, 2), "100", "0", "4000"),
        ("quicken", date(2020, 3, 2), "100", "0.000001", "4000"),
        ("quicken", date(2020, 4, 2), "100", "-1", "4000"),
    ):
        session.add(
            Lot(
                account_id=demo.alex_401k,
                security_id=fund.id,
                origin=origin,
                acquired=acquired,
                quantity=D(units),
                open_quantity=D(opened),
                cost_basis=D(cost),
                source="manual",
                source_ref=f"demo-lot-{acquired.isoformat()}",
            )
        )
    account = session.get_one(Account, demo.alex_401k)
    account.sources[0].last_checked = date(2026, 6, 14)

    detail = account_detail(session, account.id, DEMO_TODAY)

    assert detail.name == "Alex 401(k)"
    assert detail.owners == (OwnerRow(demo.alex, "Alex", D("1")),)
    assert (detail.total, detail.cash, detail.value_origin) == (
        50000,
        0,
        Origin("snapshot", DEMO_TODAY),
    )
    (holding,) = detail.holdings
    assert (holding.security_id, holding.symbol, holding.name) == (fund.id, "FUND", "Plan Fund")
    assert (holding.units, holding.price, holding.market_value) == (1000, 50, 50000)
    assert (holding.cost_basis, holding.unrealized_gain, holding.price_origin) == (
        24000,
        26000,
        Origin("manual", DEMO_TODAY),
    )
    pretax, roth = detail.sources
    assert (pretax.kind, pretax.bucket_key, pretax.balance, pretax.value) == (
        "pre_tax",
        "tax_deferred",
        70000,
        35000,
    )
    assert (pretax.source, pretax.source_note, pretax.as_of, pretax.last_checked) == (
        "manual",
        "demo",
        date(2026, 5, 16),
        date(2026, 6, 14),
    )
    assert pretax.access_rule == account_access_rule(account, "tax_deferred", "pre_tax")
    assert (roth.kind, roth.bucket_key, roth.value) == ("roth", "tax_free", 15000)
    assert list(detail.lots) == ["quicken", "snapshot", "engine"]
    assert {
        origin: [lot.open_quantity for lot in lots] for origin, lots in detail.lots.items()
    } == {"quicken": [600], "snapshot": [400], "engine": [1000]}
    assert (detail.activities, detail.activity_count) == ((), 0)


def test_activities_capped_at_500(session, demo):
    newest = DEMO_TODAY - timedelta(days=1)
    for offset in range(501):
        session.add(
            Activity(
                account_id=demo.checking,
                date=newest - timedelta(days=offset),
                activity_type="deposit",
                amount=D("100"),
                is_placeholder=offset == 0,
                source="manual",
            )
        )

    detail = account_detail(session, demo.checking, DEMO_TODAY)

    assert len(detail.activities) == 500
    assert detail.activity_count == 501
    assert detail.activities[0].day == newest
    assert detail.activities[0].is_placeholder is True
    assert detail.activities[-1].day == newest - timedelta(days=499)


def test_account_detail_reconciliation_and_imports(session, demo):
    vti = _security(session, "VTI")
    run = latest_engine_run(session)
    assert run is not None
    session.add_all(
        ReconciliationRow(
            engine_run_id=run.id,
            account_id=demo.joint_brokerage,
            security_id=security_id,
            status=status,
            quicken_units=D("100"),
            engine_units=D("100") if security_id is None else D("90"),
        )
        for security_id, status in ((vti.id, "units_differ"), (None, "match"))
    )
    for i, source in enumerate(("snapshot", "snapshot", "snapshot", "quicken"), 1):
        session.add(
            ImportRun(
                started_at=datetime(2026, 6, i, tzinfo=UTC),
                source=source,
                file_label=f"Demo {i}",
                status="ok",
            )
        )

    detail = account_detail(session, demo.joint_brokerage, DEMO_TODAY)

    assert [(row.symbol, row.status) for row in detail.reconciliation] == [
        (None, "match"),
        ("VTI", "units_differ"),
    ]
    assert [row.file_label for row in detail.import_runs] == ["Demo 3", "Demo 2", "Demo 1"]


def test_unavailable_note_only_on_reconciled_accounts(session, demo):
    run = latest_engine_run(session)
    assert run is not None
    run.summary = '{"reconcile": "unavailable"}'
    reconciled = session.get_one(Account, demo.joint_brokerage)
    reconciled.is_included = True
    reconciled.tracking_mode = "transactions"
    excluded = session.get_one(Account, demo.checking)
    excluded.is_included = False
    excluded.tracking_mode = "transactions"
    holdings = session.get_one(Account, demo.alex_401k)
    holdings.is_included = True
    holdings.tracking_mode = "holdings"

    note = Note(
        "RECONCILIATION_UNAVAILABLE",
        "Reconciliation is unavailable until the next Quicken read.",
    )
    assert note in account_detail(session, reconciled.id, DEMO_TODAY).notes
    assert note not in account_detail(session, excluded.id, DEMO_TODAY).notes
    assert note not in account_detail(session, holdings.id, DEMO_TODAY).notes


def test_account_detail_no_engine_run(session, demo):
    run = latest_engine_run(session)
    assert run is not None
    run.status = "failed"
    account = session.get_one(Account, demo.alex_401k)
    account.mapping_confirmed = False

    detail = account_detail(session, demo.alex_401k, DEMO_TODAY)

    assert (detail.total, detail.cash, detail.value_origin) == (None, None, None)
    assert (detail.holdings, detail.reconciliation) == ((), ())
    assert [source.value for source in detail.sources] == [None, None]
    assert detail.notes == (NO_RUN, Note("UNCONFIRMED", "Account mapping isn't confirmed yet."))
    security = security_detail(session, _security(session, "VTI").id, DEMO_TODAY)
    assert (security.holdings, security.units, security.market_value, security.notes) == (
        (),
        0,
        0,
        (NO_RUN,),
    )
    assert security.price is not None


def test_account_detail_masks_and_unknown(session, demo):
    account = session.get_one(Account, demo.checking)
    account.name = "Checking 123456789"
    account.source = "quicken"
    next(
        owner for owner in account.owners if owner.person_id == demo.alex
    ).person.name = "Alex 123456789"
    vti = _security(session, "VTI")
    vti.name = "Fund 123456789"
    session.add(
        Activity(
            account_id=account.id,
            date=DEMO_TODAY,
            activity_type="deposit",
            memo="Deposit 123456789",
            source="quicken",
        )
    )
    for label, source in zip("abcdef", ("quicken", "snapshot") * 3, strict=True):
        session.add(
            ImportRun(
                started_at=datetime(2026, 6, 14, tzinfo=UTC),
                source=source,
                file_label=f"Demo {label} 123456789",
                status="ok",
            )
        )

    detail = account_detail(session, demo.checking, DEMO_TODAY)

    assert detail.name == "Checking …6789"
    assert detail.owners[0] == OwnerRow(demo.alex, "Alex …6789", D("0.5"))
    assert detail.activities[0].memo == "Deposit …6789"
    assert [row.file_label for row in detail.import_runs] == [
        f"Demo {label} …6789" for label in "fedcb"
    ]
    joint = account_detail(session, demo.joint_brokerage, DEMO_TODAY)
    assert joint.holdings[0].name == "Fund …6789"
    assert security_detail(session, vti.id, DEMO_TODAY).name == "Fund …6789"
    for account_id in (999, 2**63, -(2**63) - 1, True):
        with pytest.raises(LookupError, match=r"^Account not found\.$"):
            account_detail(session, account_id, DEMO_TODAY)


def test_bucket_detail_taxable_unrealized_gain(session, demo):
    vti = _security(session, "VTI")
    acme = _security(session, "ACME")

    detail = bucket_detail(session, "taxable", DEMO_TODAY)

    assert detail.holdings == (
        BucketHolding(
            vti.id,
            "VTI",
            "Total Market Fund",
            D(100),
            D(25000),
            D(20000),
            D(5000),
            (demo.joint_brokerage,),
        ),
        BucketHolding(
            acme.id,
            "ACME",
            "Acme Corp",
            D(100),
            D(8000),
            D(5000),
            D(3000),
            (demo.alex_brokerage,),
        ),
    )
    assert (detail.cash, detail.unrealized_gain, detail.total) == (15000, 8000, 48000)


def test_bucket_detail_person_and_split(session, demo):
    personal = bucket_detail(session, "taxable", DEMO_TODAY, demo.alex)
    vti, _ = personal.holdings
    assert (vti.symbol, vti.units, vti.market_value, vti.cost_basis) == ("VTI", 50, 12500, 10000)
    assert (personal.cash, personal.unrealized_gain) == (7500, 5500)

    (fund,) = bucket_detail(session, "tax_deferred", DEMO_TODAY).holdings
    assert (fund.symbol, fund.units, fund.market_value, fund.cost_basis, fund.unrealized_gain) == (
        "FUND",
        700,
        35000,
        28000,
        7000,
    )


def test_bucket_detail_factor_one_keeps_precision(session, demo):
    vti_id = _security(session, "VTI").id
    snapshot = _snapshot(session, demo.joint_brokerage, vti_id)
    snapshot.quantity = D("1.0000023")
    snapshot.cost_basis = D("12.34567")

    detail = bucket_detail(session, "taxable", DEMO_TODAY)
    holding = next(row for row in detail.holdings if row.security_id == vti_id)

    assert (holding.units, holding.market_value, holding.cost_basis, holding.unrealized_gain) == (
        D("1.0000023"),
        D("250.000575"),
        D("12.34567"),
        D("237.654905"),
    )


def test_bucket_detail_uses_both_shares_with_half_even_rounding(session, demo):
    vti_id = _security(session, "VTI").id
    snapshot = _snapshot(session, demo.joint_brokerage, vti_id)
    snapshot.quantity = D("1.000002")
    snapshot.cost_basis = D("12.34")
    _snapshot(session, demo.joint_brokerage, None).quantity = D("1.9995")
    joint = session.get_one(Account, demo.joint_brokerage)
    joint.sources[0].balance = D("100")
    deferred = session.scalars(select(Bucket).where(Bucket.key == "tax_deferred")).one()
    joint.sources.append(
        AccountSource(kind="pre_tax", bucket=deferred, balance=D("100"), source="manual")
    )
    with localcontext(rounding=ROUND_UP):
        detail = bucket_detail(session, "taxable", DEMO_TODAY, demo.alex)
    holding = next(row for row in detail.holdings if row.security_id == vti_id)

    assert (holding.units, holding.market_value, holding.cost_basis, holding.unrealized_gain) == (
        D("0.250000"),
        D("62.50"),
        D("3.08"),
        D("59.42"),
    )
    assert detail.cash == D("5000.50")


def test_bucket_detail_zero_allocation_does_not_contribute_holdings(session, demo):
    abc = _security(session, "ABC")
    account = session.get_one(Account, demo.alex_401k)
    next(source for source in account.sources if source.kind == "roth").balance = None
    session.add(
        HoldingSnapshot(
            account_id=account.id,
            security_id=abc.id,
            date=DEMO_TODAY,
            origin="snapshot",
            quantity=D("10"),
        )
    )

    detail = bucket_detail(session, "tax_free", DEMO_TODAY)
    (holding,) = detail.holdings
    assert (
        holding.security_id,
        holding.cost_basis,
        holding.unrealized_gain,
        holding.account_ids,
    ) == (abc.id, 10000, 10000, (demo.sam_roth,))
    assert detail.unrealized_gain == 10000
    assert any(item.account_id == account.id and item.value == 0 for item in detail.items)
    alex = bucket_detail(session, "tax_free", DEMO_TODAY, demo.alex)
    assert (alex.holdings, alex.unrealized_gain) == ((), None)


def test_bucket_detail_missing_cost_and_price_do_not_imply_zero_gain(session, demo):
    vti = _security(session, "VTI")
    acme = _security(session, "ACME")
    session.add(
        HoldingSnapshot(
            account_id=demo.alex_brokerage,
            security_id=vti.id,
            date=DEMO_TODAY,
            origin="snapshot",
            quantity=D("10"),
        )
    )
    session.execute(delete(Price).where(Price.security_id == acme.id))

    detail = bucket_detail(session, "taxable", DEMO_TODAY)
    vti_holding, acme_holding = detail.holdings
    assert (
        vti_holding.units,
        vti_holding.market_value,
        vti_holding.cost_basis,
        vti_holding.unrealized_gain,
        vti_holding.account_ids,
    ) == (110, 27500, None, None, (demo.joint_brokerage, demo.alex_brokerage))
    assert (
        acme_holding.market_value,
        acme_holding.cost_basis,
        acme_holding.unrealized_gain,
    ) == (5000, 5000, None)
    assert detail.unrealized_gain is None
    account = account_detail(session, demo.alex_brokerage, DEMO_TODAY)
    unpriced = next(holding for holding in account.holdings if holding.security_id == acme.id)
    assert (unpriced.price, unpriced.cost_basis, unpriced.unrealized_gain) == (None, 5000, None)


def test_bucket_detail_skips_holdings_of_account_with_zero_total(session, demo):
    _snapshot(session, demo.joint_brokerage, None).quantity = D("-25000")

    detail = bucket_detail(session, "taxable", DEMO_TODAY)

    assert [holding.symbol for holding in detail.holdings] == ["ACME"]
    assert detail.cash == 10000


def test_bucket_detail_unknown(session, demo):
    with pytest.raises(LookupError, match=r"^Bucket not found\.$"):
        bucket_detail(session, "nope", DEMO_TODAY)
    for person_id in (999, 2**63, True):
        with pytest.raises(LookupError, match=r"^Person not found\.$"):
            bucket_detail(session, "taxable", DEMO_TODAY, person_id)


def test_security_detail_across_accounts(session, demo):
    vti = _security(session, "VTI")
    session.add(
        HoldingSnapshot(
            account_id=demo.sam_roth,
            security_id=vti.id,
            date=DEMO_TODAY,
            origin="snapshot",
            quantity=D("10"),
            cost_basis=D("2000"),
        )
    )
    assert run_engine(session, DEMO_TODAY, "America/New_York").status == "ok"

    detail = security_detail(session, vti.id, DEMO_TODAY)

    assert [(row.account_name, row.units, row.market_value) for row in detail.holdings] == [
        ("Joint brokerage", 100, 25000),
        ("Sam Roth IRA", 10, 2500),
    ]
    assert (detail.units, detail.market_value) == (110, 27500)
    assert detail.price is not None and detail.price.value == 250
    session.get_one(Account, demo.sam_roth).is_included = False
    assert security_detail(session, vti.id, DEMO_TODAY).units == 100


def test_closed_account_adds_nothing_to_a_security_or_a_house(session, demo):
    vti = _security(session, "VTI")
    lot = Lot(
        account_id=demo.joint_brokerage,
        security_id=vti.id,
        origin="quicken",
        acquired=EARLY,
        quantity=D("100"),
        open_quantity=D("100"),
        cost_basis=D("20000"),
        source="quicken",
    )
    session.add(lot)
    for account_id in (demo.joint_brokerage, demo.mortgage):
        session.get_one(Account, account_id).is_closed = True

    detail = security_detail(session, vti.id, DEMO_TODAY)
    assert (detail.holdings, detail.units, detail.market_value) == ((), 0, 0)
    home = details.real_estate_detail(session, demo.home, DEMO_TODAY)
    assert home.mortgage_balance == 0
    assert home.item is not None and home.item.value == 500000
    # Its own page says $0 and still lists its lots.
    account = account_detail(session, demo.joint_brokerage, DEMO_TODAY)
    assert (account.total, account.cash, account.holdings, account.notes) == (0, 0, (), ())
    assert [row.open_quantity for row in account.lots["quicken"]] == [100]


def test_security_closes_five_years(session, demo):
    vti = _security(session, "VTI")
    session.add_all(
        Price(security_id=vti.id, date=day, provider=provider, close=D(close))
        for day, provider, close in (
            (date(2021, 6, 14), "manual", 200),
            (date(2021, 6, 15), "manual", 201),
            (date(2024, 1, 2), "yahoo", 240),
            (date(2024, 1, 2), "manual", 239),
            (date(2026, 6, 16), "manual", 260),
        )
    )

    assert security_detail(session, vti.id, DEMO_TODAY).closes == (
        Close(date(2021, 6, 15), D(201), "manual"),
        Close(date(2024, 1, 2), D(240), "yahoo"),
        Close(DEMO_TODAY, D(250), "manual"),
    )
    for security_id in (999, 2**63, True):
        with pytest.raises(LookupError, match=r"^Security not found\.$"):
            security_detail(session, security_id, DEMO_TODAY)


def test_history_sums_to_buckets(session, demo):
    _early_valuations(session, demo)

    early, latest = net_worth_history(session, DEMO_TODAY)

    assert (early.day, early.total, early.by_bucket) == (
        EARLY,
        70000,
        {
            "taxable": 25000,
            "tax_deferred": 31500,
            "tax_free": 13500,
            "employer": 0,
            "real_estate": 0,
            "liabilities": 0,
        },
    )
    assert (latest.day, latest.total, latest.by_bucket) == (
        DEMO_TODAY,
        116000,
        {
            "taxable": 48000,
            "tax_deferred": 35000,
            "tax_free": 35000,
            "employer": 0,
            "real_estate": 0,
            "liabilities": -2000,
        },
    )
    assert all(point.total == sum(point.by_bucket.values()) for point in (early, latest))


def test_history_person_weighted(session, demo):
    _early_valuations(session, demo)

    alex = net_worth_history(session, DEMO_TODAY, demo.alex)
    sam = net_worth_history(session, DEMO_TODAY, demo.sam)
    household = net_worth_history(session, DEMO_TODAY)

    assert [point.total for point in alex] == [57500, 77000]
    assert alex[-1].by_bucket == {
        "taxable": 28000,
        "tax_deferred": 35000,
        "tax_free": 15000,
        "employer": 0,
        "real_estate": 0,
        "liabilities": -1000,
    }
    assert sam[-1].total == 39000
    assert [a.total + s.total for a, s in zip(alex, sam, strict=True)] == [
        point.total for point in household
    ]


def test_history_joint_split_buckets_add_up_across_people(session, demo):
    joint = session.get_one(Account, demo.joint_brokerage)
    joint.sources[0].balance = D("30")
    deferred = session.scalars(select(Bucket).where(Bucket.key == "tax_deferred")).one()
    joint.sources.append(
        AccountSource(kind="pre_tax", bucket=deferred, balance=D("70"), source="manual")
    )
    _valuation(session, demo.joint_brokerage, EARLY, "0", "10.02")

    household = net_worth_history(session, DEMO_TODAY)[0]
    alex = net_worth_history(session, DEMO_TODAY, demo.alex)[0]
    sam = net_worth_history(session, DEMO_TODAY, demo.sam)[0]

    assert (household.by_bucket["taxable"], household.by_bucket["tax_deferred"]) == (
        D("3.01"),
        D("7.01"),
    )
    assert (alex.by_bucket["taxable"], alex.by_bucket["tax_deferred"]) == (D("1.505"), D("3.505"))
    assert {key: alex.by_bucket[key] + sam.by_bucket[key] for key in household.by_bucket} == (
        household.by_bucket
    )


def test_history_deferred_comp_account_in_employer(session, demo):
    taxable = session.scalars(select(Bucket).where(Bucket.key == "taxable")).one()
    account = Account(
        name="Plan account",
        account_type="CHECKING",
        tracking_mode="holdings",
        source="manual",
        owners=[AccountOwner(person_id=demo.alex, share=D("1"))],
        sources=[AccountSource(kind="whole", bucket=taxable, source="manual")],
    )
    session.add(account)
    session.flush()
    session.add(
        HoldingSnapshot(
            account_id=account.id, date=DEMO_TODAY, quantity=D("60000"), origin="snapshot"
        )
    )
    assert run_engine(session, DEMO_TODAY, "America/New_York").status == "ok"
    plan = session.get_one(DeferredCompPlan, demo.deferred_comp)
    plan.balance = None
    plan.account_id = account.id

    point = net_worth_history(session, DEMO_TODAY)[-1]

    assert (point.day, point.by_bucket["employer"], point.by_bucket["taxable"]) == (
        DEMO_TODAY,
        60000,
        48000,
    )


def test_history_shared_mortgage_in_liabilities(session, demo):
    session.add(
        RealEstate(
            name="Annex", value=D("100000"), mortgage_account_id=demo.mortgage, source="manual"
        )
    )

    point = net_worth_history(session, DEMO_TODAY)[-1]

    assert (point.by_bucket["liabilities"], point.total) == (-302000, -184000)


def test_history_carries_forward_and_keeps_the_exact_remainder(session, demo):
    middle = date(2026, 2, 1)
    _valuation(session, demo.alex_401k, EARLY, "0", "10.015")
    _valuation(session, demo.mortgage, middle, "-300000", "0")
    _valuation(session, demo.alex_401k, DEMO_TODAY + timedelta(days=1), "0", "100")
    for source in session.get_one(Account, demo.alex_401k).sources:
        source.balance = D("100")

    early, carry, latest = net_worth_history(session, DEMO_TODAY)

    assert (early.day, carry.day, latest.day) == (EARLY, middle, DEMO_TODAY)
    assert early.by_bucket == carry.by_bucket
    assert (carry.by_bucket["tax_deferred"], carry.by_bucket["tax_free"], carry.total) == (
        D("5.01"),
        D("5.005"),
        D("10.015"),
    )


def test_history_missing_balances_fall_back_to_first_source(session, demo):
    account = session.get_one(Account, demo.alex_401k)
    next(source for source in account.sources if source.kind == "roth").balance = None
    checking = session.get_one(Account, demo.checking)
    checking.sources.clear()
    _valuation(session, demo.alex_401k, EARLY, "0", "100")
    _valuation(session, demo.checking, EARLY, "200", "0")

    early = net_worth_history(session, DEMO_TODAY)[0]

    assert (early.by_bucket["tax_deferred"], early.by_bucket["tax_free"], early.total) == (
        100,
        0,
        100,
    )


def test_history_empty_without_engine_run(session, demo):
    run = latest_engine_run(session)
    assert run is not None
    run.status = "failed"

    assert net_worth_history(session, DEMO_TODAY) == []
    for person_id in (999, 2**63, True):
        with pytest.raises(LookupError, match=r"^Person not found\.$"):
            net_worth_history(session, DEMO_TODAY, person_id)


@pytest.mark.parametrize(
    ("account", "totals"),
    [
        ("joint_brokerage", (25000, 20000, 5000)),
        ("checking", (0, 0, 0)),
        ("alex_401k", (50000, 40000, 10000)),
    ],
)
def test_account_totals_demo(session, demo, account, totals):
    detail = account_detail(session, getattr(demo, account), DEMO_TODAY)

    assert (detail.holdings_value, detail.cost_basis, detail.unrealized_gain) == totals


def test_account_totals_missing_cost(session, demo):
    session.get_one(Account, demo.alex_401k).is_included = False
    _snapshot(session, demo.alex_401k, _security(session, "FUND").id).cost_basis = None
    assert run_engine(session, DEMO_TODAY, "America/New_York").status == "ok"

    detail = account_detail(session, demo.alex_401k, DEMO_TODAY)

    (holding,) = detail.holdings
    assert holding.market_value == 50000
    assert (detail.holdings_value, detail.cost_basis, detail.unrealized_gain) == (
        holding.market_value,
        None,
        None,
    )
    assert Note("NO_GAIN", "Total gain not shown: 1 holding has no price or cost.") in detail.notes

    while (run := latest_engine_run(session)) is not None:
        run.status = "failed"
    detail = account_detail(session, demo.alex_401k, DEMO_TODAY)
    assert (detail.holdings_value, detail.cost_basis, detail.unrealized_gain) == (None, None, None)
    assert detail.notes == (NO_RUN,)


def test_account_totals_missing_price(session, demo):
    fund = _security(session, "FUND")
    session.execute(delete(Price).where(Price.security_id == fund.id))

    detail = account_detail(session, demo.alex_401k, DEMO_TODAY)

    (holding,) = detail.holdings
    assert holding.price is None
    assert detail.holdings_value == holding.market_value == 40000
    assert detail.cost_basis == holding.cost_basis == 40000
    assert detail.unrealized_gain is None
    assert Note("NO_GAIN", "Total gain not shown: 1 holding has no price or cost.") in detail.notes


def test_account_totals_missing_prices_are_not_gains(session, demo):
    acme = _security(session, "ACME")
    abc = _security(session, "ABC")
    session.add(
        HoldingSnapshot(
            account_id=demo.alex_brokerage,
            security_id=abc.id,
            date=DEMO_TODAY,
            origin="snapshot",
            quantity=D("10"),
            cost_basis=D("1000"),
        )
    )
    session.execute(delete(Price).where(Price.security_id.in_((acme.id, abc.id))))

    detail = account_detail(session, demo.alex_brokerage, DEMO_TODAY)
    bucket = bucket_detail(session, "taxable", DEMO_TODAY)

    assert (detail.holdings_value, detail.cost_basis, detail.unrealized_gain) == (6000, 6000, None)
    assert (
        Note("NO_GAIN", "Total gain not shown: 2 holdings have no price or cost.") in detail.notes
    )
    assert (bucket.holdings_value, bucket.cost_basis, bucket.unrealized_gain) == (
        31000,
        26000,
        None,
    )


def test_bucket_totals(session, demo):
    household = bucket_detail(session, "taxable", DEMO_TODAY)
    alex = bucket_detail(session, "taxable", DEMO_TODAY, demo.alex)

    assert (household.holdings_value, household.cost_basis) == (33000, 25000)
    assert (alex.holdings_value, alex.cost_basis) == (20500, 15000)

    session.add(
        HoldingSnapshot(
            account_id=demo.alex_brokerage,
            security_id=_security(session, "FUND").id,
            date=DEMO_TODAY,
            origin="snapshot",
            quantity=D("10"),
        )
    )
    household = bucket_detail(session, "taxable", DEMO_TODAY)
    assert (household.holdings_value, household.cost_basis, household.unrealized_gain) == (
        33500,
        None,
        None,
    )


def test_security_totals(session, demo):
    vti = _security(session, "VTI")
    detail = security_detail(session, vti.id, DEMO_TODAY)

    assert (detail.cost_basis, detail.unrealized_gain, detail.employer) == (20000, 5000, None)

    session.execute(delete(Price).where(Price.security_id == vti.id))
    detail = security_detail(session, vti.id, DEMO_TODAY)
    assert (detail.cost_basis, detail.unrealized_gain) == (20000, None)

    session.add(
        HoldingSnapshot(
            account_id=demo.alex_brokerage,
            security_id=vti.id,
            date=DEMO_TODAY,
            origin="snapshot",
            quantity=D("10"),
        )
    )
    detail = security_detail(session, vti.id, DEMO_TODAY)
    assert (detail.cost_basis, detail.unrealized_gain) == (None, None)

    run = latest_engine_run(session)
    assert run is not None
    run.status = "failed"
    detail = security_detail(session, vti.id, DEMO_TODAY)
    assert (detail.cost_basis, detail.unrealized_gain) == (None, None)


def _acme_concentration(session, demo):
    set_concentration_threshold(session, D("0.05"))
    standing = where_you_stand(session, DEMO_TODAY)
    return next(
        item.amount
        for item in insights(session, DEMO_TODAY, standing)
        if item.key == f"concentration:employer:{demo.acme}"
    )


def test_security_employer_exposure_acme(session, demo):
    acme = _security(session, "ACME")
    rival = Employer(name="Acme Subsidiary", security_id=acme.id)
    session.add(rival)
    session.flush()
    session.add(
        DeferredCompPlan(
            person_id=demo.alex,
            employer_id=rival.id,
            name="Other plan",
            balance=D("50000"),
            source="manual",
        )
    )

    exposure = security_detail(session, acme.id, DEMO_TODAY).employer

    assert exposure is not None
    assert (exposure.employer_id, exposure.name, exposure.shares, exposure.total) == (
        demo.acme,
        "Acme Corp",
        8000,
        131000,
    )
    assert [(row.kind, row.ref_id, row.value, row.counted) for row in exposure.items] == [
        ("award", demo.rsu, 8000, True),
        ("award", demo.sar, 15000, True),
        ("deferred_comp", demo.deferred_comp, 100000, True),
    ]
    assert exposure.total == _acme_concentration(session, demo)


def test_security_employer_folded_once(session, demo):
    plan = session.get_one(DeferredCompPlan, demo.deferred_comp)
    plan.account_id = demo.alex_brokerage
    plan.balance = None

    exposure = security_detail(session, _security(session, "ACME").id, DEMO_TODAY).employer

    assert exposure is not None
    assert (exposure.shares, exposure.total) == (0, 31000)
    assert exposure.total == _acme_concentration(session, demo)


def test_award_detail_sar(session, demo):
    sar = session.get_one(EquityAward, demo.sar)
    detail = details.award_detail(session, sar.id, DEMO_TODAY)

    assert (detail.label, detail.strike, detail.expires) == (
        award_label("Acme Corp", sar),
        50,
        date(2033, 1, 15),
    )
    assert detail.value.counted_value == 15000
    assert detail.item is not None and detail.item.value == 15000 and detail.item.counted
    assert detail.unvested_item is not None
    assert (detail.unvested_item.value, detail.unvested_item.counted) == (15000, False)

    for tranche in sar.tranches:
        tranche.status = "released"
    detail = details.award_detail(session, sar.id, DEMO_TODAY)
    assert (detail.item, detail.unvested_item) == (None, None)


def test_deferred_comp_detail_demo(session, demo):
    detail = details.deferred_comp_detail(session, demo.deferred_comp, DEMO_TODAY)

    assert detail.value.value == 100000
    assert detail.value.payouts == ((2031, D("50000")), (2032, D("50000")))
    assert detail.item is not None and detail.item.value == 100000


def test_real_estate_detail_home(session, demo):
    detail = details.real_estate_detail(session, demo.home, DEMO_TODAY)

    assert (detail.value, detail.cost_basis, detail.account_value) == (500000, 300000, None)
    assert (detail.mortgage_name, detail.mortgage_balance) == ("Mortgage", -300000)
    assert (detail.improvements, detail.improvements_total) == ((), 0)
    assert detail.item is not None and detail.item.value == 200000

    later = RealEstateImprovement(date=date(2026, 1, 2), description="Roof", amount=D("10000"))
    early = RealEstateImprovement(
        date=date(2025, 5, 1), description="Porch 123456789", amount=D("2500.50")
    )
    home = session.get_one(RealEstate, demo.home)
    home.improvements.extend((later, early))
    home.account_id = demo.joint_brokerage

    with localcontext(prec=4):
        detail = details.real_estate_detail(session, demo.home, DEMO_TODAY)

    assert [(row.improvement_id, row.day, row.description) for row in detail.improvements] == [
        (early.id, early.date, "Porch …6789"),
        (later.id, later.date, "Roof"),
    ]
    assert detail.account_value == 30000
    assert detail.improvements_total == D("12500.50")

    run = latest_engine_run(session)
    assert run is not None
    run.status = "failed"
    detail = details.real_estate_detail(session, demo.home, DEMO_TODAY)
    assert (detail.account_value, detail.mortgage_balance) == (None, None)
    assert detail.mortgage_name == "Mortgage"


def test_real_estate_detail_shared_mortgage(session, demo):
    home = session.get_one(RealEstate, demo.home)
    home.account_id = demo.joint_brokerage
    session.add(
        RealEstate(
            name="Annex",
            account_id=demo.joint_brokerage,
            mortgage_account_id=demo.mortgage,
            source="manual",
        )
    )

    detail = details.real_estate_detail(session, demo.home, DEMO_TODAY)

    assert (detail.account_value, detail.mortgage_balance) == (None, None)
    assert detail.item is not None
    assert [row.code for row in detail.item.notes] == ["SHARED_LINK", "SHARED_LINK"]


def test_new_details_mask_names(session, demo):
    session.get_one(Employer, demo.acme).name = "Acme Corp 123456789"
    session.get_one(DeferredCompPlan, demo.deferred_comp).name = "Deferred comp 123456789"
    session.get_one(RealEstate, demo.home).name = "Home 123456789"
    session.get_one(Account, demo.mortgage).name = "Mortgage 123456789"

    award = details.award_detail(session, demo.sar, DEMO_TODAY)
    plan = details.deferred_comp_detail(session, demo.deferred_comp, DEMO_TODAY)
    home = details.real_estate_detail(session, demo.home, DEMO_TODAY)
    exposure = security_detail(session, _security(session, "ACME").id, DEMO_TODAY).employer

    assert exposure is not None and exposure.name == "Acme Corp …6789"
    assert award.employer_name == plan.employer_name == "Acme Corp …6789"
    assert "123456789" not in award.label
    assert plan.name == "Deferred comp …6789"
    assert (home.name, home.mortgage_name) == ("Home …6789", "Mortgage …6789")


@pytest.mark.parametrize("bad_id", [999, 2**63, True])
@pytest.mark.parametrize(
    ("function", "message"),
    [
        ("award_detail", "Award"),
        ("deferred_comp_detail", "Deferred comp plan"),
        ("real_estate_detail", "Property"),
    ],
)
def test_new_details_unknown_ids(session, demo, bad_id, function, message):
    with pytest.raises(LookupError, match=rf"^{message} not found\.$"):
        getattr(details, function)(session, bad_id, DEMO_TODAY)


def test_history_summary_demo(session, demo):
    summary = details.history_summary(session, DEMO_TODAY)
    labels = dict(session.execute(select(Bucket.key, Bucket.label)).all())

    assert (summary.net_worth, summary.covered, summary.change) == (439000, 116000, 0)
    assert summary.left_out == (
        details.LeftOut("employer", labels["employer"], D("123000")),
        details.LeftOut("real_estate", labels["real_estate"], D("200000")),
    )
    assert summary.covered + sum(row.value for row in summary.left_out) == summary.net_worth


def test_history_summary_two_points_and_person(session, demo):
    _early_valuations(session, demo)

    assert details.history_summary(session, DEMO_TODAY).change == 46000

    _valuation(session, demo.checking, EARLY, "0.001", "0")
    session.get_one(DeferredCompPlan, demo.deferred_comp).balance = D("100000.001")

    with localcontext(prec=4):
        summary = details.history_summary(session, DEMO_TODAY)
        alex = details.history_summary(session, DEMO_TODAY, demo.alex)

    assert summary.change == D("45999.999")
    assert (
        alex.covered + sum(row.value for row in alex.left_out)
        == where_you_stand(session, DEMO_TODAY, demo.alex).net_worth
    )
    assert (alex.net_worth, alex.covered) == (D("200000.001"), 77000)


def test_history_summary_no_run(session, demo):
    run = latest_engine_run(session)
    assert run is not None
    run.status = "failed"

    summary = details.history_summary(session, DEMO_TODAY)
    standing = where_you_stand(session, DEMO_TODAY)

    assert (summary.points, summary.covered, summary.change) == ([], 0, None)
    assert [(row.key, row.label, row.value) for row in summary.left_out] == [
        (group.key, group.label, group.total) for group in standing.groups if group.total != 0
    ]
    with pytest.raises(LookupError, match=r"^Person not found\.$"):
        details.history_summary(session, DEMO_TODAY, 2**63)


def test_real_estate_improvements_same_day_by_id(session, demo):
    home = session.get_one(RealEstate, demo.home)
    day = date(2026, 1, 2)
    fence = RealEstateImprovement(date=day, description="Fence", amount=D("100"))
    home.improvements.append(fence)
    session.flush()
    gate = RealEstateImprovement(date=day, description="Gate", amount=D("200"))
    home.improvements.insert(0, gate)
    session.flush()
    assert fence.id < gate.id
    assert [item.id for item in home.improvements] == [gate.id, fence.id]

    detail = details.real_estate_detail(session, demo.home, DEMO_TODAY)

    assert [(item.improvement_id, item.description) for item in detail.improvements] == [
        (fence.id, "Fence"),
        (gate.id, "Gate"),
    ]
