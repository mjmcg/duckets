"""Count-only survey of a Quicken for Mac data file.

Prints counts keyed by codes or labels (transaction types, cost-basis codes, account type
labels, and so on) and nothing else: never a name, GUID, amount, date, ticker or account
number. The output is meant to be pasted into a session transcript, so it must not reveal
anything about the household whose file it reads.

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
from pathlib import Path

_MAGIC = b"SQLite format 3\x00"
_LOCKED = "Quicken's file is locked while Quicken is closed. Open Quicken, then read again."
_MISSING = "No Quicken data file at the given path."
_NOT_QUICKEN = "This file doesn't look like a Quicken data file."
_UNREADABLE = "Could not read the Quicken file."

_LIVE = "COALESCE(ZDELETIONCOUNT, 0) = 0"
_COST_BASIS_KINDS = ("STOCK", "MUTUALFUND", "ETF", "DEBT", "OPTION", "OTHER", "COMMODITY", "CRYPTO")
_IDENT = re.compile(r"[A-Za-z0-9_]+")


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
    sections["placeholders"] = lambda: _count(
        conn,
        f"""SELECT COUNT(*) FROM {txn} AND ZNOTE LIKE '%laceholder%'
            AND COALESCE(ZUNITS, 0) <> 0""",
    )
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
    source = Path(args[0]) / "data"
    if not source.is_file():
        # Never echo the path: it can contain a name.
        print(_MISSING, file=sys.stderr)
        return 2
    with tempfile.TemporaryDirectory() as tmp:
        copy = Path(tmp) / "data"
        try:
            for suffix in ("", "-wal", "-shm"):
                part = Path(f"{source}{suffix}")
                if part.is_file():
                    shutil.copyfile(part, Path(f"{copy}{suffix}"))
            with copy.open("rb") as fh:
                magic = fh.read(16)
        except OSError:
            print(_UNREADABLE, file=sys.stderr)
            return 1
        if magic != _MAGIC:
            print(_LOCKED, file=sys.stderr)
            return 1
        try:
            conn = sqlite3.connect(f"file:{copy}?mode=ro", uri=True)
            try:
                result = survey(conn)
            finally:
                conn.close()
        except NotQuickenFileError:
            print(_NOT_QUICKEN, file=sys.stderr)
            return 1
        except sqlite3.DatabaseError:
            print(_UNREADABLE, file=sys.stderr)
            return 1
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
