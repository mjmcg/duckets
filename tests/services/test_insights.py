from dataclasses import replace
from datetime import UTC, date, datetime, timedelta, timezone
from decimal import Decimal

import pytest
from sqlalchemy import select

from duckets.dev.demo import DEMO_TODAY
from duckets.models import (
    Account,
    AccountOwner,
    AccountSource,
    Activity,
    Bucket,
    DeferredCompPlan,
    Employer,
    EquityAward,
    HoldingSnapshot,
    ImportRun,
    Price,
    RealEstate,
    ReconciliationRow,
    Security,
)
from duckets.portfolio.runner import run_engine
from duckets.services.accounts import set_concentration_threshold
from duckets.services.insights import insights, percent_text, whole_money_text
from duckets.services.standing import where_you_stand
from duckets.services.valuation import latest_engine_run

D = Decimal


def _watch(session, today=DEMO_TODAY):
    return {item.key: item for item in insights(session, today, where_you_stand(session, today))}


def _acme_key(demo):
    return f"concentration:employer:{demo.acme}"


def _security_id(session, symbol):
    return session.scalars(select(Security.id).where(Security.symbol == symbol)).one()


def _price(session, symbol):
    return session.scalars(
        select(Price).where(Price.security_id == _security_id(session, symbol))
    ).one()


def test_concentration_flags_acme_demo(session, demo):
    set_concentration_threshold(session, D("0.10"))
    item = _watch(session)[_acme_key(demo)]

    assert (item.kind, item.severity, item.amount, item.fraction) == (
        "concentration",
        "warn",
        D("131000"),
        D("0.2984"),
    )
    assert item.title == "Acme Corp is 29.8% of net worth"
    assert item.detail == (
        "$131,000 across Acme Corp shares, awards and deferred comp. Your threshold is 10%."
    )
    assert item.link == f"/securities/{_security_id(session, 'ACME')}"


def test_deferred_comp_without_a_ticker_gets_the_concentration_warning(session, demo):
    employer = session.get_one(Employer, demo.acme)
    employer.security_id = None
    session.get_one(DeferredCompPlan, demo.deferred_comp).balance = D("90000")
    set_concentration_threshold(session, D("0.10"))
    standing = replace(where_you_stand(session, DEMO_TODAY), net_worth=D("100000"))
    key = f"concentration:employer:{employer.id}"

    warnings = [
        item for item in insights(session, DEMO_TODAY, standing) if item.kind == "concentration"
    ]

    assert len(warnings) == 1
    item = warnings[0]
    assert item.key == key
    assert (item.amount, item.fraction, item.link) == (D("90000"), D("0.9"), None)
    assert item.detail == ("$90,000 across Acme Corp deferred comp. Your threshold is 10%.")


def test_concentration_detail_names_parts(session, demo):
    session.get_one(DeferredCompPlan, demo.deferred_comp).balance = D("0")
    set_concentration_threshold(session, D("0.05"))

    assert where_you_stand(session, DEMO_TODAY).net_worth == D("339000")
    item = _watch(session)[_acme_key(demo)]
    assert (item.amount, item.fraction) == (D("31000"), D("0.0914"))
    assert item.title == "Acme Corp is 9.1% of net worth"
    assert item.detail == "$31,000 across Acme Corp shares and awards. Your threshold is 5%."


def test_concentration_counts_each_dollar_once(session, demo):
    set_concentration_threshold(session, D("0.10"))
    award = session.get_one(EquityAward, demo.rsu)
    next(tranche for tranche in award.tranches if tranche.status == "vested").status = "released"
    snapshot = session.scalars(
        select(HoldingSnapshot).where(
            HoldingSnapshot.account_id == demo.alex_brokerage,
            HoldingSnapshot.security_id == _security_id(session, "ACME"),
            HoldingSnapshot.origin == "snapshot",
        )
    ).one()
    snapshot.quantity = D("200")

    assert where_you_stand(session, DEMO_TODAY).net_worth == D("439000")
    assert _watch(session)[_acme_key(demo)].amount == D("131000")


