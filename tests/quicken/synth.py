"""Build synthetic Quicken for Mac data files for tests.

A Quicken for Mac file is a Core Data SQLite store at ``<name>.quicken/data``. These helpers
write one from a small spec so no test ever needs a real file. The entity numbers in
``Z_PRIMARYKEY`` start at 101, unlike Quicken's, so code that hard-codes them fails.
"""

import sqlite3
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from pathlib import Path

SCHEMA_SQL = Path(__file__).with_name("quicken-schema.sql")
_EPOCH = date(2001, 1, 1)

# (entity name, table, super-entity name or None), numbered from 101 in this order.
_ENTITIES: tuple[tuple[str, str, str | None], ...] = (
    ("Account", "ZACCOUNT", None),
    ("FinancialInstitution", "ZFINANCIALINSTITUTION", None),
    ("Security", "ZSECURITY", None),
    ("SecurityID", "ZSECURITYID", None),
    ("SecurityQuote", "ZSECURITYQUOTE", None),
    ("SecuritySplit", "ZSECURITYSPLIT", None),
    ("Position", "ZPOSITION", None),
    ("Transaction", "ZTRANSACTION", None),
    ("CashFlowTransaction", "ZTRANSACTION", "Transaction"),
    ("SmartCashFlowTransaction", "ZTRANSACTION", "Transaction"),
    ("InvestmentTransaction", "ZTRANSACTION", "Transaction"),
    ("CashFlowTransactionEntry", "ZCASHFLOWTRANSACTIONENTRY", None),
    ("Lot", "ZLOT", None),
    ("LotAssignment", "ZLOTASSIGNMENT", None),
    ("UserTag", "ZTAG", None),
    ("UserPayee", "ZUSERPAYEE", None),
)
_ENT = {name: 101 + i for i, (name, _, _) in enumerate(_ENTITIES)}

_COST_BASIS_KINDS = ("STOCK", "MUTUALFUND", "ETF", "DEBT", "OPTION", "OTHER", "COMMODITY", "CRYPTO")


def _default_cost_basis() -> dict[str, int]:
    return {"STOCK": 0, "MUTUALFUND": 0, "ETF": 0}


@dataclass(frozen=True)
class SAccount:
    guid: str
    name: str
    type_name: str = "BROKERAGENORMAL"
    currency: str = "USD"
    closed: bool = False
    account_number: str | None = None
    institution: str | None = None
    cost_basis: dict[str, int] = field(default_factory=_default_cost_basis)


@dataclass(frozen=True)
class SSecurity:
    guid: str
    name: str
    ticker: str | None = None
    type_code: int = 0
    cost_basis: int | None = None
    ids: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class SQuote:
    security: str
    day: date
    close: float


@dataclass(frozen=True)
class SSplit:
    security: str
    day: date
    numerator: float
    denominator: float


@dataclass(frozen=True)
class SPosition:
    guid: str
    account: str
    security: str
    cost_basis: int | None = None


@dataclass(frozen=True)
class SCategory:
    guid: str
    name: str
    parent: str | None = None
    deleted: bool = False


@dataclass(frozen=True)
class SLine:
    amount: Decimal
    category: str | None = None
    tags: tuple[str, ...] = ()
    transfer: bool = False


@dataclass(frozen=True)
class STxn:
    guid: str
    account: str
    ztype: int
    day: date
    amount: float = 0.0
    units: float | None = None
    position: str | None = None
    cost_basis: float | None = None
    commission: float | None = None
    acquired: date | None = None
    note: str | None = None
    numerator: float | None = None
    denominator: float | None = None
    target_account: str | None = None
    send_account: str | None = None
    transfer: str | None = None
    deleted: bool = False
    scheduled: bool = False
    payee: str | None = None
    lines: tuple[SLine, ...] = ()
    target_day: date | None = None


@dataclass(frozen=True)
class SLot:
    guid: str
    position: str
    acquired: date
    initial_units: float
    initial_cost: float
    latest_units: float
    latest_cost: float


@dataclass(frozen=True)
class SLotAssignment:
    guid: str
    source_txn: str
    dest_txn: str
    units: float


