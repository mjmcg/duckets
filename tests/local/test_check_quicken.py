"""The local first-read script prints counts only and leaves nothing behind."""

import importlib.util
import tempfile
from datetime import date
from pathlib import Path

from tests.quicken.synth import (
    SAccount,
    SPosition,
    SSecurity,
    STxn,
    SynthQuicken,
    build_quicken,
)

_SCRIPT = Path(__file__).parents[2] / "scripts" / "local" / "check_quicken.py"
_spec = importlib.util.spec_from_file_location("check_quicken", _SCRIPT)
assert _spec is not None and _spec.loader is not None
check_quicken = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(check_quicken)


def test_check_quicken_prints_counts_only(tmp_path, monkeypatch, capsys):
    spec = SynthQuicken(
        accounts=(
            SAccount(
                "brk",
                "Zanzibar Quokka Brokerage",
                institution="Test Firm",
                account_number="000000987654",
            ),
        ),
        securities=(SSecurity("qk", "Quokka Holdings Fund", "qkx", 4),),
        positions=(SPosition("pos", "brk", "qk"),),
        transactions=(STxn("buy", "brk", 3, date(2025, 1, 2), -1234.56, 7, "pos"),),
    )
    bundle = build_quicken(tmp_path / "Marmoset Family", spec)
    scratch = tmp_path / "tmp"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    denylist = tmp_path / "denylist.txt"
    denylist.write_text("", encoding="utf-8")
    monkeypatch.setenv("DUCKETS_DENYLIST", str(denylist))

    code = check_quicken.main([str(bundle)])

    out = capsys.readouterr()
    assert code == 0
    assert out.out.splitlines()[0].startswith("Read Quicken:")
    shown = (out.out + out.err).lower()
    for secret in ("zanzibar", "quokka", "marmoset", "987654", "1234.56", "1234", "qkx"):
        assert secret not in shown
    assert str(bundle).lower() not in shown
    assert list(scratch.iterdir()) == []
