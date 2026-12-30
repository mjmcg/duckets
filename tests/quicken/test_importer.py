"""Exercise the Quicken importer with synthetic bundles and migrated SQLite."""

import json
import os
import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta, timezone
from decimal import Decimal, localcontext
from pathlib import Path

import pytest
from sqlalchemy import String, delete, event, inspect, select, text
from sqlalchemy.orm import Session

from duckets.db import make_engine, migrate, session_factory
from duckets.importers.quicken import importer
from duckets.importers.quicken.reader import QuickenData, open_readonly, read_quicken, snapshot_copy
from duckets.models.household import Account, AccountSource, Bucket, Institution, Person
from duckets.models.portfolio import (
    Activity,
    HoldingSnapshot,
    ImportRun,
    Lot,
    LotAssignment,
    PositionMethod,
    Price,
    Security,
)
from duckets.models.results import AccountValuation, EngineDiagnostic
from duckets.portfolio.facts import build_facts
from duckets.portfolio.numbers import reconcile
from duckets.portfolio.runner import run_engine
from duckets.services.accounts import list_accounts, update_account
from duckets.services.details import history_summary, net_worth_history
from duckets.services.standing import where_you_stand
from tests.quicken.synth import (
    SAccount,
    SLot,
    SLotAssignment,
    SPosition,
    SQuote,
    SSecurity,
    STxn,
    SynthQuicken,
    build_quicken,
)

_HOLDS_INVESTMENTS = r"^This account holds investments, so it can't be that kind\.$"
_DAY = date(2025, 1, 2)
_READ_AT = datetime(2025, 2, 2, 0, 30, tzinfo=timezone(timedelta(hours=2)))
_IMPORT_TODAY = _READ_AT.date()
_ACCOUNT = SAccount("acct", "Test Brokerage", institution="Test Firm")
_CLOSED = SAccount("closed", "Test Closed", closed=True, institution="Test Firm")
_STOCK = SSecurity("stock", "Test Stock", "abc", 7, ids=(("QCSSYMBOL", "abc.test"),))
_FUND = SSecurity("fund", "Test Fund", "fund", 4)
_INDEX = SSecurity("index", "Test Index", type_code=6)
_POS = SPosition("pos", "acct", "stock")
_FUND_POS = SPosition("fund-pos", "acct", "fund", cost_basis=8)
_BUY = STxn("buy", "acct", 3, _DAY, -100, 10, "pos", commission=0, note="Synthetic buy note")
_BUY_TWO = STxn("buy-two", "acct", 3, _DAY, -50, 5, "fund-pos")
_SELL = STxn("sell", "acct", 19, _DAY, 40, -4, "pos")
_DIV = STxn("div", "acct", 10, _DAY, 10, position="pos")
_DRIP = STxn("drip", "acct", 13, _DAY, -20, 2, "pos", cost_basis=20)
_OUT = STxn("out", "acct", 1, _DAY, -20, transfer="in")
_IN = STxn("in", "closed", 1, _DAY, 20, transfer="out")
_STOCK_LOT = SLot("stock-lot", "pos", _DAY, 10, 100, 6, 60)
_FUND_LOT = SLot("fund-lot", "fund-pos", _DAY, 5, 50, 5, 50)
_BUNDLE = SynthQuicken(
    accounts=(_ACCOUNT, _CLOSED),
    securities=(_STOCK, _FUND, _INDEX),
    positions=(_POS, _FUND_POS),
    transactions=(_BUY, _BUY_TWO, _SELL, _DIV, _DRIP, _OUT, _IN),
    lots=(_STOCK_LOT, _FUND_LOT),
    lot_assignments=(SLotAssignment("assignment", "buy", "sell", 4),),
    quotes=(SQuote("stock", _DAY, 10), SQuote("fund", _DAY, 20), SQuote("index", _DAY, 30)),
)


def _read(path: Path, spec: SynthQuicken, *, edit_sql: str = "") -> QuickenData:
    bundle = build_quicken(path, spec)
    if edit_sql:
        with closing(sqlite3.connect(bundle / "data")) as connection, connection:
            connection.executescript(edit_sql)
    with closing(open_readonly(snapshot_copy(bundle, path / "copy"))) as connection:
        return read_quicken(connection)


def _import(
    session: Session,
    path: Path,
    spec: SynthQuicken = _BUNDLE,
    *,
    read_at: datetime = _READ_AT,
    today: date = _IMPORT_TODAY,
    denylist: Path | None = None,
    edit_sql: str = "",
) -> ImportRun:
    return importer.import_quicken(
        session,
        _read(path, spec, edit_sql=edit_sql),
        file_label="Test.quicken",
        read_at=read_at,
        today=today,
        denylist=denylist,
    )


def _by_ref(session, model):
    return {
        row.source_ref: row for row in session.scalars(select(model).filter_by(source="quicken"))
    }


def _summary(run: ImportRun) -> dict:
    assert run.status == "ok", run.summary
    return json.loads(run.summary)


def _table_counts(session: Session) -> dict[str, int]:
    connection = session.connection()
    quote = connection.dialect.identifier_preparer.quote
    return {
        table: connection.exec_driver_sql(f"SELECT count(*) FROM {quote(table)}").scalar_one()
        for table in inspect(connection).get_table_names()
    }


def _denylist(path: Path) -> Path:
    path.touch(mode=0o600)
    return path


def test_first_import_creates_records(session, tmp_path):
    run = _import(session, tmp_path)
    assert _summary(run) == {
        "accounts": {"added": 2, "changed": 0},
        "securities": {"added": 2, "changed": 0},
        "prices": {"added": 2, "changed": 0},
        "activities": {"added": 7, "changed": 0, "removed": 0},
        "lots": {"added": 2, "changed": 0, "removed": 0, "skipped": 0},
        "lot_assignments_dropped": 0,
        "snapshots": 4,
        "denylist_added": 0,
        "warnings": [],
    }
    counts = _table_counts(session)
    assert {table: counts[table] for table in (
        "institution", "account", "account_source", "security", "position_method", "price",
        "activity", "lot_assignment", "lot", "holding_snapshot", "import_run",
    )} == {
        "institution": 1, "account": 2, "account_source": 2, "security": 2, "position_method": 1,
        "price": 2, "activity": 7, "lot_assignment": 1, "lot": 2, "holding_snapshot": 4,
        "import_run": 1,
    }  # fmt: skip
    assert (run.added, run.changed, run.removed) == (9, 0, 0)
    assert (run.source, run.file_label) == ("quicken", "Test.quicken")
    assert run.started_at <= run.finished_at
    accounts = _by_ref(session, Account)
    assert accounts["closed"].is_closed and accounts["closed"].is_included
    account = accounts["acct"]
    assert (account.is_included, account.mapping_confirmed, account.opening_mode) == (
        True,
        False,
        "full_history",
    )
    assert (account.tracking_mode, account.cost_basis_method) == ("transactions", "fifo")
    institution = _by_ref(session, Institution)["name:Test Firm"]
    assert institution.id == account.institution_id == accounts["closed"].institution_id
    source = _by_ref(session, AccountSource)["acct"]
    assert (source.account_id, source.bucket.key, source.kind) == (account.id, "taxable", "whole")
    securities = _by_ref(session, Security)
    assert set(securities) == {"stock", "fund"}
    assert securities["stock"].quote_symbol == "abc.test"
    assert securities["fund"].quote_symbol == "fund"
    activities = _by_ref(session, Activity)
    assert activities["buy"].memo is None
    assert activities["drip"].subtype == "DRIP"
    lot = _by_ref(session, Lot)["stock-lot"]
    assert (lot.origin, lot.acquired, lot.quantity, lot.open_quantity, lot.cost_basis) == (
        "quicken",
        _DAY,
        Decimal(10),
        Decimal(6),
        Decimal(60),
    )


def test_reimport_is_idempotent(session, tmp_path):
    _summary(_import(session, tmp_path / "first"))
    counts = _table_counts(session)
    first_ids = {row.source_ref: row.id for row in session.scalars(select(Activity))}
    session.expire_all()
    run = _import(session, tmp_path / "second")
    _summary(run)
    assert (run.added, run.changed, run.removed) == (0, 0, 0)
    counts["import_run"] += 1
    assert _table_counts(session) == counts
    assert {row.source_ref: row.id for row in session.scalars(select(Activity))} == first_ids


def test_reimport_after_edit_and_delete(session, tmp_path):
    _summary(_import(session, tmp_path / "first"))
    old_buy_id = _by_ref(session, Activity)["buy"].id
    edited = replace(
        _BUNDLE,
        transactions=(replace(_BUY, amount=-120), _BUY_TWO, _SELL, _DRIP, _OUT, _IN),
        lots=(replace(_STOCK_LOT, guid="new-lot"), _FUND_LOT),
    )
    run = _import(session, tmp_path / "second", edited)
    summary = _summary(run)
    assert (run.added, run.changed, run.removed) == (1, 1, 2)
    assert summary["activities"] == {"added": 0, "changed": 1, "removed": 1}
    assert summary["lots"] == {"added": 1, "changed": 0, "removed": 1, "skipped": 0}
    activities = _by_ref(session, Activity)
    assert set(activities) == {"buy", "buy-two", "sell", "drip", "out", "in"}
    assert (activities["buy"].id, activities["buy"].amount, activities["buy"].unit_price) == (
        old_buy_id,
        Decimal(120),
        Decimal(12),
    )
    assert set(_by_ref(session, Lot)) == {"new-lot", "fund-lot"}
    for model in (Activity, Lot):
        keys = session.execute(select(model.source, model.source_ref)).all()
        assert len(keys) == len(set(keys))


def test_reimport_updates_and_counts_an_existing_lot(session, tmp_path):
    _summary(_import(session, tmp_path / "first"))
    lot_id = _by_ref(session, Lot)["stock-lot"].id
    edited = replace(_BUNDLE, lots=(replace(_STOCK_LOT, latest_cost=80), _FUND_LOT))
    run = _import(session, tmp_path / "second", edited)
    assert _summary(run)["lots"] == {"added": 0, "changed": 1, "removed": 0, "skipped": 0}
    assert (run.added, run.changed, run.removed) == (0, 1, 0)
    lot = _by_ref(session, Lot)["stock-lot"]
    assert (lot.id, lot.cost_basis) == (lot_id, Decimal(80))


def test_existing_mapping_is_kept(session, tmp_path):
    _summary(_import(session, tmp_path / "first"))
    account = _by_ref(session, Account)["acct"]
    source = _by_ref(session, AccountSource)["acct"]
    bucket = session.scalars(select(Bucket).filter_by(key="tax_free")).one()
    source.bucket = bucket
    account.is_included = False
    account.mapping_confirmed = True
    account.tracking_mode = "holdings"
    account.opening_mode = "quicken_lots"
    account.notes = "Synthetic household note"
    changed = replace(_ACCOUNT, name="Renamed Test Brokerage", institution="Another Test Firm")
    summary = _summary(
        _import(session, tmp_path / "second", replace(_BUNDLE, accounts=(changed, _CLOSED)))
    )
    assert summary["accounts"] == {"added": 0, "changed": 1}
    assert account.name == "Renamed Test Brokerage"
    assert not account.is_included and account.mapping_confirmed
    assert (account.tracking_mode, account.opening_mode, account.notes) == (
        "holdings",
        "quicken_lots",
        "Synthetic household note",
    )
    assert source.bucket_id == bucket.id
    assert account.institution_id == _by_ref(session, Institution)["name:Test Firm"].id


