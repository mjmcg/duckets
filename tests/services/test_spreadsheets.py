"""A household's spreadsheets: the numbers Duckets shows, in files a person can add up."""

import csv
import io
import zipfile
from datetime import date
from decimal import Decimal as D

import pytest
from sqlalchemy import delete, select

from duckets.dev.demo import DEMO_TODAY, DemoIds
from duckets.models import (
    Account,
    Activity,
    ActivityLine,
    Category,
    Price,
    Security,
)
from duckets.models.portfolio import ACTIVITY_TYPES
from duckets.portfolio.runner import run_engine
from duckets.services.accounts import list_accounts
from duckets.services.spreadsheets import make_spreadsheets

FIRST = date(2025, 1, 2)
TODAY = date(2025, 2, 3)
ZONE = "America/New_York"

# What the amount column shows for a stored amount of 100.
SHOWN = {
    "buy": "-100",
    "sell": "100",
    "dividend": "100",
    "reinvest": "0",
    "interest": "100",
    "deposit": "100",
    "withdrawal": "-100",
    "transfer_in": "100",
    "transfer_out": "-100",
    "split": "",
    "fee": "-100",
    "tax": "-100",
    "add_shares": "",
    "remove_shares": "",
    "other": "",
    "return_of_capital": "100",
    "capital_gain": "100",
    "short_sell": "100",
    "buy_to_cover": "-100",
}


def _store(session, record):
    session.add(record)
    session.flush()
    return record


def _account(session, **overrides):
    fields = dict(
        name="Test Brokerage",
        source="manual",
        account_type="BROKERAGENORMAL",
        tracking_mode="transactions",
    )
    return _store(session, Account(**(fields | overrides)))


def _security(session, symbol="vti"):
    return _store(
        session,
        Security(symbol=symbol, name="Example Stock", security_type="stock", source="manual"),
    )


def _activity(session, account, kind, day=FIRST, **fields):
    return _store(
        session,
        Activity(account_id=account.id, activity_type=kind, date=day, source="manual", **fields),
    )


def _lines(session, activity, *lines):
    for sequence, (category, amount) in enumerate(lines):
        _store(
            session,
            ActivityLine(
                activity_id=activity.id,
                sequence=sequence,
                category_id=None if category is None else category.id,
                amount=None if amount is None else D(amount),
                is_transfer=False,
            ),
        )


def _category(session, name, parent=None):
    parent_id = None if parent is None else parent.id
    return _store(session, Category(name=name, parent_id=parent_id, source="manual"))


def _read(made, name):
    with zipfile.ZipFile(io.BytesIO(made)) as archive:
        text = archive.read(name).decode("utf-8-sig")
    return list(csv.DictReader(io.StringIO(text, newline="")))


HEADERS = {
    "accounts.csv": "id,name,institution,kind,plan_type,owners,open,balance,cash,balance_date,"
    "currency",
    "transactions.csv": "id,line,date,account_id,account,type,payee,memo,category,tags,amount,"
    "total,currency,security_id,security,symbol,units,price,fee,split_ratio,placeholder",
    "holdings.csv": "account_id,account,security_id,security,symbol,date,units,price,value,cost,"
    "currency",
    "prices.csv": "security_id,security,symbol,date,price,source,currency",
}


def test_an_empty_household_has_four_files_with_their_headers(session):
    made = make_spreadsheets(session, TODAY)

    with zipfile.ZipFile(io.BytesIO(made)) as archive:
        assert archive.namelist() == list(HEADERS)
        for name, header in HEADERS.items():
            assert archive.read(name) == b"\xef\xbb\xbf" + f"{header}\r\n".encode()
            assert archive.getinfo(name).compress_type == zipfile.ZIP_DEFLATED


def test_with_no_engine_run_there_are_no_balances(session):
    _account(session)
    _account(session, name="Test Cash", is_closed=True)

    made = make_spreadsheets(session, TODAY)

    accounts = _read(made, "accounts.csv")
    assert [(row["balance"], row["cash"], row["balance_date"]) for row in accounts] == [
        ("", "", "")
    ] * 2
    assert [row["open"] for row in accounts] == ["yes", "no"]
    assert _read(made, "holdings.csv") == []


