"""Count-only survey of a Quicken for Mac data file.

Prints counts keyed by codes or labels (transaction types, cost-basis codes, account type
labels, and so on) and the file's size in megabytes, and nothing else: never a name, GUID,
amount, date, ticker or account number. The output is meant to be pasted into a session
transcript, so it must not reveal anything about the household whose file it reads.

Run it with ``uv run python scripts/local/quicken_survey.py <name>.quicken``.
It never touches the original: it copies ``data`` (and ``data-wal``, ``data-shm`` when
present) into a temporary directory outside the repo and opens the copy read-only.
Standard library only.
"""

import json
import re
import shutil
import sqlite3
import sys
import tempfile
from collections.abc import Callable, Sequence
from datetime import date
from pathlib import Path

_MAGIC = b"SQLite format 3\x00"
_LOCKED = "Quicken's file is locked while Quicken is closed. Open Quicken, then read again."
_MISSING = "No Quicken data file at the given path."
_NOT_QUICKEN = "This file doesn't look like a Quicken data file."
_UNREADABLE = "Could not read the Quicken file."

_LIVE = "COALESCE(ZDELETIONCOUNT, 0) = 0"
_COST_BASIS_KINDS = ("STOCK", "MUTUALFUND", "ETF", "DEBT", "OPTION", "OTHER", "COMMODITY", "CRYPTO")
_IDENT = re.compile(r"[A-Za-z0-9_]+")
# Whole-number columns of ZACCOUNT that aren't yes or no: they point to another table, or hold
# an id, a number, a count or a kind, which can be 0 or 1 by chance.
_NOT_YES_NO = {
    "ZBILLPAYFUNDINGACCOUNT", "ZBILLPAYPROVIDERINSTITUTION", "ZBPSACCOUNT", "ZCLOUDFILOGIN",
    "ZERROR", "ZFINANCIALINSTITUTION", "ZLOANINTERESTCATEGORY", "ZLOANSMARTTRANSACTION",
    "ZPRIMARYUSEBUSINESS",
    "ZQUICKENID", "ZLASTCHECKNUM", "ZSTATUSTRANSACTIONCOUNT", "ZIMPORTQID",
    "ZMOSTRECENTDOWNLOADSESSIONNUMBER", "ZONLINEBANKINGAGGREGATIONENABLEMENTCOUNT",
    "ZONLINEBANKINGAGGREGATIONDISABLEMENTCOUNT",
    "ZLIQUIDITY", "ZLOANCOMPOUNDINGPERIOD", "ZLOANPAYMENTFREQUENCY", "ZLOANPAYMENTPERIOD",
    "ZLOANRATETYPE", "ZLOANTERMTYPE", "ZSCHEDULELOOKAHEADVALUE",
}  # fmt: skip


def _label(column: str) -> str:
    """SQL for a column's value as a label: ``str(value)``, with NULL as ``"null"``."""
    return f"COALESCE(CAST({column} AS TEXT), 'null')"


def _by_label(conn: sqlite3.Connection, sql: str) -> dict[str, int]:
    """Run ``SELECT <label>, COUNT(*) ... GROUP BY 1`` and return it as a dict."""
    return {str(k): int(n) for k, n in conn.execute(sql)}


def _count(conn: sqlite3.Connection, sql: str) -> dict[str, int]:
    ((n,),) = conn.execute(sql).fetchall()
    return {"count": int(n)}


def _entity_numbers(conn: sqlite3.Connection) -> dict[str, int]:
    return {name: ent for ent, name in conn.execute("SELECT Z_ENT, Z_NAME FROM Z_PRIMARYKEY")}


