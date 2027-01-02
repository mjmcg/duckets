import errno
import getpass
import io
import logging
import os
import re
import ssl
import stat
import sys
import time
import warnings
from contextlib import closing, contextmanager
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from fastapi.testclient import TestClient
from sqlalchemy import func, select, text

from duckets.auth.directory import UserDirectory
from duckets.auth.passkeys import Passkey
from duckets.auth.sessions import SessionStore
from duckets.backups.archive import ACCOUNTS, Why, list_backups
from duckets.cli import _close_unserved_app, main, mask_numbers
from duckets.households.errors import HouseholdBusy, HouseholdUnavailable
from duckets.households.owner import OwnerLock
from duckets.households.registry import HouseholdRegistry, OpenHousehold
from duckets.households.settings import read_settings
from duckets.households.store import HouseholdList
from duckets.importers import pipeline
from duckets.importers.snapshot import parse_snapshot
from duckets.models.household import Account
from duckets.models.portfolio import HoldingSnapshot, ImportRun
from tests.backups.test_update import NOT_BACKED_UP, VERSION, ask_backup, make_older
from tests.conftest import connect_accounts, write_key_file
from tests.quicken.synth import (
    SAccount,
    SPosition,
    SSecurity,
    STxn,
    SynthQuicken,
    build_quicken,
)
from tests.test_keys import NOT_SET, WRONG_KEY, snapshot

FIXTURES = Path(__file__).parent / "fixtures" / "synthetic"
ADMIN_EMAIL = "admin@example.test"
OLD_PASSWORD = "Old-uncommon-secret-57391!"
NEW_PASSWORD = "New-uncommon-secret-8472!"


@pytest.fixture
def cli_env_empty(monkeypatch, settings):
    monkeypatch.setenv("DUCKETS_DATA_DIR", str(settings.data_dir))
    monkeypatch.setenv("DUCKETS_DENYLIST", str(settings.denylist))
    monkeypatch.setenv("DUCKETS_PRICES_ENABLED", "false")
    settings.denylist.write_text("", encoding="utf-8")
    return settings


@pytest.fixture
def cli_env(cli_env_empty):
    _create_household(cli_env_empty, "Existing household")
    return cli_env_empty


def _write_tls_pair(tmp_path, *, stem="synthetic", encrypted=False):
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    now = datetime.now(UTC)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(days=1))
        .sign(key, hashes.SHA256())
    )
    encryption = (
        serialization.BestAvailableEncryption(b"synthetic-password")
        if encrypted
        else serialization.NoEncryption()
    )
    cert_path = tmp_path / f"{stem}-cert.pem"
    key_path = tmp_path / f"{stem}-key.pem"
    cert_path.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            encryption,
        )
    )
    return cert_path, key_path


def _create_household(settings, name):
    registry = HouseholdRegistry(settings)
    try:
        return registry.create(name)
    finally:
        registry.close()


def _household_ids(settings):
    registry = HouseholdRegistry(settings, read_only=True)
    try:
        return registry.ids()
    finally:
        registry.close()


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


@contextmanager
def _db_session(settings, household_id=None):
    registry = HouseholdRegistry(settings, read_only=True)
    household = registry.open(household_id or registry.ids()[0])
    try:
        with household.factory() as session:
            yield session
    finally:
        household.engine.dispose()
        registry.close()


@contextmanager
def _db_write_session(settings, household_id=None):
    registry = HouseholdRegistry(settings)
    household = registry.open(household_id or registry.ids()[0])
    try:
        with household.writing(), household.factory() as session:
            yield session
    finally:
        registry.close()


def _one_household_id(settings):
    ids = _household_ids(settings)
    assert len(ids) == 1
    return ids[0]


def _seed_demo_run_for_zone(settings, time_zone):
    from duckets.dev.demo import seed_demo
    from duckets.households.settings import household_today_in_zone, set_time_zone
    from duckets.services.valuation import latest_engine_run

    with _db_write_session(settings) as session:
        seed_demo(session)
        set_time_zone(session, time_zone)
        run = latest_engine_run(session)
        assert run is not None
        run.as_of = household_today_in_zone(time_zone)
        session.commit()
        return run.id, run.as_of


def test_households_create_list_remove(cli_env_empty, capsys):
    _create_admin(cli_env_empty)
    assert main(["households", "create", "First 123456"]) == 0
    first = capsys.readouterr().out.strip()
    assert main(["households", "create", "Second"]) == 0
    second = capsys.readouterr().out.strip()

    assert main(["households"]) == 0
    assert capsys.readouterr().out.splitlines() == [
        f"{first}  First …3456",
        f"{second}  Second",
    ]

    first_file = cli_env_empty.data_dir / "households" / f"{first}.sqlite3"
    assert main(["households", "remove", first]) == 2
    out = capsys.readouterr()
    assert (out.out, out.err) == (
        "",
        f"This deletes household {first} from this Duckets. Your backups aren't changed. Duckets "
        "makes one more now and keeps it for 30 days, so make a Household export if you may want "
        "it later. Run again with --yes.\n",
    )
    assert first_file.is_file()
    assert _household_ids(cli_env_empty) == [first, second]
    assert list_backups(cli_env_empty) == []

    assert main(["households", "remove", first, "--yes"]) == 0
    out = capsys.readouterr()
    [made] = list_backups(cli_env_empty)
    assert (out.out, out.err) == (f"Deleted. The backup made first: {made.name}\n", "")
    assert made.why is Why.DELETE
    assert made.good_for(first)
    assert not first_file.exists()
    assert _household_ids(cli_env_empty) == [second]


def test_household_option_needed_with_two(cli_env_empty, capsys):
    first = _create_household(cli_env_empty, "First")
    _create_household(cli_env_empty, "Second")

    assert main(["accounts"]) == 2
    assert capsys.readouterr().err == (
        "Name a household with --household (see: duckets households).\n"
    )

    assert main(["accounts", "--household", first]) == 0
    assert capsys.readouterr().out == "0 accounts to confirm.\n"


def test_household_option_optional_with_one(cli_env, capsys):
    registry = HouseholdRegistry(cli_env)
    try:
        household = registry.open(registry.ids()[0])
        with household.writing(), household.factory() as session:
            session.add(
                Account(
                    name="Registry account",
                    account_type="BROKERAGE",
                    tracking_mode="transactions",
                    source="manual",
                )
            )
            session.commit()
    finally:
        registry.close()

    assert main(["accounts"]) == 0
    output = capsys.readouterr().out
    assert "Registry account" in output
    assert output.endswith("1 accounts to confirm.\n")


def test_household_option_write_targets_second_of_two(cli_env_empty, capsys):
    first = _create_household(cli_env_empty, "First")
    second = _create_household(cli_env_empty, "Second")
    registry = HouseholdRegistry(cli_env_empty)
    try:
        for household_id, name in ((first, "First account"), (second, "Second account")):
            household = registry.open(household_id)
            with household.writing(), household.factory() as session:
                session.add(
                    Account(
                        name=name,
                        account_type="BROKERAGE",
                        tracking_mode="transactions",
                        source="manual",
                    )
                )
                session.commit()
    finally:
        registry.close()

    # Each household has an account 1.
    assert main(["accounts", "--household", second, "--opening-mode", "1", "quicken_lots"]) == 0
    assert capsys.readouterr().out == "Account 1: opening mode quicken_lots.\n"

    with _db_session(cli_env_empty, first) as session:
        assert session.scalars(select(Account.opening_mode)).one() == "full_history"
    with _db_session(cli_env_empty, second) as session:
        assert session.scalars(select(Account.opening_mode)).one() == "quicken_lots"


@pytest.mark.parametrize(
    "command",
    [
        ["households", "remove", "{id}", "--yes"],
        ["households", "set", "{id}", "--no-price-key"],
    ],
)
def test_household_writes_reject_unlisted_valid_id(cli_env_empty, capsys, command):
    household_id = _create_household(cli_env_empty, "Removed")
    if "remove" in command:  # With its file still there, this would delete it.
        _create_admin(cli_env_empty)
        with closing(HouseholdRegistry(cli_env_empty)) as registry:
            with registry.holding(household_id):
                registry.remove(household_id)
    else:
        HouseholdList(cli_env_empty).remove(household_id)

    argv = [part.format(id=household_id) for part in command]
    assert main(argv) == 2
    out = capsys.readouterr()
    assert out.out == ""
    assert out.err == "No such household.\n"
    assert household_id not in out.out + out.err
    assert _household_ids(cli_env_empty) == []


@pytest.mark.parametrize("bad_id", ["../x", "ABCDEF0123456789", "0000000000000000"])
@pytest.mark.parametrize(
    "command",
    [
        ["read-quicken"],
        ["import-snapshot", "synthetic.csv"],
        ["refresh-prices"],
        ["accounts"],
    ],
)
def test_cli_bad_household_id_fixed_message(cli_env, capsys, monkeypatch, bad_id, command):
    monkeypatch.setenv("DUCKETS_PRICES_ENABLED", "true")

    assert main([*command, "--household", bad_id]) == 2

    out = capsys.readouterr()
    assert out.out == ""
    assert out.err == "No such household.\n"
    assert bad_id not in out.out + out.err


def test_set_price_key_reads_stdin_only(cli_env, capsys, monkeypatch):
    household_id = _one_household_id(cli_env)
    key = "synthetic-price-key"

    with pytest.raises(SystemExit) as stop:
        main(["households", "set", household_id, "--price-key", key])
    assert stop.value.code == 2
    assert key not in capsys.readouterr().err

    monkeypatch.setattr(sys, "stdin", io.StringIO(f"{key}\n"))
    assert main(["households", "set", household_id, "--price-key-stdin"]) == 0
    assert capsys.readouterr().out == "Price key set.\n"
    with _db_session(cli_env) as session:
        assert read_settings(session).finnhub_api_key == key

    assert main(["households", "set", household_id, "--no-price-key"]) == 0
    assert capsys.readouterr().out == "Price key cleared.\n"
    with _db_session(cli_env) as session:
        assert read_settings(session).finnhub_api_key is None


def test_set_price_key_refuses_empty_stdin(cli_env, capsys, monkeypatch):
    monkeypatch.setattr(sys, "stdin", io.StringIO("\n"))

    assert (
        main(
            [
                "households",
                "set",
                _one_household_id(cli_env),
                "--price-key-stdin",
            ]
        )
        == 2
    )
    assert capsys.readouterr().err == "No key on standard input.\n"
    with _db_session(cli_env) as session:
        assert read_settings(session).finnhub_api_key is None


def test_set_price_key_fails_closed_when_tty_input_cannot_be_hidden(cli_env, capsys, monkeypatch):
    from getpass import GetPassWarning

    class TtyInput(io.StringIO):
        def isatty(self):
            return True

    key = "synthetic-private-key"

    def warn_then_echo(_prompt):
        warnings.warn("terminal echo could not be disabled", GetPassWarning, stacklevel=2)
        return key

    monkeypatch.setattr(sys, "stdin", TtyInput())
    monkeypatch.setattr("duckets.cli.getpass.getpass", warn_then_echo)

    assert (
        main(
            [
                "households",
                "set",
                _one_household_id(cli_env),
                "--time-zone",
                "UTC",
                "--price-key-stdin",
            ]
        )
        == 2
    )
    out = capsys.readouterr()
    assert out.out == ""
    assert out.err == "The key can't be typed here without showing it. Pipe it in instead.\n"
    assert key not in out.out + out.err
    with _db_session(cli_env) as session:
        stored = read_settings(session)
        assert stored.time_zone == "America/New_York"
        assert stored.finnhub_api_key is None


def test_set_quicken_file_never_echoed(cli_env, tmp_path, capsys):
    path = tmp_path / "Marmoset Family" / "Private.quicken"
    household_id = _one_household_id(cli_env)

    assert (
        main(
            [
                "households",
                "set",
                household_id,
                "--quicken-file",
                str(path),
            ]
        )
        == 0
    )
    out = capsys.readouterr()
    assert out.out == "Quicken file set.\n"
    assert str(path) not in out.out + out.err
    assert "Marmoset" not in out.out + out.err
    with _db_session(cli_env) as session:
        assert read_settings(session).quicken_path == path

    assert main(["households", "set", household_id, "--no-quicken-file"]) == 0
    assert capsys.readouterr().out == "Quicken file cleared.\n"
    with _db_session(cli_env) as session:
        assert read_settings(session).quicken_path is None


def test_set_quicken_file_expanduser_failure_is_fixed(cli_env, capsys):
    assert (
        main(
            [
                "households",
                "set",
                _one_household_id(cli_env),
                "--quicken-file",
                "~nosuchuser/Private.quicken",
            ]
        )
        == 2
    )
    assert capsys.readouterr().err == "The Quicken file path can't be used.\n"
    with _db_session(cli_env) as session:
        assert read_settings(session).quicken_path is None


