"""Import holdings, lots and prices from the household's snapshot CSV template."""

from __future__ import annotations

import csv
import re
from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal, localcontext
from heapq import heappush, heapreplace

from sqlalchemy import func, inspect, select
from sqlalchemy.orm import Session

from duckets.account_kinds import propose
from duckets.db.types import utcnow
from duckets.households.settings import household_today
from duckets.models.household import Account, AccountSource, Bucket
from duckets.models.portfolio import HoldingSnapshot, ImportRun, Lot, Price, Security

TEMPLATE_HEADER = (
    "account,security,units,cost_basis,price,as_of,lot_acquired,lot_units,lot_cost_basis"
)
_TICKER = re.compile(r"[A-Za-z0-9.\-]{1,10}")
_DECIMAL = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)")
_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_LOT_TOLERANCE = Decimal("0.00000001")


@dataclass(frozen=True)
class SnapshotLot:
    acquired: date
    units: Decimal
    cost_basis: Decimal


@dataclass(frozen=True)
class SnapshotRow:
    line: int
    account: str
    security: str
    units: Decimal
    cost_basis: Decimal | None
    price: Decimal | None
    as_of: date
    lots: tuple[SnapshotLot, ...]


@dataclass(frozen=True)
class SnapshotFile:
    rows: tuple[SnapshotRow, ...]


@dataclass(frozen=True)
class SnapshotError:
    line: int
    message: str


@dataclass(frozen=True)
class SnapshotPreview:
    accounts: list[tuple[str, str]]
    added: int
    changed: int
    removed: int


class SnapshotRefused(Exception):
    """The snapshot cannot be applied to the accounts or securities it matches."""


class _ErrorCollector:
    def __init__(self, limit: int | None) -> None:
        if limit is not None and limit < 0:
            raise ValueError("error limit cannot be negative")
        self._limit = limit
        self._all: list[SnapshotError] = []
        self._lowest: list[tuple[int, int, SnapshotError]] = []
        self.total = 0

    def append(self, error: SnapshotError) -> None:
        order = self.total
        self.total += 1
        if self._limit is None:
            self._all.append(error)
            return
        if self._limit == 0:
            return

        item = (-error.line, -order, error)
        if len(self._lowest) < self._limit:
            heappush(self._lowest, item)
            return
        largest_kept = (-self._lowest[0][0], -self._lowest[0][1])
        if (error.line, order) < largest_kept:
            heapreplace(self._lowest, item)

    def sorted_errors(self) -> list[SnapshotError]:
        if self._limit is None:
            return sorted(self._all, key=lambda error: error.line)
        return [
            item[2]
            for item in sorted(
                self._lowest,
                key=lambda item: (-item[0], -item[1]),
            )
        ]


def template_csv() -> str:
    return (
        f"{TEMPLATE_HEADER}\n"
        "# Example Plan,abc,10,100,12.5,2026-06-30,,,\n"
        "# Example Plan,abc,,,,2026-06-30,2025-01-02,10,100\n"
    )


def _number(
    value: str,
    column: str,
    line: int,
    errors: _ErrorCollector,
    *,
    required: bool = True,
) -> Decimal | None:
    if not value:
        if required:
            errors.append(SnapshotError(line, f"{column} is missing."))
    elif _DECIMAL.fullmatch(value):
        return Decimal(value)
    else:
        errors.append(SnapshotError(line, f"{column} isn't a plain number."))
    return None


def _date(value: str, column: str, line: int, errors: _ErrorCollector) -> date | None:
    # The pattern, not an example: numbers in these messages are masked before they're shown.
    if not value:
        errors.append(SnapshotError(line, f"{column} is missing. Write it as YYYY-MM-DD."))
        return None
    if _DATE.fullmatch(value):
        try:
            return date.fromisoformat(value)
        except ValueError:
            pass
    errors.append(
        SnapshotError(line, f"{column} isn't one Duckets can read. Write it as YYYY-MM-DD.")
    )
    return None


def _lots_match(units: Decimal, lots: list[SnapshotLot]) -> bool:
    quantities = [units, *(lot.units for lot in lots)]
    # Allow for every decimal place and any carry from summing several lots.
    whole_places = max(0, max(value.adjusted() + 1 for value in quantities))
    decimal_places = max(0, -min(int(value.as_tuple().exponent) for value in quantities))
    with localcontext() as context:
        context.prec = whole_places + decimal_places + len(str(len(quantities)))
        return abs(sum(quantities[1:], Decimal(0)) - units) <= _LOT_TOLERANCE


