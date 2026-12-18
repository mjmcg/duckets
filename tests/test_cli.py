from datetime import date
from pathlib import Path

import pytest
from sqlalchemy import func, select

from duckets.cli import main, mask_numbers
from duckets.db import make_engine, migrate, session_factory
from duckets.importers import pipeline
from duckets.importers.snapshot import parse_snapshot
from duckets.models.household import Account
from duckets.models.portfolio import HoldingSnapshot, ImportRun
from tests.quicken.synth import (
    SAccount,
    SPosition,
    SSecurity,
    STxn,
    SynthQuicken,
    build_quicken,
)

FIXTURES = Path(__file__).parent / "fixtures" / "synthetic"


@pytest.fixture
def cli_env(monkeypatch, settings, tmp_path):
    monkeypatch.setenv("DUCKETS_DATA_DIR", str(settings.data_dir))
    monkeypatch.setenv("DUCKETS_DENYLIST", str(settings.denylist))
    monkeypatch.setenv("DUCKETS_PRICES_ENABLED", "false")
    settings.denylist.write_text("", encoding="utf-8")
    return settings


def _distinctive_bundle(tmp_path) -> Path:
    day = date(2025, 1, 2)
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
        transactions=(STxn("buy", "brk", 3, day, -1234.56, 7, "pos"),),
    )
    return build_quicken(tmp_path / "Marmoset Family", spec)


def _two_account_bundle(tmp_path) -> Path:
    spec = SynthQuicken(
        accounts=(
            SAccount("a", "Test Brokerage 000000700010", institution="Test Firm"),
            SAccount("b", "Test Cash", institution="Test Firm"),
        ),
    )
    return build_quicken(tmp_path / "bundle", spec)


def _db_session(settings):
    engine = make_engine(settings.db_path)
    migrate(engine)
    return session_factory(engine)()


def test_serve_refuses_network_bind(capsys):
    assert main(["serve", "--host", "0.0.0.0"]) == 2
    assert "needs a password" in capsys.readouterr().err


def test_cli_read_quicken_prints_counts_only(cli_env, tmp_path, capsys):
    bundle = _distinctive_bundle(tmp_path)

    code = main(["read-quicken", "--file", str(bundle)])

    out = capsys.readouterr()
    assert code == 0
    assert out.out.splitlines()[0].startswith("Read Quicken:")
    shown = (out.out + out.err).lower()
    for secret in ("zanzibar", "quokka", "marmoset", "987654", "1234.56", "1234", "qkx"):
        assert secret not in shown
    assert str(bundle).lower() not in shown


def test_cli_read_quicken_without_a_path(cli_env, capsys):
    assert main(["read-quicken"]) == 2
    assert "No Quicken file is set. Use --file or DUCKETS_QUICKEN_PATH." in capsys.readouterr().err


def test_cli_read_quicken_expands_home_in_file(cli_env, tmp_path, monkeypatch, capsys):
    bundle = _distinctive_bundle(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))

    assert main(["read-quicken", "--file", "~/" + str(bundle.relative_to(tmp_path))]) == 0
    assert capsys.readouterr().out.splitlines()[0].startswith("Read Quicken:")


@pytest.mark.parametrize(
    "argv",
    [
        ["read-quicken", "{bundle}"],
        ["read-quicken", "--file", "{bundle}", "{bundle}"],
        ["read-quicken", "--bundle={bundle}"],
        ["import-snapshot", "{bundle}", "{bundle}"],
        ["refresh-prices", "{bundle}"],
        ["accounts", "{bundle}"],
        ["accounts", "--opening-mode", "1", "{bundle}"],
        ["accounts", "--opening-mode", "{bundle}", "quicken_lots"],
        ["accounts", "--opening-mode", "1", "Zanzibar"],
        ["accounts", "--opening-mode", "9" * 40, "quicken_lots"],
        ["accounts", "--opening-mode", "9223372036854775808", "quicken_lots"],
        ["accounts", "--opening-mode", "-1", "quicken_lots"],
        ["Zanzibar", "{bundle}"],
    ],
)
def test_cli_usage_errors_never_echo_arguments(cli_env, tmp_path, capsys, argv):
    bundle = _distinctive_bundle(tmp_path)
    argv = [part.format(bundle=bundle) for part in argv]

    with pytest.raises(SystemExit) as stop:
        main(argv)

    assert stop.value.code == 2
    err = capsys.readouterr().err
    assert "usage:" in err
    assert "Traceback" not in err
    for private in (str(bundle), bundle.name, "Marmoset", "Zanzibar", "9" * 20):
        assert private not in err


def test_cli_opening_mode_validates_with_a_safe_message(cli_env, capsys):
    with pytest.raises(SystemExit) as stop:
        main(["accounts", "--opening-mode", "1", "nonsense"])

    assert stop.value.code == 2
    err = capsys.readouterr().err
    assert "invalid MODE" in err
    assert "quicken_lots" in err
    assert "nonsense" not in err


