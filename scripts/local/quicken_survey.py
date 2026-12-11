"""Count-only survey of a Quicken for Mac data file.

Prints counts keyed by codes or labels (transaction types, cost-basis codes, account type
labels, and so on) and nothing else: never a name, GUID, amount, date, ticker or account
number. The output is meant to be pasted into a session transcript, so it must not reveal
anything about the household whose file it reads.

Run it on a copy only: ``uv run python scripts/local/quicken_survey.py <name>.quicken``.
It copies ``data`` (and ``data-wal``, ``data-shm`` when present) into a temporary directory
outside the repo and opens the copy read-only. Standard library only.
"""

import json
import re
import shutil
import sqlite3
import sys
import tempfile
from collections.abc import Sequence
from pathlib import Path

_MAGIC = b"SQLite format 3\x00"
_LOCKED = "Quicken's file is locked while Quicken is closed. Open Quicken, then read again."
_MISSING = "No Quicken data file at the given path."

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


def survey(conn: sqlite3.Connection) -> dict[str, dict[str, int]]:
    """Return counts keyed by code or label, section by section. No identifying values."""
    ents = _entity_numbers(conn)
    txn_ents = [ents[n] for n in ("CashFlowTransaction", "InvestmentTransaction") if n in ents]
    in_ents = ", ".join(str(int(e)) for e in txn_ents) or "NULL"
    # Live regular transactions: the only ones the import will read.
    txn = f"ZTRANSACTION WHERE {_LIVE} AND Z_ENT IN ({in_ents}) AND ZACCOUNT IS NOT NULL"
    live_txn = f"{_LIVE} AND Z_ENT IN ({in_ents}) AND ZACCOUNT IS NOT NULL"

    result: dict[str, dict[str, int]] = {}
    result["ztype"] = _by_label(conn, f"SELECT {_label('ZTYPE')}, COUNT(*) FROM {txn} GROUP BY 1")
    result["entity"] = _entity_counts(conn)
    result["account_type"] = _by_label(
        conn,
        f"SELECT {_label('ZTYPENAME')}, COUNT(*) FROM ZACCOUNT WHERE {_LIVE} GROUP BY 1",
    )
    for kind in _COST_BASIS_KINDS:
        col = f"ZCOSTBASISALGORITHM{kind}"
        result[f"cb_account_{kind.lower()}"] = _by_label(
            conn, f"SELECT {_label(col)}, COUNT(*) FROM ZACCOUNT WHERE {_LIVE} GROUP BY 1"
        )
    col = "ZCOSTBASISALGORITHM"
    result["cb_position"] = _by_label(
        conn, f"SELECT {_label(col)}, COUNT(*) FROM ZPOSITION WHERE {_LIVE} GROUP BY 1"
    )
    result["cb_security"] = _by_label(
        conn, f"SELECT {_label(col)}, COUNT(*) FROM ZSECURITY WHERE {_LIVE} GROUP BY 1"
    )
    result["cb_transaction"] = _by_label(
        conn, f"SELECT {_label(col)}, COUNT(*) FROM {txn} GROUP BY 1"
    )
    result["security_type"] = _by_label(
        conn, f"SELECT {_label('ZTYPE')}, COUNT(*) FROM ZSECURITY WHERE {_LIVE} GROUP BY 1"
    )
    result["security_id_type"] = _by_label(
        conn,
        f"SELECT {_label('ZUNIQUEIDTYPE')}, COUNT(*) FROM ZSECURITYID WHERE {_LIVE} GROUP BY 1",
    )
    for column in ("ZAMOUNT", "ZUNITS", "ZCOSTBASIS"):
        result[f"storage_{column.lower()}"] = _by_label(
            conn, f"SELECT typeof({column}), COUNT(*) FROM {txn} GROUP BY 1"
        )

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
    result["sells"] = sells

    result["lot_assignment_cross_account"] = _count(
        conn,
        """SELECT COUNT(*) FROM ZLOTASSIGNMENT la
            JOIN ZTRANSACTION s ON s.Z_PK = la.ZSOURCETRANSACTION
            JOIN ZTRANSACTION d ON d.Z_PK = la.ZDESTINATIONTRANSACTION
            WHERE COALESCE(la.ZDELETIONCOUNT, 0) = 0
              AND s.ZACCOUNT IS NOT NULL AND d.ZACCOUNT IS NOT NULL
              AND s.ZACCOUNT <> d.ZACCOUNT""",
    )
    result["shares_moves_with_target"] = _count(
        conn,
        f"""SELECT COUNT(*) FROM {txn} AND ZTYPE IN (2, 17)
            AND (ZTARGETACCOUNT IS NOT NULL OR ZSENDACCOUNT IS NOT NULL)""",
    )
    result["placeholders"] = _count(
        conn,
        f"""SELECT COUNT(*) FROM {txn} AND ZNOTE LIKE '%laceholder%'
            AND COALESCE(ZUNITS, 0) <> 0""",
    )
    result["cash_transfer_lines"] = _count(
        conn,
        """SELECT COUNT(*) FROM ZCASHFLOWTRANSACTIONENTRY e
            JOIN ZTRANSACTION p ON p.Z_PK = e.ZPARENT
            WHERE COALESCE(e.ZDELETIONCOUNT, 0) = 0 AND COALESCE(p.ZDELETIONCOUNT, 0) = 0
              AND e.ZTRANSFER IS NOT NULL""",
    )
    result["account_numbers_present"] = _count(
        conn,
        f"""SELECT COUNT(*) FROM ZACCOUNT WHERE {_LIVE}
            AND COALESCE(ZONLINEBANKINGACCOUNTNUMBER, '') <> ''""",
    )
    result["positions_without_lots"] = _count(
        conn,
        """SELECT COUNT(*) FROM ZPOSITION p WHERE COALESCE(p.ZDELETIONCOUNT, 0) = 0
            AND EXISTS (SELECT 1 FROM ZTRANSACTION t
                        WHERE t.ZPOSITION = p.Z_PK AND COALESCE(t.ZDELETIONCOUNT, 0) = 0)
            AND NOT EXISTS (SELECT 1 FROM ZLOT l
                            WHERE l.ZPOSITION = p.Z_PK AND COALESCE(l.ZDELETIONCOUNT, 0) = 0)""",
    )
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
        for suffix in ("", "-wal", "-shm"):
            part = Path(f"{source}{suffix}")
            if part.is_file():
                shutil.copyfile(part, Path(f"{copy}{suffix}"))
        with copy.open("rb") as fh:
            if fh.read(16) != _MAGIC:
                print(_LOCKED, file=sys.stderr)
                return 1
        conn = sqlite3.connect(f"file:{copy}?mode=ro", uri=True)
        try:
            result = survey(conn)
        finally:
            conn.close()
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
