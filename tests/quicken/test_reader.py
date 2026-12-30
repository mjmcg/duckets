"""Exercise the Quicken reader with synthetic bundles only."""

import sqlite3
import traceback
from contextlib import closing
from datetime import date
from decimal import Decimal
from os import stat_result
from pathlib import Path

import pytest

from tests.quicken import synth
from tests.quicken.synth import (
    SAccount,
    SLot,
    SLotAssignment,
    SPosition,
    SQuote,
    SSecurity,
    SSplit,
    STxn,
    SynthQuicken,
    build_quicken,
    write_encrypted_stub,
)


def test_qdec_rounds_float_noise() -> None:
    from duckets.importers.quicken.reader import qdec

    assert qdec(9.999999999999) == Decimal("10")
    assert qdec(0.1 + 0.2) == Decimal("0.3")
    assert qdec(None) is None
    assert qdec(1234.56) == Decimal("1234.56")
    assert qdec(5) == Decimal("5")
    assert qdec("2.50") == Decimal("2.5")
    assert str(qdec(10.0)) == "10"
    assert str(qdec(1500.0)) == "1500"
    assert format(qdec(1e-9), "f") == "0.000000001"
    assert str(qdec("-0.0000000005")) == "0"
    assert qdec("0.0000000015") == Decimal("0.000000002")
    assert qdec("123456789012345678901234567890.5") == Decimal("123456789012345678901234567890.5")


def test_qdec_uses_float_repr_for_half_even_tie() -> None:
    from duckets.importers.quicken.reader import qdec

    assert qdec(2.5e-9) == Decimal("0.000000002")


def test_qdec_returns_plain_decimal() -> None:
    from duckets.importers.quicken.reader import qdec

    result = qdec(1e-9)
    assert type(result) is Decimal


@pytest.mark.parametrize("value", [float("nan"), float("inf"), -float("inf")])
def test_qdec_rejects_nonfinite_float(value: float) -> None:
    from duckets.importers.quicken.reader import QuickenError, qdec

    with pytest.raises(QuickenError) as error:
        qdec(value)
    assert str(error.value) == "Could not read the Quicken file."


def test_qdate_is_the_utc_date() -> None:
    from duckets.importers.quicken.reader import qdate

    assert qdate(0) == date(2001, 1, 1)
    assert qdate(86399) == date(2001, 1, 1)
    assert qdate(86400) == date(2001, 1, 2)
    assert qdate(86399.9999999) == date(2001, 1, 1)
    assert qdate(-0.25) == date(2000, 12, 31)
    assert qdate(None) is None


def test_encrypted_stub_is_refused(tmp_path: Path) -> None:
    from duckets.importers.quicken.reader import QuickenEncrypted, snapshot_copy

    bundle = build_quicken(tmp_path, SynthQuicken())
    write_encrypted_stub(bundle)
    with pytest.raises(QuickenEncrypted) as error:
        snapshot_copy(bundle, tmp_path / "copy")
    assert str(error.value) == (
        "Quicken's file is locked while Quicken is closed. Open Quicken, then read again."
    )


def test_wal_is_copied(tmp_path: Path) -> None:
    from duckets.importers.quicken.reader import snapshot_copy

    bundle = build_quicken(tmp_path, SynthQuicken())
    (bundle / "data-wal").write_bytes(b"wal")
    (bundle / "data-shm").write_bytes(b"shm")
    dest = tmp_path / "copy"
    assert snapshot_copy(bundle, dest) == dest / "data"
    assert (dest / "data-wal").read_bytes() == b"wal"
    assert (dest / "data-shm").read_bytes() == b"shm"


def test_missing_bundle(tmp_path: Path) -> None:
    from duckets.importers.quicken.reader import QuickenNotFound, snapshot_copy

    bundle = build_quicken(tmp_path, SynthQuicken())
    path = bundle / "data"
    path.unlink()
    with pytest.raises(QuickenNotFound) as error:
        snapshot_copy(bundle, tmp_path / "copy")
    assert str(path) in str(error.value)


def test_not_a_quicken_file(tmp_path: Path) -> None:
    from duckets.importers.quicken.reader import (
        QuickenError,
        open_readonly,
        read_quicken,
        snapshot_copy,
    )

    bundle = build_quicken(tmp_path, SynthQuicken())
    (bundle / "data").unlink()
    with closing(sqlite3.connect(bundle / "data")) as conn:
        conn.execute("VACUUM")
    with (
        closing(open_readonly(snapshot_copy(bundle, tmp_path / "copy"))) as conn,
        pytest.raises(QuickenError) as error,
    ):
        read_quicken(conn)
    assert str(error.value) == "This isn't a Quicken file."


def test_missing_entity_is_not_a_quicken_file(tmp_path: Path) -> None:
    from duckets.importers.quicken.reader import QuickenError, read_quicken

    bundle = build_quicken(tmp_path, SynthQuicken())
    with closing(sqlite3.connect(bundle / "data")) as conn:
        conn.execute("DELETE FROM Z_PRIMARYKEY WHERE Z_NAME = 'LotAssignment'")
        with pytest.raises(QuickenError) as error:
            read_quicken(conn)

    assert str(error.value) == "This isn't a Quicken file."
    assert error.value.__cause__ is error.value.__context__ is None