def test_cli_serve_usage_errors_still_exit_2(capsys):
    with pytest.raises(SystemExit) as stop:
        main(["serve", "--port", "not-a-port"])

    assert stop.value.code == 2
    assert "usage:" in capsys.readouterr().err


@pytest.mark.parametrize("phrase", ["expected one argument", "expected 2 arguments"])
@pytest.mark.parametrize("command", [["read-quicken"], ["import-snapshot", "{x}"]])
def test_cli_usage_error_ignores_trusted_looking_suffix(cli_env, tmp_path, capsys, command, phrase):
    crafted = str(tmp_path / f"Marmoset Zanzibar {phrase}")
    argv = [part.format(x="data.csv") for part in command] + [crafted]

    with pytest.raises(SystemExit) as stop:
        main(argv)

    assert stop.value.code == 2
    err = capsys.readouterr().err
    assert err.endswith("error: unrecognized arguments\n")
    for private in (crafted, "Marmoset", "Zanzibar"):
        assert private not in err


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        (["read-quicken", "--file"], "argument --file: expected one argument"),
        (["accounts", "--opening-mode", "1"], "argument --opening-mode: expected 2 arguments"),
        (["import-snapshot"], "the following arguments are required: file"),
    ],
)
def test_cli_missing_arguments_keep_their_fixed_message(cli_env, capsys, argv, expected):
    with pytest.raises(SystemExit) as stop:
        main(argv)

    assert stop.value.code == 2
    assert capsys.readouterr().err.endswith(f"error: {expected}\n")


def test_cli_ambiguous_serve_option_never_echoes_it(capsys, tmp_path):
    crafted = f"--h={tmp_path}/Marmoset Zanzibar"

    with pytest.raises(SystemExit) as stop:
        main(["serve", crafted])

    assert stop.value.code == 2
    err = capsys.readouterr().err
    assert err.endswith("error: invalid arguments\n")
    for private in (crafted, "Marmoset", "Zanzibar"):
        assert private not in err


def test_cli_opening_mode_accepts_any_int64_id(cli_env, capsys):
    big = 10**18
    with _db_session(cli_env) as session:
        session.add(
            Account(
                id=big,
                name="Test Big",
                account_type="brokerage",
                tracking_mode="transactions",
                source="manual",
            )
        )
        padded = Account(
            name="Test Padded",
            account_type="brokerage",
            tracking_mode="transactions",
            source="manual",
        )
        session.add(padded)
        session.commit()
        padded_id = padded.id

    assert main(["accounts", "--opening-mode", str(big), "quicken_lots"]) == 0
    assert capsys.readouterr().out == f"Account {big}: opening mode quicken_lots.\n"
    assert main(["accounts", "--opening-mode", f"{'0' * 50}{padded_id}", "quicken_lots"]) == 0
    assert capsys.readouterr().out == f"Account {padded_id}: opening mode quicken_lots.\n"
    top = "9223372036854775807"
    assert main(["accounts", "--opening-mode", top, "quicken_lots"]) == 1
    assert capsys.readouterr().err == f"No account with id {top}.\n"
    with pytest.raises(SystemExit) as stop:
        main(["accounts", "--opening-mode", "9223372036854775808", "quicken_lots"])
    assert stop.value.code == 2
    with _db_session(cli_env) as session:
        assert session.get(Account, big).opening_mode == "quicken_lots"
        assert session.get(Account, padded_id).opening_mode == "quicken_lots"


def test_cli_unexpected_error_prints_class_only(cli_env, tmp_path, capsys, monkeypatch):
    bundle = _distinctive_bundle(tmp_path)

    def boom(session, engine_run):
        raise RuntimeError("Zanzibar 1234.56")

    monkeypatch.setattr(pipeline, "reconcile", boom)

    assert main(["read-quicken", "--file", str(bundle)]) == 1

    out = capsys.readouterr()
    assert out.err == "Unexpected error: RuntimeError\n"
    assert "Zanzibar" not in out.out + out.err
    assert "1234.56" not in out.out + out.err


