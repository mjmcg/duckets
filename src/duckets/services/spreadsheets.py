"""A household as spreadsheets: its accounts, transactions, holdings and prices, as four CSV
files in one ZIP, with the numbers Duckets shows."""

from __future__ import annotations

import csv
import io
import zipfile
from collections import defaultdict
from collections.abc import Iterable, Iterator
from datetime import date
from decimal import Decimal
from fractions import Fraction

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from duckets.models import (
    Account,
    AccountOwner,
    Activity,
    ActivityLine,
    Category,
    Institution,
    Price,
    Security,
)
from duckets.services.valuation import AccountValue, latest_engine_run, value_account

ACCOUNT_COLUMNS = (
    "id name institution kind plan_type owners open balance cash balance_date currency".split()
)
TRANSACTION_COLUMNS = (
    "id line date account_id account type payee memo category tags amount total currency "
    "security_id security symbol units price fee split_ratio placeholder"
).split()
HOLDING_COLUMNS = (
    "account_id account security_id security symbol date units price value cost currency".split()
)
PRICE_COLUMNS = "security_id security symbol date price source currency".split()

CURRENCY = "USD"  # The engine's only one.

# What each type did to its account's cash, from the amount stored: 1 as it is, -1 the other
# way round, 0 nothing. None: the engine counts no cash for it.
_CASH = {
    "buy": -1,
    "buy_to_cover": -1,
    "withdrawal": -1,
    "transfer_out": -1,
    "fee": -1,
    "tax": -1,
    "sell": 1,
    "short_sell": 1,
    "dividend": 1,
    "interest": 1,
    "capital_gain": 1,
    "return_of_capital": 1,
    "deposit": 1,
    "transfer_in": 1,
    "reinvest": 0,
    "split": None,  # What's stored is the ratio.
    "other": None,
    "add_shares": None,
    "remove_shares": None,
}


def make_spreadsheets(session: Session, today: date) -> bytes:
    """Give the ZIP, made in memory."""
    run = latest_engine_run(session)
    accounts = session.scalars(
        select(Account)
        .options(selectinload(Account.owners).joinedload(AccountOwner.person))
        .order_by(Account.id)
    ).all()
    values = {}
    if run is not None:
        values = {
            account.id: value_account(session, account.id, run, today) for account in accounts
        }
    as_of = "" if run is None else run.as_of.isoformat()

    made = io.BytesIO()
    with zipfile.ZipFile(made, "w", zipfile.ZIP_DEFLATED) as archive:
        rows = _account_rows(session, accounts, values, as_of)
        _write(archive, "accounts.csv", ACCOUNT_COLUMNS, rows)
        rows = _transaction_rows(session, accounts)
        _write(archive, "transactions.csv", TRANSACTION_COLUMNS, rows)
        rows = _holding_rows(session, accounts, values, as_of)
        _write(archive, "holdings.csv", HOLDING_COLUMNS, rows)
        _write(archive, "prices.csv", PRICE_COLUMNS, _price_rows(session))
    return made.getvalue()


def _write(archive: zipfile.ZipFile, name: str, columns: list[str], rows: Iterable[tuple]) -> None:
    with (
        archive.open(name, "w") as member,
        io.TextIOWrapper(member, encoding="utf-8-sig", newline="") as text,
    ):
        writer = csv.writer(text)  # Commas, and \r\n.
        writer.writerow(columns)
        writer.writerows(rows)


def _number(number: Decimal | None) -> str:
    """Every place it has, and never an exponent."""
    return "" if number is None else format(number, "f")


def _account_rows(
    session: Session, accounts: list[Account], values: dict[int, AccountValue], as_of: str
) -> Iterator[tuple]:
    institutions = dict(session.execute(select(Institution.id, Institution.name)).all())
    for account in accounts:
        value = values.get(account.id)
        owners = sorted(account.owners, key=lambda owner: owner.person_id)
        yield (
            account.id,
            account.name,
            institutions.get(account.institution_id),
            account.kind,
            account.plan_type,
            "; ".join(f"{owner.person.name} {_number(owner.share)}" for owner in owners),
            "no" if account.is_closed else "yes",
            _number(value.total if value else None),
            _number(value.cash if value else None),
            as_of,
            CURRENCY,
        )


