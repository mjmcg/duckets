"""Read a copied Quicken for Mac Core Data store without modifying it."""

import re
import shutil
import sqlite3
from collections import Counter, defaultdict
from contextlib import closing
from dataclasses import dataclass, field, replace
from datetime import date, timedelta
from decimal import ROUND_HALF_EVEN, Decimal, localcontext
from itertools import batched
from os.path import lexists
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal

_EPOCH = date(2001, 1, 1)
_SQLITE_HEADER = b"SQLite format 3\x00"
_SNAPSHOT_FILES = ("data", "data-wal", "data-shm")
_COPY_CHANGED = "Quicken's file changed while it was being copied. Read again."
_METADATA_BATCH_SIZE = 500
_COST_BASIS_SUFFIXES = (
    "STOCK",
    "MUTUALFUND",
    "ETF",
    "DEBT",
    "OPTION",
    "OTHER",
    "COMMODITY",
    "CRYPTO",
)
_Number = float | int | str | None
_Kind = Literal["cashflow", "investment"]


class QuickenError(Exception):
    """A Quicken file could not be read. Its text can hold the file's path; its code can't."""

    code = "unreadable"


class QuickenNotFound(QuickenError):
    """The bundle's data file is missing."""

    code = "file_missing"


class QuickenEncrypted(QuickenError):
    """The bundle's data file is not unlocked SQLite."""

    code = "locked"


class QuickenChanging(QuickenError):
    """The bundle's data file changed during every copy."""

    code = "changing"


class NotQuicken(QuickenError):
    """The file is a database, but not one of Quicken's."""

    code = "not_quicken"


@dataclass(frozen=True)
class QAccount:
    pk: int
    guid: str = field(repr=False)
    name: str = field(repr=False)
    type_name: str
    currency: object
    closed: bool
    account_number: str | None = field(repr=False)
    institution: str | None = field(repr=False)
    cost_basis: dict[str, int] = field(repr=False)


@dataclass(frozen=True)
class QSecurity:
    pk: int
    guid: str = field(repr=False)
    name: str = field(repr=False)
    ticker: str | None = field(repr=False)
    quote_symbol: str | None = field(repr=False)
    cusip: str | None = field(repr=False)
    type_code: int
    cost_basis: int | None = field(repr=False)


@dataclass(frozen=True)
class QQuote:
    security_pk: int
    day: date | None
    close: Decimal | None = field(repr=False)


@dataclass(frozen=True)
class QSplit:
    security_pk: int
    day: date | None
    ratio: Decimal | None = field(repr=False)


@dataclass(frozen=True)
class QPosition:
    pk: int
    guid: str = field(repr=False)
    account_pk: int
    security_pk: int
    cost_basis: int | None = field(repr=False)


@dataclass(frozen=True)
class QTransaction:
    pk: int
    guid: str = field(repr=False)
    kind: _Kind
    account_pk: int
    position_pk: int | None
    ztype: int
    day: date | None
    amount: Decimal | None = field(repr=False)
    units: Decimal | None = field(repr=False)
    cost_basis: Decimal | None = field(repr=False)
    commission: Decimal | None = field(repr=False)
    acquired: date | None
    ratio: Decimal | None = field(repr=False)
    note: str | None = field(repr=False)
    target_account_pk: int | None
    send_account_pk: int | None
    transfer_partner_pk: int | None
    payee: str | None = field(default=None, repr=False)
    target_day: date | None = None


@dataclass(frozen=True)
class QCategory:
    pk: int
    guid: str = field(repr=False)
    name: str = field(repr=False)
    parent_pk: int | None


@dataclass(frozen=True)
class QTag:
    pk: int
    name: str = field(repr=False)


@dataclass(frozen=True)
class QEntry:
    txn_pk: int
    sequence: int | None
    amount: Decimal | None = field(repr=False)
    category_pk: int | None
    is_transfer: bool
    tag_pks: tuple[int, ...]


@dataclass(frozen=True)
class QLot:
    pk: int
    guid: str = field(repr=False)
    position_pk: int
    acquired: date | None
    initial_units: Decimal | None = field(repr=False)
    initial_cost: Decimal | None = field(repr=False)
    latest_units: Decimal | None = field(repr=False)
    latest_cost: Decimal | None = field(repr=False)