@pytest.mark.parametrize(
    ("failure", "message"),
    [
        pytest.param("copy-permission", "Could not read the Quicken file.", id="copy-permission"),
        pytest.param("stat-permission", "Could not read the Quicken file.", id="stat-permission"),
        pytest.param(
            "disappeared-copy-source",
            "Quicken's file changed while it was being copied. Read again.",
            id="disappeared-copy-source",
        ),
    ],
)
def test_errors_carry_no_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str, message: str
) -> None:
    import shutil

    from duckets.importers.quicken.reader import QuickenError, snapshot_copy

    bundle = build_quicken(tmp_path, SynthQuicken(), name="Private Bundle")
    original = bundle / "data"
    if failure == "stat-permission":
        stat = Path.stat

        def stat_denied(path: Path, **kwargs: bool) -> stat_result:
            if path == original:
                raise PermissionError(f"Denied: {path}")
            return stat(path, **kwargs)

        monkeypatch.setattr(Path, "stat", stat_denied)
    else:

        def copy_failed(source: Path, target: Path) -> str:
            if failure == "disappeared-copy-source":
                raise FileNotFoundError(f"Disappeared: {source}")
            raise PermissionError(f"Denied: {source}")

        monkeypatch.setattr(shutil, "copyfile", copy_failed)

    with pytest.raises(QuickenError) as error:
        snapshot_copy(bundle, tmp_path / "copy")

    assert str(error.value) == message
    assert str(bundle) not in "".join(traceback.format_exception(error.value))
    assert error.value.__cause__ is error.value.__context__ is None


def test_original_not_modified(tmp_path: Path) -> None:
    from duckets.importers.quicken.reader import open_readonly, read_quicken, snapshot_copy

    bundle = build_quicken(tmp_path, SynthQuicken(accounts=(SAccount("a1", "Checking"),)))
    original = bundle / "data"
    before = (original.read_bytes(), original.stat().st_mtime_ns)
    copy = snapshot_copy(bundle, tmp_path / "copy #?%")
    with closing(open_readonly(copy)) as conn:
        assert [account.guid for account in read_quicken(conn).accounts] == ["a1"]
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            conn.execute("DELETE FROM ZACCOUNT")
    assert (original.read_bytes(), original.stat().st_mtime_ns) == before


