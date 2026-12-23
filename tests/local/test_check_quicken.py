"""The local first-read script prints counts only and leaves nothing behind."""

import importlib.util
import tempfile
from datetime import date
from pathlib import Path
from types import SimpleNamespace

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


def test_check_quicken_accepts_relative_bundle(tmp_path, monkeypatch):
    bundle = _synthetic_bundle(tmp_path)
    denylist = tmp_path / "denylist.txt"
    denylist.write_text("", encoding="utf-8")
    monkeypatch.setenv("DUCKETS_DENYLIST", str(denylist))
    monkeypatch.chdir(tmp_path)

    assert check_quicken.main([str(bundle.relative_to(tmp_path))]) == 0


def _synthetic_bundle(tmp_path):
    spec = SynthQuicken(
        accounts=(SAccount("brk", "Test Brokerage", institution="Test Firm"),),
        securities=(SSecurity("qk", "Quokka Holdings Fund", "qkx", 4),),
        positions=(SPosition("pos", "brk", "qk"),),
        transactions=(STxn("buy", "brk", 3, date(2025, 1, 2), -100, 1, "pos"),),
    )
    return build_quicken(tmp_path / "Marmoset Family", spec)


def test_check_quicken_invalid_settings_print_class_only(tmp_path, monkeypatch, capsys):
    bundle = _synthetic_bundle(tmp_path)
    monkeypatch.setenv("DUCKETS_PORT", "Zanzibar-not-a-port")

    assert check_quicken.main([str(bundle)]) == 1

    out = capsys.readouterr()
    assert out.out == ""
    assert out.err == "Unexpected error: ValidationError\n"


def test_check_quicken_setup_failure_prints_class_only(tmp_path, monkeypatch, capsys):
    bundle = _synthetic_bundle(tmp_path)

    def refuse(*args, **kwargs):
        raise PermissionError(13, "Zanzibar", "/Users/marmoset/private")

    monkeypatch.setattr(check_quicken.tempfile, "TemporaryDirectory", refuse)

    assert check_quicken.main([str(bundle)]) == 1

    out = capsys.readouterr()
    assert out.out == ""
    assert out.err == "Unexpected error: PermissionError\n"


def test_check_quicken_registry_failure_closes_the_registry(tmp_path, monkeypatch, capsys):
    bundle = _synthetic_bundle(tmp_path)
    closed = []
    real_close = check_quicken.HouseholdRegistry.close

    def boom(registry, household_id):
        raise RuntimeError("Zanzibar /Users/marmoset/private")

    def close(registry):
        closed.append(True)
        real_close(registry)

    monkeypatch.setattr(check_quicken.HouseholdRegistry, "open", boom)
    monkeypatch.setattr(check_quicken.HouseholdRegistry, "close", close)

    assert check_quicken.main([str(bundle)]) == 1

    out = capsys.readouterr()
    assert out.err == "Unexpected error: RuntimeError\n"
    assert out.out == ""
    assert closed == [True]


def test_check_quicken_cleanup_failure_prints_class_only(tmp_path, monkeypatch, capsys):
    bundle = _synthetic_bundle(tmp_path)
    denylist = tmp_path / "denylist.txt"
    denylist.write_text("", encoding="utf-8")
    monkeypatch.setenv("DUCKETS_DENYLIST", str(denylist))
    ended_with = []

    class Broken:
        def __enter__(self):
            return tempfile.mkdtemp(dir=tmp_path)

        def __exit__(self, error_type, *_rest):
            ended_with.append(error_type)
            raise OSError("Zanzibar /Users/marmoset/private")

    # Only the script's own folders: the read makes one too, and must finish.
    monkeypatch.setattr(check_quicken, "tempfile", SimpleNamespace(TemporaryDirectory=Broken))

    assert check_quicken.main([str(bundle)]) == 1

    out = capsys.readouterr()
    assert out.err == "Unexpected error: OSError\n"
    # The check itself ended well: the first error is the first folder's clean-up.
    assert ended_with == [None, OSError]
    assert out.out.startswith("Read Quicken:")