@dataclass(frozen=True)
class QLotAssignment:
    guid: str = field(repr=False)
    source_txn_pk: int
    dest_txn_pk: int
    units: Decimal | None = field(repr=False)


@dataclass(frozen=True)
class QuickenData:
    accounts: tuple[QAccount, ...]
    securities: tuple[QSecurity, ...]
    quotes: tuple[QQuote, ...]
    splits: tuple[QSplit, ...]
    positions: tuple[QPosition, ...]
    transactions: tuple[QTransaction, ...]
    lots: tuple[QLot, ...]
    lot_assignments: tuple[QLotAssignment, ...]
    categories: tuple[QCategory, ...] = ()
    tags: tuple[QTag, ...] = ()
    entries: tuple[QEntry, ...] = ()
    metadata_warnings: tuple[tuple[str, int], ...] = ()


def _rounded(value: Decimal, quantum: Decimal) -> Decimal:
    with localcontext() as ctx:
        # Allow every integer digit, the fractional places, and a possible rounding carry.
        ctx.prec = max(1, value.adjusted() - quantum.adjusted() + 2)
        rounded = value.quantize(quantum, rounding=ROUND_HALF_EVEN)
    if not rounded:
        return Decimal(0)
    return Decimal(format(rounded, "f").rstrip("0").rstrip("."))


def qdec(value: _Number) -> Decimal | None:
    """Round a SQLite number to nine fractional places; use format(value, "f") for fixed point."""
    if value is None:
        return None
    number = Decimal(repr(value) if isinstance(value, float) else value)
    if not number.is_finite():
        raise QuickenError("Could not read the Quicken file.")
    return _rounded(number, Decimal("1e-9"))