def test_new_account_gets_kind(session, tmp_path):
    expected = {
        ("RETIREMENTIRA", "Example HSA"): ("hsa", None, "tax_free", "whole"),
        ("BROKERAGENORMAL", "Example 529"): ("education_529", None, "tax_free", "whole"),
        ("DEFERREDCOMPRETIREMENTROTH401K", "Example"): ("retirement", "401k", "tax_free", "roth"),
        ("CREDITCARD", "Example card"): ("credit_card", None, "liabilities", "whole"),
        ("MADEUP", "Example other"): (None, None, "real_estate", "whole"),
    }
    spec = SynthQuicken(
        accounts=tuple(SAccount(f"{type_}|{name}", name, type_) for type_, name in expected)
    )
    _summary(_import(session, tmp_path, spec))
    stored = {}
    for row in session.scalars(select(Account)):
        (part,) = row.sources
        assert (part.source, part.source_ref, row.mapping_confirmed) == (
            "quicken",
            row.source_ref,
            False,
        )
        stored[tuple(row.source_ref.split("|"))] = (
            row.kind,
            row.plan_type,
            part.bucket.key,
            part.kind,
        )
    assert stored == expected


def _people(session):
    alex = Person(household_id=1, name="Alex", birth_date=date(1970, 1, 1))
    kit = Person(household_id=1, name="Kit", birth_date=date(2015, 1, 1), is_dependent=True)
    session.add_all((alex, kit))
    session.flush()
    return alex.id, kit.id


def _settings(session):
    """What a person sets on each account, read again from the database."""
    session.flush()
    session.expire_all()
    return {
        account.source_ref: (
            account.kind,
            account.plan_type,
            account.beneficiary_id,
            account.mapping_confirmed,
            [(owner.person_id, owner.share) for owner in account.owners],
            [
                (part.id, part.bucket.key, part.kind, part.balance, part.source)
                for part in account.sources
            ],
        )
        for account in session.scalars(select(Account))
    }


def test_reread_keeps_what_the_user_set(session, tmp_path):
    _summary(_import(session, tmp_path / "first"))
    alex, kit = _people(session)
    accounts = _by_ref(session, Account)
    owners = [(alex, Decimal(1))]
    for ref, changes in (
        ("acct", {"kind": "education_529", "beneficiary_id": kit}),
        ("closed", {"kind": "retirement", "plan_type": "401k", "tax_part": "roth"}),
    ):
        changes |= {"owners": owners, "confirmed": True}
        update_account(session, accounts[ref].id, changes, _IMPORT_TODAY)
    before = _settings(session)
    assert [row[:5] for row in before.values()] == [
        ("education_529", None, kit, True, owners),
        ("retirement", "401k", None, True, owners),
    ]
    assert [[part[1:] for part in row[5]] for row in before.values()] == [
        [("tax_free", "whole", None, "quicken")],
        [("tax_free", "roth", None, "quicken")],
    ]

    run = _import(session, tmp_path / "second")
    _summary(run)
    assert (run.added, run.changed, run.removed) == (0, 0, 0)
    assert _settings(session) == before


def test_reread_leaves_an_unknown_kind_unknown(session, tmp_path):
    # An account from before kinds, whose type and tax part disagree.
    _summary(_import(session, tmp_path / "first"))
    _by_ref(session, Account)["acct"].kind = None
    tax_free = session.scalars(select(Bucket).filter_by(key="tax_free")).one()
    _by_ref(session, AccountSource)["acct"].bucket = tax_free
    before = _settings(session)
    _summary(_import(session, tmp_path / "second"))
    assert _settings(session) == before


def test_a_house_comes_in_as_an_asset(session, tmp_path):
    spec = SynthQuicken(
        accounts=(SAccount("house", "Example house", "REALESTATE"),),
        transactions=(STxn("value", "house", 1, _DAY, 1000),),
    )
    _summary(_import(session, tmp_path / "first", spec))
    before = _settings(session)
    ((kind, plan_type, _, _, _, ((_, *part),)),) = before.values()
    assert (kind, plan_type, part) == ("asset", None, ["real_estate", "whole", None, "quicken"])

    run = _import(session, tmp_path / "second", spec)
    assert _summary(run)["accounts"] == {"added": 0, "changed": 0}
    assert (run.added, run.changed, run.removed) == (0, 0, 0)
    assert _settings(session) == before


def _to_check(session):
    rows = list_accounts(session, _IMPORT_TODAY)
    return {row.name: (row.kind, row.mapping_confirmed, row.to_check) for row in rows}


def test_reread_that_adds_a_security_to_a_bank_account(session, tmp_path):
    spec = SynthQuicken(
        accounts=(SAccount("acct", "Example", "CHECKING"),),
        securities=(_STOCK,),
        transactions=(STxn("cash", "acct", 1, _DAY, 100),),
    )
    _summary(_import(session, tmp_path / "first", spec))
    alex, _ = _people(session)
    account_id = _by_ref(session, Account)["acct"].id
    owners = [(alex, Decimal(1))]
    update_account(session, account_id, {"owners": owners, "confirmed": True}, _IMPORT_TODAY)
    before = _settings(session)
    assert _to_check(session) == {"Example": ("bank", True, False)}

    # The file is read and the person's choices stay, but the account needs a look.
    with_stock = replace(spec, positions=(_POS,), transactions=(*spec.transactions, _BUY))
    assert _import(session, tmp_path / "second", with_stock).status == "ok"
    assert _settings(session) == before
    assert _to_check(session) == {"Example": ("bank", True, True)}
    with pytest.raises(ValueError, match=_HOLDS_INVESTMENTS):
        update_account(session, account_id, {"confirmed": True}, _IMPORT_TODAY)


def test_new_fsa_with_a_holding_cannot_be_confirmed(session, tmp_path):
    spec = replace(_BUNDLE, accounts=(replace(_ACCOUNT, name="FSA", type_name="CHECKING"), _CLOSED))
    _summary(_import(session, tmp_path, spec))
    alex, _ = _people(session)
    account_id = _by_ref(session, Account)["acct"].id
    changes = {"owners": [(alex, Decimal(1))], "confirmed": True}
    with pytest.raises(ValueError, match=_HOLDS_INVESTMENTS):
        update_account(session, account_id, changes, _IMPORT_TODAY)
    # Confirmed before these checks were made: it's still to check.
    update_account(session, account_id, {"owners": changes["owners"]}, _IMPORT_TODAY)
    _by_ref(session, Account)["acct"].mapping_confirmed = True
    assert _to_check(session)["FSA"] == ("fsa", True, True)
    # A request that also picks a kind is judged on that kind.
    row = update_account(session, account_id, changes | {"kind": "hsa"}, _IMPORT_TODAY)
    assert (row.kind, row.mapping_confirmed, row.to_check) == ("hsa", True, False)


def test_engine_facts_ignore_kind(session, tmp_path):
    _summary(_import(session, tmp_path))
    # The engine leaves out an account with mixed lot methods.
    session.execute(delete(PositionMethod))

    def results():
        run = run_engine(session, _IMPORT_TODAY, "UTC")
        assert run.status == "ok", run.summary
        values = session.scalars(select(AccountValuation).order_by(AccountValuation.id))
        lots = session.scalars(select(Lot).filter_by(origin="engine").order_by(Lot.id))
        return (
            build_facts(session, _IMPORT_TODAY, "UTC"),
            [(v.account_id, v.date, v.cash, v.market_value, v.cost_basis) for v in values],
            [(t.account_id, t.acquired, t.open_quantity, t.cost_basis) for t in lots],
        )

    before = results()
    assert before[1] and before[2]
    account_id = _by_ref(session, Account)["acct"].id
    for changes in (
        {"kind": "retirement", "plan_type": "roth_ira"},
        {"kind": "hsa"},
        {"kind": "brokerage"},
    ):
        update_account(session, account_id, changes, _IMPORT_TODAY)
        assert results() == before


_MOVED = _DAY + timedelta(days=3)


def _move_to_open(amount, *, closed):
    """$500 in an account that stays open, and $1,000 in one that moves `amount` to it."""
    return SynthQuicken(
        accounts=(
            SAccount("open", "Example open", "CHECKING"),
            SAccount("old", "Example old", "CHECKING", closed=closed),
        ),
        transactions=(
            STxn("open-start", "open", 1, _DAY, 500),
            STxn("old-start", "old", 1, _DAY, 1000),
            STxn("old-out", "old", 1, _MOVED, -amount, transfer="open-in"),
            STxn("open-in", "open", 1, _MOVED, amount, transfer="old-out"),
        ),
    )


def _net_worth_by_day(session):
    run = run_engine(session, _IMPORT_TODAY, "UTC")
    assert run.status == "ok", run.summary
    points = net_worth_history(session, _IMPORT_TODAY)
    # The chart's last day and where you stand today are the same figure.
    assert points[-1].total == where_you_stand(session, _IMPORT_TODAY).net_worth
    return {point.day: point.total for point in points}


def _flat(before, after):
    """`before` on each day up to the move, and `after` from that day to today."""
    days = (_IMPORT_TODAY - _DAY).days + 1
    return {
        day: before if day < _MOVED else after
        for day in (_DAY + timedelta(days=offset) for offset in range(days))
    }


def test_first_read_of_a_closed_account_keeps_its_past(session, tmp_path):
    _summary(_import(session, tmp_path, _move_to_open(1000, closed=True)))
    assert _net_worth_by_day(session) == _flat(1500, 1500)


def test_account_closed_since_the_last_read_keeps_its_past(session, tmp_path):
    _summary(_import(session, tmp_path / "first", _move_to_open(1000, closed=False)))
    assert _net_worth_by_day(session) == _flat(1500, 1500)
    _summary(_import(session, tmp_path / "second", _move_to_open(1000, closed=True)))
    assert _by_ref(session, Account)["old"].is_closed
    assert _net_worth_by_day(session) == _flat(1500, 1500)


def test_account_closed_with_money_left_counts_until_its_last_transaction(session, tmp_path):
    _summary(_import(session, tmp_path / "first", _move_to_open(600, closed=False)))
    assert _net_worth_by_day(session) == _flat(1500, 1500)
    _summary(_import(session, tmp_path / "second", _move_to_open(600, closed=True)))
    assert _net_worth_by_day(session) == _flat(1500, 1100)


def test_closed_account_with_one_transaction_leaves_the_history_alone(session, tmp_path):
    spec = SynthQuicken(
        accounts=(
            SAccount("open", "Example open", "CHECKING"),
            SAccount("old", "Example old", "CHECKING", closed=True),
        ),
        transactions=(
            STxn("old-only", "old", 1, _DAY, 1000),
            STxn("open-start", "open", 1, _MOVED, 500),
        ),
    )
    _summary(_import(session, tmp_path, spec))

    def history():
        assert run_engine(session, _IMPORT_TODAY, "UTC").status == "ok"
        return history_summary(session, _IMPORT_TODAY)

    with_closed = history()
    assert (with_closed.points[0].day, with_closed.points[0].total) == (_MOVED, 500)
    assert with_closed.change == 0
    _by_ref(session, Account)["old"].is_included = False
    assert history() == with_closed


def test_split_only_a_closed_account_records_corrects_an_open_ones_past(session, tmp_path):
    split_day = _DAY + timedelta(days=5)
    spec = SynthQuicken(
        accounts=(_ACCOUNT, _CLOSED),
        securities=(_STOCK,),
        positions=(_POS, SPosition("closed-pos", "closed", "stock")),
        transactions=(
            # 10 shares at $10, sold before the 2-for-1 split. Quicken's $5 is after it.
            STxn("buy", "acct", 3, _DAY, -100, 10, "pos"),
            STxn("sell", "acct", 19, _MOVED, 100, -10, "pos"),
            STxn("split", "closed", 23, split_day, position="closed-pos", numerator=2,
                 denominator=1),
        ),
        quotes=(SQuote("stock", _DAY, 5), SQuote("stock", split_day, 5)),
    )  # fmt: skip
    _summary(_import(session, tmp_path, spec))
    assert run_engine(session, _IMPORT_TODAY, "UTC").status == "ok"
    values = session.scalars(
        select(AccountValuation.market_value)
        .filter_by(account_id=_by_ref(session, Account)["acct"].id)
        .order_by(AccountValuation.date)
    ).all()
    assert values[:4] == [100, 100, 100, 0]