def test_balances_are_the_ones_on_screen(session, demo: DemoIds):
    session.get_one(Account, demo.alex_brokerage).is_closed = True
    session.get_one(Account, demo.sam_roth).is_included = False
    abc = session.scalars(select(Security.id).where(Security.symbol == "ABC")).one()
    session.execute(delete(Price).where(Price.security_id == abc))
    assert run_engine(session, DEMO_TODAY, ZONE).status == "ok"

    made = make_spreadsheets(session, DEMO_TODAY)

    accounts = {int(row["id"]): row for row in _read(made, "accounts.csv")}
    holdings = _read(made, "holdings.csv")
    listed = list_accounts(session, DEMO_TODAY)
    assert list(accounts) == [row.id for row in listed]
    for screen in listed:
        row = accounts[screen.id]
        assert D(row["balance"]) == screen.value
        assert row["balance_date"] == DEMO_TODAY.isoformat()
        assert row["open"] == ("no" if screen.is_closed else "yes")
        held = [D(held["value"]) for held in holdings if int(held["account_id"]) == screen.id]
        assert D(row["cash"]) + sum(held) == D(row["balance"])
    assert D(accounts[demo.alex_brokerage]["balance"]) == 0
    assert D(accounts[demo.credit_card]["cash"]) == -2000
    assert {row["currency"] for row in accounts.values()} == {"USD"}
    [unpriced] = [row for row in holdings if row["symbol"] == "ABC"]
    assert (unpriced["price"], unpriced["value"], unpriced["cost"]) == ("", "10000", "10000")
    assert unpriced["date"] == DEMO_TODAY.isoformat()


def test_amounts_add_up_to_the_cash(session):
    brokerage = _account(session)
    card = _account(session, name="Test Cash", account_type="CREDITCARD", source="quicken")
    vti = _security(session)
    for day, (kind, amount, units, price, fee) in enumerate(
        (
            ("deposit", "10000", None, None, None),
            ("buy", "1001", "10", "100", "1"),
            ("sell", "218", "2", "110", "2"),
            ("dividend", "15", None, None, None),
            ("reinvest", "100", "1", "100", None),
            ("interest", "3", None, None, None),
            ("withdrawal", "500", None, None, None),
            ("transfer_in", "250", None, None, None),
            ("transfer_out", "75", None, None, None),
            ("split", "2", None, None, None),
            ("fee", "12", None, None, None),
            ("fee", "-4", None, None, None),  # A refunded fee.
            ("tax", "30", None, None, None),
            ("add_shares", "500", "5", None, None),
            ("remove_shares", "100", "1", None, None),
            ("other", "7", None, None, None),
            ("return_of_capital", "20", None, None, None),
            ("capital_gain", "25", None, None, None),
            ("sell", "-4", "1", "1", "5"),  # A sale that cost money.
        ),
        start=2,
    ):
        _activity(
            session,
            brokerage,
            kind,
            date(2025, 1, day),
            security_id=None if kind in ("deposit", "withdrawal") else vti.id,
            amount=D(amount),
            quantity=None if units is None else D(units),
            unit_price=None if price is None else D(price),
            fee=None if fee is None else D(fee),
        )
    for row in session.scalars(
        select(Activity).where(Activity.activity_type.in_(("transfer_in", "transfer_out")))
    ):
        row.security_id = None  # Cash moved, not shares.
    _activity(session, card, "withdrawal", amount=D("40"))
    _activity(session, card, "interest", amount=D("6"))
    assert run_engine(session, TODAY, ZONE).status == "ok"

    made = make_spreadsheets(session, TODAY)

    rows = _read(made, "transactions.csv")
    assert {row["type"] for row in rows} == set(ACTIVITY_TYPES) - {"short_sell", "buy_to_cover"}
    cash = {int(row["id"]): D(row["cash"]) for row in _read(made, "accounts.csv")}
    added = {
        account.id: sum(
            D(row["amount"])
            for row in rows
            if row["amount"] and int(row["account_id"]) == account.id
        )
        for account in (brokerage, card)
    }
    assert added == cash
    assert cash[card.id] == -46
    assert [row["split_ratio"] for row in rows if row["type"] == "split"] == ["2"]