def _cash_effect(activity: Activity, account: Account) -> Decimal | None:
    """What the transaction did to its account's cash: money in is positive."""
    sign = _CASH[activity.activity_type]
    if sign == 0:
        return Decimal(0)
    amount = activity.amount
    if sign is None or amount is None:
        return None
    # Interest on a Quicken credit card is a charge, as the engine has it.
    if (
        activity.activity_type == "interest"
        and account.source == "quicken"
        and account.account_type == "CREDITCARD"
    ):
        sign, amount = -1, amount.copy_abs()
    return amount.copy_negate() if sign < 0 and amount else amount  # A 0 never becomes -0.


def _add_up(lines: list, total: Decimal | None) -> bool:
    if total is None or any(line.amount is None for line in lines):
        return False
    return sum(Fraction(line.amount) for line in lines) == Fraction(total)


def _transaction_rows(session: Session, accounts: list[Account]) -> Iterator[tuple]:
    by_id = {account.id: account for account in accounts}
    securities = {security.id: security for security in session.scalars(select(Security))}
    categories = dict(session.execute(select(Category.id, Category.name)).all())
    lines = defaultdict(list)
    for line in session.scalars(
        select(ActivityLine).order_by(ActivityLine.activity_id, ActivityLine.sequence)
    ):
        lines[line.activity_id].append(line)

    for activity in session.scalars(select(Activity).order_by(Activity.date, Activity.id)):
        account = by_id[activity.account_id]
        security = securities.get(activity.security_id)
        total = _cash_effect(activity, account)
        split = lines.get(activity.id, [])
        # A row for each line when there are several and they add up; otherwise one row.
        if len(split) > 1 and _add_up(split, total):
            parts = [(number, line.amount, [line]) for number, line in enumerate(split, 1)]
        else:
            parts = [(None, total, split)]
        for position, (number, amount, its_lines) in enumerate(parts):
            first = position == 0  # So that a column of these can be added up.
            names = (categories.get(line.category_id) for line in its_lines)
            yield (
                activity.id,
                number,
                activity.date.isoformat(),
                account.id,
                account.name,
                activity.activity_type,
                activity.payee,
                activity.memo,
                "; ".join(name for name in names if name is not None),
                "",
                _number(amount),
                _number(total),
                CURRENCY,
                activity.security_id,
                security.name if security else None,
                security.symbol if security else None,
                _number(activity.quantity) if first else "",
                _number(activity.unit_price) if first else "",
                _number(activity.fee) if first else "",
                _number(activity.amount) if first and activity.activity_type == "split" else "",
                "yes" if activity.is_placeholder else "no",
            )


def _holding_rows(
    session: Session, accounts: list[Account], values: dict[int, AccountValue], as_of: str
) -> Iterator[tuple]:
    for account in accounts:
        value = values.get(account.id)
        for holding in value.holdings if value else ():
            security = session.get_one(Security, holding.security_id)
            yield (
                account.id,
                account.name,
                security.id,
                security.name,
                security.symbol,
                as_of,
                _number(holding.units),
                _number(holding.price),
                _number(holding.market_value),
                _number(holding.cost_basis),
                security.currency,
            )


def _price_rows(session: Session) -> Iterator[tuple]:
    query = (
        select(
            Price.security_id,
            Security.name,
            Security.symbol,
            Price.date,
            Price.close,
            Price.provider,
            Security.currency,
        )
        .join(Security, Security.id == Price.security_id)
        .order_by(Price.security_id, Price.date, Price.provider)
        .execution_options(yield_per=1000)  # There can be very many.
    )
    for security_id, name, symbol, day, close, provider, currency in session.execute(query):
        yield security_id, name, symbol, day.isoformat(), _number(close), provider, currency