def _compared(session):
    """The engine's figures against Quicken's: each row's shares or cash, and its status."""
    run = run_engine(session, _IMPORT_TODAY, "UTC")
    assert run.status == "ok", run.summary
    symbols = {row.id: row.symbol for row in session.scalars(select(Security))}
    rows = reconcile(session, run)
    return {symbols.get(row.security_id): (row.engine_units, row.status) for row in rows}


# Quicken's placeholder: entered the day before the first purchase, for shares held days later.
_BEFORE = _DAY - timedelta(days=1)
_TARGET = _DAY + timedelta(days=5)
_REMOVED = STxn("removed", "acct", 17, _BEFORE, units=-6, position="pos", target_day=_TARGET)
_TEN = STxn("ten", "acct", 3, _DAY, -100, 10, "pos")


def _with_shares_left(*transactions, units, cost, account=_ACCOUNT):
    """These transactions, and the shares Quicken says are left."""
    return SynthQuicken(
        accounts=(account,),
        securities=(_STOCK,),
        positions=(_POS,),
        transactions=transactions,
        lots=(SLot("lot", "pos", _DAY, 10, 100, units, cost),),
        quotes=(SQuote("stock", _BEFORE, 10),),
    )


@pytest.mark.parametrize(
    ("spec", "expected"),
    [
        pytest.param(
            _with_shares_left(_REMOVED, _TEN, units=4, cost=40),
            {None: (-100, "match"), "abc": (4, "match")},
            id="no-addition",
        ),
        pytest.param(
            _with_shares_left(replace(_REMOVED, units=-10), _TEN, units=0, cost=0),
            {None: (-100, "match")},
            id="every-share",
        ),
        pytest.param(
            _with_shares_left(
                STxn("added", "acct", 2, _BEFORE, units=2, position="pos", cost_basis=10),
                _REMOVED,
                _TEN,
                units=6,
                cost=60,
            ),
            {None: (-100, "match"), "abc": (6, "match")},
            id="smaller-addition",
        ),
        pytest.param(
            _with_shares_left(
                _REMOVED, _TEN, STxn("sold", "acct", 19, _MOVED, 36, -3, "pos"), units=1, cost=10
            ),
            {None: (-64, "match"), "abc": (1, "match")},
            id="sale-between",
        ),
        pytest.param(
            # The removal comes first in the file, and still takes shares bought that day.
            _with_shares_left(
                _REMOVED,
                STxn("four", "acct", 3, _DAY, -40, 4, "pos"),
                STxn("eight", "acct", 3, _TARGET, -160, 8, "pos"),
                units=6,
                cost=120,
            ),
            {None: (-200, "match"), "abc": (6, "match")},
            id="purchase-on-the-target-day",
        ),
        pytest.param(
            # Right before this rule too: the addition covers the removal.
            _with_shares_left(
                STxn("added", "acct", 2, _BEFORE, units=6, position="pos", cost_basis=30),
                _REMOVED,
                _TEN,
                units=10,
                cost=100,
            ),
            {None: (-100, "match"), "abc": (10, "match")},
            id="covering-addition",
        ),
    ],
)
def test_placeholder_removal_matches_quicken(session, tmp_path, spec, expected):
    _summary(_import(session, tmp_path, spec))
    assert _compared(session) == expected
    codes = set(session.scalars(select(EngineDiagnostic.code)))
    assert codes.isdisjoint({"NO_POSITION_TO_REDUCE", "INSUFFICIENT_QUANTITY"})


def _values(session):
    """The account's market value on each day it has one."""
    assert run_engine(session, _IMPORT_TODAY, "UTC").status == "ok"
    rows = session.scalars(select(AccountValuation).order_by(AccountValuation.date))
    return {row.date: row.market_value for row in rows}


def _days(first, end, value):
    return {first + timedelta(days=n): value for n in range((end - first).days)}


def test_shares_count_until_a_placeholder_removes_them(session, tmp_path):
    _summary(_import(session, tmp_path, _with_shares_left(_REMOVED, _TEN, units=4, cost=40)))
    after_today = _IMPORT_TODAY + timedelta(days=1)
    assert _values(session) == _days(_DAY, _TARGET, 100) | _days(_TARGET, after_today, 40)


def test_closed_account_counts_until_a_placeholder_empties_it(session, tmp_path):
    spec = _with_shares_left(
        replace(_REMOVED, units=-10), _TEN, units=0, cost=0, account=replace(_ACCOUNT, closed=True)
    )
    _summary(_import(session, tmp_path, spec))
    assert _values(session) == _days(_DAY, _TARGET, 100) | {_TARGET: 0}


def test_reread_moves_a_placeholder_stored_on_its_own_date(session, tmp_path):
    spec = _with_shares_left(_REMOVED, _TEN, units=4, cost=40)
    _summary(_import(session, tmp_path / "first", spec))
    removed = _by_ref(session, Activity)["removed"]
    activity_id = removed.id
    removed.date = _BEFORE  # As reads before this rule stored it.
    session.flush()
    assert _compared(session)["abc"] == (10, "units_differ")

    run = _import(session, tmp_path / "second", spec)
    _summary(run)
    assert (run.added, run.changed, run.removed) == (0, 1, 0)
    session.expire_all()
    removed = _by_ref(session, Activity)["removed"]
    assert (removed.id, removed.date) == (activity_id, _TARGET)
    assert _compared(session) == {None: (-100, "match"), "abc": (4, "match")}

    run = _import(session, tmp_path / "third", spec)
    _summary(run)
    assert (run.added, run.changed, run.removed) == (0, 0, 0)


_COSTLY = STxn("costly", "acct", 19, _MOVED, -5, -3, "pos", commission=15)
_FEE = STxn("fee", "acct", 6, _MOVED, -9)
_REFUND = STxn("refund", "acct", 6, _MOVED, 4)


@pytest.mark.parametrize(
    ("transactions", "cash", "units"),
    [
        pytest.param([_COSTLY], "-105", 7, id="fee-larger-than-the-sale"),
        pytest.param([replace(_COSTLY, commission=None)], "-105", 7, id="no-fee"),
        pytest.param([replace(_COSTLY, commission=2)], "-105", 7, id="fee-too-small"),
        pytest.param([replace(_COSTLY, amount=-0.01, commission=None)], "-100.01", 7, id="cent"),
        pytest.param([replace(_COSTLY, units=-10)], "-105", 0, id="every-share"),
        pytest.param([_FEE, _REFUND], "-105", 10, id="fee-and-refund"),
    ],
)
def test_money_the_other_way_matches_quicken(session, tmp_path, transactions, cash, units):
    spec = _with_shares_left(_TEN, *transactions, units=units, cost=units * 10)
    _summary(_import(session, tmp_path, spec))
    shares = {"abc": (units, "match")} if units else {}
    assert _compared(session) == {None: (Decimal(cash), "match")} | shares


def test_reread_turns_money_stored_the_wrong_way(session, tmp_path):
    spec = _with_shares_left(_TEN, _COSTLY, _REFUND, units=7, cost=70)
    _summary(_import(session, tmp_path / "first", spec))
    # As reads before this rule stored them.
    stored = _by_ref(session, Activity)
    stored["costly"].amount, stored["costly"].unit_price = Decimal(5), Decimal("6.666666667")
    stored["refund"].amount = Decimal(4)
    session.flush()
    assert _compared(session)[None] == (-99, "units_differ")

    run = _import(session, tmp_path / "second", spec)
    _summary(run)
    assert (run.added, run.changed, run.removed) == (0, 2, 0)
    session.expire_all()
    stored = _by_ref(session, Activity)
    assert (stored["costly"].amount, stored["refund"].amount) == (-5, -4)
    assert _compared(session) == {None: (-101, "match"), "abc": (7, "match")}

    run = _import(session, tmp_path / "third", spec)
    _summary(run)
    assert (run.added, run.changed, run.removed) == (0, 0, 0)


def test_refresh_fills_missing_institution_and_updates_only_quicken_fields(session, tmp_path):
    first = replace(_BUNDLE, accounts=(replace(_ACCOUNT, institution=None), _CLOSED))
    _summary(_import(session, tmp_path / "first", first))
    account = _by_ref(session, Account)["acct"]
    assert account.institution_id is None
    account.mapping_confirmed = True
    account.notes = "Keep synthetic notes"
    source = _by_ref(session, AccountSource)["acct"]
    bucket_id = source.bucket_id
    refreshed = replace(
        _BUNDLE,
        accounts=(replace(_ACCOUNT, type_name="RETIREMENTIRA", closed=True), _CLOSED),
        positions=(replace(_POS, cost_basis=8), _FUND_POS),
    )
    run = _import(session, tmp_path / "second", refreshed)
    assert _summary(run)["accounts"] == {"added": 0, "changed": 1}
    assert (account.account_type, account.cost_basis_method, account.is_closed) == (
        "RETIREMENTIRA",
        "unsupported:8",
        True,
    )
    assert account.institution_id == _by_ref(session, Institution)["name:Test Firm"].id
    assert account.is_included and account.mapping_confirmed
    assert (source.bucket_id, source.kind, account.notes) == (
        bucket_id,
        "whole",
        "Keep synthetic notes",
    )


def test_transfer_pairs_link_both_legs(session, tmp_path):
    _summary(_import(session, tmp_path / "first"))
    pair = _by_ref(session, Activity)
    assert pair["out"].transfer_pair_id == pair["in"].id
    assert pair["in"].transfer_pair_id == pair["out"].id
    second = replace(_BUNDLE, transactions=(*_BUNDLE.transactions[:-1], replace(_IN, deleted=True)))
    _summary(_import(session, tmp_path / "second", second))
    pair = _by_ref(session, Activity)
    assert "in" not in pair
    assert pair["out"].transfer_pair_id is None


def test_transfer_pair_clears_when_both_legs_remain(session, tmp_path):
    _summary(_import(session, tmp_path / "first"))
    pair = _by_ref(session, Activity)
    outgoing, incoming = pair["out"].id, pair["in"].id
    assert (pair["out"].transfer_pair_id, pair["in"].transfer_pair_id) == (incoming, outgoing)
    unlinked = replace(
        _BUNDLE,
        transactions=(
            *_BUNDLE.transactions[:-2],
            replace(_OUT, transfer=None),
            replace(_IN, transfer=None),
        ),
    )
    run = _import(session, tmp_path / "second", unlinked)
    _summary(run)
    assert (run.added, run.removed) == (0, 0)
    pair = _by_ref(session, Activity)
    assert (pair["out"].id, pair["in"].id) == (outgoing, incoming)
    assert (pair["out"].transfer_pair_id, pair["in"].transfer_pair_id) == (None, None)


def test_changed_transfer_link_counts_as_changed(session, tmp_path):
    outgoing = replace(_OUT, guid="out-two", transfer="in-two")
    incoming = replace(_IN, guid="in-two", transfer="out-two")
    spec = replace(_BUNDLE, transactions=(*_BUNDLE.transactions, outgoing, incoming))
    _summary(_import(session, tmp_path / "first", spec))
    swapped = replace(
        spec,
        transactions=(
            *_BUNDLE.transactions[:-2],
            replace(_OUT, transfer="in-two"),
            replace(_IN, transfer="out-two"),
            replace(outgoing, transfer="in"),
            replace(incoming, transfer="out"),
        ),
    )

    run = _import(session, tmp_path / "second", swapped)
    summary = _summary(run)

    assert run.changed == 4
    assert summary["activities"]["changed"] == 4


def test_cleared_transfer_link_counts_as_changed(session, tmp_path):
    _summary(_import(session, tmp_path / "first"))

    run = _import(
        session,
        tmp_path / "second",
        edit_sql="UPDATE ZTRANSACTION SET ZENTEREDDATE = NULL WHERE ZGUID = 'in'",
    )
    summary = _summary(run)

    assert (run.changed, run.removed) == (1, 1)
    assert summary["activities"] == {"added": 0, "changed": 1, "removed": 1}