def test_reads_live_rows_only(tmp_path: Path) -> None:
    from duckets.importers.quicken.reader import read_quicken

    day = date(2024, 1, 2)
    bundle = build_quicken(
        tmp_path,
        SynthQuicken(
            accounts=(
                SAccount("a1", "Checking", institution="Old Bank"),
                SAccount("a2", "Old Account"),
                SAccount("wrong-entity", "Other Account"),
            ),
            securities=(
                SSecurity("s1", "Fund", ids=(("CUSIP", "OLD-ID"),)),
                SSecurity("s2", "Old Fund"),
            ),
            quotes=(SQuote("s1", day, 10.0), SQuote("s2", day, 20.0), SQuote("s1", day, 30.0)),
            splits=(
                SSplit("s1", day, 2.0, 1.0),
                SSplit("s2", day, 2.0, 1.0),
                SSplit("s1", day, 3.0, 1.0),
            ),
            positions=(
                SPosition("p1", "a1", "s1"),
                SPosition("p2", "a1", "s2"),
                SPosition("p3", "a2", "s1"),
                SPosition("p4", "a1", "s1"),
            ),
            transactions=(
                STxn("buy", "a1", 2, day, position="p1"),
                STxn("sell", "a1", 3, day, position="p1"),
                STxn("deleted", "a1", 2, day, position="p1"),
                STxn("scheduled", "a1", 1, day, scheduled=True),
                STxn("orphan", "a1", 1, day),
                STxn("dead-account", "a2", 1, day),
                STxn("to-deleted", "a1", 1, day, transfer="deleted"),
                STxn("to-scheduled", "a1", 1, day, transfer="scheduled"),
                STxn("to-orphan", "a1", 1, day, transfer="orphan"),
                STxn("to-dead-account", "a1", 1, day, transfer="dead-account"),
                STxn("deleted-entry", "a1", 1, day),
                STxn("to-deleted-entry", "a1", 1, day, transfer="deleted-entry"),
            ),
            lots=(
                SLot("l1", "p1", day, 2.0, 20.0, 1.0, 10.0),
                SLot("l2", "p2", day, 2.0, 40.0, 2.0, 40.0),
                SLot("l3", "p3", day, 2.0, 20.0, 2.0, 20.0),
                SLot("l4", "p1", day, 2.0, 20.0, 2.0, 20.0),
            ),
            lot_assignments=(
                SLotAssignment("good", "buy", "sell", 1.0),
                SLotAssignment("deleted-source", "deleted", "sell", 1.0),
                SLotAssignment("scheduled-dest", "buy", "scheduled", 1.0),
                SLotAssignment("orphan-source", "orphan", "sell", 1.0),
                SLotAssignment("dead-account-dest", "buy", "dead-account", 1.0),
                SLotAssignment("deleted-assignment", "buy", "sell", 2.0),
            ),
        ),
    )
    with closing(sqlite3.connect(bundle / "data")) as conn:
        with conn:
            conn.executescript(
                """
                UPDATE ZTRANSACTION SET ZACCOUNT = NULL WHERE ZGUID = 'orphan';
                UPDATE ZTRANSACTION SET ZDELETIONCOUNT = 1 WHERE ZGUID = 'deleted';
                UPDATE ZACCOUNT SET ZDELETIONCOUNT = 1 WHERE ZGUID = 'a2';
                UPDATE ZACCOUNT SET Z_ENT = (SELECT Z_ENT FROM Z_PRIMARYKEY WHERE Z_NAME = 'Lot')
                    WHERE ZGUID = 'wrong-entity';
                UPDATE ZFINANCIALINSTITUTION SET ZDELETIONCOUNT = 1;
                UPDATE ZSECURITY SET ZDELETIONCOUNT = 1 WHERE ZGUID = 's2';
                UPDATE ZSECURITYID SET ZDELETIONCOUNT = 1;
                UPDATE ZSECURITYQUOTE SET ZDELETIONCOUNT = 1 WHERE ZCLOSINGPRICE = 30;
                UPDATE ZSECURITYSPLIT SET ZDELETIONCOUNT = 1 WHERE ZNUMERATOR = 3;
                UPDATE ZPOSITION SET ZDELETIONCOUNT = 1 WHERE ZGUID = 'p4';
                UPDATE ZLOT SET ZDELETIONCOUNT = 1 WHERE ZGUID = 'l4';
                UPDATE ZLOTASSIGNMENT SET ZDELETIONCOUNT = 1 WHERE ZGUID = 'deleted-assignment';
                UPDATE ZCASHFLOWTRANSACTIONENTRY SET ZDELETIONCOUNT = 1
                    WHERE ZGUID = 'deleted-entry-entry';
                """
            )
        data = read_quicken(conn)

    assert [(a.guid, a.institution) for a in data.accounts] == [("a1", None)]
    assert [(s.guid, s.cusip) for s in data.securities] == [("s1", None)]
    assert [q.security_pk for q in data.quotes] == [1]
    assert [s.security_pk for s in data.splits] == [1]
    assert [p.guid for p in data.positions] == ["p1"]
    assert [lot.guid for lot in data.lots] == ["l1"]
    assert [(t.guid, t.transfer_partner_pk) for t in data.transactions] == [
        ("buy", None),
        ("sell", None),
        ("to-deleted", None),
        ("to-scheduled", None),
        ("to-orphan", None),
        ("to-dead-account", None),
        ("deleted-entry", None),
        ("to-deleted-entry", None),
    ]
    assert [assignment.guid for assignment in data.lot_assignments] == ["good"]


def test_entity_numbers_not_hardcoded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from duckets.importers.quicken.reader import entity_numbers, read_quicken

    day = date(2024, 1, 2)
    spec = SynthQuicken(
        accounts=(SAccount("a1", "Checking"),),
        transactions=(
            STxn("posted", "a1", 1, day),
            STxn("scheduled", "a1", 1, day, scheduled=True),
        ),
    )
    bundle = build_quicken(tmp_path, spec)
    with closing(sqlite3.connect(bundle / "data")) as conn:
        numbers = entity_numbers(conn)
        assert numbers == synth._ENT
        assert min(numbers.values()) == 101
        expected = read_quicken(conn)
    assert [t.guid for t in expected.transactions] == ["posted"]

    shifted = {name: number + 100 for name, number in synth._ENT.items()}
    monkeypatch.setattr(synth, "_ENT", shifted)
    bundle = build_quicken(tmp_path, spec, name="Shifted")
    with closing(sqlite3.connect(bundle / "data")) as conn:
        assert entity_numbers(conn) == shifted
        assert read_quicken(conn) == expected