def _entity_counts(conn: sqlite3.Connection) -> dict[str, int]:
    rows = conn.execute("SELECT Z_ENT, Z_NAME, Z_SUPER FROM Z_PRIMARYKEY").fetchall()
    super_of = {ent: sup for ent, _, sup in rows}
    name_of = {ent: name for ent, name, _ in rows}
    tables = {t for (t,) in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    counts: dict[str, int] = {}
    for ent, name, _ in rows:
        root = ent
        while super_of.get(root):
            root = super_of[root]
        root_name = name_of.get(root, name)
        table = f"Z{root_name.upper()}"
        if not _IDENT.fullmatch(table) or table not in tables:
            continue
        columns = {c[1] for c in conn.execute(f"PRAGMA table_info({table})")}
        live = _LIVE if "ZDELETIONCOUNT" in columns else "1"
        ((n,),) = conn.execute(
            f"SELECT COUNT(*) FROM {table} WHERE Z_ENT = ? AND {live}", (ent,)
        ).fetchall()
        counts[name] = int(n)
    return counts


def _number(column: str) -> str:
    """SQL for a column's value if it's stored as a number, else NULL. Text sorts above numbers."""
    return f"CASE WHEN typeof({column}) IN ('integer', 'real') THEN {column} END"


def _dated(column: str) -> str:
    return f"""CASE WHEN {column} IS NULL THEN 'undated'
                    WHEN {_number(column)} IS NOT NULL THEN 'dated' ELSE 'other' END"""


def _tally(
    conn: sqlite3.Connection,
    sql: str,
    *labels: str,
    form: str = "",
    by_type: bool = False,
) -> dict[str, int]:
    """Run ``SELECT <part>, ..., COUNT(*)`` and return the counts, with 0 for a label not found.

    The one check on what these sections print. A part is a word from ``labels`` or a whole
    number from 0 to 999; NULL is ``null`` and anything else ``other``, so a stored value can't
    get out whatever the SQL selects. The exception is ``by_type``: the first part is ZTYPENAME.
    """
    words = {word for label in labels for word in label.split(":")}
    counts = {} if by_type else dict.fromkeys(labels, 0)
    for *parts, n in conn.execute(sql):
        safe = [
            "null" if part is None
            else str(part) if part in words or (type(part) is int and 0 <= part <= 999)
            else "other"
            for part in parts
        ]  # fmt: skip
        if by_type:
            safe[0] = str(parts[0])
        label = form.format(*safe) if form else ":".join(safe)
        counts[label] = counts.get(label, 0) + int(n)
    return counts


def _account_yes_no(conn: sqlite3.Connection, live_acct: str) -> dict[str, int]:
    # A PRAGMA on a missing table gives no rows, not an error.
    conn.execute(f"SELECT ZCLOSED FROM {live_acct} LIMIT 1")
    counts: dict[str, int] = {}
    for _, name, declared, *_ in conn.execute("PRAGMA table_info(ZACCOUNT)").fetchall():
        capitals = name.upper()  # SQLite takes either
        if (
            declared.upper() not in ("INT", "INTEGER")
            or not _IDENT.fullmatch(name)
            or capitals.startswith(("Z_", "ZCOSTBASISALGORITHM"))
            or capitals == "ZDELETIONCOUNT"
            or capitals in _NOT_YES_NO
        ):
            continue
        values = {v for (v,) in conn.execute(f'SELECT DISTINCT "{name}" FROM {live_acct}')}
        if len(values) > 1 and values <= {0, 1, None}:
            sql = f'SELECT "{name}", ZCLOSED, COUNT(*) FROM {live_acct} GROUP BY 1, 2'
            counts |= _tally(conn, sql, form=f"{name}={{}} closed={{}}")
    return counts


class NotQuickenFileError(Exception):
    """The file has no Z_PRIMARYKEY or ZTRANSACTION table."""


def _sells(conn: sqlite3.Connection, live_txn: str) -> dict[str, int]:
    sells = {f"{z}:{w}": 0 for z in (19, 20) for w in ("with", "without")}
    for ztype, has_assignment, n in conn.execute(
        f"""SELECT ZTYPE,
                   EXISTS (SELECT 1 FROM ZLOTASSIGNMENT la
                           WHERE COALESCE(la.ZDELETIONCOUNT, 0) = 0
                             AND la.ZDESTINATIONTRANSACTION = t.Z_PK),
                   COUNT(*)
            FROM ZTRANSACTION t WHERE {live_txn} AND ZTYPE IN (19, 20) GROUP BY 1, 2"""
    ):
        sells[f"{ztype}:{'with' if has_assignment else 'without'}"] = int(n)
    return sells


def survey(conn: sqlite3.Connection) -> dict[str, dict[str, int]]:
    """Return counts keyed by code or label, section by section. No identifying values.

    A section whose table or column is missing from the file is ``{"unavailable": 1}``; no
    error text is kept. A file without Z_PRIMARYKEY or ZTRANSACTION raises NotQuickenFileError.
    """
    try:
        ents = _entity_numbers(conn)
        conn.execute("SELECT 1 FROM ZTRANSACTION LIMIT 1")
    except sqlite3.OperationalError as exc:
        raise NotQuickenFileError from exc
    txn_ents = [ents[n] for n in ("CashFlowTransaction", "InvestmentTransaction") if n in ents]
    in_ents = ", ".join(str(int(e)) for e in txn_ents) or "NULL"
    # Live regular transactions: the only ones the import will read.
    live_txn = f"{_LIVE} AND Z_ENT IN ({in_ents}) AND ZACCOUNT IS NOT NULL"
    txn = f"ZTRANSACTION WHERE {live_txn}"
    col = "ZCOSTBASISALGORITHM"

    def grouped(column: str, table_where: str) -> Callable[[], dict[str, int]]:
        return lambda: _by_label(
            conn, f"SELECT {_label(column)}, COUNT(*) FROM {table_where} GROUP BY 1"
        )

    live_acct = f"ZACCOUNT WHERE {_LIVE}"
    sections: dict[str, Callable[[], dict[str, int]]] = {
        "ztype": grouped("ZTYPE", txn),
        "entity": lambda: _entity_counts(conn),
        "account_type": grouped("ZTYPENAME", live_acct),
    }
    for kind in _COST_BASIS_KINDS:
        sections[f"cb_account_{kind.lower()}"] = grouped(f"{col}{kind}", live_acct)
    sections["cb_position"] = grouped(col, f"ZPOSITION WHERE {_LIVE}")
    sections["cb_security"] = grouped(col, f"ZSECURITY WHERE {_LIVE}")
    sections["cb_transaction"] = grouped(col, txn)
    sections["security_type"] = grouped("ZTYPE", f"ZSECURITY WHERE {_LIVE}")
    sections["security_id_type"] = grouped("ZUNIQUEIDTYPE", f"ZSECURITYID WHERE {_LIVE}")
    for column in ("ZAMOUNT", "ZUNITS", "ZCOSTBASIS"):
        sections[f"storage_{column.lower()}"] = lambda c=column: _by_label(
            conn, f"SELECT typeof({c}), COUNT(*) FROM {txn} GROUP BY 1"
        )
    sections["sells"] = lambda: _sells(conn, live_txn)
    sections["lot_assignment_cross_account"] = lambda: _count(
        conn,
        """SELECT COUNT(*) FROM ZLOTASSIGNMENT la
            JOIN ZTRANSACTION s ON s.Z_PK = la.ZSOURCETRANSACTION
            JOIN ZTRANSACTION d ON d.Z_PK = la.ZDESTINATIONTRANSACTION
            WHERE COALESCE(la.ZDELETIONCOUNT, 0) = 0
              AND s.ZACCOUNT IS NOT NULL AND d.ZACCOUNT IS NOT NULL
              AND s.ZACCOUNT <> d.ZACCOUNT""",
    )
    sections["shares_moves_with_target"] = lambda: _count(
        conn,
        f"""SELECT COUNT(*) FROM {txn} AND ZTYPE IN (2, 17)
            AND (ZTARGETACCOUNT IS NOT NULL OR ZSENDACCOUNT IS NOT NULL)""",
    )
    placeholder = f"{txn} AND ZNOTE LIKE '%laceholder%' AND COALESCE(ZUNITS, 0) <> 0"
    sections["placeholders"] = lambda: _count(conn, f"SELECT COUNT(*) FROM {placeholder}")
    sections["cash_transfer_lines"] = lambda: _count(
        conn,
        """SELECT COUNT(*) FROM ZCASHFLOWTRANSACTIONENTRY e
            JOIN ZTRANSACTION p ON p.Z_PK = e.ZPARENT
            WHERE COALESCE(e.ZDELETIONCOUNT, 0) = 0 AND COALESCE(p.ZDELETIONCOUNT, 0) = 0
              AND e.ZTRANSFER IS NOT NULL""",
    )
    sections["account_numbers_present"] = lambda: _count(
        conn,
        f"""SELECT COUNT(*) FROM ZACCOUNT WHERE {_LIVE}
            AND COALESCE(ZONLINEBANKINGACCOUNTNUMBER, '') <> ''""",
    )
    sections["positions_without_lots"] = lambda: _count(
        conn,
        """SELECT COUNT(*) FROM ZPOSITION p WHERE COALESCE(p.ZDELETIONCOUNT, 0) = 0
            AND EXISTS (SELECT 1 FROM ZTRANSACTION t
                        WHERE t.ZPOSITION = p.Z_PK AND COALESCE(t.ZDELETIONCOUNT, 0) = 0)
            AND NOT EXISTS (SELECT 1 FROM ZLOT l
                            WHERE l.ZPOSITION = p.Z_PK AND COALESCE(l.ZDELETIONCOUNT, 0) = 0)""",
    )

    acct_pks = "(SELECT a.Z_PK FROM ZACCOUNT a WHERE COALESCE(a.ZDELETIONCOUNT, 0) = 0)"
    # The import also skips a deleted account's transactions. The sections above count them.
    read_txn = f"{txn} AND ZACCOUNT IN {acct_pks}"
    blanks = "char(9, 10, 11, 12, 13, 32)"
    # A repeated id is also present, so present and missing add up to every transaction.
    sections["txn_id"] = lambda: _tally(
        conn,
        f"""WITH ids AS (SELECT TRIM(COALESCE(ZGUID, ''), {blanks}) = '' AS blank, COUNT(*) AS n
                         FROM {read_txn} GROUP BY ZGUID)
            SELECT CASE WHEN blank THEN 'missing' ELSE 'present' END, SUM(n) FROM ids GROUP BY 1
            UNION ALL
            SELECT 'repeated', COALESCE(SUM(n), 0) FROM ids WHERE NOT blank AND n > 1""",
        "present", "missing", "repeated",
    )  # fmt: skip
    # A Core Data date is seconds since 2001-01-01 UTC.
    tomorrow = ((date.today() - date(2001, 1, 1)).days + 1) * 86400
    sections["txn_date"] = lambda: _tally(
        conn,
        f"""SELECT CASE WHEN ZENTEREDDATE IS NULL THEN 'none'
                        WHEN {_number("ZENTEREDDATE")} IS NULL THEN 'other'
                        WHEN ZENTEREDDATE < {tomorrow} THEN 'up_to_today'
                        ELSE 'after_today' END, COUNT(*)
            FROM {read_txn} GROUP BY 1""",
        "none", "up_to_today", "after_today",
    )  # fmt: skip
    sections["txn_posted"] = lambda: _tally(
        conn,
        f"""SELECT CASE WHEN ZFITRANSACTION IS NULL THEN 'own' ELSE 'bank' END,
                   {_dated("ZPOSTEDDATE")}, COUNT(*)
            FROM {read_txn} GROUP BY 1, 2
            UNION ALL
            SELECT 'record', {_dated("r.ZPOSTEDDATE")}, COUNT(*) FROM ZFITRANSACTION r
            WHERE COALESCE(r.ZDELETIONCOUNT, 0) = 0
              AND r.Z_PK IN (SELECT ZFITRANSACTION FROM {read_txn})
            GROUP BY 1, 2""",
        "bank:dated", "bank:undated", "own:dated", "own:undated", "record:dated", "record:undated",
    )  # fmt: skip
    sections["cleared_mark"] = lambda: _tally(
        conn, f"SELECT ZRECONCILESTATUS, COUNT(*) FROM {read_txn} GROUP BY 1"
    )
    balance = "ZONLINEBANKINGLEDGERBALANCE"
    sections["bank_balance"] = lambda: _tally(
        conn,
        f"""SELECT {_label("ZTYPENAME")},
                   CASE WHEN {balance}AMOUNT IS NULL THEN 'none'
                        WHEN {_number(f"{balance}AMOUNT")} IS NULL THEN 'other'
                        WHEN {balance}AMOUNT < 0 THEN 'negative'
                        WHEN {balance}AMOUNT > 0 THEN 'positive' ELSE 'zero' END,
                   {_dated(f"{balance}DATE")}, COUNT(*)
            FROM {live_acct} GROUP BY 1, 2, 3""",
        "negative", "zero", "positive", "none", "dated", "undated",
        by_type=True,
    )  # fmt: skip

    # Each live account's newest statement, and how many it has. NULL sorts last.
    newest = f"""newest AS (SELECT * FROM (
            SELECT s.*, COUNT(*) OVER (PARTITION BY s.ZACCOUNT) AS n,
                   ROW_NUMBER() OVER (PARTITION BY s.ZACCOUNT
                                      ORDER BY {_number("s.ZDATEASOF")} DESC, s.Z_PK DESC) AS place
            FROM ZFISTATEMENT s
            WHERE COALESCE(s.ZDELETIONCOUNT, 0) = 0
              AND s.ZACCOUNT IN {acct_pks}
        ) WHERE place = 1)"""
    sections["broker_statement"] = lambda: _tally(
        conn,
        f"""WITH {newest}
            SELECT {_label("a.ZTYPENAME")},
                   CASE WHEN s.n IS NULL THEN 'none' WHEN s.n = 1 THEN 'one' ELSE 'several' END,
                   {_dated("s.ZDATEASOF")}, COUNT(*)
            FROM ZACCOUNT a LEFT JOIN newest s ON s.ZACCOUNT = a.Z_PK
            WHERE COALESCE(a.ZDELETIONCOUNT, 0) = 0 GROUP BY 1, 2, 3""",
        "none", "one", "several", "dated", "undated",
        by_type=True,
    )  # fmt: skip
    positions = """newest s JOIN ZFIPOSITION p
            ON p.ZFISTATEMENT = s.Z_PK AND COALESCE(p.ZDELETIONCOUNT, 0) = 0"""
    # Units of 0 are none, as in placeholders.
    sections["broker_shares"] = lambda: _tally(
        conn,
        f"""WITH {newest}
            SELECT CASE WHEN COALESCE(p.ZUNITS, 0) = 0 THEN 'without_units'
                        WHEN {_number("p.ZUNITS")} IS NULL THEN 'other'
                        ELSE 'with_units' END, COUNT(*)
            FROM {positions} GROUP BY 1
            UNION ALL
            SELECT 'accounts', COUNT(DISTINCT s.ZACCOUNT) FROM {positions}
            WHERE {_number("p.ZUNITS")} <> 0""",
        "with_units", "without_units", "accounts",
    )  # fmt: skip
    some_cash = f"{_number('s.ZAVAILCASH')} <> 0"
    market_value = _number("p.ZMARKETVALUE")
    sections["broker_cash"] = lambda: _tally(
        conn,
        f"""WITH {newest}
            SELECT CASE WHEN s.ZAVAILCASH IS NULL THEN 'none' WHEN {some_cash} THEN 'some'
                        WHEN s.ZAVAILCASH = 0 THEN 'zero' ELSE 'other' END, COUNT(*)
            FROM newest s GROUP BY 1
            UNION ALL
            SELECT 'same_as_a_position', COUNT(DISTINCT s.ZACCOUNT) FROM {positions}
            WHERE {some_cash} AND ABS({market_value} - s.ZAVAILCASH) <= 0.005
            UNION ALL
            SELECT 'no_value_to_compare', COUNT(*) FROM {positions}
            WHERE {some_cash} AND {market_value} IS NULL""",
        "none", "zero", "some", "same_as_a_position", "no_value_to_compare",
    )  # fmt: skip

    sections["placeholder_accounts"] = lambda: _tally(
        conn,
        f"""SELECT 'count', COUNT(DISTINCT ZACCOUNT) FROM {placeholder}
            AND ZACCOUNT IN {acct_pks}""",
        "count",
    )
    sections["split_transfers"] = lambda: _tally(
        conn,
        f"""SELECT CASE WHEN lines = 1 THEN 'one_line'
                        WHEN transfers = 1 THEN 'several_lines_one_transfer'
                        ELSE 'several_lines_several_transfers' END, COUNT(*)
            FROM (SELECT COUNT(*) AS lines, COUNT(e.ZTRANSFER) AS transfers
                  FROM ZCASHFLOWTRANSACTIONENTRY e
                  WHERE COALESCE(e.ZDELETIONCOUNT, 0) = 0
                    AND e.Z_ENT = (SELECT k.Z_ENT FROM Z_PRIMARYKEY k
                                   WHERE k.Z_NAME = 'CashFlowTransactionEntry')
                    AND e.ZPARENT IN (SELECT Z_PK FROM {read_txn} AND ZTYPE = 1)
                  GROUP BY e.ZPARENT)
            WHERE transfers > 0 GROUP BY 1""",
        "one_line", "several_lines_one_transfer", "several_lines_several_transfers",
    )  # fmt: skip
    sections["account_marks"] = lambda: _tally(
        conn,
        f"""SELECT ZACTIVE, ZCLOSED, ZUSEDINREPORTS, ZUSEDINAUTOUPDATES, COUNT(*)
            FROM {live_acct} GROUP BY 1, 2, 3, 4""",
        form="active={} closed={} reports={} updates={}",
    )
    sections["account_yes_no"] = lambda: _account_yes_no(conn, live_acct)

    result: dict[str, dict[str, int]] = {}
    for name, run in sections.items():
        try:
            result[name] = run()
        except sqlite3.OperationalError:
            result[name] = {"unavailable": 1}  # never keep the error text
    return result


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 1:
        print("Usage: quicken_survey.py <bundle>", file=sys.stderr)
        return 2
    try:
        source = Path(args[0]) / "data"
        if not source.is_file():
            # Never echo the path: it can contain a name.
            print(_MISSING, file=sys.stderr)
            return 2
        with tempfile.TemporaryDirectory() as tmp:
            copy = Path(tmp) / "data"
            for suffix in ("", "-wal", "-shm"):
                part = Path(f"{source}{suffix}")
                if part.is_file():
                    shutil.copyfile(part, Path(f"{copy}{suffix}"))
            sizes = {p.name: p.stat().st_size for p in Path(tmp).iterdir()}
            with copy.open("rb") as fh:
                magic = fh.read(16)
            if magic != _MAGIC:
                print(_LOCKED, file=sys.stderr)
                return 1
            conn = sqlite3.connect(f"file:{copy}?mode=ro", uri=True)
            try:
                result = survey(conn)
            finally:
                conn.close()
        # Whole megabytes, rounded up.
        result["file_mb"] = {n: -(-sizes.get(n, 0) // 1_000_000) for n in ("data", "data-wal")}
        text = json.dumps(result, indent=2, sort_keys=True)
    except NotQuickenFileError:
        print(_NOT_QUICKEN, file=sys.stderr)
        return 1
    except Exception:  # its message can quote a path or a stored value, so print none of it
        print(_UNREADABLE, file=sys.stderr)
        return 1
    print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
