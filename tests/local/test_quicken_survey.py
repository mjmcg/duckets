"""Tests for the count-only Quicken survey script."""

import importlib.util
import json
import math
import re
import sqlite3
import tempfile
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from tests.quicken.synth import (
    SAccount,
    SLine,
    SLotAssignment,
    SPosition,
    SSecurity,
    STxn,
    SynthQuicken,
    build_quicken,
    write_encrypted_stub,
)

_SCRIPT = Path(__file__).parents[2] / "scripts" / "local" / "quicken_survey.py"
_spec = importlib.util.spec_from_file_location("quicken_survey", _SCRIPT)
assert _spec is not None and _spec.loader is not None
quicken_survey = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(quicken_survey)

D = date(2024, 3, 1)


def _spec_distinctive() -> SynthQuicken:
    return SynthQuicken(
        accounts=(
            SAccount(
                "GUID-ACCT-SECRET-1",
                "ZZ-SECRET-ACCT",
                type_name="BROKERAGENORMAL",
                account_number="9988776655",
                institution="ZZ-SECRET-BANK",
            ),  # fmt: skip
        ),
        securities=(
            SSecurity(
                "GUID-SEC-SECRET-1",
                "ZZ-SECRET-FUND",
                ticker="ZZTICK",
                type_code=3,
                ids=(("CUSIP", "123456AB7"), ("QCSSYMBOL", "ZZTICK")),
            ),  # fmt: skip
        ),
        positions=(SPosition("GUID-POS-SECRET-1", "GUID-ACCT-SECRET-1", "GUID-SEC-SECRET-1"),),
        transactions=(
            STxn("GUID-T-1", "GUID-ACCT-SECRET-1", 1, D, amount=12345.67, note="ZZ-SECRET-NOTE"),
            STxn(
                "GUID-T-2",
                "GUID-ACCT-SECRET-1",
                19,
                D,
                amount=7654.32,
                units=111.25,
                position="GUID-POS-SECRET-1",
                cost_basis=5555.55,
            ),  # fmt: skip
            STxn("GUID-T-3", "GUID-ACCT-SECRET-1", 20, D, amount=1.5, units=2.0),
        ),
    )


def test_survey_prints_no_identifiers(tmp_path: Path) -> None:
    bundle = build_quicken(tmp_path, _spec_distinctive())
    _edit(
        bundle,
        """UPDATE ZACCOUNT SET ZACTIVE = 'ZZ-SECRET-FLAG', ZUSEDINREPORTS = 7171717,
               ZONLINEBANKINGLEDGERBALANCEAMOUNT = 4321.09,
               ZONLINEBANKINGLEDGERBALANCEDATE = 731111111;
           INSERT INTO ZFITRANSACTION (Z_PK, ZPOSTEDDATE, ZFITRANSACTIONID)
               VALUES (1, 732222222, 'ZZ-SECRET-BANK-ID');
           UPDATE ZTRANSACTION SET ZRECONCILESTATUS = 'ZZ-SECRET-MARK', ZFITRANSACTION = 1,
               ZPOSTEDDATE = 733333333 WHERE Z_PK = 1;
           UPDATE ZTRANSACTION SET ZRECONCILESTATUS = 8181818 WHERE Z_PK = 2;
           INSERT INTO ZFISTATEMENT (Z_PK, ZACCOUNT, ZDATEASOF, ZAVAILCASH)
               VALUES (1, 1, 734444444, 876.54);
           INSERT INTO ZFIPOSITION
               (Z_PK, ZFISTATEMENT, ZUNITS, ZMARKETVALUE, ZSECURITYNAME, ZSECURITYTICKER)
               VALUES (1, 1, 333.75, 876.54, 'ZZ-SECRET-HOLDING', 'ZZTICK');""",
    )
    result = _survey_of(bundle)
    text = json.dumps(result)
    for secret in (
        "ZZ-SECRET", "GUID-", "ZZTICK", "123456AB7", "9988776655", "12345.67", "7654.32",
        "111.25", "5555.55", "7171717", "8181818", "4321", "876.54", "333.75", "731111111",
        "732222222", "733333333", "734444444",
    ):  # fmt: skip
        assert secret not in text
    assert result["cleared_mark"] == {"other": 2, "null": 1}
    assert result["account_marks"] == {"active=other closed=0 reports=other updates=null": 1}
    assert result["ztype"] == {"1": 1, "19": 1, "20": 1}
    assert result["account_type"] == {"BROKERAGENORMAL": 1}
    assert result["security_id_type"] == {"CUSIP": 1, "QCSSYMBOL": 1}
    assert result["security_type"] == {"3": 1}
    assert result["account_numbers_present"] == {"count": 1}
    assert result["storage_zamount"] == {"real": 3}