def test_read_quicken_fields(tmp_path: Path) -> None:
    from duckets.importers.quicken.reader import (
        QAccount,
        QEntry,
        QLot,
        QLotAssignment,
        QPosition,
        QQuote,
        QSecurity,
        QSplit,
        QTransaction,
        QuickenData,
        open_readonly,
        read_quicken,
        snapshot_copy,
    )

    day = date(2024, 1, 2)
    later = date(2024, 2, 1)
    bundle = build_quicken(
        tmp_path,
        SynthQuicken(
            accounts=(
                SAccount(
                    "a1",
                    "Test Brokerage",
                    closed=True,
                    account_number="TEST-001",
                    institution="Test Bank",
                    cost_basis={"STOCK": 0, "MUTUALFUND": 1, "ETF": 2},
                ),
                SAccount("a2", "Checking", type_name="CHECKING", cost_basis={}),
            ),
            securities=(
                SSecurity(
                    "s1", "Fund", "fund", 4, 1, (("QCSSYMBOL", "fund-x"), ("CUSIP", "FAKE-CUSIP"))
                ),
            ),
            quotes=(SQuote("s1", day, 25.5),),
            splits=(
                SSplit("s1", later, 1.0, 1 / 3),
                SSplit("s1", day, 3.0, 1.0),
                SSplit("s1", date(2024, 3, 1), 1.0, 0.0),
            ),
            positions=(SPosition("p1", "a1", "s1", cost_basis=2),),
            transactions=(
                STxn("buy", "a1", 2, day, amount=-51.0, units=2.0, position="p1", commission=1.0),
                STxn(
                    "sell",
                    "a1",
                    3,
                    later,
                    amount=30.0,
                    units=-1.0,
                    position="p1",
                    cost_basis=25.5,
                    acquired=day,
                    note="Synthetic sale",
                    numerator=2.0,
                    denominator=3.0,
                ),
                STxn("out", "a2", 1, day, amount=-10.0, target_account="a1", transfer="in"),
                STxn("in", "a1", 1, day, amount=10.0, send_account="a2", transfer="out"),
                STxn("named-transfer", "a1", 1, day, amount=5.0, transfer="out"),
            ),
            lots=(SLot("l1", "p1", day, 2.0, 51.0, 1.0, 25.5),),
            lot_assignments=(SLotAssignment("la1", "buy", "sell", 1.0),),
        ),
    )
    with closing(sqlite3.connect(bundle / "data")) as conn, conn:
        # A later valid transfer must not replace the first live transfer line.
        conn.execute(
            """
            INSERT INTO ZCASHFLOWTRANSACTIONENTRY
                (Z_ENT, ZPARENT, ZSEQUENCENUMBER, ZTRANSFER)
            SELECT Z_ENT, ZPARENT, -1, 'Checking'
            FROM ZCASHFLOWTRANSACTIONENTRY WHERE ZGUID = 'named-transfer-entry'
            """
        )
        conn.execute(
            """
            INSERT INTO ZCASHFLOWTRANSACTIONENTRY
                (Z_ENT, ZDELETIONCOUNT, ZPARENT, ZSEQUENCENUMBER, ZTRANSFER)
            SELECT Z_ENT, 1, ZPARENT, -1, 'Checking'
            FROM ZCASHFLOWTRANSACTIONENTRY WHERE ZGUID = 'out-entry'
            """
        )
    with closing(open_readonly(snapshot_copy(bundle, tmp_path / "copy"))) as conn:
        data = read_quicken(conn)

    assert data == QuickenData(
        accounts=(
            QAccount(
                1,
                "a1",
                "Test Brokerage",
                "BROKERAGENORMAL",
                "USD",
                True,
                "TEST-001",
                "Test Bank",
                {"STOCK": 0, "MUTUALFUND": 1, "ETF": 2},
            ),
            QAccount(2, "a2", "Checking", "CHECKING", "USD", False, None, None, {}),
        ),
        securities=(QSecurity(1, "s1", "Fund", "fund", "fund-x", "FAKE-CUSIP", 4, 1),),
        quotes=(QQuote(1, day, Decimal("25.5")),),
        splits=(
            QSplit(1, day, Decimal("3")),
            QSplit(1, later, Decimal("3")),
            QSplit(1, date(2024, 3, 1), None),
        ),
        positions=(QPosition(1, "p1", 1, 1, 2),),
        transactions=(
            QTransaction(
                1,
                "buy",
                "investment",
                1,
                1,
                2,
                day,
                Decimal("-51"),
                Decimal("2"),
                None,
                Decimal("1"),
                None,
                None,
                None,
                None,
                None,
                None,
            ),
            QTransaction(
                2,
                "sell",
                "investment",
                1,
                1,
                3,
                later,
                Decimal("30"),
                Decimal("-1"),
                Decimal("25.5"),
                None,
                day,
                Decimal("0.666667"),
                "Synthetic sale",
                None,
                None,
                None,
            ),
            QTransaction(
                3,
                "out",
                "cashflow",
                2,
                None,
                1,
                day,
                Decimal("-10"),
                None,
                None,
                None,
                None,
                None,
                None,
                1,
                None,
                4,
            ),
            QTransaction(
                4,
                "in",
                "cashflow",
                1,
                None,
                1,
                day,
                Decimal("10"),
                None,
                None,
                None,
                None,
                None,
                None,
                None,
                2,
                3,
            ),
            QTransaction(
                5,
                "named-transfer",
                "cashflow",
                1,
                None,
                1,
                day,
                Decimal("5"),
                None,
                None,
                None,
                None,
                None,
                None,
                None,
                None,
                None,
            ),
        ),  # fmt: skip
        lots=(QLot(1, "l1", 1, day, Decimal("2"), Decimal("51"), Decimal("1"), Decimal("25.5")),),
        lot_assignments=(QLotAssignment("la1", 1, 2, Decimal("1")),),
        entries=(
            QEntry(1, 0, Decimal("-51"), None, False, ()),
            QEntry(2, 0, Decimal("30"), None, False, ()),
            QEntry(3, 0, Decimal("-10"), None, True, ()),
            QEntry(4, 0, Decimal("10"), None, True, ()),
            QEntry(5, -1, None, None, True, ()),
            QEntry(5, 0, Decimal("5"), None, True, ()),
        ),
    )
    assert data.accounts[0].closed is True
    assert data.accounts[1].closed is False