def test_set_time_zone_bad_value_saves_nothing(cli_env, tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(sys, "stdin", io.StringIO("synthetic-key\n"))
    path = tmp_path / "Private.quicken"

    assert (
        main(
            [
                "households",
                "set",
                _one_household_id(cli_env),
                "--time-zone",
                "Mars/Base",
                "--quicken-file",
                str(path),
                "--price-key-stdin",
            ]
        )
        == 2
    )
    out = capsys.readouterr()
    assert out.err == "unknown time zone\n"
    assert str(path) not in out.out + out.err
    assert "synthetic-key" not in out.out + out.err
    with _db_session(cli_env) as session:
        stored = read_settings(session)
        assert stored.time_zone == "America/New_York"
        assert stored.quicken_path is None
        assert stored.finnhub_api_key is None


def test_set_time_zone_reruns_engine_across_dates(cli_env, capsys):
    from duckets.households.settings import household_today_in_zone
    from duckets.models.results import EngineRun
    from duckets.services.valuation import latest_engine_run

    old_zone = "Etc/GMT+12"
    new_zone = "Etc/GMT-14"
    old_id, old_today = _seed_demo_run_for_zone(cli_env, old_zone)
    assert old_today != household_today_in_zone(new_zone)

    assert (
        main(
            [
                "households",
                "set",
                _one_household_id(cli_env),
                "--time-zone",
                new_zone,
            ]
        )
        == 0
    )
    assert capsys.readouterr().out == "Time zone set.\n"

    with _db_session(cli_env) as session:
        runs = session.scalars(select(EngineRun).order_by(EngineRun.id)).all()
        current = latest_engine_run(session)
        assert len(runs) == 2
        assert current is not None
        assert current.id != old_id
        assert current.as_of == household_today_in_zone(new_zone)


def test_set_time_zone_reports_failed_rerun_and_keeps_its_summary_safe(
    cli_env, capsys, monkeypatch
):
    from duckets.engine.errors import EngineError
    from duckets.models.results import EngineRun
    from duckets.portfolio import runner
    from duckets.services.valuation import latest_engine_run

    old_zone = "Etc/GMT+12"
    new_zone = "Etc/GMT-14"
    old_id, _ = _seed_demo_run_for_zone(cli_env, old_zone)
    private = "Zanzibar 987654 /Users/marmoset/Family.quicken"

    def fail(_facts):
        raise EngineError(private)

    monkeypatch.setattr(runner.engine, "run", fail)

    assert (
        main(
            [
                "households",
                "set",
                _one_household_id(cli_env),
                "--time-zone",
                new_zone,
            ]
        )
        == 0
    )
    out = capsys.readouterr()
    assert out.out == (
        "Time zone set. The numbers couldn't be recalculated; they will be on the next "
        "Quicken read.\n"
    )
    assert private not in out.out + out.err

    with _db_session(cli_env) as session:
        runs = session.scalars(select(EngineRun).order_by(EngineRun.id)).all()
        assert read_settings(session).time_zone == new_zone
        assert latest_engine_run(session).id == old_id
        assert runs[-1].status == "failed"
        assert runs[-1].summary == '{"error": "EngineError"}'
        assert all(fragment not in runs[-1].summary for fragment in ("Zanzibar", "987654"))


def test_household_set_rejects_missing_and_conflicting_options(cli_env, capsys):
    household_id = _one_household_id(cli_env)

    with pytest.raises(SystemExit) as stop:
        main(["households", "set", household_id])
    assert stop.value.code == 2
    assert capsys.readouterr().err.endswith("error: name at least one setting to change\n")

    with pytest.raises(SystemExit) as stop:
        main(
            [
                "households",
                "set",
                household_id,
                "--quicken-file",
                "synthetic",
                "--no-quicken-file",
            ]
        )
    assert stop.value.code == 2
    assert capsys.readouterr().err.endswith(
        "error: use only one of --quicken-file and --no-quicken-file\n"
    )


def test_commands_refuse_while_served(cli_env, capsys):
    from duckets.dev.demo import _main as demo_main

    _create_admin(cli_env)  # So reset-admin gets past its check for an accounts file.
    registry = HouseholdRegistry(cli_env)
    try:
        household_id = registry.ids()[0]
        commands = [
            ["read-quicken", "--household", household_id],
            ["import-snapshot", "synthetic.csv", "--household", household_id],
            ["refresh-prices"],
            ["accounts", "--household", household_id],
            ["households", "create", "Private household"],
            ["households", "remove", household_id, "--yes"],
            ["households", "set", household_id, "--no-price-key"],
            ["households", "export", household_id, "missing/holiday.sqlite3"],
            ["households", "import", "missing/holiday.sqlite3"],
            ["households", "spreadsheets", household_id, "missing/holiday.zip"],
            ["reset-admin", ADMIN_EMAIL],
            ["backup"],
            ["restore", "holiday.zip", "--household", household_id],
            ["restore", "holiday.zip", "--household", household_id, "--yes"],
            ["restore", "holiday.zip"],
            ["restore", "holiday.zip", "--yes"],
            ["serve"],
        ]
        for argv in commands:
            assert main(argv) == 2
            out = capsys.readouterr()
            assert out.out == ""
            assert out.err == (
                "Duckets is already running on this data folder. Stop it, then try again.\n"
            )

        assert demo_main() == 2
        assert capsys.readouterr().err == (
            "Duckets is already running on this data folder. Stop it, then try again.\n"
        )

        assert main(["households"]) == 0
        assert capsys.readouterr().out == f"{household_id}  Existing household\n"
    finally:
        registry.close()


def test_serve_on_an_owned_folder_prints_a_message(cli_env, capsys):
    registry = HouseholdRegistry(cli_env)
    try:
        assert main(["serve"]) == 2
    finally:
        registry.close()

    out = capsys.readouterr()
    assert out.out == ""
    assert out.err == ("Duckets is already running on this data folder. Stop it, then try again.\n")
    assert "Traceback" not in out.err


def test_serve_invalid_settings_print_a_fixed_message(cli_env, monkeypatch, capsys):
    monkeypatch.setenv("DUCKETS_PORT", "not-a-port")

    assert main(["serve"]) == 2
    assert capsys.readouterr().err == ("The settings are invalid; check the DUCKETS_ variables.\n")


@pytest.mark.parametrize("command", [["households"], ["accounts"], ["reset-admin", ADMIN_EMAIL]])
def test_other_commands_say_the_settings_are_invalid(cli_env, monkeypatch, capsys, command):
    monkeypatch.setenv("DUCKETS_BACKUP_DIR", "Marmoset/backups")

    assert main(command) == 2
    out = capsys.readouterr()
    assert out.out == ""
    assert out.err == "The settings are invalid; check the DUCKETS_ variables.\n"


@pytest.mark.parametrize("problem", ["no-key", "wrong-key"])
@pytest.mark.parametrize(
    "command",
    [
        *("serve", "households", "households create", f"reset-admin {ADMIN_EMAIL}", "backup"),
        *("restore holiday.zip --household 0123456789abcdef --yes", "backups holiday.zip", "demo"),
        "households remove not-an-id",
        "households export 0123456789abcdef missing/holiday.sqlite3",
        "households import missing/holiday.sqlite3",
        "households spreadsheets 0123456789abcdef missing/holiday.zip",
    ],
)
def test_commands_need_the_server_key(command, problem, cli_env, tmp_path, monkeypatch, capfd):
    import uvicorn

    from duckets.dev.demo import _main as demo_main

    UserDirectory(cli_env).close()
    before = snapshot(cli_env.data_dir)
    calls = []
    monkeypatch.setattr(uvicorn, "run", lambda *args, **kwargs: calls.append((args, kwargs)))
    if problem == "no-key":
        monkeypatch.delenv("DUCKETS_KEY_FILE")
        message = NOT_SET
    else:
        monkeypatch.setenv("DUCKETS_KEY_FILE", str(write_key_file(tmp_path / "other.key")))
        message = WRONG_KEY
    capfd.readouterr()

    if command == "demo":
        code = demo_main()
    else:
        argv = command.split()
        code = main([*argv, "New household"] if argv[-1] == "create" else argv)

    assert (code, capfd.readouterr()) == (2, ("", f"{message}\n"))
    assert calls == []
    assert snapshot(cli_env.data_dir) == before


def _create_admin(settings, *others):
    """Make the first user, who is an Admin, then any others, who aren't."""
    directory = UserDirectory(settings)
    try:
        return [
            directory.create_user(email, "Test Person", OLD_PASSWORD)
            for email in (ADMIN_EMAIL, *others)
        ]
    finally:
        directory.close()


def _stored_resets(settings):
    with closing(connect_accounts(settings)) as connection:
        return connection.execute("SELECT COUNT(*) FROM reset_token").fetchone()[0]


def _reset_link(output):
    """Check the whole of what reset-admin prints, and return its link."""
    link = output.splitlines()[1]
    assert output == (
        "Start Duckets, then open this link within 24 hours to choose a new password or passkey:\n"
        f"{link}\n"
        "If you open Duckets at another address, use that address with the same ending.\n"
        "Anyone with this link can take over the account. It works once.\n"
    )
    return link


def _app_client(app):
    return TestClient(
        app,
        base_url="https://localhost",
        client=("127.0.0.1", 50000),
        headers={"X-Duckets-Request": "1"},
    )


def test_reset_admin_prints_a_link_that_works(cli_env_empty, tmp_path, capsys, caplog):
    from duckets.app import create_app

    caplog.set_level(logging.DEBUG)
    [user_id] = _create_admin(cli_env_empty)
    directory = UserDirectory(cli_env_empty)
    try:
        directory.add_passkey(
            user_id,
            Passkey(
                id=b"lost-passkey",
                user_id=user_id,
                rp_id="localhost",
                user_handle=bytes.fromhex(user_id),
                public_key=b"synthetic-public-key",
                sign_count=0,
                name="Lost passkey",
                created_at=datetime.now(UTC),
            ),
        )
        with directory.transaction() as connection:
            connection.exec_driver_sql(
                "INSERT INTO totp_credential (user_id, secret, last_step) VALUES (?, ?, ?)",
                (user_id, "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP", 1),
            )
        _token, old_session = SessionStore(directory).start(
            user_id,
            kind="browser",
            device="Lost browser",
            how="password",
            address="127.0.0.1",
        )
        assert directory.totp_on(user_id) is True
    finally:
        directory.close()
    capsys.readouterr()

    assert main(["reset-admin", f" {ADMIN_EMAIL.upper()} "]) == 0

    out = capsys.readouterr()
    token = _reset_link(out.out).removeprefix("http://localhost:8423/reset/")
    assert len(token) == 43
    assert out.err == ""
    assert token not in caplog.text
    assert ADMIN_EMAIL not in (out.out + caplog.text).casefold()

    app = create_app(cli_env_empty, web_dist=tmp_path / "dist")
    with _app_client(app) as client:
        finished = client.post(f"/api/auth/reset/{token}", json={"password": NEW_PASSWORD})
        assert finished.status_code == 200
        assert client.get("/api/auth/me").json()["is_admin"] is True
        directory = app.state.directory
        assert directory.verify_password(user_id, OLD_PASSWORD) is False
        assert directory.verify_password(user_id, NEW_PASSWORD) is True
        assert directory.list_passkeys(user_id) == []
        assert directory.totp_on(user_id) is False
        assert old_session.id not in {session.id for session in app.state.sessions.list(user_id)}

        again = client.post(f"/api/auth/reset/{token}", json={"password": OLD_PASSWORD})
        assert again.status_code == 404
        assert again.json()["error"]["code"] == "reset_invalid"
        assert directory.verify_password(user_id, NEW_PASSWORD) is True


def test_reset_admin_unlocks_a_lone_admin(cli_env_empty, tmp_path, capsys):
    from duckets.app import create_app

    [user_id] = _create_admin(cli_env_empty)

    def started():
        return _app_client(create_app(cli_env_empty, web_dist=tmp_path / "dist"))

    def try_password(client, password):
        body = {"email": ADMIN_EMAIL, "password": password}
        return client.post("/api/auth/sign-in", json=body).status_code

    for _start in range(2):  # A restart forgets the wait, not the wrong tries.
        with started() as client:
            for _try in range(5):
                assert try_password(client, "Not-the-password-4821!") == 401
    with started() as client:
        assert try_password(client, OLD_PASSWORD) == 401
    capsys.readouterr()

    assert main(["reset-admin", ADMIN_EMAIL]) == 0
    token = _reset_link(capsys.readouterr().out).removeprefix("http://localhost:8423/reset/")
    with started() as client:
        finished = client.post(f"/api/auth/reset/{token}", json={"password": NEW_PASSWORD})
        assert finished.status_code == 200
        assert client.post("/api/auth/sign-out").status_code == 204

        assert try_password(client, NEW_PASSWORD) == 200
        assert client.get("/api/auth/me").json()["id"] == user_id


@pytest.mark.parametrize(
    "email",
    ["nobody@example.test", "member@example.test", "not-an-address"],
    ids=["unknown", "not-an-admin", "invalid"],
)
def test_reset_admin_refuses_anyone_else(email, cli_env_empty, capsys, caplog):
    caplog.set_level(logging.DEBUG)
    _create_admin(cli_env_empty, "member@example.test")
    capsys.readouterr()

    assert main(["reset-admin", email]) == 1

    out = capsys.readouterr()
    assert (out.out, out.err) == ("", "No Admin has that email address.\n")
    assert email not in caplog.text
    assert _stored_resets(cli_env_empty) == 0


def test_reset_admin_needs_no_session(cli_env_empty, capsys):
    _create_admin(cli_env_empty)
    with closing(connect_accounts(cli_env_empty)) as connection:
        assert connection.execute("SELECT COUNT(*) FROM session").fetchone() == (0,)
    capsys.readouterr()

    assert main(["reset-admin", ADMIN_EMAIL]) == 0

    _reset_link(capsys.readouterr().out)
    assert _stored_resets(cli_env_empty) == 1


@pytest.mark.parametrize("folder", ["missing", "without-accounts"])
def test_reset_admin_without_an_accounts_file_creates_nothing(folder, cli_env_empty, capsys):
    if folder == "without-accounts":
        _create_household(cli_env_empty, "Existing household")
        before = snapshot(cli_env_empty.data_dir)

    assert main(["reset-admin", ADMIN_EMAIL]) == 1

    out = capsys.readouterr()
    assert (out.out, out.err) == (
        "",
        "No one has set up sign-in in this data folder. Check DUCKETS_DATA_DIR.\n",
    )
    if folder == "missing":
        assert not cli_env_empty.data_dir.exists()
    else:
        assert snapshot(cli_env_empty.data_dir) == before


@pytest.mark.parametrize(
    ("problem", "code", "message"),
    [
        ("linked-households", 2, "The data folder can't be used."),
        ("accounts-refused", 2, "The data folder can't be used."),
        ("newer-accounts", 1, "Unexpected error: CommandError"),
    ],
)
def test_reset_admin_that_cannot_open_the_data_lets_go_of_the_folder(
    problem, code, message, cli_env_empty, tmp_path, monkeypatch, capsys
):
    _create_admin(cli_env_empty)
    if problem == "linked-households":
        cli_env_empty.households_dir.symlink_to(tmp_path, target_is_directory=True)
    elif problem == "accounts-refused":

        def refuse(_settings):
            raise PermissionError(13, "synthetic", "/private/synthetic")

        monkeypatch.setattr("duckets.auth.directory.UserDirectory", refuse)
    else:
        with closing(connect_accounts(cli_env_empty)) as connection, connection:
            connection.execute("UPDATE alembic_version SET version_num = 'i9999'")

    assert main(["reset-admin", ADMIN_EMAIL]) == code

    out = capsys.readouterr()
    assert (out.out, out.err) == ("", f"{message}\n")
    OwnerLock.acquire(cli_env_empty).release()


@pytest.mark.parametrize(
    ("variables", "address"),
    [
        ({}, "http://localhost:8423"),
        (
            {"HOST": "0.0.0.0", "HOSTS": '["home.example.test"]', "TLS": "yes"},
            "https://home.example.test:8423",
        ),
        (
            {"HOSTS": '["home.example.test"]', "TRUSTED_PROXIES": '["127.0.0.2"]'},
            "https://home.example.test",
        ),
        ({"TLS": "yes", "PORT": "9123"}, "https://localhost:9123"),
        ({"HOST": "0.0.0.0"}, "http://localhost:8423"),
        ({"HOST": "0.0.0.0", "TLS": "yes"}, "https://localhost:8423"),
    ],
    ids=[
        "default",
        "name-with-certificate",
        "name-behind-proxy",
        "certificate-on-this-computer",
        "network-without-a-name",
        "network-without-a-name-with-certificate",
    ],
)
def test_reset_admin_link_uses_the_served_address(
    variables, address, cli_env_empty, tmp_path, monkeypatch, capsys
):
    _create_admin(cli_env_empty)
    for name, value in variables.items():
        if name == "TLS":
            monkeypatch.setenv("DUCKETS_TLS_CERT", str(tmp_path / "cert.pem"))
            monkeypatch.setenv("DUCKETS_TLS_KEY", str(tmp_path / "key.pem"))
        else:
            monkeypatch.setenv(f"DUCKETS_{name}", value)

    assert main(["reset-admin", ADMIN_EMAIL]) == 0

    link = _reset_link(capsys.readouterr().out)
    assert link.rpartition("/")[0] == f"{address}/reset"


def test_reset_link_stops_when_the_admin_is_demoted(cli_env_empty, tmp_path, capsys):
    from duckets.app import create_app

    user_id, other_id = _create_admin(cli_env_empty, "other@example.test")
    assert main(["reset-admin", ADMIN_EMAIL]) == 0
    token = _reset_link(capsys.readouterr().out).rpartition("/")[2]

    app = create_app(cli_env_empty, web_dist=tmp_path / "dist")
    with _app_client(app) as client:
        assert client.get(f"/api/auth/reset/{token}").status_code == 200
        app.state.directory.set_admin(other_id, True)
        app.state.directory.set_admin(user_id, False)

        assert client.get(f"/api/auth/reset/{token}").status_code == 404
        refused = client.post(f"/api/auth/reset/{token}", json={"password": NEW_PASSWORD})
        assert refused.status_code == 404
        assert app.state.directory.verify_password(user_id, OLD_PASSWORD) is True


def test_serve_help_documents_forwarded_proto(capsys):
    with pytest.raises(SystemExit) as stop:
        main(["serve", "--help"])

    assert stop.value.code == 0
    output = capsys.readouterr().out
    assert "DUCKETS_TRUSTED_PROXIES" in output
    assert "X-Forwarded-Proto" in output
    assert "X-Forwarded-For" in output
    assert "public Host" in output


def test_cli_refuses_abbreviated_new_options(cli_env, capsys):
    household_id = _one_household_id(cli_env)
    assert main(["accounts", "--household", household_id]) == 0
    assert capsys.readouterr().out == "0 accounts to confirm.\n"

    with pytest.raises(SystemExit) as stop:
        main(["accounts", "--house", household_id])

    assert stop.value.code == 2
    assert capsys.readouterr().err.endswith("error: unrecognized arguments\n")


@pytest.mark.parametrize(
    ("host", "password_ready", "trusted_proxies", "tls", "message"),
    [
        (
            "0.0.0.0",
            False,
            None,
            False,
            "Duckets only listens on this computer until someone can sign in and HTTPS is set up "
            "(DUCKETS_TLS_CERT and DUCKETS_TLS_KEY, or DUCKETS_TRUSTED_PROXIES).",
        ),
        (
            "0.0.0.0",
            True,
            None,
            False,
            "A non-loopback bind needs a Duckets TLS certificate (DUCKETS_TLS_CERT and "
            "DUCKETS_TLS_KEY).",
        ),
        (
            "127.0.0.1",
            False,
            '["127.0.0.2"]',
            False,
            "Duckets only listens on this computer until someone can sign in and HTTPS is set up "
            "(DUCKETS_TLS_CERT and DUCKETS_TLS_KEY, or DUCKETS_TRUSTED_PROXIES).",
        ),
        (
            "0.0.0.0",
            False,
            None,
            True,
            "Duckets only listens on this computer until someone can sign in and HTTPS is set up "
            "(DUCKETS_TLS_CERT and DUCKETS_TLS_KEY, or DUCKETS_TRUSTED_PROXIES).",
        ),
        (
            "0.0.0.0",
            True,
            '["127.0.0.2"]',
            False,
            "A non-loopback bind needs a Duckets TLS certificate (DUCKETS_TLS_CERT and "
            "DUCKETS_TLS_KEY).",
        ),
    ],
)
def test_serve_refuses_network_without_users_or_tls(
    host,
    password_ready,
    trusted_proxies,
    tls,
    message,
    tmp_path,
    monkeypatch,
    capsys,
):
    import uvicorn

    from duckets import app as app_module

    closed = []
    directory = SimpleNamespace(
        has_users=lambda: True,
        has_usable_sign_in=lambda _rp_ids: password_ready,
        close=lambda: closed.append("directory"),
    )
    households = SimpleNamespace(close=lambda: closed.append("households"))
    application = SimpleNamespace(
        state=SimpleNamespace(directory=directory, households=households),
    )
    monkeypatch.setattr(app_module, "create_app", lambda _settings: application)
    calls = []
    monkeypatch.setattr(uvicorn, "run", lambda app, **kwargs: calls.append((app, kwargs)))
    if trusted_proxies is not None:
        monkeypatch.setenv("DUCKETS_TRUSTED_PROXIES", trusted_proxies)
    if tls:
        cert = tmp_path / "cert.pem"
        key = tmp_path / "key.pem"
        cert.write_text("synthetic", encoding="utf-8")
        key.write_text("synthetic", encoding="utf-8")
        monkeypatch.setenv("DUCKETS_TLS_CERT", str(cert))
        monkeypatch.setenv("DUCKETS_TLS_KEY", str(key))

    assert main(["serve", "--host", host]) == 2
    assert capsys.readouterr().err == f"{message}\n"
    assert set(closed) == {"directory", "households"}
    assert calls == []


@pytest.mark.parametrize(("host_approved", "expected"), [(True, 0), (False, 2)])
def test_serve_network_readiness_counts_only_passkeys_on_configured_hosts(
    host_approved,
    expected,
    monkeypatch,
    capsys,
):
    import uvicorn

    from duckets import app as app_module

    seen = []
    monkeypatch.setenv("DUCKETS_TRUSTED_PROXIES", '["127.0.0.2"]')
    if host_approved:
        monkeypatch.setenv("DUCKETS_HOSTS", '["passkeys.example.test"]')

    def has_usable_sign_in(rp_ids):
        seen.append(rp_ids)
        return "passkeys.example.test" in rp_ids

    directory = SimpleNamespace(
        has_usable_sign_in=has_usable_sign_in,
        close=lambda: None,
    )
    application = SimpleNamespace(
        state=SimpleNamespace(directory=directory, households=SimpleNamespace(close=lambda: None)),
    )
    monkeypatch.setattr(app_module, "create_app", lambda _settings: application)
    calls = []
    monkeypatch.setattr(uvicorn, "run", lambda app, **kwargs: calls.append((app, kwargs)))

    assert main(["serve"]) == expected
    assert seen == [
        frozenset({"passkeys.example.test"}) if host_approved else frozenset(),
    ]
    assert application.state.network_exposed is True
    assert bool(calls) is host_approved
    capsys.readouterr()


def test_serve_network_readiness_excludes_only_localhost_passkey(
    cli_env_empty,
    tmp_path,
    monkeypatch,
    capsys,
):
    import uvicorn

    from duckets import app as app_module
    from duckets.app import create_app

    cli_env_empty.host = "0.0.0.0"
    cli_env_empty.hosts = ["localhost"]
    monkeypatch.setenv("DUCKETS_HOSTS", '["localhost"]')
    application = create_app(cli_env_empty, web_dist=tmp_path / "dist")
    user_id = application.state.directory.create_user(
        "localhost-only@example.test",
        "Localhost Only",
    )
    application.state.directory.add_passkey(
        user_id,
        Passkey(
            id=b"localhost-passkey",
            user_id=user_id,
            rp_id="localhost",
            user_handle=bytes.fromhex(user_id),
            public_key=b"synthetic-public-key",
            sign_count=0,
            name="Localhost passkey",
            created_at=datetime.now(UTC),
        ),
    )
    monkeypatch.setattr(app_module, "create_app", lambda _settings: application)
    calls = []
    monkeypatch.setattr(uvicorn, "run", lambda app, **kwargs: calls.append((app, kwargs)))

    assert main(["serve", "--host", "0.0.0.0"]) == 2
    assert capsys.readouterr().err.startswith(
        "Duckets only listens on this computer until someone can sign in and HTTPS is set up"
    )
    assert calls == []


@pytest.mark.parametrize("port", ["0", "99999"])
def test_serve_rejects_an_unusable_port(port, monkeypatch, capsys):
    import uvicorn

    from duckets import app as app_module

    monkeypatch.setattr(app_module, "create_app", lambda settings: object())
    monkeypatch.setattr(uvicorn, "run", lambda *args, **kwargs: None)

    assert main(["serve", "--port", port]) == 2
    assert capsys.readouterr().err == ("The settings are invalid; check the DUCKETS_ variables.\n")


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost", "::1"])
def test_serve_prints_localhost(host, monkeypatch, capsys):
    import uvicorn

    from duckets import app as app_module

    application = SimpleNamespace(state=SimpleNamespace())
    monkeypatch.setattr(app_module, "create_app", lambda settings: application)
    calls = []
    monkeypatch.setattr(
        uvicorn,
        "run",
        lambda app, **kwargs: calls.append((app, kwargs)),
    )

    assert main(["serve", "--host", host, "--port", "9123"]) == 0
    assert capsys.readouterr().out == ("Duckets is running at http://localhost:9123\n")
    assert calls == [
        (
            application,
            {
                "host": host,
                "port": 9123,
                "access_log": False,
                "proxy_headers": False,
            },
        )
    ]
    assert application.state.network_exposed is False


def test_serve_prints_the_bound_loopback_address(monkeypatch, capsys):
    import uvicorn

    from duckets import app as app_module

    application = SimpleNamespace(state=SimpleNamespace())
    monkeypatch.setattr(app_module, "create_app", lambda settings: application)
    calls = []
    monkeypatch.setattr(uvicorn, "run", lambda app, **kwargs: calls.append((app, kwargs)))

    assert main(["serve", "--host", "127.0.0.2", "--port", "9123"]) == 0
    assert capsys.readouterr().out == "Duckets is running at http://127.0.0.2:9123\n"
    assert calls[0][1]["host"] == "127.0.0.2"


def test_serve_network_with_tls_uses_tls13(tmp_path, monkeypatch, capsys):
    import uvicorn

    from duckets import app as app_module

    cert, key = _write_tls_pair(tmp_path)
    monkeypatch.setenv("DUCKETS_TLS_CERT", str(cert))
    monkeypatch.setenv("DUCKETS_TLS_KEY", str(key))
    directory = SimpleNamespace(has_users=lambda: True, has_usable_sign_in=lambda _rp_ids: True)
    application = SimpleNamespace(
        state=SimpleNamespace(directory=directory, households=SimpleNamespace()),
    )
    monkeypatch.setattr(app_module, "create_app", lambda _settings: application)
    calls = []
    monkeypatch.setattr(uvicorn, "run", lambda app, **kwargs: calls.append((app, kwargs)))

    assert main(["serve", "--host", "0.0.0.0", "--port", "9123"]) == 0
    options = calls[0][1]
    assert options["ssl_certfile"] == cert
    assert options["ssl_keyfile"] == key

    def reload_files():
        raise AssertionError("Uvicorn reloaded the TLS files after preflight")

    context = options["ssl_context_factory"](SimpleNamespace(), reload_files)
    assert context.minimum_version == ssl.TLSVersion.TLSv1_3
    captured = capsys.readouterr()
    assert captured.out == "Duckets is listening on 0.0.0.0:9123\n"
    assert captured.err == (
        "No approved names are set (DUCKETS_HOSTS), so requests from other computers will be "
        "refused.\n"
    )


def test_serve_trusted_proxy_passes_exact_forwarders(monkeypatch, capsys):
    import uvicorn

    from duckets import app as app_module

    monkeypatch.setenv("DUCKETS_TRUSTED_PROXIES", '["127.0.0.2"]')
    directory = SimpleNamespace(has_users=lambda: True, has_usable_sign_in=lambda _rp_ids: True)
    application = SimpleNamespace(
        state=SimpleNamespace(directory=directory, households=SimpleNamespace()),
    )
    monkeypatch.setattr(app_module, "create_app", lambda _settings: application)
    calls = []
    monkeypatch.setattr(uvicorn, "run", lambda app, **kwargs: calls.append((app, kwargs)))

    assert main(["serve"]) == 0
    assert calls == [
        (
            application,
            {
                "host": "127.0.0.1",
                "port": 8423,
                "access_log": False,
                "proxy_headers": True,
                "forwarded_allow_ips": ["127.0.0.2"],
            },
        )
    ]
    capsys.readouterr()


def test_serve_trusted_proxy_with_approved_name_prints_proxy_address(monkeypatch, capsys):
    import uvicorn

    from duckets import app as app_module

    monkeypatch.setenv("DUCKETS_TRUSTED_PROXIES", '["127.0.0.2"]')
    monkeypatch.setenv("DUCKETS_HOSTS", '["home.example.test"]')
    directory = SimpleNamespace(has_users=lambda: True, has_usable_sign_in=lambda _rp_ids: True)
    application = SimpleNamespace(
        state=SimpleNamespace(directory=directory, households=SimpleNamespace()),
    )
    monkeypatch.setattr(app_module, "create_app", lambda _settings: application)
    monkeypatch.setattr(uvicorn, "run", lambda *_args, **_kwargs: None)

    assert main(["serve"]) == 0
    captured = capsys.readouterr()
    assert captured.out == "Duckets is running at https://home.example.test\n"
    assert captured.err == ""


def test_non_loopback_proxy_requires_and_uses_tls(tmp_path, monkeypatch, capsys):
    import uvicorn

    from duckets import app as app_module

    cert, key = _write_tls_pair(tmp_path)
    monkeypatch.setenv("DUCKETS_TLS_CERT", str(cert))
    monkeypatch.setenv("DUCKETS_TLS_KEY", str(key))
    monkeypatch.setenv("DUCKETS_TRUSTED_PROXIES", '["127.0.0.2"]')
    directory = SimpleNamespace(
        has_users=lambda: True,
        has_usable_sign_in=lambda _rp_ids: True,
    )
    application = SimpleNamespace(
        state=SimpleNamespace(directory=directory, households=SimpleNamespace()),
    )
    monkeypatch.setattr(app_module, "create_app", lambda _settings: application)
    calls = []
    monkeypatch.setattr(uvicorn, "run", lambda app, **kwargs: calls.append((app, kwargs)))

    assert main(["serve", "--host", "0.0.0.0"]) == 0
    options = calls[0][1]
    assert options["proxy_headers"] is True
    assert options["forwarded_allow_ips"] == ["127.0.0.2"]
    assert options["ssl_certfile"] == cert
    assert options["ssl_keyfile"] == key
    capsys.readouterr()


def test_serve_direct_tls_with_approved_name_prints_usable_address(
    tmp_path,
    monkeypatch,
    capsys,
):
    import uvicorn

    from duckets import app as app_module

    cert, key = _write_tls_pair(tmp_path)
    monkeypatch.setenv("DUCKETS_TLS_CERT", str(cert))
    monkeypatch.setenv("DUCKETS_TLS_KEY", str(key))
    monkeypatch.setenv("DUCKETS_HOSTS", '["home.example.test"]')
    directory = SimpleNamespace(
        has_users=lambda: True,
        has_usable_sign_in=lambda _rp_ids: True,
    )
    application = SimpleNamespace(
        state=SimpleNamespace(directory=directory, households=SimpleNamespace()),
    )
    monkeypatch.setattr(app_module, "create_app", lambda _settings: application)
    monkeypatch.setattr(uvicorn, "run", lambda *_args, **_kwargs: None)

    assert main(["serve", "--host", "0.0.0.0", "--port", "9123"]) == 0
    captured = capsys.readouterr()
    assert captured.out == "Duckets is running at https://home.example.test:9123\n"
    assert captured.err == ""


def test_serve_loopback_tls_without_approved_name_keeps_https_link(
    tmp_path,
    monkeypatch,
    capsys,
):
    import uvicorn

    from duckets import app as app_module

    cert, key = _write_tls_pair(tmp_path)
    monkeypatch.setenv("DUCKETS_TLS_CERT", str(cert))
    monkeypatch.setenv("DUCKETS_TLS_KEY", str(key))
    application = SimpleNamespace(
        state=SimpleNamespace(
            directory=SimpleNamespace(),
            households=SimpleNamespace(),
        )
    )
    monkeypatch.setattr(app_module, "create_app", lambda _settings: application)
    monkeypatch.setattr(uvicorn, "run", lambda *_args, **_kwargs: None)

    assert main(["serve", "--host", "127.0.0.1", "--port", "9123"]) == 0
    captured = capsys.readouterr()
    assert captured.out == "Duckets is running at https://localhost:9123\n"
    assert captured.err == ""


def test_serve_loopback_tls_with_approved_name_keeps_local_link(
    tmp_path,
    monkeypatch,
    capsys,
):
    import uvicorn

    from duckets import app as app_module

    cert, key = _write_tls_pair(tmp_path)
    monkeypatch.setenv("DUCKETS_TLS_CERT", str(cert))
    monkeypatch.setenv("DUCKETS_TLS_KEY", str(key))
    monkeypatch.setenv("DUCKETS_HOSTS", '["home.example.test"]')
    application = SimpleNamespace(
        state=SimpleNamespace(
            directory=SimpleNamespace(),
            households=SimpleNamespace(),
        )
    )
    monkeypatch.setattr(app_module, "create_app", lambda _settings: application)
    monkeypatch.setattr(uvicorn, "run", lambda *_args, **_kwargs: None)

    assert main(["serve", "--host", "127.0.0.1", "--port", "9123"]) == 0
    captured = capsys.readouterr()
    assert captured.out == "Duckets is running at https://localhost:9123\n"
    assert captured.err == ""


def test_serve_proxy_with_own_tls_uses_proxy_address_without_port(
    tmp_path,
    monkeypatch,
    capsys,
):
    import uvicorn

    from duckets import app as app_module

    cert, key = _write_tls_pair(tmp_path)
    monkeypatch.setenv("DUCKETS_TLS_CERT", str(cert))
    monkeypatch.setenv("DUCKETS_TLS_KEY", str(key))
    monkeypatch.setenv("DUCKETS_TRUSTED_PROXIES", '["127.0.0.2"]')
    monkeypatch.setenv("DUCKETS_HOSTS", '["home.example.test"]')
    directory = SimpleNamespace(has_users=lambda: True, has_usable_sign_in=lambda _rp_ids: True)
    application = SimpleNamespace(
        state=SimpleNamespace(directory=directory, households=SimpleNamespace()),
    )
    monkeypatch.setattr(app_module, "create_app", lambda _settings: application)
    monkeypatch.setattr(uvicorn, "run", lambda *_args, **_kwargs: None)

    assert main(["serve", "--host", "0.0.0.0", "--port", "9123"]) == 0
    captured = capsys.readouterr()
    assert captured.out == "Duckets is running at https://home.example.test\n"
    assert captured.err == ""


def test_serve_network_without_approved_names_warns(monkeypatch, capsys):
    import uvicorn

    from duckets import app as app_module

    monkeypatch.setenv("DUCKETS_TRUSTED_PROXIES", '["127.0.0.2"]')
    directory = SimpleNamespace(
        has_users=lambda: True,
        has_usable_sign_in=lambda _rp_ids: True,
    )
    application = SimpleNamespace(
        state=SimpleNamespace(directory=directory, households=SimpleNamespace()),
    )
    monkeypatch.setattr(app_module, "create_app", lambda _settings: application)
    monkeypatch.setattr(uvicorn, "run", lambda *_args, **_kwargs: None)

    assert main(["serve"]) == 0
    captured = capsys.readouterr()
    assert captured.out == "Duckets is listening on 127.0.0.1:8423\n"
    assert captured.err == (
        "No approved names are set (DUCKETS_HOSTS), so requests from other computers will be "
        "refused.\n"
    )


def test_serve_loopback_only_approved_name_still_warns(monkeypatch, capsys):
    import uvicorn

    from duckets import app as app_module

    monkeypatch.setenv("DUCKETS_TRUSTED_PROXIES", '["127.0.0.2"]')
    monkeypatch.setenv("DUCKETS_HOSTS", '["localhost"]')
    directory = SimpleNamespace(has_users=lambda: True, has_usable_sign_in=lambda _rp_ids: True)
    application = SimpleNamespace(
        state=SimpleNamespace(directory=directory, households=SimpleNamespace()),
    )
    monkeypatch.setattr(app_module, "create_app", lambda _settings: application)
    monkeypatch.setattr(uvicorn, "run", lambda *_args, **_kwargs: None)

    assert main(["serve"]) == 0
    captured = capsys.readouterr()
    assert captured.out == "Duckets is running at https://localhost\n"
    assert captured.err == (
        "No approved names are set (DUCKETS_HOSTS), so requests from other computers will be "
        "refused.\n"
    )


def test_directory_reports_usable_sign_in_on_approved_names(settings):
    directory = UserDirectory(settings)
    try:
        user_id = directory.create_user("passwordless@example.test", "Passwordless")
        assert directory.has_users() is True
        directory.add_passkey(
            user_id,
            Passkey(
                id=b"synthetic-passkey",
                user_id=user_id,
                rp_id="passkeys.example.test",
                user_handle=bytes.fromhex(user_id),
                public_key=b"synthetic-public-key",
                sign_count=0,
                name="Synthetic passkey",
                created_at=datetime.now(UTC),
            ),
        )
        assert directory.has_usable_sign_in(frozenset()) is False
        assert directory.has_usable_sign_in(frozenset({"passkeys.example.test"})) is True
        directory.create_user(
            "password@example.test",
            "Password User",
            "A-very-uncommon-secret-57391!",
        )
        assert directory.has_usable_sign_in(frozenset()) is True
    finally:
        directory.close()


@pytest.mark.parametrize("variable", ["DUCKETS_HOSTS", "DUCKETS_TRUSTED_PROXIES"])
def test_serve_invalid_network_setting_is_fixed(variable, cli_env, monkeypatch, capsys):
    monkeypatch.setenv(variable, "not-json")
    assert main(["serve"]) == 2
    assert capsys.readouterr().err == ("The settings are invalid; check the DUCKETS_ variables.\n")


def test_serve_missing_tls_file_closes_and_refuses(tmp_path, monkeypatch, capsys):
    import uvicorn

    from duckets import app as app_module

    closed = []
    directory = SimpleNamespace(
        has_users=lambda: True,
        has_usable_sign_in=lambda _rp_ids: True,
        close=lambda: closed.append("directory"),
    )
    application = SimpleNamespace(
        state=SimpleNamespace(
            directory=directory,
            households=SimpleNamespace(close=lambda: closed.append("households")),
        )
    )
    monkeypatch.setattr(app_module, "create_app", lambda _settings: application)
    monkeypatch.setattr(uvicorn, "run", lambda *_args, **_kwargs: None)
    cert = tmp_path / "missing-cert.pem"
    key = tmp_path / "missing-key.pem"
    monkeypatch.setenv("DUCKETS_TLS_CERT", str(cert))
    monkeypatch.setenv("DUCKETS_TLS_KEY", str(key))

    assert main(["serve", "--host", "0.0.0.0"]) == 2
    assert capsys.readouterr().err == ("The TLS certificate or key file can't be read.\n")
    assert set(closed) == {"directory", "households"}


def test_serve_missing_tls_file_prints_no_banner(tmp_path, monkeypatch, capsys):
    import uvicorn

    from duckets import app as app_module

    application = SimpleNamespace(
        state=SimpleNamespace(
            directory=SimpleNamespace(
                has_usable_sign_in=lambda _rp_ids: True,
                close=lambda: None,
            ),
            households=SimpleNamespace(close=lambda: None),
        )
    )
    monkeypatch.setattr(app_module, "create_app", lambda _settings: application)
    monkeypatch.setattr(uvicorn, "run", lambda *_args, **_kwargs: None)
    monkeypatch.setenv("DUCKETS_TLS_CERT", str(tmp_path / "missing-cert.pem"))
    monkeypatch.setenv("DUCKETS_TLS_KEY", str(tmp_path / "missing-key.pem"))

    assert main(["serve", "--host", "0.0.0.0"]) == 2
    assert capsys.readouterr().out == ""


def test_tls_loader_supplies_raising_password_callback(tmp_path, monkeypatch):
    from duckets.cli import _load_tls_files, _TLSKeyPasswordRequired

    cert = tmp_path / "cert.pem"
    key = tmp_path / "key.pem"
    cert.write_text("synthetic cert", encoding="utf-8")
    key.write_text("synthetic key", encoding="utf-8")
    loaded = []

    class Context:
        def __init__(self, _protocol):
            self.minimum_version = None

        def load_cert_chain(self, *, certfile, keyfile, password):
            loaded.append((certfile, keyfile, password))

    monkeypatch.setattr("duckets.cli.ssl.SSLContext", Context)
    context = _load_tls_files(cert, key)

    assert context is not None
    assert context.minimum_version == ssl.TLSVersion.TLSv1_3
    assert callable(loaded[0][2])
    with pytest.raises(_TLSKeyPasswordRequired):
        loaded[0][2]()


def test_serve_named_pipe_tls_key_is_refused_without_loading(
    tmp_path,
    monkeypatch,
    capsys,
):
    import uvicorn

    from duckets import app as app_module

    cert, _key = _write_tls_pair(tmp_path)
    key_fifo = tmp_path / "key.fifo"
    os.mkfifo(key_fifo)
    loads = []

    class Context:
        def __init__(self, _protocol):
            self.minimum_version = None

        def load_cert_chain(self, *, certfile, keyfile, password):
            loads.append((certfile, keyfile, password))

    monkeypatch.setattr("duckets.cli.ssl.SSLContext", Context)
    closed = []
    application = SimpleNamespace(
        state=SimpleNamespace(
            directory=SimpleNamespace(
                has_usable_sign_in=lambda _rp_ids: True,
                close=lambda: closed.append("directory"),
            ),
            households=SimpleNamespace(close=lambda: closed.append("households")),
        )
    )
    monkeypatch.setattr(app_module, "create_app", lambda _settings: application)
    calls = []
    monkeypatch.setattr(uvicorn, "run", lambda *args, **kwargs: calls.append((args, kwargs)))
    monkeypatch.setenv("DUCKETS_TLS_CERT", str(cert))
    monkeypatch.setenv("DUCKETS_TLS_KEY", str(key_fifo))

    assert main(["serve", "--host", "0.0.0.0"]) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == "The TLS certificate or key file can't be read.\n"
    assert set(closed) == {"directory", "households"}
    assert calls == []
    assert loads == []


@pytest.mark.parametrize("problem", ["mismatch", "encrypted"])
def test_serve_unloadable_tls_pair_closes_and_refuses(
    problem,
    tmp_path,
    monkeypatch,
    capsys,
):
    import uvicorn

    from duckets import app as app_module

    first_cert, first_key = _write_tls_pair(tmp_path, stem="first")
    if problem == "mismatch":
        _second_cert, key = _write_tls_pair(tmp_path, stem="second")
        cert = first_cert
    else:
        cert, key = _write_tls_pair(tmp_path, stem="encrypted", encrypted=True)
    closed = []
    directory = SimpleNamespace(
        has_users=lambda: True,
        has_usable_sign_in=lambda _rp_ids: True,
        close=lambda: closed.append("directory"),
    )
    application = SimpleNamespace(
        state=SimpleNamespace(
            directory=directory,
            households=SimpleNamespace(close=lambda: closed.append("households")),
        )
    )
    monkeypatch.setattr(app_module, "create_app", lambda _settings: application)
    calls = []
    monkeypatch.setattr(uvicorn, "run", lambda *args, **kwargs: calls.append((args, kwargs)))
    monkeypatch.setenv("DUCKETS_TLS_CERT", str(cert))
    monkeypatch.setenv("DUCKETS_TLS_KEY", str(key))

    assert main(["serve", "--host", "0.0.0.0"]) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == ("The TLS certificate or key file can't be read.\n")
    assert set(closed) == {"directory", "households"}
    assert calls == []


def test_serve_closes_before_readiness_error(monkeypatch):
    import uvicorn

    from duckets import app as app_module

    closed = []

    def fail(_rp_ids):
        raise RuntimeError("synthetic readiness failure")

    directory = SimpleNamespace(
        has_users=lambda: True,
        has_usable_sign_in=fail,
        close=lambda: closed.append("directory"),
    )
    application = SimpleNamespace(
        state=SimpleNamespace(
            directory=directory,
            households=SimpleNamespace(close=lambda: closed.append("households")),
        )
    )
    monkeypatch.setattr(app_module, "create_app", lambda _settings: application)
    monkeypatch.setattr(uvicorn, "run", lambda *_args, **_kwargs: None)
    monkeypatch.setenv("DUCKETS_TRUSTED_PROXIES", '["127.0.0.2"]')

    with pytest.raises(RuntimeError, match="synthetic readiness failure"):
        main(["serve", "--host", "127.0.0.1"])

    assert set(closed) == {"directory", "households"}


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


def test_cli_read_quicken_that_fails_says_why_without_the_path(cli_env, tmp_path, capsys):
    missing = tmp_path / "Zanzibar Quokka" / "Marmoset.quicken"

    assert main(["read-quicken", "--file", str(missing)]) == 1

    out = capsys.readouterr()
    assert out.out == "Duckets couldn't find the Quicken file. Nothing was changed.\n"
    for private in ("Zanzibar", "Quokka", "Marmoset", str(tmp_path)):
        assert private not in out.out + out.err
    with _db_session(cli_env) as session:
        assert session.scalars(select(ImportRun.status)).all() == ["failed"]


def test_cli_read_quicken_without_a_path(cli_env, capsys):
    assert main(["read-quicken"]) == 2
    assert "No Quicken file is set. Use --file." in capsys.readouterr().err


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
    assert err.endswith("error: unrecognized arguments\n")
    for private in (crafted, "Marmoset", "Zanzibar"):
        assert private not in err


def test_cli_opening_mode_accepts_any_int64_id(cli_env, capsys):
    big = 10**18
    with _db_write_session(cli_env) as session:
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


def test_a_snapshot_commit_while_the_household_is_busy_prints_the_busy_message(
    cli_env, capsys, monkeypatch
):
    csv = str(FIXTURES / "snapshot-basic.csv")
    real_writing = OpenHousehold.writing
    busy = True

    @contextmanager
    def busy_once(self, timeout=None):
        nonlocal busy
        if busy:
            busy = False
            raise HouseholdBusy
        with real_writing(self, timeout) as value:
            yield value

    monkeypatch.setattr(OpenHousehold, "writing", busy_once)

    assert main(["import-snapshot", csv, "--commit"]) == 1
    output = capsys.readouterr()
    assert output.out == ""
    assert output.err == "The household is busy; try again.\n"
    with _db_session(cli_env) as session:
        assert session.scalar(select(func.count()).select_from(ImportRun)) == 0


def test_cli_snapshot_commit_reports_a_failed_recalculation_but_saves(cli_env, capsys, monkeypatch):
    from duckets.engine.errors import EngineError
    from duckets.portfolio import runner

    csv = str(FIXTURES / "snapshot-basic.csv")

    def boom(_facts):
        raise EngineError("Synthetic private failure")

    monkeypatch.setattr(runner.engine, "run", boom)

    assert main(["import-snapshot", csv, "--commit"]) == 0
    assert capsys.readouterr().out.splitlines() == [
        "Saved: 3 holdings added, 0 changed, 0 lots removed.",
        "The numbers couldn't be recalculated; they will be on the next Quicken read or snapshot.",
    ]
    with _db_session(cli_env) as session:
        assert session.scalar(select(func.count()).select_from(ImportRun)) == 1
        assert session.scalar(select(func.count()).select_from(HoldingSnapshot)) == 3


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
    def fail(finnhub_api_key):
        pytest.fail("a registry was built")

    monkeypatch.setattr(pipeline, "build_registry", fail)

    assert main(["refresh-prices"]) == 0
    assert capsys.readouterr().out == "Prices are turned off (DUCKETS_PRICES_ENABLED=false).\n"


def test_refresh_prices_with_prices_off_still_rejects_an_unknown_household(cli_env, capsys):
    assert main(["refresh-prices", "--household", "missing"]) == 2
    output = capsys.readouterr()
    assert output.out == ""
    assert output.err == "No such household.\n"


def test_cli_accounts_lists_then_confirms(cli_env, tmp_path, capsys):
    bundle = _two_account_bundle(tmp_path)
    assert main(["read-quicken", "--file", str(bundle)]) == 0
    capsys.readouterr()

    assert main(["accounts"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[-1] == "2 accounts to confirm."
    assert len(lines) == 3

    with _db_write_session(cli_env) as session:
        for account in session.scalars(select(Account)):
            account.mapping_confirmed = True
        session.commit()

    assert main(["accounts"]) == 0
    assert capsys.readouterr().out == "0 accounts to confirm.\n"


def test_cli_accounts_cannot_confirm_them_all(cli_env, tmp_path, capsys):
    bundle = _two_account_bundle(tmp_path)
    assert main(["read-quicken", "--file", str(bundle)]) == 0
    capsys.readouterr()

    with pytest.raises(SystemExit) as stopped:
        main(["accounts", "--confirm-all"])

    assert stopped.value.code == 2
    output = capsys.readouterr()
    assert output.out == ""
    assert output.err.endswith("error: unrecognized arguments\n")
    with _db_session(cli_env) as session:
        assert session.scalars(select(Account.mapping_confirmed)).all() == [False, False]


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
    with _db_write_session(cli_env) as session:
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
    with _db_write_session(cli_env) as session:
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


def test_snapshot_preview_and_commit_show_removed(cli_env, tmp_path, capsys):
    initial = FIXTURES / "snapshot-basic.csv"
    corrected = tmp_path / "corrected.csv"
    corrected.write_text(
        initial.read_text()
        .replace(
            "Example Workplace Plan,abc,,,,2026-06-30,2025-01-02,4,40\n",
            "Example Workplace Plan,abc,,,,2026-06-30,2025-01-02,10,100\n",
        )
        .replace(
            "Example Workplace Plan,abc,,,,2026-06-30,2025-04-03,6,60\n",
            "",
        )
    )

    assert main(["import-snapshot", str(initial), "--commit"]) == 0
    capsys.readouterr()

    assert main(["import-snapshot", str(corrected)]) == 0
    assert capsys.readouterr().out.splitlines()[-2:] == [
        "0 holdings added, 1 changed, 1 lots removed.",
        "Nothing was saved. Run again with --commit to save.",
    ]

    assert main(["import-snapshot", str(corrected), "--commit"]) == 0
    assert capsys.readouterr().out.splitlines() == [
        "Saved: 0 holdings added, 1 changed, 1 lots removed."
    ]


def _household_log(settings, household_id):
    """Every column of the household's log but the id and time."""
    with _db_session(settings, household_id) as session:
        rows = session.execute(text("SELECT * FROM security_event ORDER BY id")).mappings()
        return [{key: row[key] for key in row if key not in {"id", "at"}} for row in rows]


def _accounts_log(settings):
    with closing(connect_accounts(settings)) as connection:
        cursor = connection.execute("SELECT * FROM security_event ORDER BY id")
        names = [column[0] for column in cursor.description]
        rows = [dict(zip(names, row, strict=True)) for row in cursor.fetchall()]
    return [{key: row[key] for key in row if key not in {"id", "at"}} for row in rows]


def _on_the_server(action, detail=None):
    """The household's row for something done by a command, where nobody signs in."""
    return {
        "actor_kind": "maintenance",
        "actor_id": None,
        "actor_name": None,
        "session_id": None,
        "device": None,
        "action": action,
        "subject_id": None,
        "subject_name": None,
        "detail": detail,
    }


@pytest.mark.parametrize(
    ("argv", "code"),
    [
        (["read-quicken"], 2),
        (["import-snapshot", str(FIXTURES / "snapshot-basic.csv")], 0),
        (["import-snapshot", str(FIXTURES / "snapshot-basic.csv"), "--commit"], 0),
        (["refresh-prices"], 0),
        (["accounts"], 0),
    ],
    ids=["read-quicken", "preview", "commit", "refresh-prices", "accounts"],
)
def test_a_command_that_reads_a_household_leaves_one_row(cli_env, argv, code):
    household_id = _one_household_id(cli_env)

    assert main(argv) == code

    assert _household_log(cli_env, household_id) == [_on_the_server("command_run", argv[0])]
    assert not cli_env.install_db_path.exists()


def test_a_quicken_read_by_command_leaves_one_row_not_two(cli_env, tmp_path):
    bundle = _distinctive_bundle(tmp_path)

    assert main(["read-quicken", "--file", str(bundle)]) == 0

    household_id = _one_household_id(cli_env)
    assert _household_log(cli_env, household_id) == [_on_the_server("command_run", "read-quicken")]


def test_a_command_is_logged_before_it_starts(cli_env, monkeypatch):
    logged_at_the_start = []

    def crash(_args, factory):
        with factory() as session:
            logged = session.execute(text("SELECT action, detail FROM security_event"))
            logged_at_the_start.extend(tuple(row) for row in logged)
        raise RuntimeError("synthetic")

    monkeypatch.setattr("duckets.cli._accounts", crash)

    assert main(["accounts"]) == 1
    assert logged_at_the_start == [("command_run", "accounts")]


def test_household_commands_are_logged(cli_env_empty, tmp_path, capsys, monkeypatch):
    assert main(["households", "create", "Example household"]) == 0
    household_id = capsys.readouterr().out.strip()
    created = _on_the_server("household_created")
    assert _household_log(cli_env_empty, household_id) == [created]

    settings = ["households", "set", household_id]
    file = str(tmp_path / "Example.quicken")
    due = [created]
    for _same_again in range(2):
        monkeypatch.setattr(sys, "stdin", io.StringIO("synthetic-key\n"))
        assert main([*settings, "--quicken-file", file, "--price-key-stdin"]) == 0
        due.append(_on_the_server("setting_changed", "quicken_file_set"))
        due.append(_on_the_server("setting_changed", "price_key_set"))
    assert main([*settings, "--no-quicken-file"]) == 0
    due.append(_on_the_server("setting_changed", "quicken_file_cleared"))
    assert main([*settings, "--no-price-key"]) == 0
    due.append(_on_the_server("setting_changed", "price_key_cleared"))
    assert _household_log(cli_env_empty, household_id) == due

    assert main(["households"]) == 0
    assert main([*settings, "--time-zone", "UTC"]) == 0
    monkeypatch.setattr(sys, "stdin", io.StringIO("synthetic-key\n"))
    assert main([*settings, "--quicken-file", "~nosuchuser/a.quicken"]) == 2
    assert main([*settings, "--quicken-file", file, "--time-zone", "Mars/Base"]) == 2
    assert _household_log(cli_env_empty, household_id) == due


def test_reset_admin_is_logged(cli_env_empty, capsys):
    [user_id] = _create_admin(cli_env_empty)

    assert main(["reset-admin", "nobody@example.test"]) == 1
    assert _accounts_log(cli_env_empty) == []
    assert main(["reset-admin", ADMIN_EMAIL]) == 0

    token = _reset_link(capsys.readouterr().out).rpartition("/")[2]
    [row] = _accounts_log(cli_env_empty)
    assert row == {
        **_on_the_accounts_file("reset_link_created"),
        "subject_id": user_id,
        "subject_email": ADMIN_EMAIL,
    }
    assert token not in str(row)


def _on_the_accounts_file(action, detail=None):
    return {
        "actor_kind": "maintenance",
        "actor_id": None,
        "actor_email": None,
        "session_id": None,
        "device": None,
        "address": None,
        "action": action,
        "outcome": "ok",
        "subject_id": None,
        "subject_email": None,
        "detail": detail,
    }


def test_removing_a_household_is_logged(cli_env, monkeypatch):
    _create_admin(cli_env)
    household_id = _one_household_id(cli_env)
    remove = ["households", "remove", household_id]

    assert main(remove) == 2  # Without --yes.
    with monkeypatch.context() as failing:

        def fail(_self, _household_id):
            raise OSError("synthetic")

        failing.setattr(HouseholdRegistry, "remove", fail)
        assert main([*remove, "--yes"]) == 1
    assert _accounts_log(cli_env) == []
    assert _household_ids(cli_env) == [household_id]

    assert main([*remove, "--yes"]) == 0
    assert _household_ids(cli_env) == []
    assert _accounts_log(cli_env) == [_on_the_accounts_file("household_deleted", household_id)]


BACKUP_NAME = r"duckets-full-\d{8}T\d{6}Z-hand\.zip"


@pytest.fixture
def backup_env(cli_env, tmp_path, monkeypatch):
    """One household, an Admin, and a backup folder that says it's on another disk."""
    _create_admin(cli_env)
    cli_env.backup_dir = tmp_path / "nas"
    cli_env.backup_dir.mkdir()
    monkeypatch.setenv("DUCKETS_BACKUP_DIR", str(cli_env.backup_dir))
    monkeypatch.setattr("duckets.backups.full.same_disk", lambda *_folders: False)
    return cli_env


def test_backup_command(backup_env, capsys, caplog):
    caplog.set_level(logging.DEBUG)

    assert main(["backup"]) == 0

    out = capsys.readouterr()
    [made] = os.listdir(backup_env.backup_dir)
    assert re.fullmatch(BACKUP_NAME, made)
    assert (out.out, out.err) == (f"Backup made: {made}\n", "")
    assert _accounts_log(backup_env) == [_on_the_accounts_file("backup_made", "hand")]
    assert str(backup_env.backup_dir) not in caplog.text
    OwnerLock.acquire(backup_env).release()


@pytest.mark.parametrize("folder", ["missing", "without-accounts"])
def test_backup_without_an_accounts_file_creates_nothing(folder, cli_env_empty, capsys):
    if folder == "without-accounts":
        _create_household(cli_env_empty, "Existing household")
        before = snapshot(cli_env_empty.data_dir)

    assert main(["backup"]) == 1

    out = capsys.readouterr()
    assert (out.out, out.err) == (
        "",
        "No one has set up sign-in in this data folder. Check DUCKETS_DATA_DIR.\n",
    )
    if folder == "missing":
        assert not cli_env_empty.data_dir.exists()
    else:
        assert snapshot(cli_env_empty.data_dir) == before


def test_backup_on_the_same_disk_says_so(cli_env, capsys):
    _create_admin(cli_env)

    assert main(["backup"]) == 0

    out = capsys.readouterr()
    [made] = os.listdir(cli_env.default_backup_folder)
    assert out.out == f"Backup made: {made}\n"
    assert out.err == (
        "This backup is on the same disk as your data, so losing that disk loses both. "
        "Set DUCKETS_BACKUP_DIR to a folder somewhere else.\n"
    )


def test_backup_into_a_folder_that_is_suddenly_empty(backup_env, capsys):
    assert main(["backup"]) == 0
    [made] = backup_env.backup_dir.iterdir()
    made.unlink()
    capsys.readouterr()

    assert main(["backup"]) == 0

    out = capsys.readouterr()
    assert out.out.startswith("Backup made: ")
    assert out.err == (
        "The backup folder was empty, and it wasn't before. "
        "If its drive isn't connected, connect it and run this again.\n"
    )
    assert main(["backup"]) == 0  # Now it has one, so there's nothing to say.
    assert capsys.readouterr().err == ""


def test_an_incomplete_backup_exits_1(backup_env, capsys):
    household_id = _one_household_id(backup_env)
    (backup_env.households_dir / f"{household_id}.sqlite3").unlink()

    assert main(["backup"]) == 1

    out = capsys.readouterr()
    [made] = os.listdir(backup_env.backup_dir)
    assert out.out == f"Backup made: {made}\n"
    assert out.err == f"Damaged or missing, so not in this backup: {household_id}\n"
    assert _accounts_log(backup_env) == [_on_the_accounts_file("backup_made", "hand")]
    assert main(["backups"]) == 0
    assert capsys.readouterr().out == f"{made}  1 household, incomplete\n"


@pytest.mark.parametrize(
    ("code", "sentence"),
    [
        ("folder_missing", "The backup folder isn't there. Is its drive connected?"),
        (
            "folder_empty",
            "The backup folder is empty, and it wasn't before. Is its drive connected?",
        ),
        ("folder_unusable", "Duckets can't write to the backup folder."),
        ("no_space", "There isn't enough free space for a backup."),
        ("copy_failed", "A file couldn't be copied. Try again."),
    ],
)
def test_a_failed_backup_says_why(code, sentence, backup_env, monkeypatch, capsys):
    from duckets.backups.full import BackupFailed

    if code == "folder_missing":
        backup_env.backup_dir.rmdir()
    else:

        def fail(*_args, **_kwargs):
            raise BackupFailed(code)

        monkeypatch.setattr("duckets.backups.full.write_full_backup", fail)

    assert main(["backup"]) == 1

    out = capsys.readouterr()
    assert (out.out, out.err) == ("", f"{sentence}\n")
    assert _accounts_log(backup_env) == []
    OwnerLock.acquire(backup_env).release()


def test_backup_that_cannot_open_the_data_lets_go_of_the_folder(backup_env, monkeypatch, capsys):
    def refuse(_settings):
        raise PermissionError(13, "synthetic", "/private/synthetic")

    with monkeypatch.context() as failing:
        failing.setattr("duckets.auth.directory.UserDirectory", refuse)
        assert main(["backup"]) == 2

    out = capsys.readouterr()
    assert (out.out, out.err) == ("", "The data folder can't be used.\n")
    assert os.listdir(backup_env.backup_dir) == []
    OwnerLock.acquire(backup_env).release()


def test_an_empty_accounts_file_is_not_backed_up(backup_env, capsys):
    """Opening it would fill it in, and the backup would look complete with nobody in it."""
    backup_env.install_db_path.write_bytes(b"")
    before = snapshot(backup_env.data_dir)

    assert main(["backup"]) == 1

    out = capsys.readouterr()
    assert (out.out, out.err) == (
        "",
        "No one has set up sign-in in this data folder. Check DUCKETS_DATA_DIR.\n",
    )
    assert snapshot(backup_env.data_dir) == before
    assert os.listdir(backup_env.backup_dir) == []


@pytest.fixture
def linked_work(backup_env, tmp_path):
    """Someone else's folder, which Duckets' working folder is a link to."""
    if os.name == "nt":
        pytest.skip("POSIX links")
    outside = tmp_path / "outside"
    (outside / "folder").mkdir(parents=True)
    (outside / "folder" / "kept").write_bytes(b"kept")
    (outside / "kept").write_bytes(b"kept")
    backup_env.work_dir.symlink_to(outside, target_is_directory=True)
    return outside


def test_backup_never_empties_a_folder_through_a_link(linked_work, backup_env, capsys):
    before = snapshot(linked_work)

    code = main(["backup"])

    assert snapshot(linked_work) == before
    out = capsys.readouterr()
    assert (code, out.out, out.err) == (2, "", "The data folder can't be used.\n")
    assert os.listdir(backup_env.backup_dir) == []


def test_the_app_never_empties_a_folder_through_a_link(linked_work, backup_env, tmp_path):
    from duckets.app import create_app

    before = snapshot(linked_work)
    app = create_app(backup_env, web_dist=tmp_path / "dist")
    with _app_client(app) as client:
        assert client.get("/api/health").status_code == 200
        assert snapshot(linked_work) == before
        with pytest.raises(HouseholdUnavailable), app.state.households.maintaining():
            pass

    assert snapshot(linked_work) == before


@pytest.mark.parametrize("complete", [True, False])
def test_a_backup_that_cannot_be_logged_is_still_announced(
    complete, backup_env, monkeypatch, capsys
):
    def fail(*_args, **_kwargs):
        raise OSError("synthetic")

    monkeypatch.setattr("duckets.auth.directory.record_install", fail)
    warning = ""
    if not complete:
        household_id = _one_household_id(backup_env)
        (backup_env.households_dir / f"{household_id}.sqlite3").unlink()
        warning = f"Damaged or missing, so not in this backup: {household_id}\n"

    assert main(["backup"]) == 1

    out = capsys.readouterr()
    [made] = os.listdir(backup_env.backup_dir)
    assert out.out == f"Backup made: {made}\n"
    assert out.err == f"{warning}Unexpected error: OSError\n"


def test_a_backup_is_logged_even_if_its_disk_cannot_be_looked_at(backup_env, monkeypatch, capsys):
    def drop_out(_one, other):
        if other == backup_env.data_dir:  # The look after the backup, not the one for free space.
            raise OSError("synthetic")
        return False

    monkeypatch.setattr("duckets.backups.full.same_disk", drop_out)
    household_id = _one_household_id(backup_env)
    (backup_env.households_dir / f"{household_id}.sqlite3").unlink()

    assert main(["backup"]) == 1

    out = capsys.readouterr()
    [made] = os.listdir(backup_env.backup_dir)
    assert out.out == f"Backup made: {made}\n"
    assert _accounts_log(backup_env) == [_on_the_accounts_file("backup_made", "hand")]
    assert out.err == (
        f"Damaged or missing, so not in this backup: {household_id}\nUnexpected error: OSError\n"
    )


@pytest.mark.parametrize("in_default", [True, False])
def test_backups_command_says_when_the_set_folder_is_not_there(
    in_default, backup_env, monkeypatch, capsys
):
    listed = ""
    if in_default:
        monkeypatch.delenv("DUCKETS_BACKUP_DIR")
        assert main(["backup"]) == 0
        [made] = os.listdir(backup_env.default_backup_folder)
        monkeypatch.setenv("DUCKETS_BACKUP_DIR", str(backup_env.backup_dir))
        listed = f"{made}  1 household\n"
    backup_env.backup_dir.rmdir()
    capsys.readouterr()

    assert main(["backups"]) == 1

    out = capsys.readouterr()
    assert (out.out, out.err) == (
        listed,
        "The backup folder isn't there. Is its drive connected?\n",
    )


def test_backups_command_says_when_a_folder_cannot_be_read(backup_env, capsys):
    backup_env.backup_dir.rmdir()
    backup_env.backup_dir.write_bytes(b"not a folder")

    assert main(["backups"]) == 1

    out = capsys.readouterr()
    assert (out.out, out.err) == ("", "Duckets can't read the backup folder.\n")


def test_backups_command_works_beside_a_running_server_and_without_a_key(
    backup_env, monkeypatch, capsys
):
    assert main(["backup"]) == 0
    [made] = os.listdir(backup_env.backup_dir)
    unreadable = "duckets-full-20200101T000000Z-daily.zip"
    (backup_env.backup_dir / unreadable).write_bytes(b"not a ZIP")
    capsys.readouterr()

    with closing(HouseholdRegistry(backup_env)):
        monkeypatch.delenv("DUCKETS_KEY_FILE")
        assert main(["backups"]) == 0

    out = capsys.readouterr()
    assert (out.out, out.err) == (f"{made}  1 household\n{unreadable}  can't be read\n", "")


def test_backups_command_before_the_first_one(cli_env_empty, capsys):
    assert main(["backups"]) == 0

    assert capsys.readouterr().out == "No backups yet. Make one with: duckets backup\n"
    assert not cli_env_empty.data_dir.exists()


def _back_up(settings, capsys):
    """Make a backup by command, and give its path."""
    before = set(os.listdir(settings.backup_dir))
    assert main(["backup"]) == 0
    capsys.readouterr()
    [made] = set(os.listdir(settings.backup_dir)) - before
    return settings.backup_dir / made


def _restore_argv(settings, backup, *more):
    return ["restore", str(backup), "--household", _one_household_id(settings), *more]


def _join(settings, email, name, role="editor", viewer_until=None):
    """Invite someone to the one household, and have them accept."""
    from duckets.models.access import Principal
    from duckets.services.people_access import accept_household_invite, create_invite

    with (
        closing(HouseholdRegistry(settings)) as registry,
        closing(UserDirectory(settings)) as directory,
    ):
        [household_id] = registry.ids()
        household = registry.open(household_id)
        admin = Principal(directory.find(ADMIN_EMAIL).id, "0" * 16, True, None)
        with household.writing(), household.factory() as session:
            invite = create_invite(
                session, directory, household_id, admin, email, role, viewer_until
            )
            session.commit()
        accept_household_invite(
            registry,
            directory,
            invite.token,
            signed_user_id=None,
            session_id=None,
            device="Test browser",
            display_name=name,
            password_hash="synthetic-hash",
        )


def _names(settings):
    """The accounts in the one household, by name."""
    with _db_session(settings) as session:
        return session.scalars(select(Account.name).order_by(Account.id)).all()


def _add_account(settings):
    with _db_write_session(settings) as session:
        account = {"account_type": "CASH", "tracking_mode": "transactions", "source": "manual"}
        session.add(Account(name="Test Cash", **account))
        session.commit()


def test_restore_command(backup_env, capsys, caplog):
    caplog.set_level(logging.DEBUG)
    _join(backup_env, "invited@example.test", "Invited Person 123456")
    _join(backup_env, "viewer@example.test", "Past Viewer", "viewer", date(2999, 1, 1))
    _join(backup_env, "other@example.test", "Other", "viewer")
    backup = _back_up(backup_env, capsys)
    _join(backup_env, "new@example.test", "New 123456")
    _add_account(backup_env)

    assert main(_restore_argv(backup_env, backup.name, "--yes")) == 0

    out = capsys.readouterr()
    assert (out.out, out.err) == (
        "Restored.\n"
        "Who can open it:\n"
        "  Invited Person …3456, Editor\n"
        "  Other, Viewer\n"
        "  Past Viewer, Viewer until 2999-01-01\n"
        "  and any Admin\n"
        "Can't open it now. Invite them again, or change their last day, if they should:\n"
        "  New …3456\n",
        "",
    )
    assert _names(backup_env) == []
    assert str(backup_env.backup_dir) not in caplog.text
    OwnerLock.acquire(backup_env).release()


def test_restore_when_only_an_admin_can_open_it(backup_env, capsys):
    backup = _back_up(backup_env, capsys)

    assert main(_restore_argv(backup_env, backup, "--yes")) == 0  # By its path this time.

    assert capsys.readouterr().out == "Restored.\nWho can open it:\n  any Admin\n"


@pytest.fixture
def new_york(monkeypatch):
    """A server whose own time isn't UTC."""
    if os.name == "nt":
        pytest.skip("POSIX time zones")
    with monkeypatch.context() as patch:
        patch.setenv("TZ", "America/New_York")
        time.tzset()
        yield
    time.tzset()


def _crafted_time(settings, capsys):
    """A backup made at a time that isn't now."""
    from duckets.backups.archive import read_backup, write_archive

    made = read_backup(_back_up(settings, capsys)).manifest
    made_at = datetime(2027, 1, 2, 3, 4, 5, tzinfo=UTC)
    household_id = _one_household_id(settings)
    files = {
        "accounts": settings.install_db_path,
        household_id: settings.households_dir / f"{household_id}.sqlite3",
    }
    return write_archive(settings.backup_dir, replace(made, made_at=made_at), files).path


def test_restore_without_yes_says_what_it_would_do(new_york, backup_env, capsys):
    backup = _crafted_time(backup_env, capsys)
    _add_account(backup_env)
    before = snapshot(backup_env.data_dir), os.listdir(backup_env.backup_dir)

    assert main(_restore_argv(backup_env, backup.name)) == 2

    out = capsys.readouterr()
    assert (out.out, out.err) == (
        "",
        f"This replaces household {_one_household_id(backup_env)} with the one in the backup from "
        "2027-01-01 22:04. Everything done in it since is lost. Duckets backs up today's data "
        "first. Run again with --yes.\n",
    )
    assert (snapshot(backup_env.data_dir), os.listdir(backup_env.backup_dir)) == before


def test_the_warning_for_a_damaged_household(new_york, backup_env, capsys):
    backup = _crafted_time(backup_env, capsys)
    household_id = _one_household_id(backup_env)
    file = backup_env.households_dir / f"{household_id}.sqlite3"
    file.write_bytes(file.read_bytes()[:5000])
    before = snapshot(backup_env.data_dir), os.listdir(backup_env.backup_dir)

    assert main(_restore_argv(backup_env, backup.name)) == 2

    out = capsys.readouterr()
    assert (out.out, out.err) == (
        "",
        f"This replaces household {household_id} with the one in the backup from "
        "2027-01-01 22:04. Everything done in it since is lost. Today's copy is damaged, so it "
        "can't be backed up, and what's in it will be gone for good. Run again with --yes.\n",
    )
    assert (snapshot(backup_env.data_dir), os.listdir(backup_env.backup_dir)) == before


def test_restore_of_a_household_that_was_removed(backup_env, capsys):
    backup = _back_up(backup_env, capsys)
    household_id = _one_household_id(backup_env)
    argv = ["restore", backup.name, "--household", household_id, "--yes"]
    assert main(["households", "remove", household_id, "--yes"]) == 0
    _create_household(backup_env, "EXISTING household")
    capsys.readouterr()

    assert main(argv) == 1
    assert capsys.readouterr().err == (
        "Another household has that name. Give a different one with --name.\n"
    )
    assert main([*argv, "--name", "New household"]) == 0

    assert capsys.readouterr().out.startswith("Restored.\n")
    assert household_id in _household_ids(backup_env)


@pytest.mark.parametrize(
    ("code", "sentence"),
    [
        ("unreadable", "That backup can't be read."),
        ("not_in_backup", "That backup doesn't have this household."),
        ("damaged", "This household's copy in that backup is damaged. Use another backup."),
        ("other_key", "This backup was made with a different server key."),
        (
            "newer",
            "This backup was made by a newer Duckets. Update Duckets, then try again.",
        ),
        ("name_invalid", "That name can't be used. Give a different one with --name."),
        ("name_taken", "Another household has that name. Give a different one with --name."),
        ("name_not_needed", "This household keeps the name it has now."),
        ("no_space", "There isn't enough free space for a backup."),
        ("not-opened", "Restored, but it can't be opened yet. Start Duckets and look at it."),
    ],
)
def test_a_restore_that_fails_says_why(code, sentence, backup_env, monkeypatch, capsys):
    from duckets.backups.full import BackupFailed
    from duckets.backups.restore import RestoredNotOpened, RestoreRefused

    backup = _back_up(backup_env, capsys)
    errors = {"no_space": BackupFailed(code), "not-opened": RestoredNotOpened()}

    def fail(*_args, **_kwargs):
        raise errors.get(code) or RestoreRefused(code)

    monkeypatch.setattr("duckets.backups.restore.restore_household", fail)

    assert main(_restore_argv(backup_env, backup.name, "--yes")) == 1

    out = capsys.readouterr()
    assert (out.out, out.err) == ("", f"{sentence}\n")
    OwnerLock.acquire(backup_env).release()


@pytest.mark.parametrize("command", ["restore", "backups"])
def test_a_backup_that_is_not_one(command, backup_env, tmp_path, capsys):
    """Found by its name or its path, it's always read as a file anyone could have put there."""
    unreadable = "duckets-full-20200101T000000Z-daily.zip"
    (backup_env.backup_dir / unreadable).write_bytes(b"not a ZIP")
    (tmp_path / "holiday.zip").write_bytes(_back_up(backup_env, capsys).read_bytes())
    before = snapshot(backup_env.data_dir)

    for asked in (unreadable, backup_env.backup_dir / unreadable, tmp_path / "holiday.zip", "x\0"):
        argv = ["backups", str(asked)]
        if command == "restore":
            argv = _restore_argv(backup_env, asked, "--yes")
        assert main(argv) == 1
        out = capsys.readouterr()
        assert (out.out, out.err) == ("", "That backup can't be read.\n")

    backup_env.backup_dir.rename(tmp_path / "elsewhere")
    backup_env.backup_dir.write_bytes(b"not a folder")
    argv[1] = unreadable
    assert main(argv) == 1
    assert capsys.readouterr().err == "Duckets can't read the backup folder.\n"
    assert {path: row[2] for path, row in snapshot(backup_env.data_dir).items()} == {
        path: row[2] for path, row in before.items()
    }


@pytest.mark.parametrize("folder", ["missing", "without-accounts", "empty-accounts"])
def test_restore_without_an_accounts_file_makes_nothing(folder, cli_env_empty, capsys):
    if folder != "missing":
        _create_household(cli_env_empty, "Existing household")
        if folder == "empty-accounts":
            cli_env_empty.install_db_path.write_bytes(b"")
        before = snapshot(cli_env_empty.data_dir)

    for more in ([], ["--yes"]):
        argv = ["restore", "holiday.zip", "--household", "0123456789abcdef", *more]
        assert main(argv) == 1
        out = capsys.readouterr()
        assert (out.out, out.err) == (
            "",
            "No one has set up sign-in in this data folder. Check DUCKETS_DATA_DIR.\n",
        )

    if folder == "missing":
        assert not cli_env_empty.data_dir.exists()
    else:
        assert snapshot(cli_env_empty.data_dir) == before


def test_restore_needs_a_household_that_could_be_one(backup_env, capsys):
    assert main(["restore", "holiday.zip", "--yes", "--household", "../x"]) == 2

    out = capsys.readouterr()
    assert (out.out, out.err) == ("", "No such household.\n")


@pytest.fixture
def new_env(backup_env, tmp_path, monkeypatch):
    """A new computer: the same key and backup folder, and no data folder yet."""
    monkeypatch.setenv("DUCKETS_DATA_DIR", str(tmp_path / "new"))
    return backup_env.model_copy(update={"data_dir": tmp_path / "new"})


RESTORED_ON_2027_01_01 = (
    "Everyone needs to sign in again.\n"
    "People, roles and passwords are as they were on 2027-01-01. Anyone removed since is back, "
    "Admins included: check Settings, Users.\n"
    "Passkeys work only at the address they were made for. If the address has changed, sign in "
    "with a password, or run: duckets reset-admin EMAIL\n"
)


def _on_the_first(settings, monkeypatch, run):
    """Run something on the first computer, whose data this is."""
    with monkeypatch.context() as patch:
        patch.setenv("DUCKETS_DATA_DIR", str(settings.data_dir))
        return run()


def test_restoring_everything(new_york, backup_env, new_env, monkeypatch, capsys, caplog):
    backup = _on_the_first(backup_env, monkeypatch, lambda: _crafted_time(backup_env, capsys))
    caplog.set_level(logging.DEBUG)

    assert main(["restore", backup.name]) == 2

    out = capsys.readouterr()
    assert (out.out, out.err) == (
        "",
        "This restores everything from the backup made 2027-01-01 22:04: people, roles, saved "
        "keys and 1 household. Run again with --yes.\n",
    )
    assert not new_env.data_dir.exists()

    assert main(["restore", backup.name, "--yes"]) == 0

    out = capsys.readouterr()
    assert (out.out, out.err) == (f"Restored 1 household.\n{RESTORED_ON_2027_01_01}", "")
    assert _household_ids(new_env) == _household_ids(backup_env)
    assert _accounts_log(new_env) == [
        _on_the_accounts_file("backup_made", "hand"),  # From before the restore: the log is kept.
        _on_the_accounts_file("install_restored", "20270102T030405Z"),
    ]
    for private in (new_env.data_dir, new_env.backup_dir, ADMIN_EMAIL, "Existing household"):
        assert str(private) not in caplog.text
    OwnerLock.acquire(new_env).release()


def test_restoring_everything_but_a_damaged_household(backup_env, new_env, monkeypatch, capsys):
    """The one that was damaged when the backup was made isn't counted before either."""

    def prepare():
        _create_household(backup_env, "Second household")
        third = _create_household(backup_env, "Broken household")
        (backup_env.households_dir / f"{third}.sqlite3").write_bytes(b"broken")
        assert main(["backup"]) == 1
        return third

    third = _on_the_first(backup_env, monkeypatch, prepare)
    [made] = os.listdir(backup_env.backup_dir)
    capsys.readouterr()

    assert main(["restore", made]) == 2
    assert "saved keys and 2 households. Run again" in capsys.readouterr().err
    assert main(["restore", made, "--yes"]) == 1

    out = capsys.readouterr()
    assert out.out.startswith("Restored 2 households.\nEveryone needs to sign in again.\n")
    assert out.err == (
        f"Not restored, because its copy is damaged: {third}\n"
        "Restore it from an older backup before you start Duckets: duckets restore BACKUP "
        "--household ID --yes\n"
    )
    assert third not in _household_ids(new_env)


NOT_EMPTY = (
    "This data folder already has data in it. Rename it, or set DUCKETS_DATA_DIR to a new folder, "
    "then try again.\n"
)


@pytest.mark.parametrize("more", [[], ["--yes"]])
@pytest.mark.parametrize("key", ["same", "another"])
def test_restoring_everything_over_data_is_refused(
    key, more, older_env, tmp_path, monkeypatch, capsys
):
    """Before anything else: with another key too, and without a backup before an update."""
    if key == "another":
        monkeypatch.setenv("DUCKETS_KEY_FILE", str(write_key_file(tmp_path / "other.key")))
    before = snapshot(older_env.data_dir)

    assert main(["restore", "holiday.zip", *more]) == 1

    out = capsys.readouterr()
    assert (out.out, out.err) == ("", NOT_EMPTY)
    assert snapshot(older_env.data_dir) == before


@pytest.mark.parametrize("more", [[], ["--yes"]])
def test_restoring_everything_needs_the_server_key(more, new_env, monkeypatch, capsys):
    monkeypatch.delenv("DUCKETS_KEY_FILE")

    assert main(["restore", "holiday.zip", *more]) == 2

    out = capsys.readouterr()
    assert (out.out, out.err) == ("", f"{NOT_SET}\n")
    assert not new_env.data_dir.exists()


def test_restoring_everything_with_another_key(backup_env, new_env, tmp_path, monkeypatch, capsys):
    backup = _on_the_first(backup_env, monkeypatch, lambda: _back_up(backup_env, capsys))
    with monkeypatch.context() as patch:
        patch.setenv("DUCKETS_KEY_FILE", str(write_key_file(tmp_path / "other.key")))

        assert main(["restore", backup.name, "--yes"]) == 1

    out = capsys.readouterr()
    assert (out.out, out.err) == (
        "",
        "This backup was made with a different server key. Set DUCKETS_KEY_FILE to that key, "
        "then try again.\n",
    )
    assert main(["restore", backup.name, "--yes"]) == 0  # As it says: nothing is in the way.


@pytest.mark.parametrize(
    ("code", "sentence"),
    [
        ("unreadable", "That backup can't be read.\n"),
        (
            "accounts_damaged",
            "This backup's accounts file is damaged. Use another backup. Or start Duckets, set it "
            "up, then restore each household from this one.\n",
        ),
        (
            "newer",
            "This backup was made by a newer Duckets. Update Duckets, then try again.\n",
        ),
        ("not_empty", NOT_EMPTY),
        ("no_space", "There isn't enough free space for a backup.\n"),
    ],
)
def test_restoring_everything_that_fails_says_why(
    code, sentence, backup_env, new_env, monkeypatch, capsys
):
    from duckets.backups.full import BackupFailed
    from duckets.backups.restore import RestoreRefused

    backup = _on_the_first(backup_env, monkeypatch, lambda: _back_up(backup_env, capsys))

    def fail(*_args):
        raise BackupFailed(code) if code == "no_space" else RestoreRefused(code)

    monkeypatch.setattr("duckets.backups.restore.restore_everything", fail)

    assert main(["restore", backup.name, "--yes"]) == 1

    out = capsys.readouterr()
    assert (out.out, out.err) == ("", sentence)
    OwnerLock.acquire(new_env).release()


def test_restoring_everything_where_no_folder_can_be_made(backup_env, new_env, monkeypatch, capsys):
    backup = _on_the_first(backup_env, monkeypatch, lambda: _back_up(backup_env, capsys))

    def fail(_settings):
        raise PermissionError("synthetic")

    monkeypatch.setattr(OwnerLock, "acquire", fail)

    assert main(["restore", backup.name, "--yes"]) == 2

    out = capsys.readouterr()
    assert (out.out, out.err) == ("", "The data folder can't be used.\n")


def test_restoring_everything_from_what_is_not_a_backup(new_env, capsys):
    assert main(["restore", "holiday.zip", "--yes"]) == 1

    out = capsys.readouterr()
    assert (out.out, out.err) == ("", "That backup can't be read.\n")
    assert not new_env.data_dir.exists()


def test_going_back_after_an_update(older_env, tmp_path, capsys):
    """As the README says to, with the backup inside the folder that was renamed."""
    household_id = _one_household_id(older_env)
    assert main(["accounts"]) == 0  # The newer version's first start.
    _add_account(older_env)
    renamed = older_env.data_dir.rename(tmp_path / "renamed")
    [backup] = (renamed / older_env.default_backup_folder.name).iterdir()
    assert backup.name.endswith("-update.zip")
    before = snapshot(renamed)
    capsys.readouterr()

    assert main(["restore", str(backup), "--yes"]) == 0

    assert capsys.readouterr().out.startswith("Restored 1 household.\n")
    assert _household_ids(older_env) == [household_id]
    assert _names(older_env) == []
    assert snapshot(renamed) == before


def test_backups_command_lists_the_households_in_one(backup_env, tmp_path, monkeypatch, capsys):
    """Beside a running server, which empties its own working folder when it likes."""
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path / "temporary"))
    (tmp_path / "temporary").mkdir()
    first = _one_household_id(backup_env)
    second = _create_household(backup_env, "Second 123456")
    third = _create_household(backup_env, "Broken household")
    (backup_env.households_dir / f"{third}.sqlite3").write_bytes(b"broken")
    assert main(["backup"]) == 1
    [made] = os.listdir(backup_env.backup_dir)
    capsys.readouterr()

    with closing(HouseholdRegistry(backup_env)) as registry, registry.maintaining():
        assert main(["backups", made]) == 0
        assert not backup_env.work_dir.exists()

    out = capsys.readouterr()
    assert out.err == ""
    assert out.out.splitlines() == [
        f"{first}  Existing household",
        f"{second}  Second …3456",
        f"{third}  can't be read",
    ]
    assert os.listdir(tmp_path / "temporary") == []


def test_backups_command_says_once_that_the_key_is_another(
    backup_env, tmp_path, monkeypatch, capsys
):
    backup = _back_up(backup_env, capsys)
    monkeypatch.setenv("DUCKETS_KEY_FILE", str(write_key_file(tmp_path / "other.key")))
    monkeypatch.setenv("DUCKETS_DATA_DIR", str(tmp_path / "other"))

    assert main(["backups", str(backup)]) == 1

    out = capsys.readouterr()
    assert (out.out, out.err) == ("", "This backup was made with a different server key.\n")
    assert not (tmp_path / "other").exists()


PASSPHRASE = f"  {OLD_PASSWORD} "  # Its spaces count too.


@pytest.fixture
def taken_out(cli_env, tmp_path):
    """A command that makes a Household export of the one household, and the file it makes."""
    file = tmp_path / "holiday.sqlite3"
    argv = ["households", "export", _one_household_id(cli_env), str(file)]
    return SimpleNamespace(settings=cli_env, file=file, argv=argv)


def _type(monkeypatch, file, *answers):
    """Answer each hidden prompt. Gives the prompts, and the file's mode at each."""
    asked, waiting = [], iter(answers)

    class Terminal(io.StringIO):
        def isatty(self):
            return True

    def answer(prompt):
        asked.append((prompt, stat.S_IMODE(file.stat().st_mode)))
        typed = next(waiting)
        if isinstance(typed, BaseException):
            raise typed
        return typed

    monkeypatch.setattr(sys, "stdin", Terminal())
    monkeypatch.setattr("duckets.cli.getpass.getpass", answer)
    return asked


def _household_in(file, passphrase):
    """The household's name, read as another tool would."""
    from sqlcipher3 import dbapi2 as sqlcipher

    with closing(sqlcipher.connect(str(file))) as connection:
        if passphrase is not None:
            connection.execute(f"PRAGMA key = '{passphrase}'")
        return connection.execute("SELECT name FROM household").fetchall()


def _nothing_was_made(taken_out):
    assert not os.path.lexists(taken_out.file)
    assert _household_log(taken_out.settings, taken_out.argv[2]) == []
    OwnerLock.acquire(taken_out.settings).release()


def test_household_export_with_a_passphrase(taken_out, monkeypatch, capsys, caplog):
    caplog.set_level(logging.DEBUG)
    asked = _type(monkeypatch, taken_out.file, PASSPHRASE, PASSPHRASE)

    assert main(taken_out.argv) == 0

    out = capsys.readouterr()
    assert (out.out, out.err) == (
        f"Household export made: {taken_out.file}\n"
        "Only its passphrase opens it. Duckets doesn't keep the passphrase.\n",
        "",
    )
    assert [prompt for prompt, _mode in asked] == ["Passphrase: ", "Passphrase again: "]
    if os.name != "nt":  # The file is there first, and only its owner can read it.
        assert {mode for _prompt, mode in asked} == {0o600}
        assert stat.S_IMODE(taken_out.file.stat().st_mode) == 0o600
    assert _household_in(taken_out.file, PASSPHRASE) == [("Existing household",)]
    log = _household_log(taken_out.settings, taken_out.argv[2])
    assert log == [_on_the_server("household_exported", "encrypted")]
    assert OLD_PASSWORD not in caplog.text + str(log)
    assert str(taken_out.file) not in caplog.text


@pytest.mark.parametrize("ending", ["\n", "\r\n", "", "\nAnother line\n"])
def test_a_passphrase_piped_in_loses_only_its_line_ending(ending, taken_out, monkeypatch):
    monkeypatch.setattr(sys, "stdin", io.StringIO(f"{PASSPHRASE}{ending}", newline="\n"))

    assert main(taken_out.argv) == 0

    assert _household_in(taken_out.file, PASSPHRASE) == [("Existing household",)]


def test_household_export_without_encryption(taken_out, monkeypatch, capsys):
    asked = _type(monkeypatch, taken_out.file)

    assert main([*taken_out.argv, "--no-encryption"]) == 0

    out = capsys.readouterr()
    assert (out.out, out.err) == (
        f"Household export made: {taken_out.file}\n"
        "It isn't encrypted: anyone with this file can read everything in it.\n",
        "",
    )
    assert asked == []
    assert _household_in(taken_out.file, None) == [("Existing household",)]
    log = _household_log(taken_out.settings, taken_out.argv[2])
    assert log == [_on_the_server("household_exported", "not_encrypted")]


@pytest.mark.parametrize(
    ("typed", "sentence"),
    [
        (["short"] * 2, "Use at least 12 characters."),
        (["x" * 1025] * 2, "Use at most 1,024 characters."),
        (["PASSWORD1234"] * 2, "Choose a less common passphrase."),
        ([f"{OLD_PASSWORD}\0"] * 2, "That passphrase can't be used."),
        ([OLD_PASSWORD, f"{OLD_PASSWORD} "], "The two passphrases don't match."),
        (
            [getpass.GetPassWarning("synthetic")],
            "The passphrase can't be typed here without showing it. Pipe it in instead.",
        ),
    ],
    ids=["short", "long", "common", "nul", "not-the-same", "would-show"],
)
def test_a_passphrase_that_is_refused(typed, sentence, taken_out, monkeypatch, capsys):
    _type(monkeypatch, taken_out.file, *typed)

    assert main(taken_out.argv) == 2

    out = capsys.readouterr()
    assert (out.out, out.err) == ("", f"{sentence}\n")
    _nothing_was_made(taken_out)


def test_stopping_at_the_passphrase_leaves_no_file(taken_out, monkeypatch):
    _type(monkeypatch, taken_out.file, KeyboardInterrupt())

    with pytest.raises(KeyboardInterrupt):
        main(taken_out.argv)

    _nothing_was_made(taken_out)


@pytest.mark.parametrize("kind", ["file", "link", "folder"])
def test_household_export_never_writes_over_anything(
    kind, taken_out, tmp_path, monkeypatch, capsys
):
    if kind == "file":
        taken_out.file.write_bytes(b"kept")
    elif kind == "folder":
        taken_out.file.mkdir()
    elif os.name == "nt":
        pytest.skip("POSIX links")
    else:
        taken_out.file.symlink_to(tmp_path / "elsewhere")
    asked = _type(monkeypatch, taken_out.file)

    assert main(taken_out.argv) == 2

    out = capsys.readouterr()
    assert (out.out, out.err) == ("", "That file is already there. Choose another name.\n")
    assert asked == []
    assert os.path.lexists(taken_out.file)
    assert not (tmp_path / "elsewhere").exists()
    if kind == "file":
        assert taken_out.file.read_bytes() == b"kept"
    assert _household_log(taken_out.settings, taken_out.argv[2]) == []


@pytest.mark.parametrize("place", ["missing/holiday.sqlite3", "~nosuchuser/holiday.sqlite3"])
def test_household_export_where_no_file_can_be_made(place, taken_out, tmp_path, capsys):
    place = place if place.startswith("~") else str(tmp_path / place)

    assert main([*taken_out.argv[:3], place, "--no-encryption"]) == 2

    out = capsys.readouterr()
    assert (out.out, out.err) == ("", "Duckets can't write that file.\n")
    _nothing_was_made(taken_out)


def test_a_household_export_that_cannot_be_written_leaves_no_file(taken_out, monkeypatch, capsys):
    """A full disk may say so only when it's asked whether everything is there."""

    def fail(_descriptor):
        raise OSError(errno.ENOSPC, "synthetic", str(taken_out.file))

    monkeypatch.setattr(os, "fsync", fail)

    assert main([*taken_out.argv, "--no-encryption"]) == 2

    out = capsys.readouterr()
    assert (out.out, out.err) == ("", "Duckets can't write that file.\n")
    assert not taken_out.file.exists()


def test_a_household_export_that_cannot_be_closed_is_not_made(taken_out, monkeypatch, capsys):
    monkeypatch.setattr(os, "fsync", os.close)  # So closing the file itself fails.

    assert main([*taken_out.argv, "--no-encryption"]) == 2

    out = capsys.readouterr()
    assert (out.out, out.err) == ("", "Duckets can't write that file.\n")
    assert not taken_out.file.exists()


def test_a_household_export_stays_when_nothing_can_be_printed(taken_out, monkeypatch):
    class Closed(io.StringIO):
        def write(self, _text):
            raise BrokenPipeError(errno.EPIPE, "synthetic")

    monkeypatch.setattr(sys, "stdout", Closed())

    assert main([*taken_out.argv, "--no-encryption"]) == 1

    assert _household_in(taken_out.file, None) == [("Existing household",)]


@pytest.mark.skipif(os.name == "nt", reason="an open file can't be removed there")
def test_a_household_export_that_is_gone_is_not_made(taken_out, capsys):
    """Duckets empties its own working folder while it makes one."""
    taken_out.settings.work_dir.mkdir()
    file = taken_out.settings.work_dir / "holiday.sqlite3"

    assert main([*taken_out.argv[:3], str(file), "--no-encryption"]) == 2

    out = capsys.readouterr()
    assert (out.out, out.err) == ("", "Duckets can't write that file.\n")
    assert not file.exists()


@pytest.mark.parametrize("size", [20_000, 2_000_000])
def test_a_household_export_that_does_not_fit_leaves_no_file(size, taken_out, monkeypatch, capsys):
    """Closing the file tries to write the rest again, and that fails too."""
    resource = pytest.importorskip("resource", reason="POSIX limits")
    before = resource.getrlimit(resource.RLIMIT_FSIZE)

    def make(*_args):
        resource.setrlimit(resource.RLIMIT_FSIZE, (10_000, before[1]))
        return b"x" * size

    monkeypatch.setattr("duckets.backups.household.make_household_export", make)

    try:
        code = main([*taken_out.argv, "--no-encryption"])
    finally:
        resource.setrlimit(resource.RLIMIT_FSIZE, before)

    out = capsys.readouterr()
    assert (code, out.out, out.err) == (2, "", "Duckets can't write that file.\n")
    assert not taken_out.file.exists()


@pytest.mark.parametrize(
    ("code", "sentence"),
    [
        (
            "household_damaged",
            "This household is damaged. Restore it from a Full backup first.",
        ),
        ("no_space", "There isn't enough free space to export it."),
        ("copy_failed", "A file couldn't be copied. Try again."),
        ("not-opened", "This household can't be opened."),
    ],
)
def test_a_failed_household_export_says_why(code, sentence, taken_out, monkeypatch, capsys):
    from duckets.backups.full import BackupFailed

    def fail(*_args):
        raise HouseholdUnavailable("synthetic") if code == "not-opened" else BackupFailed(code)

    monkeypatch.setattr("duckets.backups.household.make_household_export", fail)

    assert main([*taken_out.argv, "--no-encryption"]) == 1

    out = capsys.readouterr()
    assert (out.out, out.err) == ("", f"{sentence}\n")
    _nothing_was_made(taken_out)


@pytest.mark.parametrize("limit", [10, 9])
def test_a_household_export_too_big_to_import_says_so(limit, taken_out, monkeypatch, capsys):
    from duckets.backups import household

    assert household.MAX_IMPORT_BYTES == 200_000_000
    monkeypatch.setattr(household, "MAX_IMPORT_BYTES", limit)
    monkeypatch.setattr(household, "make_household_export", lambda *_args: b"x" * 10)

    assert main([*taken_out.argv, "--no-encryption"]) == 0

    said = "It's over 200 MB, so Duckets can't import it back.\n"
    assert (said in capsys.readouterr().out) is (limit == 9)
    assert taken_out.file.read_bytes() == b"x" * 10


def test_household_export_of_an_unknown_household(taken_out, capsys):
    assert main(["households", "export", "a" * 16, str(taken_out.file)]) == 2

    assert capsys.readouterr().err == "No such household.\n"
    _nothing_was_made(taken_out)


@pytest.fixture
def given(taken_out, monkeypatch, capsys):
    """Make a Household export, encrypted or not. Gives the command that imports it."""

    def make(passphrase=None):
        if passphrase is None:
            assert main([*taken_out.argv, "--no-encryption"]) == 0
        else:
            _type(monkeypatch, taken_out.file, passphrase, passphrase)
            assert main(taken_out.argv) == 0
        capsys.readouterr()
        return ["households", "import", str(taken_out.file)]

    return make


def _household_names(settings):
    with closing(HouseholdRegistry(settings, read_only=True)) as registry:
        return [entry.name for entry in registry.households()]


def _imported_as(name, settings):
    """What the command says, with the id of the newest household."""
    return (
        f"Imported as {name} ({_household_ids(settings)[-1]}). Only Admins can open it. Invite "
        "people to it, and enter its price key and Quicken file again if it had them.\n"
    )


def _not_imported(settings, capsys, sentence):
    out = capsys.readouterr()
    assert (out.out, out.err) == ("", f"{sentence}\n")
    assert _household_names(settings) == ["Existing household"]
    OwnerLock.acquire(settings).release()


def test_importing_a_household(given, cli_env, monkeypatch, capsys, caplog):
    caplog.set_level(logging.DEBUG)
    argv = given(PASSPHRASE)
    asked = _type(monkeypatch, Path(argv[-1]), PASSPHRASE)

    assert main([*argv, "--name", "Marmoset 000000987654"]) == 0

    out = capsys.readouterr()
    assert (out.out, out.err) == (_imported_as("Marmoset …7654", cli_env), "")
    assert [prompt for prompt, _mode in asked] == ["Passphrase: "]
    assert _household_names(cli_env) == ["Existing household", "Marmoset 000000987654"]
    log = _household_log(cli_env, _household_ids(cli_env)[-1])
    assert log == [_on_the_server("household_imported", "encrypted")]
    for private in (OLD_PASSWORD, "Marmoset", argv[-1]):
        assert private not in caplog.text


def test_importing_a_plain_household_asks_for_nothing(given, cli_env, monkeypatch, capsys):
    argv = given()
    asked = _type(monkeypatch, Path(argv[-1]))

    assert main([*argv, "--name", "New household"]) == 0

    assert capsys.readouterr().out == _imported_as("New household", cli_env)
    assert asked == []


def test_importing_into_a_new_data_folder(given, tmp_path, monkeypatch, capsys):
    argv = given()
    settings = SimpleNamespace(data_dir=tmp_path / "new")
    monkeypatch.setenv("DUCKETS_DATA_DIR", str(settings.data_dir))

    assert main(argv) == 0

    assert capsys.readouterr().out.startswith("Imported as Existing household (")


@pytest.mark.parametrize(
    ("typed", "sentence", "code"),
    [
        (
            f"{OLD_PASSWORD} ",
            "That passphrase doesn't open this file, or it isn't a Household export.",
            1,
        ),
        (
            getpass.GetPassWarning("synthetic"),
            "The passphrase can't be typed here without showing it. Pipe it in instead.",
            2,
        ),
    ],
    ids=["wrong", "would-show"],
)
def test_importing_with_the_wrong_passphrase(
    typed, sentence, code, given, cli_env, monkeypatch, capsys
):
    argv = given(PASSPHRASE)
    _type(monkeypatch, Path(argv[-1]), typed)

    assert main(argv) == code

    _not_imported(cli_env, capsys, sentence)


@pytest.mark.parametrize(
    ("kind", "sentence"),
    [
        ("empty", "That file isn't a Household export, or it's damaged."),
        ("cut-short", "That file isn't a Household export, or it's damaged."),
        # So big that it couldn't be read: it's refused by its size.
        ("too-large", "That file is too big. Duckets imports up to 200 MB."),
        ("missing", "That file can't be read."),
        ("folder", "That file can't be read."),
        ("no-such-home", "That file can't be read."),
    ],
)
def test_importing_what_is_not_an_export(
    kind, sentence, given, cli_env, tmp_path, monkeypatch, capsys
):
    argv = given()
    file = Path(argv[-1])
    asked = _type(monkeypatch, file)
    if kind == "empty":
        file.write_bytes(b"")
    elif kind == "cut-short":
        os.truncate(file, file.stat().st_size // 2)
    elif kind == "too-large":
        os.truncate(file, 1 << 40)
    else:
        places = {"missing": tmp_path / "missing", "folder": tmp_path}
        argv[-1] = str(places.get(kind, "~nosuchuser/holiday.sqlite3"))

    assert main(argv) == 1

    _not_imported(cli_env, capsys, sentence)
    assert asked == []


@pytest.mark.parametrize(
    ("code", "sentence"),
    [
        ("newer", "This file was made by a newer Duckets. Update Duckets, then try again."),
        ("name_invalid", "That name can't be used. Give a different one with --name."),
        ("name_taken", "Another household has that name. Give a different one with --name."),
        ("no_space", "There isn't enough free space to import it."),
        ("copy_failed", "It couldn't be imported. Nothing was changed. Try again."),
    ],
)
def test_an_import_that_fails_says_why(code, sentence, given, cli_env, monkeypatch, capsys):
    from duckets.backups.full import BackupFailed
    from duckets.backups.importing import ImportRefused

    argv = given()

    def fail(*_args, **_kwargs):
        raise (BackupFailed if code in ("no_space", "copy_failed") else ImportRefused)(code)

    if code != "name_taken":  # It is: the household it was made from is still there.
        monkeypatch.setattr("duckets.backups.importing.import_household", fail)

    assert main(argv) == 1

    _not_imported(cli_env, capsys, sentence)


@pytest.fixture
def sheets(cli_env, tmp_path):
    """A command that makes the one household's spreadsheets, and the file it makes."""
    file = tmp_path / "holiday.zip"
    argv = ["households", "spreadsheets", _one_household_id(cli_env), str(file)]
    return SimpleNamespace(settings=cli_env, file=file, argv=argv)


def test_households_spreadsheets(sheets, capsys, caplog):
    import zipfile

    caplog.set_level(logging.DEBUG)

    assert main(sheets.argv) == 0

    out = capsys.readouterr()
    assert (out.out, out.err) == (
        f"Exported to {sheets.file}. It isn't encrypted: anyone with this file can read it. "
        "Duckets can't read it back.\n",
        "",
    )
    with zipfile.ZipFile(sheets.file) as made:
        names = ["accounts.csv", "transactions.csv", "holdings.csv", "prices.csv"]
        assert made.namelist() == names
    if os.name != "nt":
        assert stat.S_IMODE(sheets.file.stat().st_mode) == 0o600
    log = _household_log(sheets.settings, sheets.argv[2])
    assert log == [_on_the_server("spreadsheets_exported", "csv")]
    assert str(sheets.file) not in caplog.text
    OwnerLock.acquire(sheets.settings).release()


def test_spreadsheets_hold_the_household_until_the_log_is_saved(sheets, monkeypatch):
    from duckets import cli
    from duckets.services import spreadsheets

    opened, held = [], []
    real_open = HouseholdRegistry.open

    def open_and_keep(registry, household_id):
        opened.append(real_open(registry, household_id))
        return opened[-1]

    def watch(module, name):
        real = getattr(module, name)

        def look(*args, **kwargs):
            held.append((name, opened[-1].write_lock.locked()))
            return real(*args, **kwargs)

        monkeypatch.setattr(module, name, look)

    monkeypatch.setattr(HouseholdRegistry, "open", open_and_keep)
    watch(spreadsheets, "make_spreadsheets")
    watch(cli, "record_household")

    assert main(sheets.argv) == 0

    assert held == [("make_spreadsheets", True), ("record_household", True)]


def test_households_spreadsheets_never_write_over_a_file(sheets, capsys):
    sheets.file.write_bytes(b"kept")

    assert main(sheets.argv) == 2

    out = capsys.readouterr()
    assert (out.out, out.err) == ("", "That file is already there. Choose another name.\n")
    assert sheets.file.read_bytes() == b"kept"
    assert _household_log(sheets.settings, sheets.argv[2]) == []


def test_spreadsheets_that_cannot_be_written_leave_no_file(sheets, monkeypatch, capsys):
    def fail(_descriptor):
        raise OSError(errno.ENOSPC, "synthetic", str(sheets.file))

    monkeypatch.setattr(os, "fsync", fail)

    assert main(sheets.argv) == 2

    out = capsys.readouterr()
    assert (out.out, out.err) == ("", "Duckets can't write that file.\n")
    assert not sheets.file.exists()
    log = _household_log(sheets.settings, sheets.argv[2])
    assert log == [_on_the_server("spreadsheets_exported", "csv")]  # Saved before the writing.


@pytest.mark.parametrize("byte", [-2000, 2000], ids=["opens", "does-not-open"])
def test_a_damaged_household_gives_no_spreadsheets(byte, sheets, capsys):
    path = sheets.settings.households_dir / f"{sheets.argv[2]}.sqlite3"
    data = bytearray(path.read_bytes())
    data[byte] ^= 1
    path.write_bytes(data)

    assert main(sheets.argv) == 1

    out = capsys.readouterr()
    assert (out.out, out.err) == (
        "",
        "This household is damaged. Restore it from a Full backup first.\n",
    )
    assert not sheets.file.exists()


def test_households_spreadsheets_of_an_unknown_household(sheets, capsys):
    assert main(["households", "spreadsheets", "a" * 16, str(sheets.file)]) == 2

    assert capsys.readouterr().err == "No such household.\n"
    _nothing_was_made(sheets)


def test_a_large_household_in_time(cli_env, tmp_path):
    """16,000 transactions and 150,000 prices."""
    import zipfile
    from decimal import Decimal

    from sqlalchemy import insert

    from duckets.dev.demo import seed_demo
    from duckets.models.portfolio import Activity, Price

    day = date(1950, 1, 1)
    with _db_write_session(cli_env) as session:
        seed_demo(session)
        account = session.scalar(select(func.min(Account.id)))
        session.execute(
            insert(Activity),
            [
                {
                    "account_id": account,
                    "security_id": 1,
                    "date": day + timedelta(days=number),
                    "activity_type": "buy",
                    "quantity": Decimal("1"),
                    "amount": Decimal("10"),
                    "payee": "Example payee",
                    "source": "manual",
                }
                for number in range(16_000)
            ],
        )
        session.execute(
            insert(Price),
            [
                {
                    "security_id": 1 + number % 4,
                    "date": day + timedelta(days=number // 4),
                    "close": Decimal("100.25"),
                    "provider": "example",
                }
                for number in range(150_000)
            ],
        )
        session.commit()
    file = tmp_path / "holiday.zip"

    started = time.monotonic()
    assert main(["households", "spreadsheets", _one_household_id(cli_env), str(file)]) == 0

    assert time.monotonic() - started < 30
    with zipfile.ZipFile(file) as made:
        for name, fewest in (("transactions.csv", 16_000), ("prices.csv", 150_000)):
            assert made.read(name).count(b"\r\n") > fewest


@pytest.fixture
def older_env(cli_env, monkeypatch):
    """One household and an Admin, both in files an older Duckets made. `serve` ends at once."""
    import uvicorn

    _create_admin(cli_env)
    make_older(cli_env, _one_household_id(cli_env))
    make_older(cli_env, ACCOUNTS)
    monkeypatch.setattr(uvicorn, "run", lambda app, **_options: _close_unserved_app(app))
    return cli_env


def _run(argv):
    from duckets.dev.demo import _main as demo_main

    return demo_main() if argv == ["demo"] else main(argv)


@pytest.mark.parametrize(
    ("command", "code"),
    [
        ("serve", 0),
        ("read-quicken", 2),  # It opens the household, then finds no Quicken file is set.
        ("import-snapshot FILE", 0),
        ("refresh-prices", 0),
        ("accounts", 0),
        ("households create New", 0),
        ("households set ID --no-price-key", 0),
        ("households remove ID --yes", 0),
        ("households export ID FILE", 2),  # A file with that name is already there.
        ("households spreadsheets ID FILE", 2),  # So is that.
        ("households import missing/holiday.sqlite3", 1),
        (f"reset-admin {ADMIN_EMAIL}", 0),
        ("backup", 0),
        ("demo", 0),
    ],
)
def test_every_command_backs_up_first(command, code, older_env):
    household_id = _one_household_id(older_env)
    words = {"ID": household_id, "FILE": str(FIXTURES / "snapshot-basic.csv")}

    assert _run([words.get(word, word) for word in command.split()]) == code

    [made] = [backup for backup in list_backups(older_env) if backup.why is Why.UPDATE]
    assert (made.manifest.households, made.manifest.problems) == ((household_id,), {})
    versions = [ask_backup(older_env, made, id_, VERSION) for id_ in (household_id, ACCOUNTS)]
    assert versions == [[("0013",)], [("i0006",)]]


@pytest.mark.parametrize("command", ["serve", "accounts", f"reset-admin {ADMIN_EMAIL}", "backup"])
def test_no_command_updates_what_it_cannot_back_up(command, older_env, capsys):
    older_env.default_backup_folder.write_bytes(b"not a folder")
    files = [older_env.install_db_path, *older_env.households_dir.iterdir()]
    before = [path.read_bytes() for path in files]
    capsys.readouterr()

    assert main(command.split()) == 2

    out = capsys.readouterr()
    assert (out.out, out.err) == ("", f"{NOT_BACKED_UP}\n")
    assert [path.read_bytes() for path in files] == before
    OwnerLock.acquire(older_env).release()


@pytest.mark.parametrize("accounts", ["missing", "empty"])
def test_removing_a_household_without_an_accounts_file_creates_none(accounts, cli_env, capsys):
    household_id = _one_household_id(cli_env)
    if accounts == "empty":
        cli_env.install_db_path.write_bytes(b"")
    before = snapshot(cli_env.data_dir)

    for more in ([], ["--yes"]):
        assert main(["households", "remove", household_id, *more]) == 1
        out = capsys.readouterr()
        assert (out.out, out.err) == (
            "",
            "No one has set up sign-in in this data folder. Check DUCKETS_DATA_DIR.\n",
        )

    assert snapshot(cli_env.data_dir) == before


@pytest.mark.parametrize("more", [[], ["--yes"]])
@pytest.mark.parametrize("asked", ["../x", "0123456789abcdef"])
def test_removing_a_household_that_is_not_there(asked, more, backup_env, capsys):
    """An id that could be one is looked for; either way, nothing is made or said first."""
    assert main(["households", "remove", asked, *more]) == 2

    out = capsys.readouterr()
    assert (out.out, out.err) == ("", "No such household.\n")
    assert os.listdir(backup_env.backup_dir) == []
    assert _accounts_log(backup_env) == []


def test_removing_a_damaged_household(backup_env, capsys):
    household_id = _one_household_id(backup_env)
    file = backup_env.households_dir / f"{household_id}.sqlite3"
    file.write_bytes(file.read_bytes()[:5000])

    assert main(["households", "remove", household_id]) == 2

    out = capsys.readouterr()
    assert (out.out, out.err) == (
        "",
        f"This deletes household {household_id} from this Duckets. It's damaged, so it can't be "
        "backed up, and what's in it will be gone for good. Run again with --yes.\n",
    )
    assert file.exists()
    assert os.listdir(backup_env.backup_dir) == []

    assert main(["households", "remove", household_id, "--yes"]) == 0

    out = capsys.readouterr()
    [made] = os.listdir(backup_env.backup_dir)
    assert (out.out, out.err) == (
        f"Deleted. The backup made first: {made}\n",
        f"Damaged or missing, so not in this backup: {household_id}\n",
    )
    assert not file.exists()
    assert _household_ids(backup_env) == []


def test_removing_a_household_whose_file_stays(backup_env, monkeypatch, capsys):
    household_id = _one_household_id(backup_env)
    file, unlink = backup_env.households_dir / f"{household_id}.sqlite3", Path.unlink

    def refuse(path, **kwargs):
        if path == file:
            raise PermissionError(13, "synthetic", str(path))
        unlink(path, **kwargs)

    with monkeypatch.context() as failing:
        failing.setattr(Path, "unlink", refuse)
        assert main(["households", "remove", household_id, "--yes"]) == 1

    out = capsys.readouterr()
    [made] = os.listdir(backup_env.backup_dir)
    assert (out.out, out.err) == (
        f"Deleted. The backup made first: {made}\n",
        "Deleted, but its file couldn't be removed. Run this again.\n",
    )
    assert _household_ids(backup_env) == []
    assert file.exists()

    assert main(["households", "remove", household_id, "--yes"]) == 0  # As it says.
    assert not file.exists()
    OwnerLock.acquire(backup_env).release()


@pytest.mark.parametrize(
    ("code", "sentence"),
    [
        ("folder_missing", "The backup folder isn't there. Is its drive connected?"),
        ("no_space", "There isn't enough free space for a backup."),
    ],
)
def test_removing_a_household_that_cannot_be_backed_up(
    code, sentence, backup_env, monkeypatch, capsys
):
    from duckets.backups.full import BackupFailed

    household_id = _one_household_id(backup_env)
    if code == "folder_missing":
        backup_env.backup_dir.rmdir()
    else:

        def fail(*_args, **_kwargs):
            raise BackupFailed(code)

        monkeypatch.setattr("duckets.backups.full.write_full_backup", fail)

    assert main(["households", "remove", household_id, "--yes"]) == 1

    out = capsys.readouterr()
    assert (out.out, out.err) == ("", f"{sentence}\n")
    assert _household_ids(backup_env) == [household_id]
    assert (backup_env.households_dir / f"{household_id}.sqlite3").is_file()
    assert _accounts_log(backup_env) == []
    OwnerLock.acquire(backup_env).release()


def test_removing_a_household_never_empties_a_folder_through_a_link(
    linked_work, backup_env, capsys
):
    household_id, before = _one_household_id(backup_env), snapshot(linked_work)

    assert main(["households", "remove", household_id, "--yes"]) == 2

    out = capsys.readouterr()
    assert (out.out, out.err) == ("", "The data folder can't be used.\n")
    assert snapshot(linked_work) == before
    assert _household_ids(backup_env) == [household_id]