def test_survey_counts_sections(tmp_path: Path) -> None:
    a, b = "A", "B"
    spec = SynthQuicken(
        accounts=(SAccount(a, "acct a", type_name="CHECKING"), SAccount(b, "acct b")),
        securities=(SSecurity("S", "fund", ticker="fund"),),
        positions=(SPosition("P", a, "S"), SPosition("P2", a, "S")),
        transactions=(
            STxn("sell-with", a, 19, D, units=5.0, position="P"),
            STxn("sell-without", a, 19, D, units=5.0, position="P"),
            STxn("sell20", b, 20, D, units=1.0),
            STxn("ph", a, 18, D, units=3.0, note="a Placeholder row"),
            STxn("ph-zero", a, 18, D, units=0.0, note="placeholder zero"),
            STxn("move", a, 2, D, units=1.0, target_account=b),
            STxn("move-plain", a, 17, D, units=1.0),
            STxn("xfer-1", a, 1, D, amount=-10.0, transfer="xfer-2"),
            STxn("xfer-2", b, 1, D, amount=10.0, transfer="xfer-1"),
            STxn("gone", a, 19, D, deleted=True),
            STxn("sched", a, 1, D, scheduled=True),
        ),
        lot_assignments=(
            SLotAssignment("LA1", "ph", "sell-with", 1.0),
            SLotAssignment("LA2", "sell-without", "sell20", 1.0),
        ),
    )
    bundle = build_quicken(tmp_path, spec)
    con = sqlite3.connect(bundle / "data")
    try:
        result = quicken_survey.survey(con)
    finally:
        con.close()
    assert result["ztype"] == {"1": 2, "2": 1, "17": 1, "18": 2, "19": 2, "20": 1}
    assert result["sells"] == {"19:with": 1, "19:without": 1, "20:with": 1, "20:without": 0}
    assert result["placeholders"] == {"count": 1}
    assert result["shares_moves_with_target"] == {"count": 1}
    assert result["cash_transfer_lines"] == {"count": 2}
    assert result["lot_assignment_cross_account"] == {"count": 1}
    assert result["positions_without_lots"] == {"count": 1}
    assert result["entity"]["CashFlowTransaction"] == 2
    assert result["entity"]["InvestmentTransaction"] == 7
    assert result["entity"]["Account"] == 2
    assert result["account_type"] == {"CHECKING": 1, "BROKERAGENORMAL": 1}
    assert result["cb_account_stock"] == {"0": 2}
    assert result["cb_account_debt"] == {"null": 2}