def _parse(text: str, limit: int | None) -> tuple[SnapshotFile, list[SnapshotError], int]:
    lines = (
        (line, raw)
        for line, raw in enumerate(text.splitlines(), 1)
        if raw.strip() and not raw.lstrip().startswith("#")
    )
    header_line, header = next(lines, (1, ""))
    errors = _ErrorCollector(limit)
    if header.strip() != TEMPLATE_HEADER:
        message = "The first line isn't the template's. Start from Duckets' template."
        errors.append(SnapshotError(header_line, message))
        return SnapshotFile(()), errors.sorted_errors(), errors.total

    holdings: dict[tuple[str, str, date], tuple[SnapshotRow, list[SnapshotLot]]] = {}
    holdings_with_lot_errors: set[int] = set()
    for line, raw in lines:
        try:
            fields = next(csv.reader([raw], strict=True))
        except csv.Error:
            message = "Duckets can't read this line. Check its quotation marks."
            errors.append(SnapshotError(line, message))
            continue
        if len(fields) != 9:
            errors.append(SnapshotError(line, "This line doesn't have 9 columns."))
            continue

        before = errors.total
        account, security, units, basis, price, as_of, acquired, lot_units, lot_basis = (
            field.strip() for field in fields
        )
        if not account:
            errors.append(SnapshotError(line, "The account is missing."))
        if not security:
            errors.append(SnapshotError(line, "The security is missing."))
        if security.upper() == "CASH":
            security = "CASH"
        snapshot_date = _date(as_of, "The date", line, errors)
        canonical_security = security.upper() if _TICKER.fullmatch(security) else security
        key = (account, canonical_security, snapshot_date) if snapshot_date is not None else None

        if acquired or lot_units or lot_basis:
            for value, column in ((units, "Units"), (basis, "Cost basis"), (price, "Price")):
                if value:
                    message = f"{column} must be empty on a tax lot's line."
                    errors.append(SnapshotError(line, message))
            lot_date = _date(acquired, "The lot date", line, errors)
            lot_quantity = _number(lot_units, "Lot units", line, errors)
            lot_cost = _number(lot_basis, "Lot cost basis", line, errors)
            if security == "CASH":
                errors.append(SnapshotError(line, "Cash can't have tax lots."))
            holding = holdings.get(key) if key is not None else None
            if holding is None and key is not None and account and security:
                errors.append(SnapshotError(line, "This tax lot has no holding above it."))
            if holding is not None:
                row, lots = holding
                if errors.total != before:
                    holdings_with_lot_errors.add(row.line)
                else:
                    assert lot_date is not None and lot_quantity is not None
                    assert lot_cost is not None
                    lots.append(SnapshotLot(lot_date, lot_quantity, lot_cost))
        else:
            quantity = _number(units, "Units", line, errors)
            cost = _number(basis, "Cost basis", line, errors, required=False)
            close = _number(price, "Price", line, errors, required=False)
            if security == "CASH" and close is not None:
                errors.append(SnapshotError(line, "Cash can't have a price."))
            if key is not None and key in holdings:
                errors.append(SnapshotError(line, "This holding is already in the file."))
            if errors.total == before:
                assert key is not None and snapshot_date is not None and quantity is not None
                row = SnapshotRow(line, account, security, quantity, cost, close, snapshot_date, ())
                holdings[key] = row, []

    rows: list[SnapshotRow] = []
    for row, lots in holdings.values():
        if lots and row.line not in holdings_with_lot_errors and not _lots_match(row.units, lots):
            errors.append(
                SnapshotError(row.line, "The tax lots don't add up to this line's units.")
            )
        else:
            rows.append(replace(row, lots=tuple(lots)))
    return SnapshotFile(tuple(rows)), errors.sorted_errors(), errors.total


def parse_snapshot(text: str) -> tuple[SnapshotFile, list[SnapshotError]]:
    file, errors, _total = _parse(text, None)
    return file, errors


def parse_snapshot_capped(text: str, limit: int) -> tuple[SnapshotFile, list[SnapshotError], int]:
    return _parse(text, limit)


@dataclass(frozen=True)
class _HoldingChange:
    row: SnapshotRow
    account: Account
    security: Security | None
    existing: HoldingSnapshot | None

    @property
    def rewritten(self) -> bool:
        return self.existing is not None and (
            self.existing.quantity != self.row.units
            or self.existing.cost_basis != self.row.cost_basis
            or self.existing.market_value is not None
        )