def test_added_transaction_with_link_is_not_changed(session, tmp_path):
    without_pair = replace(_BUNDLE, transactions=_BUNDLE.transactions[:-2])
    _summary(_import(session, tmp_path / "first", without_pair))

    run = _import(session, tmp_path / "second")
    summary = _summary(run)

    assert (run.added, run.changed) == (2, 0)
    assert summary["activities"] == {"added": 2, "changed": 0, "removed": 0}


def test_transaction_row_and_link_change_count_once(session, tmp_path):
    _summary(_import(session, tmp_path / "first"))
    changed = replace(
        _BUNDLE,
        transactions=(
            *_BUNDLE.transactions[:-2],
            replace(_OUT, amount=-21, transfer=None),
            _IN,
        ),
    )

    run = _import(session, tmp_path / "second", changed)

    assert run.changed == 1
    assert _summary(run)["activities"]["changed"] == 1


def _with_two_purchases() -> SynthQuicken:
    return replace(
        _BUNDLE,
        transactions=(*_BUNDLE.transactions, replace(_BUY, guid="second-buy")),
        lot_assignments=(
            SLotAssignment("assign1", "buy", "sell", 2),
            SLotAssignment("assign2", "second-buy", "sell", 2),
        ),
    )


def _assignment_units(session):
    activities = _by_ref(session, Activity)
    return {
        row.lot_activity_id: row.quantity
        for row in session.scalars(
            select(LotAssignment).filter_by(activity_id=activities["sell"].id)
        )
    }


def _assignment_order(session):
    activities = _by_ref(session, Activity)
    refs = {row.id: row.source_ref for row in activities.values()}
    sale_id = activities["sell"].id
    return [
        (refs[row.lot_activity_id], row.quantity)
        for row in session.scalars(
            select(LotAssignment)
            .where(LotAssignment.activity_id == sale_id)
            .order_by(LotAssignment.id)
        )
    ]


def _specific_engine_lots(session, wanted):
    account = _by_ref(session, Account)["acct"]
    account.cost_basis_method = "specific"
    session.execute(delete(PositionMethod))
    engine_run = run_engine(session, _READ_AT.date(), "UTC")
    assert engine_run.status == "ok"
    refs = {
        suffix: row.source_ref
        for row in session.scalars(select(Activity).where(Activity.source == "quicken"))
        for suffix in (f"act{row.id}", f"act{row.id}:buy")
    }
    lots = []
    for lot in session.scalars(select(Lot).where(Lot.origin == "engine")):
        ref = refs[lot.source_ref.rsplit("/", 1)[-1]]
        if ref in wanted:
            lots.append((ref, lot.quantity, lot.open_quantity, lot.cost_basis))
    return sorted(lots)


def test_reread_after_reordered_lot_assignments_matches_fresh_read(
    session, engine, settings, tmp_path
):
    expensive = replace(
        _BUY,
        guid="expensive-buy",
        day=_DAY - timedelta(days=1),
        amount=-150,
        units=10,
    )
    initial = replace(
        _BUNDLE,
        transactions=(*_BUNDLE.transactions, expensive),
        lot_assignments=(
            SLotAssignment("cheap-first", "buy", "sell", 4),
            SLotAssignment("expensive-second", expensive.guid, "sell", 4),
        ),
    )
    reordered = replace(
        initial,
        lot_assignments=tuple(reversed(initial.lot_assignments)),
    )
    _summary(_import(session, tmp_path / "first", initial))
    _summary(_import(session, tmp_path / "second", reordered))
    deletes = []

    def record_delete(_conn, _cursor, statement, _params, _context, _executemany):
        if "delete from lot_assignment" in statement.casefold():
            deletes.append(statement)

    event.listen(engine, "before_cursor_execute", record_delete)
    try:
        stable_run = _import(session, tmp_path / "third", reordered)
    finally:
        event.remove(engine, "before_cursor_execute", record_delete)
    assert (stable_run.changed, stable_run.removed) == (0, 0)
    assert _summary(stable_run)["activities"]["changed"] == 0
    assert deletes == []
    reread = (
        _assignment_order(session),
        _specific_engine_lots(session, {"buy", "expensive-buy"}),
    )

    fresh_engine = make_engine(tmp_path / "fresh-database" / "test.sqlite3", os.urandom(32))
    migrate(fresh_engine)
    try:
        with session_factory(fresh_engine)() as fresh_session:
            _summary(_import(fresh_session, tmp_path / "fresh", reordered))
            fresh = (
                _assignment_order(fresh_session),
                _specific_engine_lots(fresh_session, {"buy", "expensive-buy"}),
            )
    finally:
        fresh_engine.dispose()

    expected = (
        [
            ("expensive-buy", Decimal(4)),
            ("buy", Decimal(4)),
        ],
        [
            ("buy", Decimal(10), Decimal(10), Decimal(100)),
            ("expensive-buy", Decimal(10), Decimal(6), Decimal(90)),
        ],
    )
    assert reread == fresh == expected


def test_reread_with_same_assignments_keeps_rows(session, engine, tmp_path):
    spec = _with_two_purchases()
    _summary(_import(session, tmp_path / "first", spec))
    deletes = []

    def record_delete(_conn, _cursor, statement, _params, _context, _executemany):
        if "delete from lot_assignment" in statement.casefold():
            deletes.append(statement)

    event.listen(engine, "before_cursor_execute", record_delete)
    try:
        run = _import(session, tmp_path / "second", spec)
    finally:
        event.remove(engine, "before_cursor_execute", record_delete)

    assert deletes == []
    assert (run.added, run.changed, run.removed) == (0, 0, 0)
    assert _summary(run)["activities"]["changed"] == 0


def test_lot_assignments_follow_drafts(session, tmp_path):
    spec = _with_two_purchases()
    _summary(_import(session, tmp_path / "first", spec))
    activities = _by_ref(session, Activity)
    assert _assignment_units(session) == {
        activities["buy"].id: Decimal(2),
        activities["second-buy"].id: Decimal(2),
    }
    updated = replace(spec, lot_assignments=(replace(spec.lot_assignments[0], units=4),))
    _summary(_import(session, tmp_path / "second", updated))
    assert _assignment_units(session) == {activities["buy"].id: Decimal(4)}


def test_assignments_for_the_same_sale_and_purchase_are_summed(session, tmp_path):
    spec = replace(
        _BUNDLE,
        lot_assignments=(
            SLotAssignment("assign1", "buy", "sell", 1),
            SLotAssignment("assign2", "buy", "sell", 3),
        ),
    )
    _summary(_import(session, tmp_path, spec))
    assert _assignment_units(session) == {_by_ref(session, Activity)["buy"].id: Decimal(4)}


def test_repeated_purchase_assignments_keep_first_position(session, tmp_path):
    spec = replace(
        _with_two_purchases(),
        lot_assignments=(
            SLotAssignment("assign1", "buy", "sell", 1),
            SLotAssignment("assign2", "second-buy", "sell", 2),
            SLotAssignment("assign3", "buy", "sell", 3),
        ),
    )

    _summary(_import(session, tmp_path, spec))

    assert _assignment_order(session) == [
        ("buy", Decimal(4)),
        ("second-buy", Decimal(2)),
    ]


def test_deleted_activity_with_assignments_is_removed(session, tmp_path):
    spec = _with_two_purchases()
    _summary(_import(session, tmp_path / "first", spec))
    updated = replace(spec, transactions=(replace(_BUY, deleted=True), *spec.transactions[1:]))
    run = _import(session, tmp_path / "second", updated)
    summary = _summary(run)
    assert summary["activities"] == {"added": 0, "changed": 1, "removed": 1}
    activities = _by_ref(session, Activity)
    assert "buy" not in activities
    assert _assignment_units(session) == {activities["second-buy"].id: Decimal(2)}


def test_assignments_to_undated_purchase_are_counted_not_stored(session, tmp_path):
    _summary(_import(session, tmp_path / "first"))
    run = _import(
        session,
        tmp_path / "second",
        edit_sql="UPDATE ZTRANSACTION SET ZENTEREDDATE = NULL WHERE ZGUID = 'buy'",
    )
    summary = _summary(run)
    assert "buy" not in _by_ref(session, Activity)
    assert _assignment_units(session) == {}
    assert summary["lot_assignments_dropped"] == 1
    assert summary["warnings"] == ["Transactions left out, with no date (1)"]


def test_removal_clears_inbound_links_and_assignments_on_stale_activities(session, tmp_path):
    _summary(_import(session, tmp_path / "first"))
    activities = _by_ref(session, Activity)
    manual = Activity(
        source="manual",
        account_id=activities["out"].account_id,
        date=_DAY,
        activity_type="transfer_out",
        transfer_pair_id=activities["in"].id,
        amount=Decimal(20),
    )
    session.add(manual)
    session.flush()
    session.add_all(
        LotAssignment(
            activity_id=manual.id, lot_activity_id=activities[ref].id, quantity=Decimal(2)
        )
        for ref in ("buy", "buy-two")
    )
    updated = replace(
        _BUNDLE,
        transactions=tuple(
            replace(txn, deleted=True) if txn.guid in {"buy", "sell", "in"} else txn
            for txn in _BUNDLE.transactions
        ),
    )
    run = _import(session, tmp_path / "second", updated)
    assert _summary(run)["activities"]["removed"] == 3
    assert manual.transfer_pair_id is None
    assert (manual.source, manual.amount) == ("manual", Decimal(20))
    assert session.execute(
        select(LotAssignment.activity_id, LotAssignment.lot_activity_id)
    ).all() == [(manual.id, activities["buy-two"].id)]


def _holdings(session, day):
    account = _by_ref(session, Account)["acct"]
    symbols = {row.id: row.symbol for row in session.scalars(select(Security))}
    return {
        symbols.get(row.security_id): (row.quantity, row.cost_basis, row.market_value)
        for row in session.scalars(
            select(HoldingSnapshot).filter_by(account_id=account.id, date=day, origin="quicken")
        )
    }


def test_holding_snapshots(session, tmp_path):
    spec = replace(
        _BUNDLE,
        transactions=(
            *_BUNDLE.transactions,
            STxn("added", "acct", 2, _DAY, 30, 3, "pos", cost_basis=30),
        ),
        lots=(
            _STOCK_LOT,
            SLot("another-lot", "pos", _DAY, 2, 20, 2, 20),
            replace(_FUND_LOT, latest_units=0, latest_cost=0),
        ),
    )
    day = _READ_AT.date()
    _summary(_import(session, tmp_path / "first", spec))
    original = {"abc": (Decimal(8), Decimal(80), None), None: (Decimal(-120), None, None)}
    assert _holdings(session, day) == original
    account_id = _by_ref(session, Account)["acct"].id
    security_id = _by_ref(session, Security)["stock"].id
    for origin in ("snapshot", "engine"):
        session.add(
            HoldingSnapshot(
                account_id=account_id,
                security_id=security_id,
                date=day,
                quantity=Decimal(25),
                origin=origin,
            )
        )
    spec = replace(spec, lots=(_STOCK_LOT, _FUND_LOT))
    summary = _summary(_import(session, tmp_path / "same-day", spec))
    expected = {
        "abc": (Decimal(6), Decimal(60), None),
        "fund": (Decimal(5), Decimal(50), None),
        None: (Decimal(-120), None, None),
    }
    assert _holdings(session, day) == expected
    assert summary["snapshots"] == 4
    next_read_at = _READ_AT + timedelta(days=1)
    _summary(
        _import(
            session,
            tmp_path / "next-day",
            read_at=next_read_at,
            today=next_read_at.date(),
        )
    )
    assert _holdings(session, day + timedelta(days=1)) == _holdings(session, day) == expected
    assert {
        (row.origin, row.quantity, row.date)
        for row in session.scalars(
            select(HoldingSnapshot).where(HoldingSnapshot.origin != "quicken")
        )
    } == {("snapshot", Decimal(25), day), ("engine", Decimal(25), day)}
    assert _table_counts(session)["holding_snapshot"] == 10


