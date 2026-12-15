"""Immutable source records for the import pipeline. References belong to the source."""

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Literal


@dataclass(frozen=True)
class Coverage:
    kind: Literal["full", "window"]
    start: date | None = None
    end: date | None = None


@dataclass(frozen=True)
class StatementAccount:
    ref: str = field(repr=False)
    name: str = field(repr=False)
    account_type: str
    currency: str
    closed: bool
    institution: str | None = field(repr=False)
    account_number: str | None = field(repr=False)  # Only for feeding the denylist.
    last_four: str | None = field(repr=False)
    tracking_mode: str | None = None
    bucket_key: str | None = None
    source_kind: str | None = None
    cost_basis_method: str | None = None
    is_included: bool | None = None
    balance: Decimal | None = field(default=None, repr=False)
    balance_date: date | None = None


@dataclass(frozen=True)
class StatementSecurity:
    ref: str = field(repr=False)
    symbol: str | None = field(repr=False)
    quote_symbol: str | None = field(repr=False)
    cusip: str | None = field(repr=False)
    name: str = field(repr=False)
    security_type: str
    currency: str


@dataclass(frozen=True)
class StatementPrice:
    security_ref: str = field(repr=False)
    date: date
    close: Decimal = field(repr=False)


@dataclass(frozen=True)
class StatementLine:
    """Amounts retain the source sign."""

    sequence: int
    category_ref: str | None = field(repr=False)
    amount: Decimal | None = field(repr=False)
    is_transfer: bool


@dataclass(frozen=True)
class StatementTransaction:
    """Activity type gives the direction of the unsigned amount."""

    ref: str = field(repr=False)
    account_ref: str = field(repr=False)
    date: date
    activity_type: str
    subtype: str | None
    amount: Decimal | None = field(repr=False)
    fee: Decimal | None = field(repr=False)
    payee: str | None = field(repr=False)
    security_ref: str | None = field(repr=False)
    quantity: Decimal | None = field(repr=False)
    unit_price: Decimal | None = field(repr=False)
    acquired: date | None = field(repr=False)
    transfer_ref: str | None = field(repr=False)
    is_placeholder: bool
    lot_assignments: tuple[tuple[str, Decimal], ...] = field(repr=False)
    lines: tuple[StatementLine, ...] = ()
    tags: tuple[str, ...] = field(default=(), repr=False)
    pending: bool = False


@dataclass(frozen=True)
class StatementCategory:
    ref: str = field(repr=False)
    name: str = field(repr=False)
    parent_ref: str | None = field(repr=False)


@dataclass(frozen=True)
class StatementLot:
    ref: str = field(repr=False)
    account_ref: str = field(repr=False)
    security_ref: str = field(repr=False)
    acquired: date = field(repr=False)
    quantity: Decimal = field(repr=False)
    open_quantity: Decimal = field(repr=False)
    cost_basis: Decimal = field(repr=False)


@dataclass(frozen=True)
class StatementPosition:
    """A missing security reference denotes cash in the account currency."""

    account_ref: str = field(repr=False)
    security_ref: str | None = field(repr=False)
    date: date
    units: Decimal = field(repr=False)
    cost_basis: Decimal | None = field(repr=False)


@dataclass(frozen=True)
class StatementPositionMethod:
    account_ref: str = field(repr=False)
    security_ref: str = field(repr=False)
    method: str


@dataclass(frozen=True)
class Problem:
    """A name-free diagnostic and its occurrence count."""

    code: str
    count: int


@dataclass(frozen=True)
class Statement:
    source: str
    coverage: Coverage
    accounts: tuple[StatementAccount, ...] = ()
    securities: tuple[StatementSecurity, ...] = ()
    prices: tuple[StatementPrice, ...] = ()
    transactions: tuple[StatementTransaction, ...] = ()
    categories: tuple[StatementCategory, ...] = ()
    lots: tuple[StatementLot, ...] = ()
    positions: tuple[StatementPosition, ...] = ()
    position_methods: tuple[StatementPositionMethod, ...] = ()
    problems: tuple[Problem, ...] = ()