def _link_plan_account(session, demo):
    bucket = session.scalars(select(Bucket.id).where(Bucket.key == "taxable")).one()
    account = Account(
        name="Plan account",
        account_type="BROKERAGENORMAL",
        tracking_mode="holdings",
        mapping_confirmed=True,
        source="manual",
        owners=[AccountOwner(person_id=demo.alex, share=D("1"))],
        sources=[AccountSource(kind="whole", bucket_id=bucket, source="manual")],
    )
    session.add(account)
    session.flush()
    session.add(
        HoldingSnapshot(
            account_id=account.id,
            security_id=_security_id(session, "ACME"),
            date=DEMO_TODAY,
            origin="snapshot",
            quantity=D("100"),
            cost_basis=D("5000"),
        )
    )
    assert run_engine(session, DEMO_TODAY, "America/New_York").status == "ok"
    plan = session.get_one(DeferredCompPlan, demo.deferred_comp)
    plan.balance = None
    plan.account_id = account.id
    set_concentration_threshold(session, D("0.10"))
    return account.id


def test_concentration_skips_plan_account(session, demo):
    _link_plan_account(session, demo)

    assert where_you_stand(session, DEMO_TODAY).net_worth == D("347000")
    assert _watch(session)[_acme_key(demo)].amount == D("39000")


def test_concentration_includes_shared_plan_account_as_shares(session, demo):
    account_id = _link_plan_account(session, demo)
    session.add(RealEstate(name="Annex", account_id=account_id, source="manual"))

    item = _watch(session)[_acme_key(demo)]
    assert item.amount == D("39000")
    assert "shares and awards." in item.detail


def test_concentration_counts_split_account_holdings_once(session, demo):
    set_concentration_threshold(session, D("0.10"))
    employer = Employer(name="Plan Company", security_id=_security_id(session, "FUND"))
    session.add(employer)
    session.flush()

    item = _watch(session)[f"concentration:employer:{employer.id}"]
    assert item.amount == D("50000")
    assert "across Plan Company shares." in item.detail


@pytest.mark.parametrize(
    ("threshold", "flagged"),
    [
        ("0.35", False),
        ("0.2984", True),
        ("0.2985", False),
        ("0.298405", True),
        ("0.298406", False),
    ],
)
def test_threshold_adjustable(session, demo, threshold, flagged):
    set_concentration_threshold(session, D(threshold))
    assert (_acme_key(demo) in _watch(session)) is flagged


def test_concentration_flags_exact_threshold_and_skips_nonpositive_net_worth(session, demo):
    set_concentration_threshold(session, D("0.5"))
    standing = where_you_stand(session, DEMO_TODAY)

    exact = replace(standing, net_worth=D("262000"))
    assert _acme_key(demo) in {item.key for item in insights(session, DEMO_TODAY, exact)}

    empty = replace(standing, net_worth=D("0"))
    assert all(item.kind != "concentration" for item in insights(session, DEMO_TODAY, empty))


def test_insights_need_household_view(session, demo):
    standing = where_you_stand(session, DEMO_TODAY, demo.alex)
    with pytest.raises(ValueError, match=r"^Insights need the household view\.$"):
        insights(session, DEMO_TODAY, standing)


def test_stale_quicken_after_7_days(session, demo):
    finished = datetime(2026, 6, 7, 12, tzinfo=UTC)
    run = ImportRun(source="quicken", status="ok", started_at=finished, finished_at=finished)
    session.add(run)
    assert "stale:quicken" not in _watch(session)
    account = session.get_one(Account, demo.checking)
    account.source = "quicken"
    account.source_ref = "q1"
    later = datetime(2026, 6, 15, 12, tzinfo=UTC)
    session.add(ImportRun(source="quicken", status="failed", started_at=later, finished_at=later))

    assert _watch(session)["stale:quicken"].title == "Quicken last read 8 days ago"
    run.finished_at = datetime(2026, 6, 7, 20, tzinfo=timezone(timedelta(hours=-4)))
    assert "stale:quicken" not in _watch(session)


def test_snapshot_missing_this_quarter(session, demo):
    today = date(2026, 7, 1)
    session.add(
        HoldingSnapshot(account_id=demo.checking, date=today, origin="engine", quantity=D("10000"))
    )
    account_ids = (
        demo.joint_brokerage,
        demo.checking,
        demo.alex_401k,
        demo.sam_roth,
        demo.alex_brokerage,
        demo.credit_card,
        demo.mortgage,
    )
    items = _watch(session, today)
    assert {key for key in items if key.startswith("stale:snapshot:")} == {
        f"stale:snapshot:{account_id}" for account_id in account_ids
    }
    assert all(
        items[f"stale:snapshot:{account_id}"].detail == "Last snapshot 2026-06-15."
        for account_id in account_ids
    )
    assert not any(key.startswith("stale:snapshot:") for key in _watch(session))
    session.add(
        HoldingSnapshot(
            account_id=demo.checking, date=today, origin="snapshot", quantity=D("10000")
        )
    )
    assert f"stale:snapshot:{demo.checking}" not in _watch(session, today)