@pytest.mark.parametrize("ztype", (14, 15, 16, 17, 23))
def test_cash_excludes_non_cash_activity_amounts(session, tmp_path, ztype):
    spec = SynthQuicken(
        accounts=(_ACCOUNT,),
        securities=(_STOCK,),
        positions=(_POS,),
        transactions=(
            STxn("cash", "acct", 1, _DAY, 100),
            STxn(
                "non-cash",
                "acct",
                ztype,
                _DAY,
                20,
                1,
                "pos",
                cost_basis=20,
                numerator=2,
                denominator=1,
            ),
        ),
    )
    _summary(_import(session, tmp_path, spec))
    assert _holdings(session, _READ_AT.date()) == {None: (Decimal(100), None, None)}


def test_cash_excludes_undated_transaction_amounts(session, tmp_path):
    spec = SynthQuicken(
        accounts=(_ACCOUNT,),
        transactions=(
            STxn("dated", "acct", 1, _DAY, 100),
            STxn("undated", "acct", 1, _DAY, 20),
        ),
    )
    run = _import(
        session,
        tmp_path,
        spec,
        edit_sql="UPDATE ZTRANSACTION SET ZENTEREDDATE = NULL WHERE ZGUID = 'undated'",
    )
    assert _summary(run)["warnings"] == ["Transactions left out, with no date (1)"]
    assert _holdings(session, _READ_AT.date()) == {None: (Decimal(100), None, None)}


def test_a_non_usd_account_is_left_out_with_one_warning(session, tmp_path):
    dollar = replace(_ACCOUNT, account_number="700001")
    foreign = SAccount(
        "gbp",
        "Synthetic GBP Checking",
        type_name="CHECKING",
        currency="GBP",
        account_number="700002",
    )
    spec = SynthQuicken(
        accounts=(dollar, foreign),
        transactions=(
            STxn("dollar-cash", "acct", 1, _DAY, 100),
            STxn("foreign-cash", "gbp", 1, _DAY, 250),
        ),
    )
    denylist = _denylist(tmp_path / "denylist.txt")

    run = _import(session, tmp_path / "bundle", spec, denylist=denylist)

    warning = (
        "1 account in another currency was left out; Duckets supports US dollars only for now."
    )
    summary = _summary(run)
    assert summary["warnings"] == [warning]
    assert set(_by_ref(session, Account)) == {"acct"}
    assert set(_by_ref(session, Activity)) == {"dollar-cash"}
    assert _holdings(session, _READ_AT.date()) == {None: (Decimal(100), None, None)}
    denylist_text = denylist.read_text(encoding="utf-8")
    assert "700001" in denylist_text.splitlines()
    assert "700002" in denylist_text.splitlines()
    assert "Synthetic GBP Checking" not in json.dumps(summary)
    assert "700002" not in json.dumps(summary)


def test_multiple_non_usd_accounts_use_the_plural_warning(session, tmp_path):
    spec = SynthQuicken(
        accounts=(
            SAccount("gbp", "Synthetic GBP Checking", type_name="CHECKING", currency="GBP"),
            SAccount("cad", "Synthetic CAD Checking", type_name="CHECKING", currency="CAD"),
        )
    )

    run = _import(session, tmp_path, spec)

    assert _summary(run)["warnings"] == [
        "2 accounts in another currency were left out; Duckets supports US dollars only for now."
    ]
    assert session.scalars(select(Account)).first() is None


def test_a_transfer_to_a_non_usd_account_imports_the_dollar_side(session, tmp_path):
    spec = SynthQuicken(
        accounts=(
            _ACCOUNT,
            SAccount("gbp", "Synthetic GBP Checking", type_name="CHECKING", currency="GBP"),
        ),
        transactions=(
            STxn("dollar-out", "acct", 1, _DAY, -20, transfer="foreign-in"),
            STxn("foreign-in", "gbp", 1, _DAY, 20, transfer="dollar-out"),
        ),
    )

    run = _import(session, tmp_path, spec)

    assert _summary(run)["warnings"] == [
        "Transfers with no other side, kept as deposits or withdrawals (1)",
        ("1 account in another currency was left out; Duckets supports US dollars only for now."),
    ]
    activity = _by_ref(session, Activity)["dollar-out"]
    assert (activity.activity_type, activity.amount, activity.transfer_pair_id) == (
        "withdrawal",
        Decimal(20),
        None,
    )
    assert set(_by_ref(session, Account)) == {"acct"}
    assert set(_by_ref(session, Activity)) == {"dollar-out"}


def test_a_lot_assignment_to_a_dropped_transaction_is_left_out(session, tmp_path):
    spec = SynthQuicken(
        accounts=(
            _ACCOUNT,
            SAccount("gbp", "Synthetic GBP Brokerage", currency="GBP"),
        ),
        securities=(_STOCK,),
        positions=(
            SPosition("dollar-pos", "acct", "stock"),
            SPosition("foreign-pos", "gbp", "stock"),
        ),
        transactions=(
            STxn("foreign-buy", "gbp", 3, _DAY, -20, 2, "foreign-pos"),
            STxn("dollar-sell", "acct", 19, _DAY, 20, -2, "dollar-pos"),
        ),
        lot_assignments=(SLotAssignment("assignment", "foreign-buy", "dollar-sell", 2),),
    )

    run = _import(session, tmp_path, spec)

    _summary(run)
    assert set(_by_ref(session, Activity)) == {"dollar-sell"}
    assert session.scalars(select(LotAssignment)).first() is None


def test_null_empty_and_lowercase_usd_text_import(session, tmp_path):
    spec = SynthQuicken(
        accounts=(
            replace(_ACCOUNT, currency=" usd "),
            SAccount("empty", "Synthetic Empty Currency", type_name="CHECKING", currency=""),
            SAccount("null", "Synthetic Null Currency", type_name="CHECKING", currency=None),
            SAccount("gbp", "Synthetic GBP Checking", type_name="CHECKING", currency="GBP"),
        ),
        transactions=(
            STxn("lowercase", "acct", 1, _DAY, 10),
            STxn("empty", "empty", 1, _DAY, 20),
            STxn("null", "null", 1, _DAY, 30),
            STxn("foreign", "gbp", 1, _DAY, 30),
        ),
    )

    run = _import(session, tmp_path, spec)

    assert _summary(run)["warnings"] == [
        ("1 account in another currency was left out; Duckets supports US dollars only for now.")
    ]
    assert set(_by_ref(session, Account)) == {"acct", "empty", "null"}
    assert set(_by_ref(session, Activity)) == {"lowercase", "empty", "null"}


@pytest.mark.parametrize("currency", (123, b"USD", b""))
def test_numeric_bytes_and_empty_bytes_currency_are_non_usd_and_never_raise(
    session, tmp_path, currency
):
    spec = SynthQuicken(
        accounts=(SAccount("foreign", "Synthetic Foreign", type_name="CHECKING"),),
        transactions=(STxn("foreign-cash", "foreign", 1, _DAY, 25),),
    )
    data = _read(tmp_path, spec)
    data = replace(data, accounts=(replace(data.accounts[0], currency=currency),))

    run = importer.import_quicken(
        session,
        data,
        file_label="Test.quicken",
        read_at=_READ_AT,
        today=_IMPORT_TODAY,
        denylist=None,
    )

    _summary(run)
    assert session.scalars(select(Account)).first() is None
    assert _summary(run)["warnings"] == [
        "1 account in another currency was left out; Duckets supports US dollars only for now."
    ]


def test_a_category_used_only_by_a_left_out_account_is_not_imported(session, tmp_path):
    from duckets.models.portfolio import Category
    from tests.quicken.synth import SCategory, SLine

    spec = SynthQuicken(
        accounts=(
            SAccount("dollar", "Synthetic Dollar", type_name="CHECKING"),
            SAccount(
                "foreign",
                "Synthetic Foreign",
                type_name="CHECKING",
                currency="GBP",
            ),
        ),
        categories=(
            SCategory("parent", "Parent"),
            SCategory("kept", "Kept", parent="parent"),
            SCategory("foreign-only", "Foreign only"),
            SCategory("unused", "Unused"),
        ),
        transactions=(
            STxn(
                "dollar-purchase",
                "dollar",
                1,
                _DAY,
                amount=-10,
                lines=(SLine(Decimal("-10.00"), "kept"),),
            ),
            STxn(
                "foreign-purchase",
                "foreign",
                1,
                _DAY,
                amount=-20,
                lines=(SLine(Decimal("-20.00"), "foreign-only"),),
            ),
        ),
    )

    _summary(_import(session, tmp_path, spec))

    assert set(_by_ref(session, Category)) == {"parent", "kept"}


def test_a_kept_category_with_a_deleted_parent_imports_without_the_parent(session, tmp_path):
    from duckets.models.portfolio import Category
    from tests.quicken.synth import SCategory, SLine

    spec = SynthQuicken(
        accounts=(SAccount("checking", "Synthetic Checking", type_name="CHECKING"),),
        categories=(
            SCategory("deleted", "Deleted", deleted=True),
            SCategory("kept", "Kept", parent="deleted"),
        ),
        transactions=(
            STxn(
                "purchase",
                "checking",
                1,
                _DAY,
                amount=-10,
                lines=(SLine(Decimal("-10.00"), "kept"),),
            ),
        ),
    )

    _summary(_import(session, tmp_path, spec))

    category = _by_ref(session, Category)["kept"]
    assert category.parent_id is None


def test_a_parent_used_only_below_a_left_out_account_is_not_imported(session, tmp_path):
    from duckets.models.portfolio import Category
    from tests.quicken.synth import SCategory, SLine

    spec = SynthQuicken(
        accounts=(
            SAccount("dollar", "Synthetic Dollar", type_name="CHECKING"),
            SAccount(
                "foreign",
                "Synthetic Foreign",
                type_name="CHECKING",
                currency="GBP",
            ),
        ),
        categories=(
            SCategory("parent", "Parent"),
            SCategory("child", "Child", parent="parent"),
        ),
        transactions=(
            STxn("dollar-cash", "dollar", 1, _DAY, amount=10),
            STxn(
                "foreign-purchase",
                "foreign",
                1,
                _DAY,
                amount=-10,
                lines=(SLine(Decimal("-10.00"), "child"),),
            ),
        ),
    )

    _summary(_import(session, tmp_path, spec))

    assert session.scalars(select(Category)).first() is None


def test_an_existing_category_used_only_by_a_left_out_account_is_updated(session, tmp_path):
    from duckets.models.portfolio import Category
    from tests.quicken.synth import SCategory, SLine

    session.add(Category(source="quicken", source_ref="foreign", name="Old name"))
    session.flush()
    spec = SynthQuicken(
        accounts=(
            SAccount(
                "foreign",
                "Synthetic Foreign",
                type_name="CHECKING",
                currency="GBP",
            ),
        ),
        categories=(SCategory("foreign", "New name"),),
        transactions=(
            STxn(
                "purchase",
                "foreign",
                1,
                _DAY,
                amount=-10,
                lines=(SLine(Decimal("-10.00"), "foreign"),),
            ),
        ),
    )

    _summary(_import(session, tmp_path, spec))

    category = _by_ref(session, Category)["foreign"]
    assert category.name == "New name"


def test_existing_category_tree_stays_linked_when_only_left_out_lines_remain(session, tmp_path):
    from duckets.models.portfolio import Category
    from tests.quicken.synth import SCategory, SLine

    first = SynthQuicken(
        accounts=(SAccount("dollar", "Synthetic Dollar", type_name="CHECKING"),),
        categories=(
            SCategory("parent", "Parent"),
            SCategory("child", "Child", parent="parent"),
        ),
        transactions=(
            STxn(
                "purchase",
                "dollar",
                1,
                _DAY,
                amount=-10,
                lines=(SLine(Decimal("-10.00"), "child"),),
            ),
        ),
    )
    _summary(_import(session, tmp_path / "first", first))
    original = _by_ref(session, Category)
    parent_id = original["parent"].id
    child_id = original["child"].id

    second = SynthQuicken(
        accounts=(
            SAccount("dollar", "Synthetic Dollar", type_name="CHECKING"),
            SAccount(
                "foreign",
                "Synthetic Foreign",
                type_name="CHECKING",
                currency="GBP",
            ),
        ),
        categories=(
            SCategory("parent", "Renamed parent"),
            SCategory("child", "Renamed child", parent="parent"),
        ),
        transactions=(
            STxn("dollar-cash", "dollar", 1, _DAY, amount=10),
            STxn(
                "foreign-purchase",
                "foreign",
                1,
                _DAY,
                amount=-10,
                lines=(SLine(Decimal("-10.00"), "child"),),
            ),
        ),
    )

    _summary(_import(session, tmp_path / "second", second))

    categories = _by_ref(session, Category)
    assert categories["parent"].id == parent_id
    assert categories["parent"].name == "Renamed parent"
    assert categories["child"].id == child_id
    assert categories["child"].name == "Renamed child"
    assert categories["child"].parent_id == parent_id