@dataclass(frozen=True)
class SynthQuicken:
    accounts: tuple[SAccount, ...] = ()
    securities: tuple[SSecurity, ...] = ()
    quotes: tuple[SQuote, ...] = ()
    splits: tuple[SSplit, ...] = ()
    positions: tuple[SPosition, ...] = ()
    transactions: tuple[STxn, ...] = ()
    lots: tuple[SLot, ...] = ()
    lot_assignments: tuple[SLotAssignment, ...] = ()
    categories: tuple[SCategory, ...] = ()


# Entry lines get ZQUICKENIDs in their own range, apart from the transactions' ids.
_ENTRY_ID_BASE = 500000


def _transfer_text(txn: STxn, txn_pk: dict[str, int]) -> str | None:
    """Quicken's ZTRANSFER: the counterpart entry line's ZQUICKENID, as text."""
    if not txn.transfer:
        return None
    if txn.transfer not in txn_pk:
        raise ValueError("transfer names a transaction that is not in the spec")
    return str(_ENTRY_ID_BASE + txn_pk[txn.transfer])


def _seconds(day: date | None) -> int | None:
    """Core Data timestamp: seconds since 2001-01-01 UTC, at noon."""
    if day is None:
        return None
    return (day - _EPOCH).days * 86400 + 43200


def _insert(con: sqlite3.Connection, table: str, ent: str, pk: int, **cols: object) -> None:
    names = ["Z_PK", "Z_ENT", "Z_OPT", *cols]
    values = [pk, _ENT[ent], 1, *cols.values()]
    marks = ", ".join("?" for _ in names)
    con.execute(f"INSERT INTO {table} ({', '.join(names)}) VALUES ({marks})", values)


def build_quicken(dest: Path, spec: SynthQuicken, name: str = "Test") -> Path:
    """Write ``dest/<name>.quicken/data`` from ``spec`` and return the bundle path."""
    bundle = dest / f"{name}.quicken"
    bundle.mkdir(parents=True)
    con = sqlite3.connect(bundle / "data")
    try:
        con.executescript(SCHEMA_SQL.read_text())
        _fill(con, spec)
        con.commit()
    finally:
        con.close()
    return bundle


def _fill_cashflow_metadata(
    con: sqlite3.Connection, spec: SynthQuicken, txn_pk: dict[str, int]
) -> dict[str, int]:
    payee_pk: dict[str, int] = {}
    for txn in spec.transactions:
        if txn.payee is not None and txn.payee not in payee_pk:
            payee_pk[txn.payee] = len(payee_pk) + 1
            _insert(con, "ZUSERPAYEE", "UserPayee", payee_pk[txn.payee], ZNAME=txn.payee)

    category_pk = {category.guid: i for i, category in enumerate(spec.categories, 1)}
    for category in spec.categories:
        _insert(
            con, "ZTAG", "UserTag", category_pk[category.guid],
            ZGUID=category.guid, ZNAME=category.name, ZDELETIONCOUNT=int(category.deleted),
            ZPARENTCATEGORY=category_pk[category.parent] if category.parent is not None else None,
        )  # fmt: skip

    entry_ent, tag_ent = _ENT["CashFlowTransactionEntry"], _ENT["UserTag"]
    join_table = f'"Z_{entry_ent}USERTAGS"'
    con.execute(
        f'CREATE TABLE {join_table} ("Z_{entry_ent}CASHFLOWTRANSACTIONENTRIES" INTEGER, '
        f'"Z_{tag_ent}USERTAGS" INTEGER)'
    )
    tag_pk: dict[str, int] = {}
    extra_entry_pk = len(txn_pk)
    for txn in spec.transactions:
        pk = txn_pk[txn.guid]
        transfer = _transfer_text(txn, txn_pk)
        if not txn.lines:
            _insert(
                con, "ZCASHFLOWTRANSACTIONENTRY", "CashFlowTransactionEntry", pk,
                ZGUID=f"{txn.guid}-entry", ZQUICKENID=_ENTRY_ID_BASE + pk, ZPARENT=pk,
                ZAMOUNT=txn.amount, ZSEQUENCENUMBER=0, ZTRANSFER=transfer,
            )  # fmt: skip
        for sequence, line in enumerate(txn.lines):
            entry_pk = pk
            if sequence:
                extra_entry_pk += 1
                entry_pk = extra_entry_pk
            _insert(
                con, "ZCASHFLOWTRANSACTIONENTRY", "CashFlowTransactionEntry", entry_pk,
                ZGUID=f"{txn.guid}-entry-{sequence}", ZQUICKENID=_ENTRY_ID_BASE + entry_pk,
                ZPARENT=pk, ZAMOUNT=float(line.amount), ZSEQUENCENUMBER=sequence,
                ZCATEGORYTAG=category_pk[line.category] if line.category is not None else None,
                ZTRANSFER=(transfer or "unlinked-transfer") if line.transfer else None,
            )  # fmt: skip
            for name in line.tags:
                if name not in tag_pk:
                    tag_pk[name] = len(category_pk) + len(tag_pk) + 1
                    _insert(con, "ZTAG", "UserTag", tag_pk[name], ZNAME=name)
                con.execute(f"INSERT INTO {join_table} VALUES (?, ?)", (entry_pk, tag_pk[name]))
    return payee_pk