def test_reads_a_placeholders_target_date(tmp_path: Path) -> None:
    from duckets.importers.quicken.reader import read_quicken

    day, later = date(2024, 1, 2), date(2024, 2, 1)
    bundle = build_quicken(
        tmp_path,
        SynthQuicken(
            accounts=(SAccount("a1", "Test Brokerage"),),
            transactions=(
                STxn("placeholder", "a1", 17, day, units=-1, target_day=later),
                STxn("ordinary", "a1", 17, day, units=-1),
            ),
        ),
    )
    with closing(sqlite3.connect(bundle / "data")) as conn:
        assert [(t.guid, t.day, t.target_day) for t in read_quicken(conn).transactions] == [
            ("placeholder", day, later),
            ("ordinary", day, None),
        ]
        # A file without the column is refused, never read as if it had no such dates.
        conn.execute("ALTER TABLE ZTRANSACTION DROP COLUMN ZPLACEHOLDERTARGETDATE")
        with pytest.raises(sqlite3.OperationalError, match="ZPLACEHOLDERTARGETDATE"):
            read_quicken(conn)


def test_reprs_carry_no_household_data(tmp_path: Path) -> None:
    from duckets.importers.quicken.reader import read_quicken

    day = date(2024, 1, 2)
    spec = SynthQuicken(
        accounts=(
            SAccount(
                "guid-account",
                "Privacy Account",
                account_number="fake-number",
                institution="Privacy Bank",
                cost_basis={"STOCK": 42},
            ),
        ),
        securities=(
            SSecurity(
                "guid-security",
                "Privacy Fund",
                "fund",
                cost_basis=43,
                ids=(("QCSSYMBOL", "quote-fund"), ("CUSIP", "fake-cusip")),
            ),
        ),
        quotes=(SQuote("guid-security", day, 110.0),),
        splits=(SSplit("guid-security", day, 2.5, 1.0),),
        positions=(SPosition("guid-position", "guid-account", "guid-security", 44),),
        transactions=(
            STxn(
                "guid-buy",
                "guid-account",
                2,
                day,
                220.0,
                5.5,
                "guid-position",
                330.0,
                6.5,
                note="Privacy Note",
                numerator=3.5,
                denominator=1.0,
            ),
            STxn("guid-sell", "guid-account", 3, day, position="guid-position"),
        ),
        lots=(SLot("guid-lot", "guid-position", day, 7.5, 440.0, 8.5, 550.0),),
        lot_assignments=(SLotAssignment("guid-assignment", "guid-buy", "guid-sell", 9.5),),
    )
    bundle = build_quicken(tmp_path, spec)
    with closing(sqlite3.connect(bundle / "data")) as conn:
        rendered = repr(read_quicken(conn))

    private = (
        "guid-account", "guid-security", "guid-position", "guid-buy", "guid-sell",
        "guid-lot", "guid-assignment", "Privacy Account", "fake-number", "Privacy Bank",
        "Privacy Fund", "'fund'", "quote-fund", "fake-cusip", "Privacy Note",
        "cost_basis=", "'110'", "'2.5'", "'220'", "'5.5'", "'330'", "'6.5'", "'3.5'",
        "'7.5'", "'440'", "'8.5'", "'550'", "'9.5'",
    )  # fmt: skip
    assert [value for value in private if value in rendered] == []


def test_wal_append_during_copy_still_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import shutil

    from duckets.importers.quicken.reader import open_readonly, read_quicken, snapshot_copy

    bundle = build_quicken(tmp_path, SynthQuicken(accounts=(SAccount("a1", "Before"),)))
    source_db = bundle / "data"
    copyfile = shutil.copyfile
    appends = 0
    with closing(sqlite3.connect(source_db)) as writer:
        writer.execute("PRAGMA journal_mode = WAL")
        writer.execute("UPDATE ZACCOUNT SET ZNAME = 'In WAL'")
        writer.commit()
        with closing(sqlite3.connect(source_db)) as appender:

            def copy_then_append(source: Path, target: Path) -> str:
                nonlocal appends
                copied = copyfile(source, target)
                if source == source_db:
                    with appender:
                        appender.execute("UPDATE ZACCOUNT SET ZNAME = 'Committed during copy'")
                    appends += 1
                return copied

            monkeypatch.setattr(shutil, "copyfile", copy_then_append)
            snapshot = snapshot_copy(bundle, tmp_path / "copy")
            with closing(open_readonly(snapshot)) as conn:
                assert [account.name for account in read_quicken(conn).accounts] == [
                    "Committed during copy"
                ]
    assert appends == 1