def test_a_category_parent_cycle_imports_without_hanging(session, tmp_path):
    import signal

    from duckets.models.portfolio import Category
    from tests.quicken.synth import SCategory, SLine

    spec = SynthQuicken(
        accounts=(SAccount("checking", "Synthetic Checking", type_name="CHECKING"),),
        categories=(
            SCategory("one", "One", parent="two"),
            SCategory("two", "Two", parent="one"),
        ),
        transactions=(
            STxn(
                "purchase",
                "checking",
                1,
                _DAY,
                amount=-10,
                lines=(SLine(Decimal("-10.00"), "one"),),
            ),
        ),
    )

    previous = signal.signal(signal.SIGALRM, lambda *_args: (_ for _ in ()).throw(TimeoutError()))
    signal.setitimer(signal.ITIMER_REAL, 30)
    try:
        run = _import(session, tmp_path, spec)
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)

    _summary(run)
    categories = _by_ref(session, Category)
    assert categories["one"].parent_id == categories["two"].id
    assert categories["two"].parent_id == categories["one"].id


def test_import_quicken_without_today_is_a_type_error(session, tmp_path):
    data = _read(tmp_path, SynthQuicken(accounts=(_ACCOUNT,)))

    with pytest.raises(TypeError, match="today"):
        importer.import_quicken(
            session,
            data,
            file_label="Test.quicken",
            read_at=_READ_AT,
            denylist=None,
        )


def test_snapshot_cash_ignores_transactions_after_the_snapshot_day(session, tmp_path):
    spec = SynthQuicken(
        accounts=(_ACCOUNT,),
        transactions=(
            STxn("before", "acct", 1, _DAY, 40),
            STxn("on-day", "acct", 1, _READ_AT.date(), 60),
            STxn("after", "acct", 1, _READ_AT.date() + timedelta(days=1), 500),
        ),
    )

    _summary(_import(session, tmp_path, spec))

    assert _holdings(session, _READ_AT.date()) == {None: (Decimal(100), None, None)}


def test_a_cash_transaction_with_units_but_no_position_counts_only_from_its_date(session, tmp_path):
    spec = SynthQuicken(
        accounts=(_ACCOUNT,),
        transactions=(
            STxn("before", "acct", 1, _DAY, 100),
            STxn(
                "future",
                "acct",
                1,
                _READ_AT.date() + timedelta(days=1),
                25,
                units=2,
            ),
        ),
    )

    _summary(_import(session, tmp_path, spec))

    assert _holdings(session, _READ_AT.date()) == {None: (Decimal(100), None, None)}


def test_future_cash_ignores_a_left_out_position(session, tmp_path):
    today = _DAY
    spec = SynthQuicken(
        accounts=(_ACCOUNT,),
        securities=(_STOCK,),
        positions=(_POS,),
        transactions=(
            STxn("deposit", "acct", 1, today, 100),
            STxn(
                "future",
                "acct",
                1,
                today + timedelta(days=1),
                25,
                units=2,
                position="pos",
            ),
        ),
    )
    read_at = datetime(today.year, today.month, today.day, 12, tzinfo=UTC)

    _summary(
        _import(
            session,
            tmp_path,
            spec,
            read_at=read_at,
            today=today,
            edit_sql="UPDATE ZPOSITION SET ZDELETIONCOUNT = 1 WHERE ZGUID = 'pos';",
        )
    )

    assert _holdings(session, today) == {None: (Decimal(100), None, None)}


@pytest.mark.parametrize("units", (None, 0))
def test_position_linked_cash_without_units_follows_the_snapshot_day(session, tmp_path, units):
    today = _DAY
    tomorrow = today + timedelta(days=1)
    spec = SynthQuicken(
        accounts=(_ACCOUNT,),
        securities=(_STOCK,),
        positions=(_POS,),
        transactions=(
            STxn("deposit", "acct", 1, today, 100),
            STxn("buy", "acct", 3, today, -50, 5, "pos"),
            STxn("future-dividend", "acct", 10, tomorrow, 10, units, "pos"),
        ),
        lots=(SLot("lot", "pos", today, 5, 50, 5, 50),),
    )

    _summary(_import(session, tmp_path, spec, today=today))

    assert _holdings(session, today) == {
        "abc": (Decimal(5), Decimal(50), None),
        None: (Decimal(50), None, None),
    }


def test_backward_read_removes_later_quicken_snapshots(session, tmp_path):
    early_day = date(2025, 2, 1)
    late_day = date(2025, 2, 2)
    spec = SynthQuicken(
        accounts=(_ACCOUNT,),
        transactions=(STxn("cash", "acct", 1, early_day, 100),),
    )
    _summary(_import(session, tmp_path / "late", spec, today=late_day))

    updated = replace(
        spec,
        transactions=(STxn("cash", "acct", 1, early_day, 200),),
    )
    _summary(_import(session, tmp_path / "early", updated, today=early_day))

    account_id = _by_ref(session, Account)["acct"].id
    snapshots = session.scalars(
        select(HoldingSnapshot).filter_by(
            account_id=account_id,
            origin="quicken",
        )
    )
    assert {(row.date, row.quantity) for row in snapshots} == {(early_day, Decimal(200))}


def test_future_buy_counts_cash_and_shares_on_the_snapshot_day(session, tmp_path):
    today = _DAY
    tomorrow = today + timedelta(days=1)
    spec = SynthQuicken(
        accounts=(_ACCOUNT,),
        securities=(_STOCK,),
        positions=(_POS,),
        transactions=(
            STxn("deposit", "acct", 1, today, 100),
            STxn("future-buy", "acct", 3, tomorrow, -100, 10, "pos"),
        ),
        lots=(SLot("future-lot", "pos", tomorrow, 10, 100, 10, 100),),
    )
    read_at = datetime(today.year, today.month, today.day, 12, tzinfo=UTC)

    _summary(_import(session, tmp_path, spec, read_at=read_at, today=today))

    assert _holdings(session, today) == {
        "abc": (Decimal("10"), Decimal("100"), None),
        None: (Decimal("0"), None, None),
    }


def test_an_account_already_imported_that_turns_non_usd_stops_the_read_and_changes_nothing(
    session, tmp_path
):
    initial = SynthQuicken(
        accounts=(_ACCOUNT,),
        transactions=(STxn("cash", "acct", 1, _DAY, 100),),
    )
    _summary(_import(session, tmp_path / "first", initial))
    before = {
        model: set(session.execute(select(model.id)).scalars())
        for model in (Account, AccountSource, Activity, HoldingSnapshot)
    }

    changed = replace(
        initial,
        accounts=(replace(_ACCOUNT, currency="GBP"),),
        transactions=(STxn("cash", "acct", 1, _DAY, 900),),
    )
    run = _import(session, tmp_path / "second", changed)

    assert run.status == "failed"
    assert json.loads(run.summary) == {
        "error": (
            "An account already in Duckets isn't in US dollars in this file; "
            "the read stopped and nothing changed."
        )
    }
    assert {
        model: set(session.execute(select(model.id)).scalars())
        for model in (Account, AccountSource, Activity, HoldingSnapshot)
    } == before
    assert _by_ref(session, Activity)["cash"].amount == Decimal(100)
    assert _holdings(session, _READ_AT.date()) == {None: (Decimal(100), None, None)}


def test_snapshot_groups_positions_for_the_same_account_and_security(session, tmp_path):
    spec = replace(
        _BUNDLE,
        positions=(*_BUNDLE.positions, replace(_POS, guid="pos-two")),
        lots=(_STOCK_LOT, SLot("second-stock-lot", "pos-two", _DAY, 2, 20, 2, 20)),
    )
    _summary(_import(session, tmp_path / "first", spec))
    assert _holdings(session, _READ_AT.date())["abc"] == (Decimal(8), Decimal(80), None)
    zero = replace(spec, lots=(_STOCK_LOT, replace(spec.lots[1], latest_units=-6)))
    _summary(_import(session, tmp_path / "second", zero))
    assert set(_holdings(session, _READ_AT.date())) == {None}
    assert set(_by_ref(session, Lot)) == {"stock-lot", "second-stock-lot"}


@pytest.mark.parametrize(("precision", "large"), [(3, 10_000), (28, 10**28)])
def test_import_sums_are_exact_under_caller_precision(session, tmp_path, precision, large):
    stored = float(large)  # The synthetic Quicken schema stores these inputs as SQLite REAL.
    spec = SynthQuicken(
        accounts=(_ACCOUNT,),
        securities=(_STOCK, _FUND),
        positions=(_POS, _FUND_POS),
        transactions=(
            replace(_BUY, amount=-stored),
            replace(_SELL, amount=stored),
            STxn("large-cash", "acct", 1, _DAY, stored),
            STxn("small-cash", "acct", 1, _DAY, 1),
        ),
        lots=(
            replace(_STOCK_LOT, latest_units=stored, latest_cost=stored),
            replace(_STOCK_LOT, guid="small-stock-lot", latest_units=1, latest_cost=1),
            replace(_FUND_LOT, latest_units=stored),
            replace(_FUND_LOT, guid="small-fund-lot", latest_units=1),
            replace(_FUND_LOT, guid="negative-fund-lot", latest_units=-stored),
            replace(_FUND_LOT, guid="small-negative-fund-lot", latest_units=-1),
        ),
        lot_assignments=(
            SLotAssignment("large-assignment", "buy", "sell", stored),
            SLotAssignment("small-assignment", "buy", "sell", 1),
        ),
    )
    expected = Decimal(large + 1)
    with localcontext() as context:
        context.prec = precision
        _summary(_import(session, tmp_path, spec))
        assert context.prec == precision
    session.expire_all()
    assert _assignment_units(session) == {_by_ref(session, Activity)["buy"].id: expected}
    assert _holdings(session, _READ_AT.date()) == {
        "abc": (expected, expected, None),
        None: (expected, None, None),
    }


def test_held_security_refreshes_in_place(session, tmp_path):
    _summary(_import(session, tmp_path / "first"))
    security_id = _by_ref(session, Security)["stock"].id
    updated = replace(
        _STOCK, ticker="cf", name="Test Renamed Fund", type_code=4, ids=(("CUSIP", "TESTCUSIP"),)
    )
    spec = replace(_BUNDLE, securities=(updated, _FUND, _INDEX))
    run = _import(session, tmp_path / "second", spec)
    assert _summary(run)["securities"] == {"added": 0, "changed": 1}
    row = _by_ref(session, Security)["stock"]
    assert (row.id, row.symbol, row.name, row.cusip, row.security_type) == (
        security_id,
        "cf",
        "Test Renamed Fund",
        "TESTCUSIP",
        "mutual_fund",
    )