def test_price_stale_insight(session, demo):
    _price(session, "VTI").date = date(2026, 6, 5)
    assert _watch(session)["stale:prices"].title == "1 security has a stale or missing price"

    session.delete(_price(session, "ABC"))
    assert _watch(session)["stale:prices"].title == "2 securities have stale or missing prices"


def test_recheck_due_after_90_days_for_split(session, demo):
    account = session.get_one(Account, demo.alex_401k)
    for source in account.sources:
        source.last_checked = date(2026, 3, 16)

    key = f"recheck:account_source:{account.id}"
    items = [item for item in _watch(session).values() if item.key.startswith("recheck:")]
    assert [(item.key, item.detail) for item in items] == [
        (key, "Last checked 2026-03-16, more than 90 days ago.")
    ]

    account.sources[0].last_checked = date(2026, 3, 17)
    assert key in _watch(session)
    account.sources[1].last_checked = date(2026, 3, 17)
    assert key not in _watch(session)
    account.sources[0].last_checked = account.sources[0].as_of = None
    assert _watch(session)[key].detail == "Never checked."


def test_recheck_due_after_365_days(session, demo):
    award = session.get_one(EquityAward, demo.rsu)
    award.last_checked = date(2025, 6, 14)

    key = f"recheck:award:{award.id}"
    assert _watch(session)[key].title == "Re-check Acme Corp RSU · granted Mar 2024"
    award.last_checked = date(2025, 6, 15)
    assert key not in _watch(session)


def _add_differences(session, demo):
    run = latest_engine_run(session)
    assert run is not None
    session.add_all(
        ReconciliationRow(
            engine_run_id=run.id,
            account_id=account_id,
            security_id=security_id,
            status=status,
            quicken_units=D("100"),
            engine_units=engine_units,
        )
        for account_id, security_id, status, engine_units in (
            (demo.joint_brokerage, _security_id(session, "VTI"), "units_differ", D("90")),
            (demo.joint_brokerage, None, "match", D("100")),
            (demo.alex_brokerage, _security_id(session, "ACME"), "only_in_quicken", None),
            (demo.alex_brokerage, _security_id(session, "ABC"), "only_in_quicken", None),
        )
    )


def test_reconciliation_insight_per_account(session, demo):
    _add_differences(session, demo)
    items = _watch(session)
    joint = items[f"reconciliation:{demo.joint_brokerage}"]
    alex = items[f"reconciliation:{demo.alex_brokerage}"]
    assert (joint.title, joint.detail) == ("1 holding differs from Quicken", "Joint brokerage")
    assert (alex.title, alex.detail) == ("2 holdings differ from Quicken", "Alex brokerage")


def test_reconciliation_unavailable_has_one_exact_insight(session, demo):
    run = latest_engine_run(session)
    assert run is not None
    run.summary = '{"reconcile": "unavailable"}'

    item = _watch(session)["reconcile:unavailable"]

    assert (item.kind, item.severity) == ("reconciliation", "warn")
    assert item.title == "Reconciliation is unavailable until the next Quicken read."
    assert (item.detail, item.link) == ("", None)


def test_placeholder_insight(session, demo):
    rows = [
        Activity(
            account_id=account_id,
            security_id=_security_id(session, "VTI"),
            date=DEMO_TODAY,
            activity_type="add_shares",
            quantity=D("5"),
            is_placeholder=is_placeholder,
            source="quicken",
            source_ref=ref,
        )
        for account_id, is_placeholder, ref in (
            (demo.joint_brokerage, True, "p1"),
            (demo.joint_brokerage, True, "p2"),
            (demo.alex_brokerage, False, "p3"),
        )
    ]
    session.add_all(rows)
    items = _watch(session)
    key = f"placeholder:{demo.joint_brokerage}"
    assert [item.key for item in items.values() if item.key.startswith("placeholder:")] == [key]
    assert items[key].severity == "warn"

    rows[0].quantity = D("0.00")
    rows[1].quantity = None
    assert key not in _watch(session)