@pytest.mark.parametrize("kind", ACTIVITY_TYPES)
def test_what_each_type_does_to_the_cash(session, kind):
    _activity(session, _account(session), kind, amount=D("100"))

    [row] = _read(make_spreadsheets(session, TODAY), "transactions.csv")

    assert (row["type"], row["amount"], row["total"]) == (kind, SHOWN[kind], SHOWN[kind])
    assert row["split_ratio"] == ("100" if kind == "split" else "")


@pytest.mark.parametrize(
    ("kind", "account", "stored", "shown"),
    [
        ("fee", {}, "-5", "5"),
        ("sell", {}, "-5", "-5"),
        ("interest", {"account_type": "CREDITCARD", "source": "quicken"}, "5", "-5"),
        ("interest", {"account_type": "CREDITCARD"}, "5", "5"),  # Not Quicken's word.
        ("buy", {}, "0.00", "0.00"),  # Never "-0.00".
        ("buy", {}, "1234567.890", "-1234567.890"),  # Never rounded.
        ("deposit", {}, "1E+3", "1000"),  # Never an exponent.
    ],
)
def test_the_amount_of_a_stored_one(session, kind, account, stored, shown):
    _activity(session, _account(session, **account), kind, amount=D(stored))

    [row] = _read(make_spreadsheets(session, TODAY), "transactions.csv")

    assert row["amount"] == row["total"] == shown


def test_split_lines(session):
    account = _account(session)
    card = _account(session, name="Test Cash", account_type="CREDITCARD", source="quicken")
    food = _category(session, "Food")
    groceries = _category(session, "Groceries")
    vti = _security(session)
    sale = _activity(
        session,
        account,
        "sell",
        date(2025, 1, 6),
        security_id=vti.id,
        amount=D("200"),
        quantity=D("2"),
        unit_price=D("101"),
        fee=D("2"),
    )
    _lines(session, sale, (food, "150"), (groceries, "50"))
    spent = _activity(session, account, "withdrawal", date(2025, 1, 3), amount=D("150"))
    for sequence, category, amount in ((1, groceries, "-50"), (0, food, "-100")):
        _store(
            session,
            ActivityLine(
                activity_id=spent.id,
                sequence=sequence,
                category_id=category.id,
                amount=D(amount),
                is_transfer=False,
            ),
        )
    reinvested = _activity(
        session,
        account,
        "reinvest",
        date(2025, 1, 7),
        security_id=vti.id,
        amount=D("100"),
        quantity=D("1"),
    )
    _lines(session, reinvested, (food, "60"), (groceries, "40"))
    other = _activity(session, account, "other", date(2025, 1, 8), amount=D("10"))
    _lines(session, other, (food, "4"), (groceries, "6"))
    interest = _activity(session, card, "interest", date(2025, 1, 9), amount=D("10"))
    _lines(session, interest, (food, "4"), (groceries, "6"))
    one = _activity(session, account, "deposit", date(2025, 1, 10), amount=D("10"))
    _lines(session, one, (food, "10"))

    rows = _read(make_spreadsheets(session, TODAY), "transactions.csv")

    columns = ("id", "line", "category", "amount", "total", "units", "price", "fee")
    assert [tuple(row[column] for column in columns) for row in rows] == [
        (str(spent.id), "1", "Food", "-100", "-150", "", "", ""),
        (str(spent.id), "2", "Groceries", "-50", "-150", "", "", ""),
        (str(sale.id), "1", "Food", "150", "200", "2", "101", "2"),
        (str(sale.id), "2", "Groceries", "50", "200", "", "", ""),
        (str(reinvested.id), "", "Food; Groceries", "0", "0", "1", "", ""),
        (str(other.id), "", "Food; Groceries", "", "", "", "", ""),
        (str(interest.id), "", "Food; Groceries", "-10", "-10", "", "", ""),
        (str(one.id), "", "Food", "10", "10", "", "", ""),
    ]
    # What isn't the line's own is on every row of it.
    assert [(row["date"], row["account"], row["type"]) for row in rows[:2]] == [
        ("2025-01-03", "Test Brokerage", "withdrawal")
    ] * 2
    assert (rows[3]["security_id"], rows[3]["security"], rows[3]["symbol"]) == (
        str(vti.id),
        "Example Stock",
        "vti",
    )