def test_quicken_price_is_added_beside_another_providers_price(session, tmp_path):
    first = replace(_BUNDLE, quotes=())
    _summary(_import(session, tmp_path / "first", first))
    security_id = _by_ref(session, Security)["stock"].id
    fetched_at = _READ_AT - timedelta(days=1)
    yahoo = Price(
        security_id=security_id,
        date=_DAY,
        provider="yahoo",
        close=Decimal(25),
        fetched_at=fetched_at,
    )
    session.add(yahoo)
    session.flush()
    yahoo_id = yahoo.id
    second = replace(first, quotes=(SQuote("stock", _DAY, 10),))
    run = _import(session, tmp_path / "second", second)
    assert _summary(run)["prices"] == {"added": 1, "changed": 0}
    prices = {
        row.provider: row
        for row in session.scalars(select(Price).filter_by(security_id=security_id, date=_DAY))
    }
    assert set(prices) == {"quicken", "yahoo"}
    assert (prices["yahoo"].id, prices["yahoo"].close, prices["yahoo"].fetched_at) == (
        yahoo_id,
        Decimal(25),
        fetched_at,
    )
    assert (prices["quicken"].close, prices["quicken"].fetched_at) == (Decimal(10), _READ_AT)


def test_prices_upserted(session, tmp_path):
    invalid_quotes = tuple(SQuote("stock", _DAY + timedelta(days=i), 30) for i in (1, 2))
    spec = replace(_BUNDLE, quotes=(*_BUNDLE.quotes, *invalid_quotes))
    edits = (
        "UPDATE ZSECURITYQUOTE SET ZQUOTEDATE = NULL WHERE Z_PK = 4;"
        "UPDATE ZSECURITYQUOTE SET ZCLOSINGPRICE = NULL WHERE Z_PK = 5;"
    )
    assert _summary(_import(session, tmp_path / "first", spec, edit_sql=edits))["prices"] == {
        "added": 2,
        "changed": 0,
    }
    edited = replace(spec, quotes=(replace(spec.quotes[0], close=40), *spec.quotes[1:]))
    later = _READ_AT + timedelta(days=1)
    assert _summary(
        _import(
            session,
            tmp_path / "second",
            edited,
            read_at=later,
            today=later.date(),
            edit_sql=edits,
        )
    )["prices"] == {"added": 0, "changed": 1}
    assert {
        (symbol, price.date, price.provider, price.close, price.fetched_at.astimezone(UTC))
        for price, symbol in session.execute(
            select(Price, Security.symbol).join(Security, Price.security_id == Security.id)
        )
    } == {
        ("abc", _DAY, "quicken", Decimal(40), later.astimezone(UTC)),
        ("fund", _DAY, "quicken", Decimal(20), _READ_AT.astimezone(UTC)),
    }


def test_same_day_quotes_do_not_report_changes_when_reimported(session, tmp_path):
    spec = replace(_BUNDLE, quotes=(*_BUNDLE.quotes, SQuote("stock", _DAY, 12)))
    assert _summary(_import(session, tmp_path / "first", spec))["prices"] == {
        "added": 2,
        "changed": 0,
    }
    later = _READ_AT + timedelta(days=1)
    assert _summary(_import(session, tmp_path / "second", spec, read_at=later, today=later.date()))[
        "prices"
    ] == {"added": 0, "changed": 0}
    quote = session.scalars(
        select(Price).join(Security).where(Security.source_ref == "stock")
    ).one()
    assert (quote.close, quote.fetched_at) == (Decimal(12), _READ_AT)


def test_position_methods_replaced(session, tmp_path):
    securities = (_STOCK, _FUND, replace(_FUND, guid="third"), replace(_FUND, guid="fourth"))
    positions = (
        _POS,
        _FUND_POS,
        SPosition("third-pos", "acct", "third", cost_basis=9),
        SPosition("fourth-pos", "acct", "fourth", cost_basis=9),
    )
    spec = SynthQuicken(accounts=(_ACCOUNT,), securities=securities, positions=positions)
    _summary(_import(session, tmp_path / "first", spec))
    rows = select(Security.source_ref, PositionMethod.method).join(
        Security, PositionMethod.security_id == Security.id
    )
    assert set(session.execute(rows)) == {("stock", "fifo"), ("fund", "unsupported:8")}
    changed = replace(spec, positions=(_POS, replace(_FUND_POS, cost_basis=7), *positions[2:]))
    _summary(_import(session, tmp_path / "changed", changed))
    assert set(session.execute(rows)) == {("stock", "fifo"), ("fund", "unsupported:7")}
    updated = replace(spec, positions=(_POS, replace(_FUND_POS, cost_basis=9), *positions[2:]))
    _summary(_import(session, tmp_path / "second", updated))
    assert set(session.execute(rows)) == {("stock", "fifo")}


def test_lots_with_missing_fields_skipped(session, tmp_path):
    spec = replace(
        _BUNDLE,
        lots=(
            _STOCK_LOT,
            replace(_STOCK_LOT, guid="no-acquired"),
            _FUND_LOT,
            replace(_STOCK_LOT, guid="no-initial-units"),
            replace(_STOCK_LOT, guid="no-latest-units"),
        ),
    )
    run = _import(
        session,
        tmp_path,
        spec,
        edit_sql=(
            "UPDATE ZLOT SET ZACQUISITIONDATE = NULL WHERE ZGUID = 'no-acquired';"
            "UPDATE ZLOT SET ZLATESTCOSTBASIS = NULL WHERE ZGUID = 'fund-lot';"
            "UPDATE ZLOT SET ZINITIALUNITS = NULL WHERE ZGUID = 'no-initial-units';"
            "UPDATE ZLOT SET ZLATESTUNITS = NULL WHERE ZGUID = 'no-latest-units';"
        ),
    )
    assert _summary(run)["lots"] == {"added": 1, "changed": 0, "removed": 0, "skipped": 4}
    assert set(_by_ref(session, Lot)) == {"stock-lot"}


def test_failure_rolls_back(session, tmp_path, monkeypatch):
    _summary(_import(session, tmp_path / "first"))
    before = _table_counts(session)
    caller_row = Institution(source="manual", name="Test Caller Firm")
    session.add(caller_row)
    denylist = _denylist(tmp_path / "denylist.txt")
    number = "000000700001"
    marker = "Test private failure marker"
    stock_price = select(Price).join(Security).where(Security.source_ref == "stock")

    class TestImportError(Exception):
        pass

    def fail(_data):
        assert number in denylist.read_text()
        assert _by_ref(session, Account)["acct"].name == "Test Updated Brokerage"
        assert session.scalars(stock_price).one().close == Decimal(80)
        raise TestImportError(marker)

    monkeypatch.setattr(importer.mapping, "map_transactions", fail)
    updated = replace(
        _BUNDLE,
        accounts=(replace(_ACCOUNT, name="Test Updated Brokerage", account_number=number), _CLOSED),
        quotes=(replace(_BUNDLE.quotes[0], close=80), *_BUNDLE.quotes[1:]),
    )
    run = _import(session, tmp_path / "second", updated, denylist=denylist)
    before["institution"] += 1  # The caller's pending write survives the import savepoint.
    before["import_run"] += 1  # Only the failure record survives from the importer.
    assert _table_counts(session) == before
    assert run.status == "failed"
    assert (run.added, run.changed, run.removed) == (0, 0, 0)
    assert run.summary == json.dumps({"error": "TestImportError"})
    assert marker not in run.summary
    assert _by_ref(session, Account)["acct"].name == "Test Brokerage"
    assert session.scalars(stock_price).one().close == Decimal(10)
    assert session.get(Institution, caller_row.id) is caller_row
    assert number in denylist.read_text()


def test_failed_import_preserves_a_safe_materialized_caller_savepoint(
    session, engine, tmp_path, monkeypatch
):
    def fail(_data):
        assert _by_ref(session, Account)
        raise ValueError("Synthetic private error")

    monkeypatch.setattr(importer.mapping, "map_transactions", fail)
    with session.begin_nested() as caller_savepoint:
        caller_row = Institution(source="manual", name="Test Caller Firm")
        session.add(caller_row)
        session.flush()
        run = _import(session, tmp_path)
        assert (run.status, run.summary) == ("failed", json.dumps({"error": "ValueError"}))
        assert inspect(run).persistent
        assert caller_savepoint.is_active and session.get_nested_transaction() is caller_savepoint
        assert session.get(Institution, caller_row.id) is caller_row
        assert not _by_ref(session, Account)
    session.rollback()
    with Session(engine) as fresh:
        counts = _table_counts(fresh)
        assert (counts["institution"], counts["account"], counts["import_run"]) == (0, 0, 0)


def test_caller_can_roll_back_successful_import_from_a_fresh_transaction(session, engine, tmp_path):
    run = _import(session, tmp_path)
    _summary(run)
    assert run.id is not None
    assert len(_by_ref(session, Activity)) == 7
    with Session(engine) as fresh:
        assert _table_counts(fresh)["import_run"] == 0
    session.rollback()
    with Session(engine) as fresh:
        counts = _table_counts(fresh)
        assert all(counts[table] == 0 for table in ("account", "activity", "lot", "import_run"))


def test_caller_keeps_control_of_existing_transaction(session, engine, tmp_path):
    session.add(Institution(source="manual", name="Test Existing Firm"))
    session.flush()
    _summary(_import(session, tmp_path))
    session.commit()
    with Session(engine) as fresh:
        counts = _table_counts(fresh)
        assert (counts["institution"], counts["activity"], counts["import_run"]) == (2, 7, 1)


def test_caller_can_roll_back_after_releasing_its_own_savepoint(session, engine, tmp_path):
    with session.begin_nested():
        _summary(_import(session, tmp_path))
    session.rollback()
    with Session(engine) as fresh:
        counts = _table_counts(fresh)
        assert (counts["activity"], counts["import_run"]) == (0, 0)


@pytest.mark.parametrize(
    ("use_broken_denylist", "expected_status"),
    [(False, "ok"), (True, "failed")],
)
def test_import_under_a_caller_savepoint_opened_after_a_select(
    session, engine, tmp_path, use_broken_denylist, expected_status
):
    assert session.execute(text("SELECT 1")).scalar_one() == 1
    with session.begin_nested() as caller_savepoint:
        session.connection()  # Materialize the caller's savepoint before the importer runs.
        run = _import(session, tmp_path, denylist=tmp_path if use_broken_denylist else None)
        assert caller_savepoint.is_active and session.get_nested_transaction() is caller_savepoint
        assert run.status == expected_status
        assert inspect(run).persistent and run.id is not None
    session.rollback()
    with Session(engine) as fresh:
        counts = _table_counts(fresh)
        assert (counts["activity"], counts["import_run"]) == (0, 0)


@pytest.mark.parametrize("commit", [False, True])
def test_denylist_read_error_in_safe_transaction_is_flushed(session, engine, tmp_path, commit):
    run = _import(session, tmp_path, denylist=tmp_path)
    assert (run.status, run.summary) == ("failed", json.dumps({"error": "IsADirectoryError"}))
    assert inspect(run).persistent and run.id is not None
    assert not _by_ref(session, Account)
    with Session(engine) as fresh:
        assert _table_counts(fresh)["import_run"] == 0
    if commit:
        session.commit()
    else:
        session.rollback()
    with Session(engine) as fresh:
        counts = _table_counts(fresh)
        assert (counts["account"], counts["activity"], counts["import_run"]) == (0, 0, int(commit))


def test_account_numbers_reach_the_denylist_only(session, tmp_path):
    denylist = _denylist(tmp_path / "denylist.txt")
    number = "000000700002"
    spec = replace(_BUNDLE, accounts=(replace(_ACCOUNT, account_number=number), _CLOSED))
    run = _import(session, tmp_path, spec, denylist=denylist)
    assert _summary(run)["denylist_added"] == 1
    assert number in denylist.read_text().splitlines()
    connection = session.connection()
    schema = inspect(connection)
    quote = connection.dialect.identifier_preparer.quote
    for table in schema.get_table_names():
        for column in schema.get_columns(table):
            if isinstance(column["type"], String):
                name = quote(column["name"])
                assert (
                    connection.exec_driver_sql(
                        f"SELECT 1 FROM {quote(table)} WHERE instr({name}, ?) > 0 LIMIT 1",
                        (number,),
                    ).first()
                    is None
                ), (table, column["name"])
    assert number not in run.summary