def test_wal_restart_during_copy_is_retried(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import shutil

    from duckets.importers.quicken.reader import open_readonly, snapshot_copy

    bundle = build_quicken(tmp_path, SynthQuicken())
    wal = bundle / "data-wal"
    copyfile = shutil.copyfile
    wal_copies = 0
    query = "SELECT (SELECT value FROM t1), (SELECT value FROM t2)"
    with closing(sqlite3.connect(bundle / "data")) as writer:
        writer.execute("PRAGMA journal_mode = WAL")
        writer.execute("PRAGMA wal_autocheckpoint = 0")
        writer.executescript(
            """
            CREATE TABLE t1(value);
            CREATE TABLE t2(value);
            CREATE TABLE t3(value);
            INSERT INTO t1 VALUES ('t1-0');
            INSERT INTO t2 VALUES ('t2-0');
            """
        )
        assert writer.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone() == (0, 0, 0)
        with writer:
            writer.execute("UPDATE t1 SET value = 't1-A'")
        prefix_size = wal.stat().st_size
        with writer:
            writer.execute("UPDATE t1 SET value = 't1-B'")
            writer.execute("UPDATE t2 SET value = 't2-B'")
        assert writer.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone() == (0, 3, 3)
        inode = wal.stat().st_ino

        def copy_across_restart(source: Path, target: Path) -> str:
            nonlocal wal_copies
            if source != wal:
                return copyfile(source, target)
            wal_copies += 1
            if wal_copies > 1:
                return copyfile(source, target)

            # Keep A's WAL prefix over B's already-checkpointed pages, then restart in place.
            with source.open("rb", buffering=0) as original, target.open("wb") as staged:
                staged.write(original.read(prefix_size))
                with writer:
                    writer.execute("UPDATE t1 SET value = 't1-C'")
                    writer.execute("UPDATE t2 SET value = 't2-C'")
                    writer.execute("INSERT INTO t3 VALUES (1)")
                assert wal.stat().st_ino == inode
                staged.write(original.read())
            return str(target)

        monkeypatch.setattr(shutil, "copyfile", copy_across_restart)
        snapshot = snapshot_copy(bundle, tmp_path / "copy")
        assert writer.execute(query).fetchone() == ("t1-C", "t2-C")
        with closing(open_readonly(snapshot)) as conn:
            assert conn.execute(query).fetchone() == ("t1-C", "t2-C")
    assert wal_copies == 2


@pytest.mark.parametrize("short_header", [False, True], ids=["checkpoint-sequence", "short-header"])
def test_staged_wal_header_mismatch_retries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, short_header: bool
) -> None:
    import shutil

    from duckets.importers.quicken.reader import open_readonly, read_quicken, snapshot_copy

    bundle = build_quicken(tmp_path, SynthQuicken(accounts=(SAccount("a1", "Before"),)))
    wal = bundle / "data-wal"
    copyfile = shutil.copyfile
    wal_copies = 0
    with closing(sqlite3.connect(bundle / "data")) as writer:
        writer.execute("PRAGMA journal_mode = WAL")
        with writer:
            writer.execute("UPDATE ZACCOUNT SET ZNAME = 'In WAL'")

        def copy_with_mismatched_header(source: Path, target: Path) -> str:
            nonlocal wal_copies
            copied = copyfile(source, target)
            if source == wal:
                wal_copies += 1
                if wal_copies == 1:
                    with target.open("r+b") as staged:
                        if short_header:
                            staged.truncate(24)
                        else:
                            staged.seek(12)
                            byte = staged.read(1)[0]
                            staged.seek(12)
                            staged.write(bytes([byte ^ 1]))
            return copied

        monkeypatch.setattr(shutil, "copyfile", copy_with_mismatched_header)
        snapshot = snapshot_copy(bundle, tmp_path / "copy")
        assert wal_copies == 2
        with closing(open_readonly(snapshot)) as conn:
            assert [account.name for account in read_quicken(conn).accounts] == ["In WAL"]


@pytest.mark.parametrize(
    "keeps_changing", [False, True], ids=["retry-succeeds", "retries-exhausted"]
)
def test_snapshot_retries_checkpoint_during_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, keeps_changing: bool
) -> None:
    import shutil

    from duckets.importers.quicken.reader import (
        QuickenError,
        open_readonly,
        read_quicken,
        snapshot_copy,
    )

    bundle = build_quicken(tmp_path, SynthQuicken(accounts=(SAccount("a1", "Before"),)))
    dest = tmp_path / "copy"
    copyfile = shutil.copyfile
    attempts = 0
    with closing(sqlite3.connect(bundle / "data")) as writer:
        writer.execute("PRAGMA journal_mode = WAL")

        def copy_then_checkpoint(source: Path, target: Path) -> str:
            nonlocal attempts
            copied = copyfile(source, target)
            if source == bundle / "data":
                attempts += 1
                if attempts == 1 or keeps_changing:
                    with writer:
                        writer.execute("UPDATE ZACCOUNT SET ZNAME = ZNAME || 'x'")
                    assert writer.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone() == (0, 0, 0)
            return copied

        monkeypatch.setattr(shutil, "copyfile", copy_then_checkpoint)
        if keeps_changing:
            with pytest.raises(QuickenError, match="changed while it was being copied"):
                snapshot_copy(bundle, dest)
            assert attempts == 4  # The initial copy plus three retries.
            assert not list(dest.iterdir())
        else:
            snapshot = snapshot_copy(bundle, dest)
            assert attempts == 2
            with closing(open_readonly(snapshot)) as conn:
                assert [account.name for account in read_quicken(conn).accounts] == ["Beforex"]


