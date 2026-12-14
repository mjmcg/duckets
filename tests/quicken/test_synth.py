"""Tests for the synthetic Quicken bundle builder."""

import sqlite3
from datetime import date
from pathlib import Path

import pytest

from tests.quicken.synth import (
    SAccount,
    SLot,
    SPosition,
    SQuote,
    SSecurity,
    STxn,
    SynthQuicken,
    build_quicken,
    write_encrypted_stub,
)


def _spec() -> SynthQuicken:
    return SynthQuicken(
        accounts=(SAccount("a1", "Brokerage", institution="Bank"),),
        securities=(SSecurity("s1", "Acme", ticker="ACM", ids=(("CUSIP", "123456789"),)),),
        quotes=(SQuote("s1", date(2024, 1, 2), 10.5),),
        positions=(SPosition("p1", "a1", "s1"),),
        transactions=(
            STxn("t1", "a1", 2, date(2024, 1, 2), amount=-105.0, units=10.0, position="p1"),
        ),
        lots=(SLot("l1", "p1", date(2024, 1, 2), 10.0, 105.0, 10.0, 105.0),),
    )


def _rows(bundle: Path, sql: str) -> list[tuple]:
    con = sqlite3.connect(bundle / "data")
    try:
        return con.execute(sql).fetchall()
    finally:
        con.close()


def test_build_round_trips(tmp_path: Path) -> None:
    bundle = build_quicken(tmp_path, _spec())
    assert bundle == tmp_path / "Test.quicken"
    for table, count in [
        ("ZACCOUNT", 1),
        ("ZSECURITY", 1),
        ("ZSECURITYID", 1),
        ("ZSECURITYQUOTE", 1),
        ("ZPOSITION", 1),
        ("ZTRANSACTION", 1),
        ("ZCASHFLOWTRANSACTIONENTRY", 1),
        ("ZLOT", 1),
    ]:
        assert _rows(bundle, f"select count(*) from {table}") == [(count,)], table
    ((ent,),) = _rows(bundle, "select Z_ENT from ZTRANSACTION")
    assert _rows(bundle, f"select Z_NAME, Z_SUPER from Z_PRIMARYKEY where Z_ENT = {ent}") == [
        (
            "InvestmentTransaction",
            _rows(bundle, "select Z_ENT from Z_PRIMARYKEY where Z_NAME='Transaction'")[0][0],
        )
    ]
    assert ent >= 101
    # Core Data seconds: 2024-01-02 noon UTC
    assert _rows(bundle, "select ZENTEREDDATE from ZTRANSACTION") == [
        ((date(2024, 1, 2) - date(2001, 1, 1)).days * 86400 + 43200,)
    ]
    assert _rows(bundle, "select ZACCOUNT, ZPOSITION from ZTRANSACTION") == [(1, 1)]


def test_deleted_rows_are_tombstones(tmp_path: Path) -> None:
    spec = SynthQuicken(
        accounts=(SAccount("a1", "Brokerage"),),
        securities=(SSecurity("s1", "Acme"),),
        positions=(SPosition("p1", "a1", "s1"),),
        transactions=(
            STxn("t1", "a1", 2, date(2024, 1, 2), position="p1"),
            STxn("t2", "a1", 2, date(2024, 1, 3), position="p1", deleted=True),
        ),
    )
    bundle = build_quicken(tmp_path, spec)
    rows = _rows(
        bundle, "select ZGUID, ZDELETIONCOUNT, ZACCOUNT, ZPOSITION from ZTRANSACTION order by Z_PK"
    )
    assert rows == [("t1", 0, 1, 1), ("t2", 1, None, None)]


def test_stub_is_not_sqlite(tmp_path: Path) -> None:
    bundle = build_quicken(tmp_path, SynthQuicken())
    write_encrypted_stub(bundle)
    data = (bundle / "data").read_bytes()
    assert len(data) == 24576
    assert data[:16] != b"SQLite format 3\x00"