def test_denylist_is_written_before_the_first_sql_statement(session, engine, tmp_path):
    denylist = _denylist(tmp_path / "denylist.txt")
    number = "000000700004"
    spec = replace(_BUNDLE, accounts=(replace(_ACCOUNT, account_number=number), _CLOSED))
    observed = []

    def record_order(_conn, _cursor, _statement, _params, _context, _executemany):
        if not observed:
            observed.append(number in denylist.read_text().splitlines())

    event.listen(engine, "before_cursor_execute", record_order)
    try:
        _summary(_import(session, tmp_path, spec, denylist=denylist))
    finally:
        event.remove(engine, "before_cursor_execute", record_order)
    assert observed == [True]


def test_no_denylist_given(session, tmp_path):
    spec = replace(_BUNDLE, accounts=(replace(_ACCOUNT, account_number="000000700003"), _CLOSED))
    assert _summary(_import(session, tmp_path, spec))["denylist_added"] == 0
    assert len(_by_ref(session, Account)) == 2


def test_snapshot_and_hand_records_untouched(session, tmp_path):
    for source, ref in (("snapshot", "acct"), ("manual", None)):
        account = Account(
            source=source, source_ref=ref, name=_ACCOUNT.name, tracking_mode="holdings",
            account_type="manual", notes="Test existing account",
        )  # fmt: skip
        security = Security(
            source=source, source_ref="stock" if ref else None, name=_STOCK.name,
            symbol=_STOCK.ticker, security_type="other",
        )  # fmt: skip
        session.add_all((account, security))
        session.flush()
        session.add(Activity(
            source=source, source_ref="buy" if ref else None, account_id=account.id,
            date=_DAY, activity_type="deposit", amount=Decimal(30),
        ))  # fmt: skip
        session.add(Lot(
            source=source, source_ref="stock-lot" if ref else None, account_id=account.id,
            security_id=security.id, origin="snapshot", acquired=_DAY, quantity=Decimal(4),
            open_quantity=Decimal(4), cost_basis=Decimal(40),
        ))  # fmt: skip
    _summary(_import(session, tmp_path))
    for source in ("snapshot", "manual"):
        account = session.scalars(select(Account).filter_by(source=source)).one()
        security = session.scalars(select(Security).filter_by(source=source)).one()
        activity = session.scalars(select(Activity).filter_by(source=source)).one()
        lot = session.scalars(select(Lot).filter_by(source=source)).one()
        assert (account.name, account.account_type, account.tracking_mode, account.notes) == (
            _ACCOUNT.name,
            "manual",
            "holdings",
            "Test existing account",
        )
        assert (security.name, security.symbol, security.security_type) == (
            _STOCK.name,
            "abc",
            "other",
        )
        assert (activity.account_id, activity.amount) == (account.id, Decimal(30))
        assert (lot.account_id, lot.security_id, lot.cost_basis) == (
            account.id,
            security.id,
            Decimal(40),
        )
    assert _table_counts(session)["account"] == 4
    assert _table_counts(session)["security"] == 4


def test_summary_carries_no_household_data(session, tmp_path):
    spec = SynthQuicken(
        accounts=(SAccount("marker-acct", "Test Private Name", institution="Test Private Firm"),),
        securities=(SSecurity("marker-stock", "Test Private Stock", "cf", 7),),
        positions=(SPosition("marker-pos", "marker-acct", "marker-stock"),),
        transactions=(
            STxn(
                "marker-txn",
                "marker-acct",
                1,
                _DAY,
                42000,
                note="Test Private Memo",
            ),
        ),  # fmt: skip
    )
    run = _import(session, tmp_path, spec)
    _summary(run)
    for marker in (
        "marker-acct", "marker-stock", "marker-pos", "marker-txn", "Test Private Name",
        "Test Private Firm", "Test Private Stock", "Test Private Memo", "42000",
    ):  # fmt: skip
        assert marker not in run.summary
        assert marker not in repr(run)


def _renamed_bundle():
    return replace(
        _BUNDLE,
        accounts=(replace(_ACCOUNT, name="Test Long Brokerage Source Name"), _CLOSED),
        securities=(replace(_STOCK, name="Test Long Investment Source Name"), _FUND, _INDEX),
    )


def test_reimport_keeps_chosen_name(session, tmp_path):
    _summary(_import(session, tmp_path / "first"))
    account = _by_ref(session, Account)["acct"]
    security = _by_ref(session, Security)["stock"]
    for row in (account, security):
        row.name = "Short"
        row.name_set_by_user = True
    session.flush()

    summary = _summary(_import(session, tmp_path / "second", _renamed_bundle()))
    assert (account.name, security.name) == ("Short", "Short")
    assert (account.imported_name, security.imported_name) == (
        "Test Long Brokerage Source Name",
        "Test Long Investment Source Name",
    )
    assert account.name_set_by_user and security.name_set_by_user
    assert summary["accounts"] == summary["securities"] == {"added": 0, "changed": 1}


def test_reimport_follows_quicken_when_not_chosen(session, tmp_path):
    _summary(_import(session, tmp_path / "first"))
    account = _by_ref(session, Account)["acct"]
    security = _by_ref(session, Security)["stock"]
    summary = _summary(_import(session, tmp_path / "second", _renamed_bundle()))

    assert (account.name, account.imported_name, account.name_set_by_user) == (
        "Test Long Brokerage Source Name",
        "Test Long Brokerage Source Name",
        False,
    )
    assert (security.name, security.imported_name, security.name_set_by_user) == (
        "Test Long Investment Source Name",
        "Test Long Investment Source Name",
        False,
    )
    assert summary["accounts"] == summary["securities"] == {"added": 0, "changed": 1}


def _purchase_lines(session, activity_id):
    from duckets.models.portfolio import ActivityLine

    return session.scalars(
        select(ActivityLine).filter_by(activity_id=activity_id).order_by(ActivityLine.sequence)
    ).all()


def _purchase_tags(session, activity_id):
    from duckets.models.portfolio import ActivityTag, Tag

    return set(
        session.execute(
            select(Tag.name, ActivityTag.origin)
            .join(ActivityTag)
            .where(ActivityTag.activity_id == activity_id)
        )
    )


def test_import_stores_payee_lines_tags(session, tmp_path, caplog):
    from duckets.models.portfolio import Category
    from tests.quicken.synth import split_purchase

    run = _import(session, tmp_path, split_purchase())
    _summary(run)
    activity = _by_ref(session, Activity)["purchase"]
    categories = _by_ref(session, Category)
    food, groceries = categories["food"], categories["groceries"]
    assert (food.name, groceries.name, groceries.parent_id) == ("Food", "Groceries", food.id)
    assert activity.payee == "Corner Market"
    assert [
        (line.sequence, line.amount, line.category_id, line.is_transfer)
        for line in _purchase_lines(session, activity.id)
    ] == [
        (0, Decimal("-60.00"), groceries.id, False),
        (1, Decimal("-40.00"), food.id, False),
    ]
    assert _purchase_tags(session, activity.id) == {
        ("Vacation", "quicken"),
        ("Reimbursable", "quicken"),
    }
    for private_name in ("Corner Market", "Food", "Groceries", "Vacation", "Reimbursable"):
        assert private_name not in run.summary + caplog.text


def test_reimport_keeps_duckets_tags(session, tmp_path):
    from duckets.models.portfolio import ActivityTag, Tag
    from tests.quicken.synth import split_purchase

    spec = split_purchase()
    _summary(_import(session, tmp_path / "first", spec))
    activity = _by_ref(session, Activity)["purchase"]
    vacation = session.scalar(select(Tag).filter_by(name="Vacation"))
    tax = Tag(name="Tax")
    session.add(tax)
    session.flush()
    for tag in (tax, vacation):
        session.add(ActivityTag(activity_id=activity.id, tag_id=tag.id, origin="duckets"))
    session.flush()

    same = _import(session, tmp_path / "same", spec)
    _summary(same)
    assert same.changed == 0
    assert _purchase_tags(session, activity.id) == {
        ("Vacation", "quicken"),
        ("Reimbursable", "quicken"),
        ("Vacation", "duckets"),
        ("Tax", "duckets"),
    }

    (txn,) = spec.transactions
    first, second = txn.lines
    txn = replace(txn, lines=(first, replace(second, tags=())))
    changed = _import(session, tmp_path / "changed", replace(spec, transactions=(txn,)))
    _summary(changed)
    assert changed.changed == 1
    assert _purchase_tags(session, activity.id) == {
        ("Vacation", "quicken"),
        ("Vacation", "duckets"),
        ("Tax", "duckets"),
    }


def test_reimport_updates_lines_and_payee_once(session, tmp_path):
    from tests.quicken.synth import split_purchase

    spec = split_purchase()
    _summary(_import(session, tmp_path / "first", spec))
    activity = _by_ref(session, Activity)["purchase"]
    (txn,) = spec.transactions
    first, second = txn.lines
    txn = replace(
        txn,
        payee="Example Market",
        lines=(replace(first, amount=Decimal("-50.00")), replace(second, transfer=True)),
    )
    updated = replace(spec, transactions=(txn,))
    changed = _import(session, tmp_path / "changed", updated)
    _summary(changed)
    assert changed.changed == 1
    assert activity.payee == "Example Market"
    assert [(line.amount, line.is_transfer) for line in _purchase_lines(session, activity.id)] == [
        (Decimal("-50.00"), False),
        (Decimal("-40.00"), True),
    ]
    blank = replace(updated, transactions=(replace(txn, payee=" \t "),))
    changed = _import(session, tmp_path / "blank", blank)
    _summary(changed)
    assert changed.changed == 1
    assert activity.payee is None


def test_category_rename_and_reparent(session, tmp_path):
    from duckets.models.portfolio import Category
    from tests.quicken.synth import SCategory, split_purchase

    spec = split_purchase()
    _summary(_import(session, tmp_path / "first", spec))
    old = _by_ref(session, Category)["groceries"]
    food, groceries = spec.categories
    renamed = replace(
        spec,
        categories=(
            food,
            replace(groceries, name="Pantry", parent="home"),
            SCategory("home", "Home"),
        ),
    )
    _summary(_import(session, tmp_path / "changed", renamed))
    current = _by_ref(session, Category)
    assert current.keys() == {"food", "groceries", "home"}
    assert session.scalars(select(Category)).all() == list(current.values())
    assert (current["groceries"].id, old.name, old.parent_id) == (
        old.id,
        "Pantry",
        current["home"].id,
    )


def test_removed_activity_takes_lines_and_tags(session, tmp_path):
    from duckets.models.portfolio import ActivityTag, Category, Tag
    from tests.quicken.synth import split_purchase

    spec = split_purchase()
    _summary(_import(session, tmp_path / "first", spec))
    activity = _by_ref(session, Activity)["purchase"]
    study = Tag(name="Study")
    session.add(study)
    session.flush()
    session.add(ActivityTag(activity_id=activity.id, tag_id=study.id, origin="duckets"))
    session.flush()

    run = _import(session, tmp_path / "removed", replace(spec, transactions=()))
    _summary(run)
    assert run.removed == 1
    assert _by_ref(session, Activity) == {}
    assert _purchase_lines(session, activity.id) == []
    assert _purchase_tags(session, activity.id) == set()
    assert set(session.scalars(select(Tag.name))) == {"Vacation", "Reimbursable", "Study"}
    assert set(session.scalars(select(Category.name))) == {"Food", "Groceries"}


def test_tag_shared_with_duckets_spelling(session, tmp_path):
    from duckets.models.portfolio import Tag
    from tests.quicken.synth import split_purchase

    vacation = Tag(name="vacation")
    session.add(vacation)
    session.flush()
    _summary(_import(session, tmp_path, split_purchase()))
    activity = _by_ref(session, Activity)["purchase"]
    assert _purchase_tags(session, activity.id) == {
        ("vacation", "quicken"),
        ("Reimbursable", "quicken"),
    }
    assert session.scalars(select(Tag).filter_by(name="Vacation")).all() == [vacation]