def test_cli_import_snapshot_preview_then_commit(cli_env, capsys):
    csv = str(FIXTURES / "snapshot-basic.csv")

    assert main(["import-snapshot", csv]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[-1] == "Nothing was saved. Run again with --commit to save."
    with _db_session(cli_env) as session:
        assert session.scalar(select(func.count()).select_from(HoldingSnapshot)) == 0

    assert main(["import-snapshot", csv, "--commit"]) == 0
    assert capsys.readouterr().out.startswith("Saved: ")
    with _db_session(cli_env) as session:
        assert session.scalar(select(func.count()).select_from(HoldingSnapshot)) > 0


def test_cli_import_snapshot_refuses_commit_with_errors(cli_env, capsys):
    path = FIXTURES / "snapshot-errors.csv"
    problems = len(parse_snapshot(path.read_text(encoding="utf-8-sig"))[1])

    assert main(["import-snapshot", str(path), "--commit"]) == 1

    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == f"{problems} problems:"
    assert lines[1].startswith("line ")
    with _db_session(cli_env) as session:
        assert session.scalar(select(func.count()).select_from(HoldingSnapshot)) == 0
        assert session.scalar(select(func.count()).select_from(ImportRun)) == 0


def test_cli_refresh_prices_disabled(cli_env, capsys, monkeypatch):
    def fail(settings):
        pytest.fail("a registry was built")

    monkeypatch.setattr(pipeline, "build_registry", fail)

    assert main(["refresh-prices"]) == 0
    assert capsys.readouterr().out == "Prices are turned off (DUCKETS_PRICES_ENABLED=false).\n"


def test_cli_accounts_lists_then_confirms(cli_env, tmp_path, capsys):
    bundle = _two_account_bundle(tmp_path)
    assert main(["read-quicken", "--file", str(bundle)]) == 0
    capsys.readouterr()

    assert main(["accounts"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[-1] == "2 accounts to confirm."
    assert len(lines) == 3

    assert main(["accounts", "--confirm-all"]) == 0
    assert capsys.readouterr().out.splitlines()[-1] == "Confirmed 2 accounts."

    assert main(["accounts"]) == 0
    assert capsys.readouterr().out == "0 accounts to confirm.\n"


def test_cli_masks_long_numbers(cli_env, tmp_path, capsys):
    assert mask_numbers("Test 1234-5678-9012 Brokerage") == "Test …9012 Brokerage"
    assert mask_numbers("Joint 12345") == "Joint …2345"
    assert mask_numbers("Test 2024 Fund") == "Test 2024 Fund"
    assert mask_numbers("IRA 98 765 4321") == "IRA …4321"

    bundle = _two_account_bundle(tmp_path)
    assert main(["read-quicken", "--file", str(bundle)]) == 0
    capsys.readouterr()
    assert main(["accounts"]) == 0
    out = capsys.readouterr().out
    assert "Test Brokerage …0010" in out
    assert "000000700010" not in out


def test_cli_opening_mode(cli_env, capsys):
    with _db_session(cli_env) as session:
        ledger = Account(
            name="Test Ledger",
            account_type="brokerage",
            tracking_mode="transactions",
            source="manual",
        )
        held = Account(
            name="Test Held", account_type="brokerage", tracking_mode="holdings", source="manual"
        )
        session.add_all([ledger, held])
        session.commit()
        ledger_id, held_id = ledger.id, held.id

    assert main(["accounts", "--opening-mode", str(ledger_id), "quicken_lots"]) == 0
    assert capsys.readouterr().out == f"Account {ledger_id}: opening mode quicken_lots.\n"
    assert main(["accounts", "--opening-mode", str(held_id), "quicken_lots"]) == 1
    assert (
        capsys.readouterr().err
        == "An account tracked by holdings can't open from Quicken's lots.\n"
    )
    assert main(["accounts", "--opening-mode", "999", "quicken_lots"]) == 1
    assert capsys.readouterr().err == "No account with id 999.\n"
    with _db_session(cli_env) as session:
        assert session.get(Account, ledger_id).opening_mode == "quicken_lots"
        assert session.get(Account, held_id).opening_mode == "full_history"


_SNAPSHOT_HEADER = (
    "account,security,units,cost_basis,price,as_of,lot_acquired,lot_units,lot_cost_basis"
)


def test_cli_import_snapshot_masks_account_names(cli_env, tmp_path, capsys):
    csv = tmp_path / "snapshot.csv"
    csv.write_text(
        f"{_SNAPSHOT_HEADER}\nTest Plan 000000700010,abc,10,100,12.5,2026-06-30,,,\n",
        encoding="utf-8",
    )
    with _db_session(cli_env) as session:
        session.add(
            Account(
                name="Test Plan 000000700010",
                account_type="brokerage",
                tracking_mode="transactions",
                source="manual",
            )
        )
        session.commit()

    assert main(["import-snapshot", str(csv)]) == 1
    refused = capsys.readouterr()
    assert "…0010" in refused.err
    assert "000000700010" not in refused.out + refused.err

    new_csv = tmp_path / "new.csv"
    new_csv.write_text(
        f"{_SNAPSHOT_HEADER}\nTest Annuity 000000800020,abc,10,100,12.5,2026-06-30,,,\n",
        encoding="utf-8",
    )
    assert main(["import-snapshot", str(new_csv)]) == 0
    preview = capsys.readouterr().out
    assert "  Test Annuity …0020 (new)" in preview
    assert "000000800020" not in preview
