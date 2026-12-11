"""Tests for the count-only Quicken survey script."""

import importlib.util
import json
import sqlite3
from datetime import date
from pathlib import Path

import pytest

from tests.quicken.synth import (
    SAccount,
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
    con = sqlite3.connect(bundle / "data")
    try:
        result = quicken_survey.survey(con)
    finally:
        con.close()
    text = json.dumps(result)
    for secret in (
        "ZZ-SECRET", "GUID-", "ZZTICK", "123456AB7", "9988776655", "12345.67", "7654.32",
        "111.25", "5555.55",
    ):  # fmt: skip
        assert secret not in text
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
    con = sqlite3.connect(bundle / "data")
    try:
        assert printed == quicken_survey.survey(con)
    finally:
        con.close()