# One tax lot in the file: its holding, what the file says, and the saved or new row for it.
_LotChange = tuple[_HoldingChange, SnapshotLot, Lot]


def _resolve_security(
    session: Session, value: str, new_securities: dict[str, Security]
) -> Security:
    ticker = _TICKER.fullmatch(value) is not None
    symbol = value.upper() if ticker else None
    if symbol is not None:
        existing = session.scalars(
            select(Security).where(func.upper(Security.symbol) == symbol).order_by(Security.id)
        ).first()
        if existing is not None:
            return existing
    existing_names = session.scalars(select(Security).where(Security.imported_name == value))
    name_match = min(
        (
            candidate
            for candidate in (*existing_names, *session.dirty, *session.new)
            if isinstance(candidate, Security)
            and (candidate.imported_name or candidate.name) == value
            and candidate not in session.deleted
        ),
        key=lambda candidate: (candidate.id is None, candidate.id or 0),
        default=None,
    )
    if name_match is not None:
        return name_match

    ref = f"ticker:{symbol}" if ticker else f"name:{value}"
    if ref not in new_securities:
        new_securities[ref] = Security(
            symbol=symbol,
            name=value,
            security_type="other" if ticker else "collective_fund",
            currency="USD",
            source="snapshot",
            source_ref=ref,
        )
    return new_securities[ref]


def _resolve_accounts(session: Session, file: SnapshotFile) -> dict[str, Account]:
    matches: dict[str, list[Account]] = {row.account: [] for row in file.rows}
    existing = session.scalars(
        select(Account).where(Account.imported_name.in_(tuple(matches))).order_by(Account.id)
    )
    # Include account changes the caller has staged but not flushed.
    for candidate in dict.fromkeys((*existing, *session.dirty, *session.new)):
        if isinstance(candidate, Account) and candidate not in session.deleted:
            imported_name = candidate.imported_name or candidate.name
            if imported_name in matches:
                matches[imported_name].append(candidate)

    accounts: dict[str, Account] = {}
    for name, candidates in matches.items():
        if any(a.tracking_mode == "transactions" for a in candidates):
            raise SnapshotRefused(
                f"{name} comes from Quicken. "
                "A file can only bring in accounts Quicken doesn't have."
            )
        accounts[name] = (
            candidates[0]
            if candidates
            else Account(
                name=name,
                account_type="BROKERAGE",
                tracking_mode="holdings",
                source="snapshot",
                source_ref=f"name:{name}",
                mapping_confirmed=False,
            )
        )
    return accounts


def _prepare(session: Session, file: SnapshotFile) -> tuple[list[_HoldingChange], list[_LotChange]]:
    today = household_today(session)
    for row in file.rows:
        if row.as_of > today:
            raise SnapshotRefused(f"Line {row.line}: The date is after today.")
    accounts = _resolve_accounts(session, file)
    changes: list[_HoldingChange] = []
    securities: dict[str, Security] = {}
    new_securities: dict[str, Security] = {}
    seen: set[tuple[Account, Security | None, date]] = set()
    for row in file.rows:
        account = accounts[row.account]
        security = None
        if row.security != "CASH":
            if row.security not in securities:
                securities[row.security] = _resolve_security(session, row.security, new_securities)
            security = securities[row.security]
        elif row.price is not None or row.lots:
            raise SnapshotRefused(f"Line {row.line}: Cash can't have a price or tax lots.")
        key = (account, security, row.as_of)
        if key in seen:
            raise SnapshotRefused(
                f"Line {row.line}: This holding is already in the file under another name."
            )
        seen.add(key)
        existing = None
        if account.id is not None and (security is None or security.id is not None):
            existing = session.scalars(
                select(HoldingSnapshot).where(
                    HoldingSnapshot.account_id == account.id,
                    HoldingSnapshot.security_id == (security.id if security is not None else None),
                    HoldingSnapshot.date == row.as_of,
                    HoldingSnapshot.origin == "snapshot",
                )
            ).one_or_none()
        changes.append(_HoldingChange(row, account, security, existing))
    for change in changes:
        row = change.row
        if _TICKER.fullmatch(row.security):
            new_ticker = new_securities.get(f"ticker:{row.security.upper()}")
            if new_ticker is not None and new_ticker is not change.security:
                # Creating this symbol would override today's name match on the next import.
                raise SnapshotRefused(
                    f"Line {row.line}: This ticker is already the name of another security."
                )
    return changes, _prepare_lots(session, changes)