def _fill(con: sqlite3.Connection, spec: SynthQuicken) -> None:
    # Z_PK of each row, keyed by GUID (or institution name), so relationships can be resolved.
    inst_pk: dict[str, int] = {}
    for acct in spec.accounts:
        if acct.institution is not None and acct.institution not in inst_pk:
            inst_pk[acct.institution] = len(inst_pk) + 1
            _insert(
                con, "ZFINANCIALINSTITUTION", "FinancialInstitution",
                inst_pk[acct.institution], ZNAME=acct.institution,
            )  # fmt: skip

    acct_pk = {a.guid: i for i, a in enumerate(spec.accounts, 1)}
    for acct in spec.accounts:
        basis = {f"ZCOSTBASISALGORITHM{k}": acct.cost_basis.get(k) for k in _COST_BASIS_KINDS}
        _insert(
            con, "ZACCOUNT", "Account", acct_pk[acct.guid],
            ZGUID=acct.guid, ZNAME=acct.name, ZTYPENAME=acct.type_name,
            ZCURRENCY=acct.currency, ZCLOSED=int(acct.closed), ZACTIVE=int(not acct.closed),
            ZFINANCIALINSTITUTION=inst_pk.get(acct.institution) if acct.institution else None,
            ZONLINEBANKINGACCOUNTNUMBER=acct.account_number, **basis,
        )  # fmt: skip

    sec_pk = {s.guid: i for i, s in enumerate(spec.securities, 1)}
    id_pk = 0
    for sec in spec.securities:
        _insert(
            con, "ZSECURITY", "Security", sec_pk[sec.guid],
            ZGUID=sec.guid, ZNAME=sec.name, ZTICKER=sec.ticker, ZTYPE=sec.type_code,
            ZCOSTBASISALGORITHM=sec.cost_basis,
        )  # fmt: skip
        for id_type, id_value in sec.ids:
            id_pk += 1
            _insert(
                con, "ZSECURITYID", "SecurityID", id_pk,
                ZSECURITY=sec_pk[sec.guid], ZUNIQUEID=id_value, ZUNIQUEIDTYPE=id_type,
            )  # fmt: skip

    for i, q in enumerate(spec.quotes, 1):
        _insert(
            con, "ZSECURITYQUOTE", "SecurityQuote", i,
            ZSECURITY=sec_pk[q.security], ZQUOTEDATE=_seconds(q.day), ZCLOSINGPRICE=q.close,
        )  # fmt: skip
    for i, sp in enumerate(spec.splits, 1):
        _insert(
            con, "ZSECURITYSPLIT", "SecuritySplit", i,
            ZSECURITY=sec_pk[sp.security], ZSPLITDATE=_seconds(sp.day),
            ZNUMERATOR=sp.numerator, ZDENOMINATOR=sp.denominator,
        )  # fmt: skip

    pos_pk = {p.guid: i for i, p in enumerate(spec.positions, 1)}
    for pos in spec.positions:
        _insert(
            con, "ZPOSITION", "Position", pos_pk[pos.guid],
            ZGUID=pos.guid, ZACCOUNT=acct_pk[pos.account], ZSECURITY=sec_pk[pos.security],
            ZCOSTBASISALGORITHM=pos.cost_basis,
        )  # fmt: skip

    txn_pk = {t.guid: i for i, t in enumerate(spec.transactions, 1)}
    payee_pk = _fill_cashflow_metadata(con, spec, txn_pk)
    for t in spec.transactions:
        pk = txn_pk[t.guid]
        if t.scheduled:
            ent = "SmartCashFlowTransaction"
        else:
            ent = "CashFlowTransaction" if t.ztype == 1 else "InvestmentTransaction"
        live = not t.deleted
        _insert(
            con, "ZTRANSACTION", ent, pk,
            ZGUID=t.guid, ZQUICKENID=pk, ZDELETIONCOUNT=0 if live else 1,
            ZACCOUNT=acct_pk[t.account] if live else None,
            ZPOSITION=pos_pk[t.position] if live and t.position else None,
            ZTYPE=t.ztype, ZENTEREDDATE=_seconds(t.day), ZAMOUNT=t.amount, ZUNITS=t.units,
            ZCOSTBASIS=t.cost_basis, ZCOMMISSION=t.commission,
            ZACQUISITIONDATE=_seconds(t.acquired), ZNOTE=t.note,
            ZNUMERATOR=t.numerator, ZDENOMINATOR=t.denominator,
            ZTARGETACCOUNT=acct_pk[t.target_account] if t.target_account else None,
            ZSENDACCOUNT=acct_pk[t.send_account] if t.send_account else None,
            ZUSERPAYEE=payee_pk[t.payee] if t.payee is not None else None,
            ZPLACEHOLDERTARGETDATE=_seconds(t.target_day),
        )  # fmt: skip

    for i, lot in enumerate(spec.lots, 1):
        _insert(
            con, "ZLOT", "Lot", i,
            ZGUID=lot.guid, ZPOSITION=pos_pk[lot.position],
            ZACQUISITIONDATE=_seconds(lot.acquired),
            ZINITIALUNITS=lot.initial_units, ZINITIALCOSTBASIS=lot.initial_cost,
            ZLATESTUNITS=lot.latest_units, ZLATESTCOSTBASIS=lot.latest_cost,
        )  # fmt: skip
    for i, la in enumerate(spec.lot_assignments, 1):
        _insert(
            con, "ZLOTASSIGNMENT", "LotAssignment", i,
            ZGUID=la.guid, ZSOURCETRANSACTION=txn_pk[la.source_txn],
            ZDESTINATIONTRANSACTION=txn_pk[la.dest_txn], ZUNITS=la.units,
        )  # fmt: skip

    for name, table, parent in _ENTITIES:
        ((z_max,),) = con.execute(f"SELECT COALESCE(MAX(Z_PK), 0) FROM {table}").fetchall()
        con.execute(
            "INSERT INTO Z_PRIMARYKEY (Z_ENT, Z_NAME, Z_SUPER, Z_MAX) VALUES (?, ?, ?, ?)",
            (_ENT[name], name, _ENT[parent] if parent else 0, z_max),
        )


def write_encrypted_stub(bundle: Path) -> None:
    """Replace the bundle's data file with bytes that are not SQLite, like an encrypted file."""
    (bundle / "data").write_bytes(bytes(range(256)) * 96)


def split_purchase() -> SynthQuicken:
    return SynthQuicken(
        accounts=(SAccount("checking", "Synthetic Checking", type_name="CHECKING"),),
        categories=(
            SCategory("food", "Food"),
            SCategory("groceries", "Groceries", parent="food"),
        ),
        transactions=(
            STxn(
                "purchase",
                "checking",
                1,
                date(2025, 1, 2),
                amount=-100,
                payee="Corner Market",
                lines=(
                    SLine(Decimal("-60.00"), "groceries", ("Vacation",)),
                    SLine(Decimal("-40.00"), "food", ("Vacation", "Reimbursable")),
                ),
            ),
        ),
    )