def test_main_refuses_encrypted_stub(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    bundle = build_quicken(tmp_path, SynthQuicken())
    write_encrypted_stub(bundle)
    assert quicken_survey.main([str(bundle)]) != 0
    out = capsys.readouterr()
    assert (
        "Quicken's file is locked while Quicken is closed. Open Quicken, then read again."
        in out.err + out.out
    )


def test_main_missing_bundle(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    missing = tmp_path / "ZZ-Secret-Name.quicken"
    assert quicken_survey.main([str(missing)]) == 2
    out = capsys.readouterr()
    assert "No Quicken data file at the given path." in out.err + out.out
    assert "ZZ-Secret-Name" not in out.err + out.out
    assert str(tmp_path) not in out.err + out.out


def test_main_prints_json(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    bundle = build_quicken(tmp_path, _spec_distinctive())
    assert quicken_survey.main([str(bundle)]) == 0
    printed = json.loads(capsys.readouterr().out)
    size = (bundle / "data").stat().st_size
    assert printed.pop("file_mb") == {"data": math.ceil(size / 1_000_000), "data-wal": 0}
    con = sqlite3.connect(bundle / "data")
    try:
        assert printed == quicken_survey.survey(con)
    finally:
        con.close()


def test_main_prints_file_sizes_and_leaves_the_original_alone(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    bundle = build_quicken(tmp_path, _spec_distinctive())
    con = sqlite3.connect(bundle / "data")  # held open, as Quicken holds it
    try:
        con.execute("PRAGMA journal_mode = WAL")
        con.execute("PRAGMA wal_autocheckpoint = 0")
        con.execute("CREATE TABLE filler (x BLOB)")
        con.execute("INSERT INTO filler VALUES (zeroblob(1200000))")
        con.commit()
        before = {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in bundle.iterdir()}
        assert quicken_survey.main([str(bundle)]) == 0
        after = {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in bundle.iterdir()}
    finally:
        con.close()
    assert json.loads(capsys.readouterr().out)["file_mb"]["data-wal"] == 2
    assert after == before


def test_main_opens_only_the_copy_and_read_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bundle = build_quicken(tmp_path, _spec_distinctive())
    staging = tmp_path / "staging"
    staging.mkdir()
    monkeypatch.setattr(quicken_survey.tempfile, "tempdir", str(staging))
    opened = []
    connect = sqlite3.connect

    def spy(*args: object, **options: object) -> sqlite3.Connection:
        opened.append((args, options))
        return connect(*args, **options)

    monkeypatch.setattr(quicken_survey.sqlite3, "connect", spy)
    assert quicken_survey.main([str(bundle)]) == 0
    (((target,), options),) = opened
    assert re.fullmatch(rf"file:{re.escape(str(staging))}/[^/]+/data\?mode=ro", target)
    assert options == {"uri": True}
    assert list(staging.iterdir()) == []


def test_main_prints_nothing_of_an_unexpected_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    bundle = build_quicken(tmp_path, _spec_distinctive(), name="ZZ-Secret-Name")
    _edit(
        bundle,
        """CREATE TABLE loose AS SELECT * FROM Z_PRIMARYKEY;
           DROP TABLE Z_PRIMARYKEY; ALTER TABLE loose RENAME TO Z_PRIMARYKEY;
           UPDATE Z_PRIMARYKEY SET Z_ENT = 'ZZ-SECRET-ENT' WHERE Z_NAME = 'CashFlowTransaction';""",
    )
    assert quicken_survey.main([str(bundle)]) == 1
    out = capsys.readouterr()
    assert (out.out, out.err) == ("", "Could not read the Quicken file.\n")


def test_main_prints_nothing_when_the_copy_cannot_be_removed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    bundle = build_quicken(tmp_path, _spec_distinctive(), name="ZZ-Secret-Name")

    class Stuck(tempfile.TemporaryDirectory):
        def __exit__(self, *exc: object) -> None:
            super().__exit__(*exc)
            raise PermissionError(13, "Permission denied", str(bundle))

    monkeypatch.setattr(quicken_survey.tempfile, "TemporaryDirectory", Stuck)
    assert quicken_survey.main([str(bundle)]) == 1
    out = capsys.readouterr()
    assert (out.out, out.err) == ("", "Could not read the Quicken file.\n")


def test_main_can_be_interrupted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def stop(_conn: object) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(quicken_survey, "survey", stop)
    with pytest.raises(KeyboardInterrupt):
        quicken_survey.main([str(build_quicken(tmp_path, SynthQuicken()))])


def test_survey_degrades_per_section(tmp_path: Path) -> None:
    bundle = build_quicken(tmp_path, _spec_distinctive())
    full = _survey_of(bundle)
    con = sqlite3.connect(bundle / "data")
    try:
        cols = [r[1] for r in con.execute("PRAGMA table_info(ZACCOUNT)")]
        keep = ", ".join(c for c in cols if c != "ZCOSTBASISALGORITHMCRYPTO")
        con.executescript(
            f"CREATE TABLE acct_new AS SELECT {keep} FROM ZACCOUNT;"
            "DROP TABLE ZACCOUNT; ALTER TABLE acct_new RENAME TO ZACCOUNT;"
            "DROP TABLE ZLOTASSIGNMENT;"
        )
        con.commit()
    finally:
        con.close()
    result = _survey_of(bundle)
    gone = {"cb_account_crypto", "sells", "lot_assignment_cross_account"}
    for name in gone:
        assert result[name] == {"unavailable": 1}
    for name, counts in full.items():
        if name == "entity":  # entities whose table is gone are skipped by design
            assert result[name] == {k: v for k, v in counts.items() if k != "LotAssignment"}
        elif name not in gone:
            assert result[name] == counts, name


def _survey_of(bundle: Path) -> dict[str, dict[str, int]]:
    con = sqlite3.connect(bundle / "data")
    try:
        return quicken_survey.survey(con)
    finally:
        con.close()


def _edit(bundle: Path, script: str) -> None:
    """Change the made-up file with SQL: ``synth.py`` can't write statements or marks."""
    con = sqlite3.connect(bundle / "data")
    try:
        con.executescript(script)
        con.commit()
    finally:
        con.close()


def _made_up(tmp_path: Path, *txns: STxn, types: tuple[str, ...] = ("CHECKING",)) -> Path:
    """A file with an account per type, ``a1`` on, and the given transactions, ids from 1."""
    accounts = tuple(SAccount(f"a{i}", f"acct {i}", type_name=t) for i, t in enumerate(types, 1))
    return build_quicken(tmp_path, SynthQuicken(accounts=accounts, transactions=txns))


def _plain(count: int) -> tuple[STxn, ...]:
    """``count`` live transactions, then a deleted one and a scheduled one."""
    live = tuple(STxn(f"t{i}", "a1", 1, D) for i in range(1, count + 1))
    return (*live, STxn("gone", "a1", 1, D, deleted=True), STxn("due", "a1", 1, D, scheduled=True))


def test_txn_id(tmp_path: Path) -> None:
    bundle = _made_up(tmp_path, *_plain(6))
    # t1 shares its id only with rows the import doesn't read, so it isn't repeated.
    _edit(
        bundle,
        """UPDATE ZTRANSACTION SET ZGUID = 't1' WHERE ZGUID IN ('gone', 'due');
           UPDATE ZTRANSACTION SET ZGUID = 't2' WHERE ZGUID = 't3';
           UPDATE ZTRANSACTION SET ZGUID = NULL WHERE ZGUID = 't4';
           UPDATE ZTRANSACTION SET ZGUID = ' ' WHERE ZGUID IN ('t5', 't6');""",
    )
    assert _survey_of(bundle)["txn_id"] == {"present": 3, "missing": 3, "repeated": 2}


def test_txn_id_of_only_tabs_or_line_breaks_is_missing(tmp_path: Path) -> None:
    bundle = _made_up(tmp_path, *_plain(5))
    _edit(
        bundle,
        """UPDATE ZTRANSACTION SET ZGUID = char(9) WHERE Z_PK IN (1, 2);
           UPDATE ZTRANSACTION SET ZGUID = char(13, 10) WHERE Z_PK IN (3, 4);""",
    )
    assert _survey_of(bundle)["txn_id"] == {"present": 1, "missing": 4, "repeated": 0}


def test_transactions_in_a_deleted_or_missing_account_are_left_out(tmp_path: Path) -> None:
    move, spend = SLine(Decimal("-5"), transfer=True), SLine(Decimal("-5"))
    bundle = _made_up(
        tmp_path,
        STxn("kept", "a1", 1, D, lines=(move,)),
        STxn("lost", "a2", 1, D, lines=(move, spend)),
        STxn("stray", "a1", 1, D, lines=(move, move)),
        types=("CHECKING", "CHECKING"),
    )
    # All three have the same id, so only the import's view of them says it isn't repeated.
    _edit(
        bundle,
        """UPDATE ZACCOUNT SET ZDELETIONCOUNT = 1 WHERE Z_PK = 2;
           INSERT INTO ZFITRANSACTION (Z_PK, ZPOSTEDDATE) VALUES (1, 5);
           UPDATE ZTRANSACTION SET ZRECONCILESTATUS = 3, ZFITRANSACTION = 1 WHERE Z_PK > 1;
           UPDATE ZTRANSACTION SET ZACCOUNT = 99 WHERE ZGUID = 'stray';
           UPDATE ZTRANSACTION SET ZGUID = 'kept';""",
    )
    result = _survey_of(bundle)
    names = ("txn_id", "txn_date", "txn_posted", "cleared_mark", "split_transfers")
    found = {name: {k: n for k, n in result[name].items() if n} for name in names}
    assert found == {
        "txn_id": {"present": 1},
        "txn_date": {"up_to_today": 1},
        "txn_posted": {"own:undated": 1},
        "cleared_mark": {"null": 1},
        "split_transfers": {"one_line": 1},
    }
    assert result["ztype"] == {"1": 3}  # printed before these sections, so unchanged


def test_txn_date(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    class Today(date):
        @classmethod
        def today(cls) -> date:
            return D

    monkeypatch.setattr(quicken_survey, "date", Today)
    midnight = (D - date(2001, 1, 1)).days * 86400
    bundle = _made_up(tmp_path, *_plain(6))
    _edit(
        bundle,
        f"""UPDATE ZTRANSACTION SET ZENTEREDDATE = {midnight + 86400};
            UPDATE ZTRANSACTION SET ZENTEREDDATE = NULL WHERE Z_PK = 1;
            UPDATE ZTRANSACTION SET ZENTEREDDATE = {midnight + 86399.5} WHERE Z_PK = 2;
            UPDATE ZTRANSACTION SET ZENTEREDDATE = -86400.5 WHERE Z_PK = 3;
            UPDATE ZTRANSACTION SET ZENTEREDDATE = 'soon' WHERE Z_PK = 4;""",
    )
    assert _survey_of(bundle)["txn_date"] == {
        "none": 1, "up_to_today": 2, "after_today": 2, "other": 1,
    }  # fmt: skip


def test_txn_posted(tmp_path: Path) -> None:
    bundle = _made_up(tmp_path, *_plain(7))
    # Records 1 (shared by two transactions) and 2 count. 3 is deleted; 4 and 5 belong to
    # no live transaction.
    _edit(
        bundle,
        """INSERT INTO ZFITRANSACTION (Z_PK, ZPOSTEDDATE, ZDELETIONCOUNT)
               VALUES (1, 5, 0), (2, NULL, NULL), (3, 5, 1), (4, 5, 0), (5, 5, 0);
           UPDATE ZTRANSACTION SET ZFITRANSACTION = 1, ZPOSTEDDATE = 5 WHERE Z_PK IN (1, 2);
           UPDATE ZTRANSACTION SET ZFITRANSACTION = 2 WHERE Z_PK = 3;
           UPDATE ZTRANSACTION SET ZFITRANSACTION = 3 WHERE Z_PK = 4;
           UPDATE ZTRANSACTION SET ZPOSTEDDATE = 5 WHERE Z_PK = 5;
           UPDATE ZTRANSACTION SET ZPOSTEDDATE = 'soon' WHERE Z_PK = 6;
           UPDATE ZTRANSACTION SET ZFITRANSACTION = 4, ZPOSTEDDATE = 5
               WHERE ZGUID IN ('gone', 'due');""",
    )
    assert _survey_of(bundle)["txn_posted"] == {
        "bank:dated": 2, "bank:undated": 2, "own:dated": 1, "own:undated": 1, "own:other": 1,
        "record:dated": 1, "record:undated": 1,
    }  # fmt: skip


def test_cleared_mark_prints_only_small_whole_numbers(tmp_path: Path) -> None:
    bundle = _made_up(tmp_path, *_plain(9))
    values = ("0", "2", "2", "999", "NULL", "1000", "-1", "2.5", "'present'", "7", "7")
    for pk, value in enumerate(values, 1):
        _edit(bundle, f"UPDATE ZTRANSACTION SET ZRECONCILESTATUS = {value} WHERE Z_PK = {pk}")
    assert _survey_of(bundle)["cleared_mark"] == {
        "0": 1, "2": 2, "999": 1, "null": 1, "other": 4,
    }  # fmt: skip


def test_bank_balance(tmp_path: Path) -> None:
    types = ("CHECKING", "CHECKING", "CREDITCARD", "SAVINGS", "LOAN", "GONE")
    bundle = _made_up(tmp_path, types=types)
    balances = ("-5.25, 5", "0, NULL", "10, 5", "NULL, NULL", "'much', 'soon'", "10, 5")
    for pk, pair in enumerate(balances, 1):
        _edit(
            bundle,
            f"""UPDATE ZACCOUNT SET (ZONLINEBANKINGLEDGERBALANCEAMOUNT,
                    ZONLINEBANKINGLEDGERBALANCEDATE) = ({pair}) WHERE Z_PK = {pk};
                UPDATE ZACCOUNT SET ZDELETIONCOUNT = 1 WHERE ZTYPENAME = 'GONE';""",
        )
    assert _survey_of(bundle)["bank_balance"] == {
        "CHECKING:negative:dated": 1,
        "CHECKING:zero:undated": 1,
        "CREDITCARD:positive:dated": 1,
        "SAVINGS:none:undated": 1,
        "LOAN:other:other": 1,
    }


def test_broker_statement(tmp_path: Path) -> None:
    types = ("NEVER", "ONCE", "OFTEN", "BLANK", "DROPPED", "GONE")
    bundle = _made_up(tmp_path, types=types)
    # OFTEN's undated statement comes last though it has the higher number. DROPPED's only
    # statement is deleted. GONE is a deleted account.
    _edit(
        bundle,
        """INSERT INTO ZFISTATEMENT (Z_PK, ZACCOUNT, ZDATEASOF, ZDELETIONCOUNT)
               VALUES (1, 2, 5, 0), (2, 3, 5, NULL), (3, 3, NULL, 0), (4, 4, NULL, 0),
                      (5, 4, NULL, 0), (6, 5, 5, 1), (7, 6, 5, 0);
           UPDATE ZACCOUNT SET ZDELETIONCOUNT = 1 WHERE ZTYPENAME = 'GONE';""",
    )
    assert _survey_of(bundle)["broker_statement"] == {
        "NEVER:none:undated": 1,
        "ONCE:one:dated": 1,
        "OFTEN:several:dated": 1,
        "BLANK:several:undated": 1,
        "DROPPED:none:undated": 1,
    }


def test_broker_shares_reads_only_the_newest_statement(tmp_path: Path) -> None:
    bundle = _made_up(tmp_path, types=("BROKERAGENORMAL",) * 3)
    # a1: statement 2 is newest by date, over a higher number and a date that is text.
    # a2: a tie, so the higher number, 6. a3 is deleted.
    _edit(
        bundle,
        """INSERT INTO ZFISTATEMENT (Z_PK, ZACCOUNT, ZDATEASOF)
               VALUES (2, 1, 9), (3, 1, 5), (4, 1, 'soon'), (5, 2, 5), (6, 2, 5), (7, 3, 5);
           INSERT INTO ZFIPOSITION (Z_PK, ZFISTATEMENT, ZUNITS, ZDELETIONCOUNT)
               VALUES (1, 2, 7.5, 0), (2, 2, 3, NULL), (3, 2, NULL, 0), (4, 2, 0, 0),
                      (5, 2, 'many', 0), (6, 2, 9, 1), (7, 3, 1, 0), (8, 4, 1, 0),
                      (9, 5, 1, 0), (10, 6, NULL, 0), (11, 7, 1, 0);
           UPDATE ZACCOUNT SET ZDELETIONCOUNT = 1 WHERE Z_PK = 3;""",
    )
    assert _survey_of(bundle)["broker_shares"] == {
        "with_units": 2, "without_units": 3, "accounts": 1, "other": 1,
    }  # fmt: skip


def test_broker_cash(tmp_path: Path) -> None:
    bundle = _made_up(tmp_path, types=("BROKERAGENORMAL",) * 7)
    # a1's cash is one of its positions. a2's is a cent off one, and equals only a1's other
    # position. a3 has none, a4 zero, a5 text, a6 some in an older statement only. a7 has
    # no statement.
    _edit(
        bundle,
        """INSERT INTO ZFISTATEMENT (Z_PK, ZACCOUNT, ZDATEASOF, ZAVAILCASH)
               VALUES (1, 1, 5, 100), (2, 2, 5, 50), (3, 3, 5, NULL), (4, 4, 5, 0),
                      (5, 5, 5, 'lots'), (6, 6, 5, 70), (7, 6, 9, NULL);
           INSERT INTO ZFIPOSITION (Z_PK, ZFISTATEMENT, ZMARKETVALUE, ZDELETIONCOUNT)
               VALUES (1, 1, 100.004, 0), (2, 1, 50, 0), (3, 2, 50.01, 0), (4, 2, NULL, 0),
                      (5, 2, '50x', 0), (6, 2, 50, 1), (7, 2, NULL, 1), (8, 3, NULL, 0),
                      (9, 4, 0, 0), (10, 4, NULL, 0), (11, 6, 70, 0);""",
    )
    assert _survey_of(bundle)["broker_cash"] == {
        "none": 2, "zero": 1, "some": 2, "other": 1,
        "same_as_a_position": 1, "no_value_to_compare": 2,
    }  # fmt: skip


def test_placeholder_accounts(tmp_path: Path) -> None:
    bundle = _made_up(
        tmp_path,
        STxn("p1", "a1", 18, D, units=3.0, note="Placeholder"),
        STxn("p2", "a1", 18, D, units=4.0, note="placeholder"),
        STxn("p3", "a2", 18, D, units=5.0, note="a placeholder"),
        STxn("p-zero", "a3", 18, D, units=0.0, note="placeholder"),
        STxn("p-gone", "a3", 18, D, units=5.0, note="placeholder", deleted=True),
        STxn("p-lost", "a4", 18, D, units=5.0, note="placeholder"),
        types=("BROKERAGENORMAL",) * 4,
    )
    _edit(bundle, "UPDATE ZACCOUNT SET ZDELETIONCOUNT = 1 WHERE Z_PK = 4")
    result = _survey_of(bundle)
    assert result["placeholder_accounts"] == {"count": 2}
    assert result["placeholders"] == {"count": 4}


def test_split_transfers(tmp_path: Path) -> None:
    move, spend = SLine(Decimal("-5"), transfer=True), SLine(Decimal("-5"))
    bundle = _made_up(
        tmp_path,
        STxn("whole", "a1", 1, D, lines=(move,)),
        STxn("pay", "a1", 1, D, lines=(spend, move, spend)),
        STxn("pay-2", "a1", 1, D, lines=(move, spend)),
        STxn("both", "a1", 1, D, lines=(move, move)),
        STxn("spent", "a1", 1, D, lines=(spend, spend)),
        STxn("trimmed", "a1", 1, D, lines=(move, spend)),
        STxn("shares", "a1", 2, D, lines=(move, spend)),
        STxn("gone", "a1", 1, D, lines=(move, spend), deleted=True),
        STxn("due", "a1", 1, D, lines=(move, spend), scheduled=True),
        STxn("odd", "a1", 1, D, lines=(move, spend)),
    )
    # "odd" has a row that isn't one of the lines the import reads.
    _edit(
        bundle,
        """UPDATE ZCASHFLOWTRANSACTIONENTRY SET ZDELETIONCOUNT = 1 WHERE ZGUID = 'trimmed-entry-1';
           UPDATE ZCASHFLOWTRANSACTIONENTRY SET Z_ENT = NULL WHERE ZGUID = 'odd-entry-1';""",
    )
    assert _survey_of(bundle)["split_transfers"] == {
        "one_line": 3, "several_lines_one_transfer": 2, "several_lines_several_transfers": 1,
    }  # fmt: skip


def test_account_marks(tmp_path: Path) -> None:
    bundle = _made_up(tmp_path, types=("CHECKING",) * 5)
    marks = ("1, 0, 1, 1", "0, 0, 1, 1", "0, 0, 1, 1", "'no', 0, NULL, 1234", "0, 1, 0, 0")
    for pk, values in enumerate(marks, 1):
        _edit(
            bundle,
            f"""UPDATE ZACCOUNT SET (ZACTIVE, ZCLOSED, ZUSEDINREPORTS, ZUSEDINAUTOUPDATES)
                    = ({values}) WHERE Z_PK = {pk};
                UPDATE ZACCOUNT SET ZDELETIONCOUNT = 1 WHERE Z_PK = 5;""",
        )
    assert _survey_of(bundle)["account_marks"] == {
        "active=1 closed=0 reports=1 updates=1": 1,
        "active=0 closed=0 reports=1 updates=1": 2,
        "active=other closed=0 reports=null updates=other": 1,
    }


def test_account_yes_no(tmp_path: Path) -> None:
    bundle = _made_up(tmp_path, types=("CHECKING",) * 4)
    # Account 1 is open, 2 closed, 3 open but not active, 4 deleted. Only ZACTIVE, ZCLOSED and
    # ZUSEDINREPORTS are yes-or-no columns that differ between live accounts.
    _edit(
        bundle,
        """ALTER TABLE ZACCOUNT ADD COLUMN "ZZ-SECRET COLUMN" INTEGER;
           UPDATE ZACCOUNT SET ZACTIVE = Z_PK = 1, ZCLOSED = Z_PK = 2, ZTAXABLE = Z_PK <> 4,
               ZAUTORECONCILE = Z_PK - 1,
               ZSYNCWITHCLOUD = CASE Z_PK WHEN 1 THEN 1 WHEN 2 THEN 'no' END,
               ZUSEDINREPORTS = CASE Z_PK WHEN 1 THEN 1 END, "ZZ-SECRET COLUMN" = Z_PK = 1,
               Z_OPT = Z_PK = 1, ZDELETIONCOUNT = CASE Z_PK WHEN 1 THEN 0 WHEN 4 THEN 1 END,
               ZCOSTBASISALGORITHMDEBT = Z_PK = 1, ZFINANCIALINSTITUTION = Z_PK = 1,
               ZPRIMARYUSEBUSINESS = Z_PK = 1, ZCURRENCY = Z_PK = 1, ZCREDITLIMIT = Z_PK = 1;""",
    )
    assert _survey_of(bundle)["account_yes_no"] == {
        "ZACTIVE=1 closed=0": 1, "ZACTIVE=0 closed=1": 1, "ZACTIVE=0 closed=0": 1,
        "ZCLOSED=0 closed=0": 2, "ZCLOSED=1 closed=1": 1,
        "ZUSEDINREPORTS=1 closed=0": 1, "ZUSEDINREPORTS=null closed=1": 1,
        "ZUSEDINREPORTS=null closed=0": 1,
    }  # fmt: skip


def test_account_yes_no_skips_the_same_columns_in_small_letters(tmp_path: Path) -> None:
    bundle = _made_up(tmp_path, types=("CHECKING", "CHECKING"))
    skipped = ("Z_OPT", "ZDELETIONCOUNT", "ZCOSTBASISALGORITHMDEBT", "ZPRIMARYUSEBUSINESS")
    _edit(
        bundle,
        """UPDATE ZACCOUNT SET ZACTIVE = Z_PK = 1, Z_OPT = Z_PK = 1,
               ZDELETIONCOUNT = CASE Z_PK WHEN 1 THEN 0 END,
               ZCOSTBASISALGORITHMDEBT = Z_PK = 1, ZPRIMARYUSEBUSINESS = Z_PK = 1;"""
        + "".join(f"ALTER TABLE ZACCOUNT RENAME COLUMN {c} TO {c.lower()};" for c in skipped),
    )
    assert _survey_of(bundle)["account_yes_no"] == {
        "ZACTIVE=1 closed=0": 1, "ZACTIVE=0 closed=0": 1,
    }  # fmt: skip


def test_account_yes_no_prints_only_the_yes_or_no_columns_of_the_schema(tmp_path: Path) -> None:
    bundle = _made_up(tmp_path, types=("CHECKING", "CHECKING"))
    con = sqlite3.connect(bundle / "data")
    try:
        columns = con.execute("PRAGMA table_info(ZACCOUNT)").fetchall()
    finally:
        con.close()
    # Every whole-number column holds 1 in one account and nothing in the other. Z_PK has to
    # differ, and an account is live only with a ZDELETIONCOUNT of 0 or nothing.
    numbers = [name for _, name, declared, *_ in columns if declared == "INTEGER"]
    ones = ", ".join(f"{name} = 1" for name in numbers if name not in ("Z_PK", "ZDELETIONCOUNT"))
    nothing = ", ".join(f"{name} = NULL" for name in numbers if name != "Z_PK")
    _edit(
        bundle,
        f"""UPDATE ZACCOUNT SET {ones}, ZDELETIONCOUNT = 0 WHERE Z_PK = 1;
            UPDATE ZACCOUNT SET {nothing} WHERE Z_PK = 2;""",
    )
    yes_or_no = (
        "ZACTIVE", "ZAUTORECONCILE", "ZCANDIDATENOCASHTRANSACTIONS", "ZCANDIDATESINGLEMUTUALFUND",
        "ZCLOSED", "ZCONFIRMATIONNEEDED", "ZDISPLAYVALUELINESHAVECOMPLETEDINITIALSETUP",
        "ZLOANHASBEENSETUP", "ZLOANHASOFFEREDTOCONVERTLIABILITY", "ZLOANUSEMATURITYDATE",
        "ZNOCASHTRANSACTIONS", "ZOFXPAYMENTSENABLED", "ZOFXTRANSFERDESTENABLED",
        "ZOFXTRANSFERSOURCEENABLED", "ZONLINEBANKINGACCOUNTINFOSESSIONNEEDED",
        "ZONLINEBANKINGACCOUNTISENABLED", "ZONLINEBANKINGACCOUNTISINBIDCHANGE",
        "ZONLINEBANKINGAWAITINGINITIALDOWNLOAD", "ZONLINEBANKINGCHANGEPINFIRSTCOMPLETED",
        "ZSHOWCREDITLIMITLINEINCHART", "ZSIMPLEINVESTING", "ZSINGLEMUTUALFUND",
        "ZSYNCRESETREQUIRED", "ZSYNCWITHCLOUD", "ZTAXABLE", "ZUSEDINAUTOUPDATES",
        "ZUSEDINREPORTS",
    )  # fmt: skip
    assert _survey_of(bundle)["account_yes_no"] == {
        f"{name}={value} closed={value}": 1 for name in yes_or_no for value in ("1", "null")
    }


@pytest.mark.parametrize(
    "missing", ["ALTER TABLE ZACCOUNT DROP COLUMN ZCLOSED", "DROP TABLE ZACCOUNT"]
)
def test_account_yes_no_without_its_table_or_column(tmp_path: Path, missing: str) -> None:
    bundle = _made_up(tmp_path)
    _edit(bundle, missing)
    assert _survey_of(bundle)["account_yes_no"] == {"unavailable": 1}


def test_missing_statements_table_affects_only_its_sections(tmp_path: Path) -> None:
    bundle = build_quicken(tmp_path, _spec_distinctive())
    full = _survey_of(bundle)
    _edit(bundle, "DROP TABLE ZFISTATEMENT")
    gone = {"broker_statement", "broker_shares", "broker_cash"}
    assert _survey_of(bundle) == full | {name: {"unavailable": 1} for name in gone}
    assert all(full[name] != {"unavailable": 1} for name in gone)


def test_main_not_a_quicken_file(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    bundle = tmp_path / "ZZ-Secret.quicken"
    bundle.mkdir()
    con = sqlite3.connect(bundle / "data")
    con.execute("CREATE TABLE other (x INTEGER)")
    con.commit()
    con.close()
    assert quicken_survey.main([str(bundle)]) == 1
    out = capsys.readouterr()
    assert out.err.strip() == "This file doesn't look like a Quicken data file."
    assert "Traceback" not in out.err


def test_main_copy_failure_prints_no_path(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    bundle = build_quicken(tmp_path, SynthQuicken(), name="ZZ-Secret-Name")

    def boom(*_a: object, **_k: object) -> None:
        raise PermissionError(13, "Permission denied", str(bundle / "data"))

    monkeypatch.setattr(quicken_survey.shutil, "copyfile", boom)
    assert quicken_survey.main([str(bundle)]) == 1
    out = capsys.readouterr()
    assert out.err.strip() == "Could not read the Quicken file."
    assert out.out == ""
    assert "ZZ-Secret-Name" not in out.err + out.out
    assert str(tmp_path) not in out.err + out.out