@pytest.mark.parametrize(
    ("problem", "code"),
    [
        ("missing", "file_missing"),
        ("stub", "locked"),
        ("text", "locked"),
        ("empty", "locked"),
        ("keeps-changing", "changing"),
        ("no-accounts-table", "not_quicken"),
        ("no-entity", "not_quicken"),
        ("endless-amount", "unreadable"),
        ("denied", "unreadable"),
        ("used-destination", "unreadable"),
    ],
)
def test_each_error_has_its_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, problem: str, code: str
) -> None:
    import shutil

    from duckets.importers.quicken.reader import (
        QuickenError,
        open_readonly,
        read_quicken,
        snapshot_copy,
    )

    def copy_fails(source: Path, _target: Path) -> str:
        raise (FileNotFoundError if problem == "keeps-changing" else PermissionError)(source)

    day = date(2024, 1, 2)
    bundle = build_quicken(
        tmp_path,
        SynthQuicken(
            accounts=(SAccount("a1", "Checking"),), transactions=(STxn("t", "a1", 1, day),)
        ),
    )
    dest = tmp_path / "copy"
    store = bundle / "data"
    if problem in {"missing", "no-accounts-table"}:
        store.unlink()
    if problem == "stub":
        write_encrypted_stub(bundle)
    elif problem in {"text", "empty"}:
        store.write_text("Example" if problem == "text" else "", encoding="utf-8")
    elif problem in {"keeps-changing", "denied"}:
        monkeypatch.setattr(shutil, "copyfile", copy_fails)
    elif problem == "used-destination":
        dest.mkdir()
        (dest / "data").write_bytes(b"")
    elif problem != "missing":
        statement = {
            "no-accounts-table": "VACUUM",
            "no-entity": "DELETE FROM Z_PRIMARYKEY WHERE Z_NAME = 'Lot'",
            "endless-amount": "UPDATE ZTRANSACTION SET ZAMOUNT = 9e999",
        }[problem]
        with closing(sqlite3.connect(store)) as conn, conn:
            conn.execute(statement)

    with pytest.raises(QuickenError) as error:
        with closing(open_readonly(snapshot_copy(bundle, dest))) as conn:
            read_quicken(conn)
    assert error.value.code == code


@pytest.mark.parametrize("inside_bundle", [True, False], ids=["inside-bundle", "stale-sidecar"])
def test_snapshot_rejects_unsafe_destination(tmp_path: Path, inside_bundle: bool) -> None:
    from duckets.importers.quicken.reader import QuickenError, snapshot_copy

    bundle = build_quicken(tmp_path, SynthQuicken())
    dest = (bundle if inside_bundle else tmp_path) / "copy"
    if not inside_bundle:
        dest.mkdir()
        (dest / "data-wal").write_bytes(b"stale")

    with pytest.raises(QuickenError, match="snapshot directory"):
        snapshot_copy(bundle, dest)
    assert not (dest / "data").exists()
    if inside_bundle:
        assert not dest.exists()
    else:
        assert (dest / "data-wal").read_bytes() == b"stale"


def test_duplicate_entry_ids_do_not_duplicate_transactions(tmp_path: Path) -> None:
    from duckets.importers.quicken.reader import read_quicken

    day = date(2024, 1, 2)
    bundle = build_quicken(
        tmp_path,
        SynthQuicken(
            accounts=(SAccount("a1", "Checking"), SAccount("a2", "Savings")),
            transactions=(
                STxn("out", "a1", 1, day, transfer="in"),
                STxn("in", "a2", 1, day, transfer="out"),
                STxn("unrelated", "a2", 1, day),
            ),
        ),
    )
    with closing(sqlite3.connect(bundle / "data")) as conn:
        with conn:
            conn.execute(
                """
                UPDATE ZCASHFLOWTRANSACTIONENTRY
                SET ZQUICKENID = (
                    SELECT ZQUICKENID FROM ZCASHFLOWTRANSACTIONENTRY WHERE ZGUID = 'in-entry'
                )
                WHERE ZGUID = 'unrelated-entry'
                """
            )
        data = read_quicken(conn)

    assert [(t.guid, t.transfer_partner_pk) for t in data.transactions] == [
        ("out", None),
        ("in", 1),
        ("unrelated", None),
    ]


def _read_split_purchase(tmp_path, edit=None):
    from duckets.importers.quicken.reader import open_readonly, read_quicken

    bundle = build_quicken(tmp_path, synth.split_purchase())
    if edit is not None:
        with closing(sqlite3.connect(bundle / "data")) as conn, conn:
            edit(conn)
    with closing(open_readonly(bundle / "data")) as conn:
        return read_quicken(conn)


def test_reads_payee_lines_categories_tags(tmp_path):
    data = _read_split_purchase(tmp_path)
    (txn,) = data.transactions
    assert txn.payee == "Corner Market"
    food, groceries = data.categories
    assert (food.name, groceries.name, groceries.parent_pk) == ("Food", "Groceries", food.pk)
    assert [(e.txn_pk, e.sequence, e.amount, e.category_pk) for e in data.entries] == [
        (txn.pk, 0, Decimal("-60.00"), groceries.pk),
        (txn.pk, 1, Decimal("-40.00"), food.pk),
    ]
    assert [tag.name for tag in data.tags] == ["Vacation", "Reimbursable"]