def test_scheduled_uses_smart_entity(tmp_path: Path) -> None:
    spec = SynthQuicken(
        accounts=(SAccount("a1", "Checking", type_name="CHECKING"),),
        transactions=(
            STxn("t1", "a1", 1, date(2024, 1, 2)),
            STxn("t2", "a1", 1, date(2024, 2, 2), scheduled=True),
        ),
    )
    bundle = build_quicken(tmp_path, spec)
    names = _rows(
        bundle,
        (
            "select t.ZGUID, p.Z_NAME from ZTRANSACTION t "
            "join Z_PRIMARYKEY p on p.Z_ENT = t.Z_ENT order by t.Z_PK"
        ),
    )
    assert names == [("t1", "CashFlowTransaction"), ("t2", "SmartCashFlowTransaction")]


def test_institution_is_shared_and_transfer_is_text(tmp_path: Path) -> None:
    spec = SynthQuicken(
        accounts=(
            SAccount("a1", "One", institution="Bank"),
            SAccount("a2", "Two", institution="Bank"),
        ),
        transactions=(
            STxn("t1", "a1", 1, date(2024, 1, 2), amount=-5.0, transfer="t2"),
            STxn("t2", "a2", 1, date(2024, 1, 2), amount=5.0, transfer="t1"),
        ),
    )
    bundle = build_quicken(tmp_path, spec)
    assert _rows(bundle, "select ZNAME from ZFINANCIALINSTITUTION") == [("Bank",)]
    assert _rows(bundle, "select count(distinct ZFINANCIALINSTITUTION) from ZACCOUNT") == [(1,)]
    assert _rows(
        bundle,
        (
            "select ZPARENT, ZAMOUNT, ZSEQUENCENUMBER, ZTRANSFER, typeof(ZTRANSFER) "
            "from ZCASHFLOWTRANSACTIONENTRY order by Z_PK"
        ),
    ) == [
        (1, -5.0, 0, "500002", "text"),
        (2, 5.0, 0, "500001", "text"),
    ]


def test_transfer_names_counterpart_line_quickenid(tmp_path: Path) -> None:
    spec = SynthQuicken(
        accounts=(SAccount("a1", "One"), SAccount("a2", "Two")),
        transactions=(
            STxn("t1", "a1", 1, date(2024, 1, 2), amount=-5.0, transfer="t2"),
            STxn("t2", "a2", 1, date(2024, 1, 2), amount=5.0, transfer="t1"),
        ),
    )
    bundle = build_quicken(tmp_path, spec)
    rows = _rows(
        bundle,
        "select e.ZTRANSFER = cast(o.ZQUICKENID as text), "
        "(select count(*) from ZTRANSACTION t where cast(t.ZQUICKENID as text) = e.ZTRANSFER), "
        "e.ZQUICKENID != o.ZQUICKENID "
        "from ZCASHFLOWTRANSACTIONENTRY e join ZCASHFLOWTRANSACTIONENTRY o on o.Z_PK != e.Z_PK",
    )
    assert rows == [(1, 0, 1), (1, 0, 1)]


def test_tag_join_table_uses_synthetic_entity_numbers(tmp_path: Path) -> None:
    bundle = build_quicken(tmp_path, SynthQuicken())
    entities = dict(_rows(bundle, "SELECT Z_NAME, Z_ENT FROM Z_PRIMARYKEY"))
    assert {"CashFlowTransactionEntry", "UserTag", "UserPayee"} <= entities.keys()
    entry, tag = entities["CashFlowTransactionEntry"], entities["UserTag"]
    assert entry != 15
    columns = _rows(bundle, f'PRAGMA table_info("Z_{entry}USERTAGS")')
    assert {column[1] for column in columns} == {
        f"Z_{entry}CASHFLOWTRANSACTIONENTRIES",
        f"Z_{tag}USERTAGS",
    }


def test_unknown_transfer_raises_value_error(tmp_path: Path) -> None:
    spec = SynthQuicken(
        accounts=(SAccount("a1", "One"),),
        transactions=(STxn("t1", "a1", 1, date(2024, 1, 2), transfer="secret-guid"),),
    )
    with pytest.raises(ValueError, match="transfer") as exc:
        build_quicken(tmp_path, spec)
    assert "secret-guid" not in str(exc.value)