def _changed(session: Session, changes: list[_HoldingChange], lots: list[_LotChange]) -> int:
    """How many saved holdings the file changes: their own figures, their tax lots or their price.

    Ask before anything is written.
    """
    lots_change = {
        id(change)
        for change, values, lot in lots
        if (lot.acquired, lot.quantity, lot.open_quantity, lot.cost_basis)
        != (values.acquired, values.units, values.units, values.cost_basis)
    }
    # One price is saved for a security and day: the file's last.
    prices = {
        (change.security, change.row.as_of): change.row.price
        for change in changes
        if change.row.price is not None
    }
    saved_prices: dict[tuple[int, date], Decimal] = {}
    if prices:
        days = [day for _security, day in prices]
        # Every price in the file's span, in one query: a file can hold thousands of securities.
        saved_prices = {
            (security_id, day): close
            for security_id, day, close in session.execute(
                select(Price.security_id, Price.date, Price.close).where(
                    Price.provider == "snapshot", Price.date.between(min(days), max(days))
                )
            )
        }

    def price_changes(change: _HoldingChange) -> bool:
        if change.security is None or change.row.price is None:
            return False
        day = change.row.as_of
        return saved_prices.get((change.security.id, day)) != prices[change.security, day]

    return sum(
        change.existing is not None
        and (change.rewritten or id(change) in lots_change or price_changes(change))
        for change in changes
    )


def _preview(
    session: Session, changes: list[_HoldingChange], lots: list[_LotChange], removed: int
) -> SnapshotPreview:
    accounts = dict.fromkeys(change.account for change in changes)
    return SnapshotPreview(
        [
            (account.name, "new" if inspect(account).transient else "existing")
            for account in accounts
        ],
        added=sum(change.existing is None for change in changes),
        changed=_changed(session, changes, lots),
        removed=removed,
    )


def preview_snapshot(session: Session, file: SnapshotFile) -> SnapshotPreview:
    """Compare snapshot holdings without flushing or staging any writes."""
    with session.no_autoflush:
        changes, lots = _prepare(session, file)
        return _preview(session, changes, lots, len(_replaced_lots(session, changes, lots)))


def _prepare_lots(session: Session, changes: list[_HoldingChange]) -> list[_LotChange]:
    lots: list[_LotChange] = []
    seen: set[str] = set()
    for change in changes:
        row, account, security = change.row, change.account, change.security
        if security is None:
            continue
        for index, values in enumerate(row.lots, 1):
            ref = f"{row.account}|{row.security}|{row.as_of}|{index}"
            clash = f"Line {row.line}: These tax lots can't be told apart from another holding's."
            if ref in seen:
                raise SnapshotRefused(clash)
            seen.add(ref)
            lot = session.scalars(
                select(Lot).where(Lot.source == "snapshot", Lot.source_ref == ref)
            ).one_or_none()
            if lot is None:
                lot = Lot(source="snapshot", source_ref=ref, origin="snapshot")
            elif (lot.account_id, lot.security_id) != (account.id, security.id):
                raise SnapshotRefused(clash)
            lots.append((change, values, lot))
    return lots


def _replaced_lots(
    session: Session,
    changes: list[_HoldingChange],
    lots: list[_LotChange],
) -> list[Lot]:
    written_lots = {lot for *_, lot in lots}
    candidates_by_holding: dict[tuple[int, int], list[Lot]] = {}
    removed: list[Lot] = []
    for change in changes:
        row, account, security = change.row, change.account, change.security
        if security is None or account.id is None or security.id is None:
            continue
        key = (account.id, security.id)
        if key not in candidates_by_holding:
            candidates_by_holding[key] = session.scalars(
                select(Lot).where(
                    Lot.source == "snapshot",
                    Lot.account_id == account.id,
                    Lot.security_id == security.id,
                )
            ).all()
        for lot in candidates_by_holding[key]:
            parts = lot.source_ref.rsplit("|", 2) if lot.source_ref is not None else ()
            if len(parts) == 3 and parts[-2] == str(row.as_of) and lot not in written_lots:
                removed.append(lot)
    return removed