def test_watch_order(session, demo):
    set_concentration_threshold(session, D("0.10"))
    _add_differences(session, demo)
    _price(session, "VTI").date = date(2026, 6, 5)
    session.get_one(EquityAward, demo.rsu).last_checked = date(2025, 6, 14)

    assert list(_watch(session)) == [
        _acme_key(demo),
        f"reconciliation:{demo.joint_brokerage}",
        f"reconciliation:{demo.alex_brokerage}",
        f"recheck:award:{demo.rsu}",
        "stale:prices",
    ]


def test_insight_names_masked(session, demo):
    set_concentration_threshold(session, D("0.10"))
    _add_differences(session, demo)
    session.get_one(Employer, demo.acme).name = "Acme 123456"
    session.get_one(Account, demo.joint_brokerage).name = "Joint 123456"

    items = _watch(session)
    assert items[_acme_key(demo)].title == "Acme …3456 is 29.8% of net worth"
    assert "$131,000 across Acme …3456 shares" in items[_acme_key(demo)].detail
    assert items[f"reconciliation:{demo.joint_brokerage}"].detail == "Joint …3456"


@pytest.mark.parametrize(
    ("fraction", "expected"),
    [
        ("0.2984", "29.8%"),
        ("0.15", "15%"),
        ("0.10", "10%"),
        ("0.35", "35%"),
        ("0.0005", "0%"),
        ("1", "100%"),
    ],
)
def test_percent_text(fraction, expected):
    assert percent_text(D(fraction)) == expected


@pytest.mark.parametrize(
    ("amount", "expected"),
    [
        (131000, "$131,000"),
        (D("131000.00"), "$131,000"),
        (D("31000.50"), "$31,001"),
        (D("31000.49"), "$31,000"),
        (D("0.49"), "$0"),
        (D("-0.4"), "$0"),
        (D("-1234.5"), "-$1,235"),
        (D("1234567.5"), "$1,234,568"),
    ],
)
def test_whole_money_text(amount, expected):
    assert whole_money_text(amount) == expected


def test_recheck_stale_deferred_comp(session, demo):
    plan = session.get_one(DeferredCompPlan, demo.deferred_comp)
    plan.last_checked = date(2025, 6, 14)

    key = f"recheck:deferred_comp:{plan.id}"
    item = _watch(session)[key]
    assert item.title == "Re-check Acme deferred comp"
    assert item.detail == "Last checked 2025-06-14, more than 365 days ago."
    assert item.link == f"/deferred-comp/{plan.id}"

    plan.last_checked = date(2025, 6, 15)
    assert key not in _watch(session)

    plan.balance = None
    plan.account_id = demo.alex_brokerage
    plan.last_checked = date(2025, 6, 14)
    assert key not in _watch(session)


def test_recheck_stale_income_stream(session, demo):
    from duckets.models import IncomeStream

    pension = session.scalars(
        select(IncomeStream).where(
            IncomeStream.person_id == demo.sam, IncomeStream.kind == "pension"
        )
    ).one()
    pension.last_checked = date(2025, 6, 14)

    key = f"recheck:income_stream:{pension.id}"
    item = _watch(session)[key]
    assert item.title == "Re-check Sam's pension"
    assert item.link == "/income"

    pension.last_checked = date(2025, 6, 15)
    assert key not in _watch(session)


def test_recheck_stale_real_estate(session, demo):
    home = session.get_one(RealEstate, demo.home)
    home.last_checked = date(2025, 6, 14)

    key = f"recheck:real_estate:{home.id}"
    assert _watch(session)[key].title == "Re-check Home"

    home.last_checked = date(2025, 6, 15)
    assert key not in _watch(session)

    home.value = None
    home.last_checked = date(2025, 6, 14)
    assert key not in _watch(session)


def test_recheck_never_checked(session, demo):
    home = session.get_one(RealEstate, demo.home)
    home.last_checked = home.as_of = None

    assert _watch(session)[f"recheck:real_estate:{home.id}"].detail == "Never checked."


def test_snapshot_never_imported(session, demo):
    account = Account(
        name="Empty brokerage",
        account_type="BROKERAGENORMAL",
        tracking_mode="holdings",
        is_included=True,
        is_closed=False,
        source="manual",
    )
    session.add(account)
    session.flush()

    key = f"stale:snapshot:{account.id}"
    assert _watch(session)[key].detail == "No snapshot yet."

    account.is_closed = True
    assert key not in _watch(session)