def qdate(seconds: float | int | None) -> date | None:
    """Return the UTC day of a Core Data timestamp."""
    if seconds is None:
        return None
    return _EPOCH + timedelta(days=seconds // 86400)


def _split_ratio(numerator: _Number, denominator: _Number) -> Decimal | None:
    top, bottom = qdec(numerator), qdec(denominator)
    if top is None or not bottom:
        return None
    with localcontext() as ctx:
        # Retain enough guard digits that division cannot create a six-place rounding tie.
        ctx.prec = len(top.as_tuple().digits) + len(bottom.as_tuple().digits) + 18
        return _rounded(top / bottom, Decimal("1e-6"))


def _wal_generation(path: Path) -> bytes | None:
    try:
        with path.open("rb") as file:
            header = file.read(32)
    except FileNotFoundError:
        return None
    # The checkpoint sequence and both salts change when SQLite restarts a WAL in place.
    return header[12:24] if len(header) == 32 else None


def _snapshot_state(
    bundle: Path,
) -> tuple[tuple[int, int, int, int, int], int | None, bytes | None] | None:
    try:
        info = (bundle / "data").stat()
    except FileNotFoundError:
        return None
    data = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
    wal = bundle / "data-wal"
    try:
        wal_inode = wal.stat().st_ino
    except FileNotFoundError:
        return data, None, None
    return data, wal_inode, _wal_generation(wal)


def snapshot_copy(bundle: Path, dest_dir: Path) -> Path:
    """Copy the store and sidecars into a fresh snapshot directory outside the bundle."""
    try:
        return _copy_snapshot(bundle, dest_dir)
    except OSError:
        pass
    raise QuickenError("Could not read the Quicken file.") from None


def _copy_snapshot(bundle: Path, dest_dir: Path) -> Path:
    state = _snapshot_state(bundle)
    if state is None:
        raise QuickenNotFound(f"Quicken data file not found: {bundle / 'data'}")
    if dest_dir.resolve().is_relative_to(bundle.resolve()) or any(
        lexists(dest_dir / name) for name in _SNAPSHOT_FILES
    ):
        raise QuickenError("Choose a fresh snapshot directory outside the Quicken bundle.")

    dest_dir.mkdir(parents=True, exist_ok=True)
    for attempt in range(4):  # Initial copy plus up to three retries.
        if attempt:
            state = _snapshot_state(bundle)
        if state is None:
            continue
        _, wal_inode, wal_generation = state

        with TemporaryDirectory(dir=dest_dir) as staging:
            staged = Path(staging)
            try:
                shutil.copyfile(bundle / "data", staged / "data")
                if wal_inode is not None:
                    shutil.copyfile(bundle / "data-wal", staged / "data-wal")
            except FileNotFoundError:
                continue
            try:
                shutil.copyfile(bundle / "data-shm", staged / "data-shm")
            except FileNotFoundError:
                pass

            # Appends preserve the generation; a restart can overwrite already-copied frames.
            staged_generation = _wal_generation(staged / "data-wal")
            if staged_generation != wal_generation or _snapshot_state(bundle) != state:
                continue
            with (staged / "data").open("rb") as file:
                if file.read(len(_SQLITE_HEADER)) != _SQLITE_HEADER:
                    raise QuickenEncrypted(
                        "Quicken's file is locked while Quicken is closed. "
                        "Open Quicken, then read again."
                    )
            for path in staged.iterdir():
                path.replace(dest_dir / path.name)
            return dest_dir / "data"

    raise QuickenChanging(_COPY_CHANGED) from None


def open_readonly(path: Path) -> sqlite3.Connection:
    """Open the snapshot, not the original Quicken store."""
    return sqlite3.connect(f"{path.absolute().as_uri()}?mode=ro", uri=True)


def entity_numbers(conn: sqlite3.Connection) -> dict[str, int]:
    """Resolve the entity numbers in this store's Core Data model."""
    with closing(conn.cursor()) as cursor:
        cursor.row_factory = None
        return dict(cursor.execute("SELECT Z_NAME, Z_ENT FROM Z_PRIMARYKEY"))


def _accounts(cursor: sqlite3.Cursor, entities: dict[str, int]) -> tuple[QAccount, ...]:
    basis_columns = ", ".join(f"a.ZCOSTBASISALGORITHM{suffix}" for suffix in _COST_BASIS_SUFFIXES)
    rows = cursor.execute(
        f"""
        SELECT a.Z_PK, a.ZGUID, a.ZNAME, a.ZTYPENAME, a.ZCURRENCY, a.ZCLOSED,
               a.ZONLINEBANKINGACCOUNTNUMBER, i.ZNAME, {basis_columns}
        FROM ZACCOUNT AS a
        LEFT JOIN ZFINANCIALINSTITUTION AS i ON i.Z_PK = a.ZFINANCIALINSTITUTION
            AND i.Z_ENT = ? AND COALESCE(i.ZDELETIONCOUNT, 0) = 0
        WHERE a.Z_ENT = ? AND COALESCE(a.ZDELETIONCOUNT, 0) = 0
        ORDER BY a.Z_PK
        """,
        (entities["FinancialInstitution"], entities["Account"]),
    )
    return tuple(
        QAccount(
            pk,
            guid,
            name,
            type_name,
            currency,
            bool(closed),
            account_number,
            institution,
            {
                suffix: code
                for suffix, code in zip(_COST_BASIS_SUFFIXES, basis, strict=True)
                if code is not None
            },
        )
        for pk, guid, name, type_name, currency, closed, account_number, institution, *basis in rows
    )


def _securities(cursor: sqlite3.Cursor, entities: dict[str, int]) -> tuple[QSecurity, ...]:
    rows = cursor.execute(
        """
        SELECT s.Z_PK, s.ZGUID, s.ZNAME, s.ZTICKER,
               MAX(CASE WHEN i.ZUNIQUEIDTYPE = 'QCSSYMBOL' THEN i.ZUNIQUEID END),
               MAX(CASE WHEN i.ZUNIQUEIDTYPE = 'CUSIP' THEN i.ZUNIQUEID END),
               s.ZTYPE, s.ZCOSTBASISALGORITHM
        FROM ZSECURITY AS s
        LEFT JOIN ZSECURITYID AS i ON i.ZSECURITY = s.Z_PK
            AND i.Z_ENT = ? AND COALESCE(i.ZDELETIONCOUNT, 0) = 0
        WHERE s.Z_ENT = ? AND COALESCE(s.ZDELETIONCOUNT, 0) = 0
        GROUP BY s.Z_PK
        ORDER BY s.Z_PK
        """,
        (entities["SecurityID"], entities["Security"]),
    )
    return tuple(QSecurity(*row) for row in rows)


def _transactions(
    cursor: sqlite3.Cursor, entities: dict[str, int], account_pks: set[int]
) -> tuple[QTransaction, ...]:
    kinds: dict[int, _Kind] = {
        entities["CashFlowTransaction"]: "cashflow",
        entities["InvestmentTransaction"]: "investment",
    }
    rows = cursor.execute(
        """
        WITH entries AS MATERIALIZED (
            SELECT Z_PK, ZPARENT, ZSEQUENCENUMBER, ZTRANSFER,
                   CAST(ZQUICKENID AS TEXT) AS quicken_id
            FROM ZCASHFLOWTRANSACTIONENTRY
            WHERE Z_ENT = ? AND COALESCE(ZDELETIONCOUNT, 0) = 0
        ),
        ordered_transfers AS (
            SELECT ZPARENT, ZTRANSFER,
                   ROW_NUMBER() OVER (
                       PARTITION BY ZPARENT ORDER BY ZSEQUENCENUMBER, Z_PK
                   ) AS ordinal
            FROM entries
            WHERE ZTRANSFER IS NOT NULL
        ),
        counterparts AS (
            SELECT quicken_id, MIN(ZPARENT) AS parent
            FROM entries
            WHERE quicken_id IS NOT NULL
            GROUP BY quicken_id
            HAVING COUNT(*) = 1
        )
        SELECT t.Z_PK, t.ZGUID, t.Z_ENT, t.ZACCOUNT, t.ZPOSITION, t.ZTYPE, t.ZENTEREDDATE,
               t.ZAMOUNT, t.ZUNITS, t.ZCOSTBASIS, t.ZCOMMISSION, t.ZACQUISITIONDATE,
               t.ZNUMERATOR, t.ZDENOMINATOR, t.ZNOTE, t.ZTARGETACCOUNT, t.ZSENDACCOUNT,
               partner.parent, payee.ZNAME, t.ZPLACEHOLDERTARGETDATE
        FROM ZTRANSACTION AS t
        LEFT JOIN ordered_transfers AS line ON line.ZPARENT = t.Z_PK AND line.ordinal = 1
        LEFT JOIN counterparts AS partner ON partner.quicken_id = line.ZTRANSFER
        LEFT JOIN ZUSERPAYEE AS payee ON payee.Z_PK = t.ZUSERPAYEE
            AND COALESCE(payee.ZDELETIONCOUNT, 0) = 0
        WHERE t.Z_ENT IN (?, ?) AND COALESCE(t.ZDELETIONCOUNT, 0) = 0 AND t.ZACCOUNT IS NOT NULL
        ORDER BY t.Z_PK
        """,
        (entities["CashFlowTransactionEntry"], *kinds),
    ).fetchall()
    txn_pks = {row[0] for row in rows if row[3] in account_pks}
    return tuple(
        QTransaction(
            pk,
            guid,
            kinds[entity],
            account,
            position,
            ztype,
            qdate(entered),
            qdec(amount),
            qdec(units),
            qdec(cost_basis),
            qdec(commission),
            qdate(acquired),
            _split_ratio(numerator, denominator),
            note,
            target,
            send,
            partner if partner in txn_pks else None,
            payee,
            qdate(target_day),
        )
        for (
            pk,
            guid,
            entity,
            account,
            position,
            ztype,
            entered,
            amount,
            units,
            cost_basis,
            commission,
            acquired,
            numerator,
            denominator,
            note,
            target,
            send,
            partner,
            payee,
            target_day,
        ) in rows
        if pk in txn_pks
    )


def _quote_identifier(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _tag_join(cursor: sqlite3.Cursor, entry_entity: int) -> tuple[str, str, str] | None:
    table = cursor.execute(
        "SELECT name FROM sqlite_schema WHERE type = 'table' AND name = ? COLLATE NOCASE",
        (f"Z_{entry_entity}USERTAGS",),
    ).fetchone()
    if table is None:
        return None
    quoted_table = _quote_identifier(table[0])
    entry_column = f"Z_{entry_entity}CASHFLOWTRANSACTIONENTRIES".casefold()
    columns = [row[1] for row in cursor.execute(f"PRAGMA table_info({quoted_table})")]
    entry = next((name for name in columns if name.casefold() == entry_column), None)
    tags = [name for name in columns if re.fullmatch(r"Z_[0-9]+USERTAGS", name, re.IGNORECASE)]
    if len(columns) != 2 or entry is None or len(tags) != 1:
        return None
    return quoted_table, _quote_identifier(entry), _quote_identifier(tags[0])


def _entry_categories(cursor: sqlite3.Cursor, category_pks: set[int]) -> tuple[QCategory, ...]:
    categories: dict[int, QCategory] = {}
    for batch in batched(sorted(category_pks), _METADATA_BATCH_SIZE):
        marks = ", ".join("?" for _ in batch)
        rows = cursor.execute(
            f"""
            WITH RECURSIVE ancestors(pk, guid, name, parent_pk) AS (
                SELECT Z_PK, ZGUID, ZNAME, ZPARENTCATEGORY FROM ZTAG
                WHERE Z_PK IN ({marks}) AND COALESCE(ZDELETIONCOUNT, 0) = 0
                UNION
                SELECT t.Z_PK, t.ZGUID, t.ZNAME, t.ZPARENTCATEGORY FROM ZTAG AS t
                JOIN ancestors AS a ON t.Z_PK = a.parent_pk
                WHERE COALESCE(t.ZDELETIONCOUNT, 0) = 0
            )
            SELECT pk, guid, name, parent_pk FROM ancestors
            """,
            batch,
        )
        categories.update((row[0], QCategory(*row)) for row in rows)
    return tuple(categories[pk] for pk in sorted(categories))


def _cashflow_metadata(
    cursor: sqlite3.Cursor,
    entry_entity: int,
    txn_pks: set[int],
    warnings: Counter[str],
) -> tuple[tuple[QEntry, ...], tuple[QCategory, ...], tuple[QTag, ...]]:
    join = _tag_join(cursor, entry_entity)
    if join is None:
        warnings["Tags left out, not found in the file"] += 1
        tag_columns, tag_joins = "NULL, NULL", ""
    else:
        table, entry_col, tag_col = join
        tag_columns = "tag.Z_PK, tag.ZNAME"
        tag_joins = f"""
            LEFT JOIN {table} AS link ON link.{entry_col} = e.Z_PK
            LEFT JOIN ZTAG AS tag ON tag.Z_PK = link.{tag_col}
                AND COALESCE(tag.ZDELETIONCOUNT, 0) = 0
        """

    entries: dict[int, QEntry] = {}
    tags: dict[int, QTag] = {}
    entry_tags: dict[int, set[int]] = defaultdict(set)
    category_pks: set[int] = set()
    for batch in batched(sorted(txn_pks), _METADATA_BATCH_SIZE):
        marks = ", ".join("?" for _ in batch)
        rows = cursor.execute(
            f"""
            SELECT e.Z_PK, e.ZPARENT, e.ZSEQUENCENUMBER, e.ZAMOUNT, e.ZCATEGORYTAG,
                   category.Z_PK, e.ZTRANSFER IS NOT NULL, {tag_columns}
            FROM ZCASHFLOWTRANSACTIONENTRY AS e
            LEFT JOIN ZTAG AS category ON category.Z_PK = e.ZCATEGORYTAG
                AND COALESCE(category.ZDELETIONCOUNT, 0) = 0
            {tag_joins}
            WHERE e.Z_ENT = ? AND COALESCE(e.ZDELETIONCOUNT, 0) = 0
                AND e.ZPARENT IN ({marks})
            ORDER BY e.ZPARENT, e.ZSEQUENCENUMBER, e.Z_PK
            """,
            (entry_entity, *batch),
        )
        for pk, txn, sequence, amount, original_category, category, transfer, tag, name in rows:
            if pk not in entries:
                entries[pk] = QEntry(txn, sequence, qdec(amount), category, bool(transfer), ())
                if category is not None:
                    category_pks.add(category)
                elif original_category is not None:
                    warnings["Lines with a deleted category, left with none"] += 1
            if tag is not None:
                tags[tag] = QTag(tag, name)
                entry_tags[pk].add(tag)

    return (
        tuple(
            replace(entry, tag_pks=tuple(sorted(entry_tags.get(pk, ()))))
            for pk, entry in entries.items()
        ),
        _entry_categories(cursor, category_pks),
        tuple(tags[pk] for pk in sorted(tags)),
    )


def read_quicken(conn: sqlite3.Connection) -> QuickenData:
    """Read live Quicken records, using primary keys only to relate this snapshot's rows."""
    with closing(conn.cursor()) as cursor:
        cursor.row_factory = None
        account_table = cursor.execute(
            "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'ZACCOUNT' COLLATE NOCASE"
        ).fetchone()
        if account_table is None:
            raise NotQuicken("This isn't a Quicken file.")
        try:
            return _read_records(cursor, entity_numbers(conn))
        except KeyError:
            pass
    raise NotQuicken("This isn't a Quicken file.") from None


def _read_records(cursor: sqlite3.Cursor, entities: dict[str, int]) -> QuickenData:
    accounts = _accounts(cursor, entities)
    securities = _securities(cursor, entities)
    account_pks = {account.pk for account in accounts}
    security_pks = {security.pk for security in securities}

    quotes = tuple(
        QQuote(security, qdate(day), qdec(close))
        for security, day, close in cursor.execute(
            """
            SELECT ZSECURITY, ZQUOTEDATE, ZCLOSINGPRICE FROM ZSECURITYQUOTE
            WHERE Z_ENT = ? AND COALESCE(ZDELETIONCOUNT, 0) = 0
            ORDER BY ZSECURITY, ZQUOTEDATE, Z_PK
            """,
            (entities["SecurityQuote"],),
        )
        if security in security_pks
    )
    splits = tuple(
        QSplit(security, qdate(day), _split_ratio(numerator, denominator))
        for security, day, numerator, denominator in cursor.execute(
            """
            SELECT ZSECURITY, ZSPLITDATE, ZNUMERATOR, ZDENOMINATOR FROM ZSECURITYSPLIT
            WHERE Z_ENT = ? AND COALESCE(ZDELETIONCOUNT, 0) = 0
            ORDER BY ZSECURITY, ZSPLITDATE, Z_PK
            """,
            (entities["SecuritySplit"],),
        )
        if security in security_pks
    )
    positions = tuple(
        QPosition(pk, guid, account, security, cost_basis)
        for pk, guid, account, security, cost_basis in cursor.execute(
            """
            SELECT Z_PK, ZGUID, ZACCOUNT, ZSECURITY, ZCOSTBASISALGORITHM FROM ZPOSITION
            WHERE Z_ENT = ? AND COALESCE(ZDELETIONCOUNT, 0) = 0
            ORDER BY Z_PK
            """,
            (entities["Position"],),
        )
        if account in account_pks and security in security_pks
    )
    position_pks = {position.pk for position in positions}
    lot_rows = cursor.execute(
        """
        SELECT Z_PK, ZGUID, ZPOSITION, ZACQUISITIONDATE, ZINITIALUNITS, ZINITIALCOSTBASIS,
               ZLATESTUNITS, ZLATESTCOSTBASIS
        FROM ZLOT
        WHERE Z_ENT = ? AND COALESCE(ZDELETIONCOUNT, 0) = 0
        ORDER BY Z_PK
        """,
        (entities["Lot"],),
    )
    lots = tuple(
        QLot(
            pk,
            guid,
            position,
            qdate(acquired),
            qdec(initial_units),
            qdec(initial_cost),
            qdec(units),
            qdec(cost),
        )
        for pk, guid, position, acquired, initial_units, initial_cost, units, cost in lot_rows
        if position in position_pks
    )
    transactions = _transactions(cursor, entities, account_pks)
    txn_pks = {txn.pk for txn in transactions}
    lot_assignments = tuple(
        QLotAssignment(guid, source, dest, qdec(units))
        for guid, source, dest, units in cursor.execute(
            """
            SELECT ZGUID, ZSOURCETRANSACTION, ZDESTINATIONTRANSACTION, ZUNITS FROM ZLOTASSIGNMENT
            WHERE Z_ENT = ? AND COALESCE(ZDELETIONCOUNT, 0) = 0
            ORDER BY Z_PK
            """,
            (entities["LotAssignment"],),
        )
        if source in txn_pks and dest in txn_pks
    )
    warnings: Counter[str] = Counter()
    entries, categories, tags = _cashflow_metadata(
        cursor, entities["CashFlowTransactionEntry"], txn_pks, warnings
    )
    return QuickenData(
        accounts,
        securities,
        quotes,
        splits,
        positions,
        transactions,
        lots,
        lot_assignments,
        categories,
        tags,
        entries,
        tuple(warnings.items()),
    )