def commit_snapshot(session: Session, file: SnapshotFile, *, file_label: str) -> ImportRun:
    """Apply a snapshot and flush its import run; the caller owns the transaction."""
    started_at = utcnow()
    with session.no_autoflush:
        changes, lots = _prepare(session, file)
        new_accounts = dict.fromkeys(
            change.account for change in changes if inspect(change.account).transient
        )
        if new_accounts:
            buckets = {bucket.key: bucket.id for bucket in session.scalars(select(Bucket))}
            with_securities = {change.account for change in changes if change.security is not None}
            for account in new_accounts:
                guess = propose(
                    account.account_type, account.name, cash_only=account not in with_securities
                )
                account.kind, account.plan_type = guess.kind, guess.plan_type
                bucket_key, source_kind = guess.part
                account.sources.append(
                    AccountSource(
                        bucket_id=buckets[bucket_key],
                        kind=source_kind,
                        source="snapshot",
                        source_ref=account.source_ref,
                    )
                )
            session.add_all(new_accounts)
        session.add_all(
            dict.fromkeys(
                change.security
                for change in changes
                if change.security is not None and inspect(change.security).transient
            )
        )
    session.flush()
    replaced_lots = _replaced_lots(session, changes, lots)
    preview = _preview(session, changes, lots, len(replaced_lots))
    for lot in replaced_lots:
        session.delete(lot)
    removed = len(replaced_lots)

    prices: dict[tuple[int, date], Price] = {}
    with session.no_autoflush:
        for change in changes:
            row, account, security, holding = (
                change.row,
                change.account,
                change.security,
                change.existing,
            )
            if holding is None:
                session.add(
                    HoldingSnapshot(
                        account_id=account.id,
                        security_id=security.id if security is not None else None,
                        date=row.as_of,
                        quantity=row.units,
                        cost_basis=row.cost_basis,
                        market_value=None,
                        origin="snapshot",
                    )
                )
            elif change.rewritten:
                holding.quantity = row.units
                holding.cost_basis = row.cost_basis
                holding.market_value = None
            if security is None:
                continue
            if row.price is not None:
                key = (security.id, row.as_of)
                if key not in prices:
                    price = session.scalars(
                        select(Price).where(
                            Price.security_id == security.id,
                            Price.date == row.as_of,
                            Price.provider == "snapshot",
                        )
                    ).one_or_none()
                    if price is None:
                        price = Price(security_id=security.id, date=row.as_of, provider="snapshot")
                        session.add(price)
                    prices[key] = price
                prices[key].close = row.price

    for change, values, lot in lots:
        lot.account_id = change.account.id
        lot.security_id = change.security.id
        lot.acquired = values.acquired
        lot.quantity = lot.open_quantity = values.units
        lot.cost_basis = values.cost_basis
        session.add(lot)

    run = ImportRun(
        source="snapshot",
        file_label=file_label,
        started_at=started_at,
        finished_at=utcnow(),
        status="ok",
        added=preview.added,
        changed=preview.changed,
        removed=removed,
    )
    session.add(run)
    session.flush()
    return run


def remove_snapshot(session: Session, account_id: int, day: date) -> int:
    """Remove one snapshot day and return the number of snapshot lots removed."""
    holdings = session.scalars(
        select(HoldingSnapshot).where(
            HoldingSnapshot.account_id == account_id,
            HoldingSnapshot.date == day,
            HoldingSnapshot.origin == "snapshot",
        )
    ).all()
    if not holdings:
        raise LookupError("snapshot not found")

    lots = []
    for lot in session.scalars(
        select(Lot).where(Lot.account_id == account_id, Lot.source == "snapshot")
    ):
        parts = lot.source_ref.rsplit("|", 2) if lot.source_ref is not None else ()
        if len(parts) == 3 and parts[-2] == day.isoformat():
            lots.append(lot)

    prices = []
    removed_security_ids = {
        holding.security_id for holding in holdings if holding.security_id is not None
    }
    for security_id in removed_security_ids:
        shared = session.scalar(
            select(HoldingSnapshot.id)
            .where(
                HoldingSnapshot.account_id != account_id,
                HoldingSnapshot.security_id == security_id,
                HoldingSnapshot.date == day,
                HoldingSnapshot.origin == "snapshot",
            )
            .limit(1)
        )
        if shared is None:
            price = session.scalar(
                select(Price).where(
                    Price.security_id == security_id,
                    Price.date == day,
                    Price.provider == "snapshot",
                )
            )
            if price is not None:
                prices.append(price)

    for row in (*holdings, *lots, *prices):
        session.delete(row)
    session.flush()
    return len(lots)