def test_tag_table_found_by_entity_number(tmp_path):
    def add_decoy(conn):
        conn.execute("INSERT INTO ZTAG (Z_PK, ZNAME) VALUES (9, 'Decoy')")
        conn.execute('INSERT INTO "Z_15USERTAGS" VALUES (1, 9)')

    data = _read_split_purchase(tmp_path, add_decoy)
    vacation, reimbursable = data.tags
    assert (vacation.name, reimbursable.name) == ("Vacation", "Reimbursable")
    assert [entry.tag_pks for entry in data.entries] == [
        (vacation.pk,),
        (vacation.pk, reimbursable.pk),
    ]


def test_tag_join_quotes_discovered_identifiers(tmp_path):
    from duckets.importers.quicken.reader import open_readonly, read_quicken

    queries: list[str] = []
    bundle = build_quicken(tmp_path, synth.split_purchase())
    with closing(open_readonly(bundle / "data")) as conn:
        conn.set_trace_callback(queries.append)
        read_quicken(conn)

    entry, tag = synth._ENT["CashFlowTransactionEntry"], synth._ENT["UserTag"]
    table = f'"Z_{entry}USERTAGS"'
    assert f"PRAGMA table_info({table})" in queries
    (join,) = [query for query in queries if f"LEFT JOIN {table} AS link" in query]
    assert f'link."Z_{entry}CASHFLOWTRANSACTIONENTRIES"' in join
    assert f'link."Z_{tag}USERTAGS"' in join


@pytest.mark.parametrize("shape", ["missing", "two-tag-columns", "extra-column"])
def test_no_tag_table(tmp_path, shape):
    from duckets.importers.quicken.mapping import map_transactions

    def remove_join(conn):
        ent = conn.execute(
            "SELECT Z_ENT FROM Z_PRIMARYKEY WHERE Z_NAME = 'CashFlowTransactionEntry'"
        ).fetchone()[0]
        conn.execute(f'DROP TABLE "Z_{ent}USERTAGS"')
        if shape != "missing":
            extra_column = "Z_801USERTAGS" if shape == "two-tag-columns" else "OTHER"
            conn.execute(
                f'CREATE TABLE "Z_{ent}USERTAGS" ("Z_{ent}CASHFLOWTRANSACTIONENTRIES" INTEGER, '
                f'"Z_800USERTAGS" INTEGER, "{extra_column}" INTEGER)'
            )
            conn.execute(f'INSERT INTO "Z_{ent}USERTAGS" VALUES (1, 3, 0)')

    data = _read_split_purchase(tmp_path, remove_join)
    assert data.tags == () and all(entry.tag_pks == () for entry in data.entries)
    assert data.transactions[0].payee == "Corner Market"
    assert [category.name for category in data.categories] == ["Food", "Groceries"]
    assert "Tags left out, not found in the file (1)" in map_transactions(data)[1]


def test_deleted_payee_and_category_ignored(tmp_path):
    from duckets.importers.quicken.mapping import map_transactions

    def delete_rows(conn):
        conn.execute("UPDATE ZUSERPAYEE SET ZDELETIONCOUNT = 1")
        conn.execute("UPDATE ZTAG SET ZDELETIONCOUNT = 1 WHERE ZGUID = 'groceries'")
        conn.execute("UPDATE ZTAG SET ZDELETIONCOUNT = 1 WHERE ZNAME = 'Vacation'")

    data = _read_split_purchase(tmp_path, delete_rows)
    assert data.transactions[0].payee is None
    assert [category.name for category in data.categories] == ["Food"]
    assert [tag.name for tag in data.tags] == ["Reimbursable"]
    assert data.entries[0].category_pk is None
    assert "Lines with a deleted category, left with none (1)" in map_transactions(data)[1]


def test_split_metadata_does_not_read_scheduled_transactions(tmp_path):
    from dataclasses import replace

    from duckets.importers.quicken.reader import open_readonly, read_quicken

    spec = synth.split_purchase()
    (txn,) = spec.transactions
    scheduled = replace(
        txn,
        guid="scheduled",
        scheduled=True,
        lines=(synth.SLine(Decimal("-20.00"), "not-read", ("Not Read Tag",)),),
    )
    bundle = build_quicken(
        tmp_path,
        replace(
            spec,
            transactions=(txn, scheduled),
            categories=(*spec.categories, synth.SCategory("not-read", "Not Read Category")),
        ),
    )
    with closing(open_readonly(bundle / "data")) as conn:
        data = read_quicken(conn)
    assert len(data.entries) == 2
    assert [category.name for category in data.categories] == ["Food", "Groceries"]
    assert [tag.name for tag in data.tags] == ["Vacation", "Reimbursable"]


def test_split_metadata_names_are_hidden_from_reader_repr(tmp_path):
    representation = repr(_read_split_purchase(tmp_path))
    for private_name in ("Corner Market", "Food", "Groceries", "Vacation", "Reimbursable"):
        assert private_name not in representation
    # Confirm the test actually read metadata rather than passing on an empty result.
    assert "QCategory(" in representation and "QTag(" in representation
