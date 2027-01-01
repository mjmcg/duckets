import errno
import logging
import os
import shutil
import sqlite3
import stat
import tempfile
import threading
import time
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from sqlalchemy.exc import DatabaseError
from sqlcipher3 import dbapi2 as sqlcipher

from duckets.auth.passwords import WeakPassword
from duckets.backups import household as household_backup
from duckets.backups.databases import DamagedDatabase
from duckets.backups.full import BackupFailed
from duckets.backups.household import STAYS, copy_rows, make_household_backup
from duckets.db.engine import connect_encrypted, engine_on, migrate
from duckets.dev.demo import seed_demo
from duckets.households.errors import HouseholdUnavailable, UnknownHousehold
from duckets.households.registry import HouseholdRegistry
from duckets.models import (
    Account,
    Activity,
    ActivityLine,
    ActivityTag,
    Category,
    EngineDiagnostic,
    EngineRun,
    ImportRun,
    Institution,
    KeyDate,
    Lot,
    LotAssignment,
    PositionMethod,
    RealEstate,
    RealEstateImprovement,
    ReconciliationRow,
    Security,
    Tag,
)
from duckets.settings import Settings
from tests.conftest import write_key_file

PASSPHRASE = "A-very-uncommon-secret-57391!"
SQLITE_HEADER = b"SQLite format 3\x00"
PAGE = 4096
BOTH = pytest.mark.parametrize("passphrase", [None, PASSPHRASE], ids=["plain", "encrypted"])
posix = pytest.mark.skipif(os.name == "nt", reason="POSIX files and permissions")

# Every table and column a household has: what goes in a Household backup, and what stays behind.
GOES = {
    "account": "id institution_id name account_type cost_basis_method is_closed is_included "
    "tracking_mode notes source source_ref source_note as_of last_checked created_at updated_at "
    "employer_id mapping_confirmed opening_mode access_rule imported_name name_set_by_user kind "
    "plan_type beneficiary_id",
    "account_owner": "account_id person_id share",
    "account_source": "id account_id bucket_id kind balance source source_ref source_note as_of "
    "last_checked",
    "account_valuation": "id engine_run_id account_id date cash market_value cost_basis status",
    "activity": "id account_id security_id date activity_type quantity amount fee "
    "transfer_pair_id memo source source_ref source_note as_of last_checked created_at updated_at "
    "subtype unit_price is_placeholder acquired payee",
    "activity_line": "id activity_id sequence category_id amount is_transfer",
    "activity_tag": "activity_id tag_id origin",
    "award_tranche": "id award_id vest_date units status",
    "bucket": "id key label sort_order is_liability",
    "category": "id name parent_id source source_ref source_note as_of last_checked",
    "deferred_comp_payout": "id plan_id year amount",
    "deferred_comp_plan": "id person_id employer_id name balance account_id payout_trigger source "
    "source_ref source_note as_of last_checked",
    "employer": "id name security_id",
    "engine_diagnostic": "id engine_run_id code account_id subject message",
    "engine_run": "id started_at finished_at as_of status import_run_id summary",
    "equity_award": "id person_id employer_id award_type grant_date units strike expires notes "
    "source source_ref source_note as_of last_checked",
    "holding_snapshot": "id account_id security_id date quantity cost_basis market_value origin",
    "household": "id name concentration_threshold time_zone",
    "import_run": "id source started_at finished_at file_label added changed removed status "
    "summary",
    "income_stream": "id person_id kind monthly_amount start_date start_age cola "
    "survivor_fraction dollars source source_ref source_note as_of last_checked",
    "institution": "id name source source_ref source_note as_of last_checked",
    "key_date": "id person_id date label kind",
    "lot": "id account_id security_id origin acquired quantity cost_basis open_quantity source "
    "source_ref source_note as_of last_checked",
    "lot_assignment": "id activity_id lot_activity_id quantity",
    "person": "id household_id name birth_date planned_retirement is_dependent",
    "position_method": "account_id security_id method",
    "price": "id security_id date close provider fetched_at",
    "real_estate": "id name account_id value cost_basis mortgage_account_id source source_ref "
    "source_note as_of last_checked",
    "real_estate_improvement": "id real_estate_id date description amount",
    "reconciliation_row": "id engine_run_id account_id security_id quicken_units engine_units "
    "quicken_cost engine_cost status",
    "security": "id symbol name security_type currency source source_ref source_note as_of "
    "last_checked quote_symbol cusip imported_name name_set_by_user",
    "tag": "id name",
}
STAYS_BEHIND = {
    "household": "uid quicken_path finnhub_api_key",
    "invite": "id code_hash email_key role viewer_until created_by expires_at used_at",
    "membership": "user_id role viewer_until created_at",
    "security_event": "id at actor_kind actor_id actor_name session_id device action subject_id "
    "subject_name detail",
}


def _names(tables):
    return {f"{table}.{column}" for table, columns in tables.items() for column in columns.split()}


def test_every_column_goes_or_stays():
    with closing(sqlite3.connect(":memory:")) as new:
        migrate(engine_on(new))
        tables = new.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
        there = {
            f"{table}.{column[1]}"
            for (table,) in tables
            if table != "alembic_version"
            for column in new.execute(f"PRAGMA table_xinfo({table})")  # Generated ones too.
        }
    goes, stays = _names(GOES), _names(STAYS_BEHIND)

    assert there == goes | stays, (
        "New column: does it go in a Household backup? A key, a path or anything about who signs "
        f"in must not. {sorted(there ^ (goes | stays))}"
    )
    assert goes & stays == set()
    whole = STAYS_BEHIND.keys() - GOES.keys()
    assert STAYS == whole | {name for name in stays if name.partition(".")[0] not in whole}


def _fill(session):
    """The demo, and a row in every table it leaves empty."""
    demo = seed_demo(session)
    day, now = date(2026, 1, 2), datetime(2026, 1, 2, 3, 4, 5, 678, tzinfo=UTC)
    made = {"source": "manual", "source_note": "a — “made up” note é 🦆\nin two lines"}
    account = {"account_id": demo.joint_brokerage}
    security = {"security_id": session.scalar(select(Security.id).limit(1))}
    run = {"engine_run_id": session.scalar(select(EngineRun.id).limit(1))}
    institution = Institution(name="Test Firm", **made)
    parent = Category(name="Example", **made)
    tag = Tag(name="Quokka")
    out = Activity(
        **account,
        **made,
        **security,
        date=day,
        activity_type="transfer_out",
        quantity=Decimal("0.123456789012345678901234567890"),
        amount=Decimal("-1234.56"),
        payee='it\'s a "made up" payee',
        memo="",
    )
    into = Activity(account_id=demo.checking, date=day, activity_type="transfer_in", **made)
    session.add_all((institution, parent, tag, out, into))
    session.flush()
    session.get_one(Account, demo.checking).institution_id = institution.id
    out.transfer_pair_id, into.transfer_pair_id = into.id, out.id  # A circle.
    child = Category(name="Child", parent_id=parent.id, **made)
    session.add(child)
    session.flush()
    home = session.scalar(select(RealEstate.id))
    lot = {
        "origin": "quicken",
        "acquired": day,
        "quantity": Decimal(1),
        "open_quantity": Decimal(1),
    }
    session.add_all(
        (
            ActivityLine(activity_id=out.id, sequence=1, category_id=child.id, is_transfer=False),
            ActivityTag(activity_id=out.id, tag_id=tag.id, origin="quicken"),
            EngineDiagnostic(code="example", message="Example", **run),
            ImportRun(source="snapshot", started_at=now, file_label="example.csv", status="ok"),
            KeyDate(date=day, label="Example", kind="entered"),
            Lot(cost_basis=Decimal(10), **lot, **account, **security, **made),
            LotAssignment(activity_id=out.id, lot_activity_id=into.id, quantity=Decimal(1)),
            PositionMethod(method="fifo", **account, **security),
            RealEstateImprovement(
                real_estate_id=home, date=day, description="Example", amount=Decimal(1)
            ),
            ReconciliationRow(status="match", **run, **account),
        )
    )


@pytest.fixture(scope="module")
def made_once(tmp_path_factory):
    """A data folder with one full household and a large one. Each test gets a copy."""
    root = tmp_path_factory.mktemp("install")
    settings = Settings(data_dir=root / "data", key_file=write_key_file(root / "server.key"))
    with closing(HouseholdRegistry(settings)) as registry:
        full = registry.create("Marmoset Family", _fill)
    return settings, full


@pytest.fixture(scope="module")
def large_once(tmp_path_factory):
    """16,000 transactions and 150,000 prices."""
    root = tmp_path_factory.mktemp("large")
    settings = Settings(data_dir=root / "data", key_file=write_key_file(root / "server.key"))
    day = date(1950, 1, 1)
    with closing(HouseholdRegistry(settings)) as registry:
        large = registry.create("Second household", seed_demo)
        with closing(_source(registry, large)) as connection, connection:
            (account,) = connection.execute("SELECT min(id) FROM account").fetchone()
            connection.executemany(
                "INSERT INTO activity (account_id, security_id, date, activity_type, quantity, "
                "amount, payee, source, created_at, updated_at, is_placeholder) "
                "VALUES (?, 1, ?, 'buy', '1', '10', 'Example payee', 'manual', ?, ?, 0)",
                (
                    (account, str(day + timedelta(days=number)), str(day), str(day))
                    for number in range(16_000)
                ),
            )
            connection.executemany(
                "INSERT INTO price (security_id, date, close, provider) "
                "VALUES (?, ?, '100.25', 'example')",
                (
                    (1 + number % 4, str(day + timedelta(days=number // 4)))
                    for number in range(150_000)
                ),
            )
    return settings, large


def _install(original, id_, settings):
    shutil.copytree(original.data_dir, settings.data_dir)
    settings.key_file = original.key_file
    registry = HouseholdRegistry(settings)
    registry.open(id_)
    return SimpleNamespace(settings=settings, registry=registry, id=id_)


@pytest.fixture
def install(made_once, settings):
    install = _install(*made_once, settings)
    with closing(install.registry):
        yield install


@pytest.fixture
def large(large_once, settings):
    install = _install(*large_once, settings)
    with closing(install.registry):
        yield install


def _file(install):
    return install.settings.households_dir / f"{install.id}.sqlite3"


def _source(registry, id_):
    """The household's own file."""
    path = registry.settings.households_dir / f"{id_}.sqlite3"
    return connect_encrypted(str(path), registry.server_key.for_household(id_))


def _ask(install, query):
    with closing(_source(install.registry, install.id)) as connection, connection:
        return connection.execute(query).fetchall()


def _make(install, passphrase=None):
    return make_household_backup(install.registry, install.id, passphrase)


def _opened(made, passphrase, folder):
    """Open a backup as another tool would."""
    path = folder / "made.sqlite3"
    path.write_bytes(made)
    if passphrase is None:
        return sqlite3.connect(path)
    connection = sqlcipher.connect(str(path))
    connection.execute(f"PRAGMA key = '{passphrase}'")
    return connection


def _stored(connection, tables=GOES):
    """Each table's rows, with each value's type in SQLite."""
    stored = {}
    for table, columns in tables.items():
        names = columns.split()
        asked = ", ".join([*names, *(f"typeof({name})" for name in names)])
        stored[table] = sorted(connection.execute(f"SELECT {asked} FROM {table}"), key=repr)
    return stored


LOGGED = "SELECT action, actor_kind, detail FROM security_event"


def _refused(install, code, passphrase=None):
    """It fails with this code and nothing else, leaves nothing behind and isn't logged."""
    with pytest.raises(BackupFailed) as raised:
        _make(install, passphrase)
    assert raised.value.code == code
    assert raised.value.args == (code,)
    assert raised.value.__cause__ is raised.value.__context__ is None
    assert list(install.settings.work_dir.glob("*")) == []


@BOTH
def test_every_row_goes(passphrase, install, tmp_path):
    with closing(_source(install.registry, install.id)) as source:
        before = _stored(source)
        (version,) = source.execute("SELECT version_num FROM alembic_version").fetchone()
    assert [table for table, rows in before.items() if not rows] == []

    made = _make(install, passphrase)

    assert made.startswith(SQLITE_HEADER) is (passphrase is None)
    with closing(_opened(made, passphrase, tmp_path)) as backup:
        assert backup.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert backup.execute("PRAGMA foreign_key_check").fetchall() == []
        assert backup.execute("SELECT version_num FROM alembic_version").fetchall() == [(version,)]
        assert _stored(backup) == before
        kept = {
            table: backup.execute(f"SELECT * FROM {table}").fetchall() for table in STAYS_BEHIND
        }
        assert kept.pop("household") != []
        assert kept == {"invite": [], "membership": [], "security_event": []}
        query = "SELECT uid, quicken_path, finnhub_api_key FROM household"
        assert backup.execute(query).fetchall() == [("", None, None)]
    with closing(_source(install.registry, install.id)) as source:
        assert _stored(source) == before
    detail = "not_encrypted" if passphrase is None else "encrypted"
    assert _ask(install, LOGGED) == [("household_backup_made", "maintenance", detail)]


def test_nothing_that_stays_is_in_the_file(install):
    """Not even in its unused space, where SQLite leaves what was deleted."""
    settings = "UPDATE household SET finnhub_api_key = '{}', quicken_path = '{}'"
    member = "INSERT INTO membership VALUES ('{}', 'editor', NULL, '2026-12-20')"
    invite = (
        "INSERT INTO invite VALUES ('{}', '{}', '{}', 'viewer', NULL, '{}', '2999-01-01', NULL)"
    )
    event = (
        "INSERT INTO security_event (at, actor_kind, actor_id, actor_name, session_id, device, "
        "action, detail) VALUES ('2026-12-20', 'user', '{}', '{}', '{}', '{}', 'example', '{}')"
    )
    deleted = {
        settings: ["synthetic-price-key", "/private/synthetic/Old.quicken"],
        member: ["a" * 16],
        invite: ["b" * 16, "c" * 64, "invited@example.test", "d" * 16],
        event: ["e" * 16, "Invited Person", "f" * 16, "Test browser", "marigold"],
    }
    kept = {
        settings: ["synthetic-private-key", "/private/synthetic/New.quicken"],
        member: ["1" * 16],
        invite: ["2" * 16, "3" * 64, "new@example.test", "4" * 16],
        event: ["5" * 16, "Past Viewer", "6" * 16, "Another browser", "zanzibar"],
    }
    for statement, texts in deleted.items():
        _ask(install, statement.format(*texts))
    for table in ("membership", "invite", "security_event"):
        _ask(install, f"DELETE FROM {table}")
    for statement, texts in kept.items():
        _ask(install, statement.format(*texts))

    made = _make(install)

    assert b"Joint brokerage" in made and b"Quokka" in made  # So a text that's there is found.
    texts = [install.id, *sum([*deleted.values(), *kept.values()], [])]
    assert [text for text in texts if text.encode() in made] == []


@posix
def test_plain_never_touches_the_disk(install, tmp_path, monkeypatch):
    """A folder's own time changes when a file is made in it, even one that's gone again."""
    temporary = tmp_path / "temporary"
    temporary.mkdir()
    for name in ("SQLITE_TMPDIR", "TMPDIR"):
        monkeypatch.setenv(name, str(temporary))
    monkeypatch.setattr(tempfile, "tempdir", str(temporary))
    data = install.settings.data_dir
    folders = [temporary, *(path for path in (data, *data.rglob("*")) if path.is_dir())]

    def times():
        return {folder: folder.stat().st_mtime_ns for folder in folders}

    before, at_the_end = times(), []
    real = household_backup.record_household

    def look_then_log(*args, **kwargs):  # Saving the log is the first thing that writes.
        at_the_end.append(times())
        return real(*args, **kwargs)

    monkeypatch.setattr(household_backup, "record_household", look_then_log)

    _make(install)

    assert at_the_end == [before]
    assert not install.settings.work_dir.exists()
    assert os.listdir(temporary) == []


def _fail(monkeypatch, name, error, call=1):
    """Make one step of a backup fail, the first or a later time it's run."""
    real, calls = getattr(household_backup, name), []

    def run(*args, **kwargs):
        calls.append(name)
        if len(calls) == call:
            raise error
        return real(*args, **kwargs)

    monkeypatch.setattr(household_backup, name, run)
    return calls


def test_encrypted_leaves_no_working_file(install, monkeypatch):
    real, seen = household_backup._check, []

    def look_then_check(connection):
        for path in install.settings.work_dir.rglob("*.sqlite3"):
            seen.append(path)
            assert SQLITE_HEADER not in path.read_bytes()
            assert b"Joint brokerage" not in path.read_bytes()
            if os.name != "nt":
                assert stat.S_IMODE(path.stat().st_mode) == 0o600
        real(connection)

    monkeypatch.setattr(household_backup, "_check", look_then_check)

    _make(install, PASSPHRASE)

    assert len(seen) == 1
    assert os.listdir(install.settings.work_dir) == []


@pytest.mark.parametrize(
    ("name", "call"),
    [
        ("connect_passphrase", 1),
        ("migrate", 1),
        ("copy_rows", 1),
        ("connect_passphrase", 2),  # To check it.
        ("_check", 2),
        ("record_household", 1),
    ],
)
@pytest.mark.parametrize(
    ("error", "code"),
    [
        (sqlcipher.OperationalError("database or disk is full"), "no_space"),
        (OSError(errno.ENOSPC, "synthetic", "/private/synthetic"), "no_space"),
        (sqlcipher.DatabaseError("synthetic"), "copy_failed"),
    ],
    ids=["full", "full-disk", "other"],
)
def test_encrypted_leaves_no_working_file_after_a_failure(
    name, call, error, code, install, monkeypatch
):
    calls = _fail(monkeypatch, name, error, call)

    _refused(install, code, PASSPHRASE)

    assert len(calls) == call
    assert _ask(install, LOGGED) == []


def _around(error):
    return DatabaseError("synthetic", {}, error)


@pytest.mark.parametrize(
    ("name", "error", "code"),
    [
        ("migrate", sqlite3.DatabaseError("synthetic"), "copy_failed"),
        ("migrate", _around(sqlite3.DatabaseError("synthetic")), "copy_failed"),
        ("record_household", _around(sqlcipher.DatabaseError("synthetic")), "copy_failed"),
        (
            "record_household",
            _around(sqlcipher.OperationalError("database or disk is full")),
            "no_space",
        ),
        ("copy_rows", OSError(errno.EIO, "synthetic", "/private/synthetic"), "copy_failed"),
        ("copy_rows", DamagedDatabase(), "copy_failed"),  # The household was sound.
    ],
)
def test_every_kind_of_error_gets_a_code(name, error, code, install, monkeypatch):
    _fail(monkeypatch, name, error)

    _refused(install, code)

    assert _ask(install, LOGGED) == []


def test_the_disk_fills_up(install, monkeypatch):
    """A file that may not grow gets SQLite's own error for a full disk."""
    real = household_backup.connect_passphrase

    def small(*args, **kwargs):
        connection = real(*args, **kwargs)
        connection.execute("PRAGMA max_page_count = 20")
        return connection

    monkeypatch.setattr(household_backup, "connect_passphrase", small)

    _refused(install, "no_space", PASSPHRASE)


def _overwrite_a_page(path, page):
    with path.open("r+b") as file:
        file.seek(page * PAGE)
        file.write(b"\0" * PAGE)


@BOTH
def test_a_damaged_household_gives_no_backup(passphrase, large):
    with closing(_source(large.registry, large.id)) as connection:
        pages = connection.execute("SELECT max(rowid) FROM price").fetchone()
        assert pages[0] >= 150_000
    path = _file(large)
    _overwrite_a_page(path, path.stat().st_size // PAGE // 2)

    _refused(large, "household_damaged", passphrase)

    # The same, when it's so damaged that Duckets can't open it at all.
    _overwrite_a_page(path, 0)
    with closing(HouseholdRegistry(_released(large))) as registry:
        again = SimpleNamespace(settings=large.settings, registry=registry, id=large.id)
        _refused(again, "household_damaged", passphrase)


def _released(install):
    install.registry.close()
    return install.settings


@pytest.mark.parametrize("problem", ["newer", "missing", "cannot-be-read"])
def test_a_sound_household_that_does_not_open_is_not_called_damaged(problem, install, tmp_path):
    """Or someone would restore an older copy over it."""
    if problem == "newer":
        _ask(install, "UPDATE alembic_version SET version_num = '9999'")
    elif problem == "missing":
        _file(install).rename(tmp_path / "elsewhere.sqlite3")
    elif os.name == "nt" or os.geteuid() == 0:
        pytest.skip("POSIX permissions")
    with closing(HouseholdRegistry(_released(install))) as registry:
        if problem == "cannot-be-read":
            _file(install).chmod(0)
        with pytest.raises(HouseholdUnavailable):
            make_household_backup(registry, install.id, None)


def test_a_household_that_is_not_listed(install):
    with pytest.raises(UnknownHousehold):
        make_household_backup(install.registry, "a" * 16, None)


@BOTH
def test_a_save_waits_and_is_whole(passphrase, install, tmp_path, monkeypatch):
    household = install.registry.open(install.id)
    stop, saving, failures = threading.Event(), threading.Event(), []

    def save():
        try:
            for number in range(100_000):
                if stop.is_set():
                    return
                with household.writing():
                    for half in ("one", "two"):  # Two commits, so only the lock keeps a pair whole.
                        with household.factory() as session:
                            session.add(Tag(name=f"pair {number} {half}"))
                            session.commit()
                        time.sleep(0.005)
                saving.set()
        except Exception as error:
            failures.append(error)

    real = household_backup.copy_rows

    def look_then_copy(source, target):
        assert install.registry._maintenance_lock.locked()
        count = "SELECT count(*) FROM tag"
        before = source.execute(count).fetchone()
        time.sleep(0.05)
        real(source, target)
        assert target.execute(count).fetchone() == before

    monkeypatch.setattr(household_backup, "copy_rows", look_then_copy)
    saver = threading.Thread(target=save)
    saver.start()
    try:
        assert saving.wait(5)
        made = [_make(install, passphrase) for _ in range(5)]
    finally:
        stop.set()
        saver.join(10)

    assert failures == []
    counts = []
    for each in made:
        with closing(_opened(each, passphrase, tmp_path)) as backup:
            query = "SELECT name FROM tag WHERE name LIKE 'pair %'"
            pairs = [name.rpartition(" ")[0] for (name,) in backup.execute(query)]
        assert all(pairs.count(pair) == 2 for pair in pairs)
        counts.append(len(pairs))
    assert counts[0] > 0


@BOTH
def test_a_large_household_in_time(passphrase, large, tmp_path):
    started = time.monotonic()
    made = _make(large, passphrase)

    assert time.monotonic() - started < 30
    with closing(_opened(made, passphrase, tmp_path)) as backup:
        for table, count in (("activity", 16_000), ("price", 150_004)):
            assert backup.execute(f"SELECT count(*) FROM {table}").fetchone() == (count,)


def test_a_row_that_points_at_nothing_is_an_error():
    """Else a copy could be short, and nobody would know."""
    with (
        closing(sqlite3.connect(":memory:")) as source,
        closing(sqlite3.connect(":memory:")) as new,
    ):
        for connection in (source, new):
            migrate(engine_on(connection))
        source.execute("PRAGMA foreign_keys = OFF")
        source.execute("INSERT INTO account_owner VALUES (1, 1, '1')")
        source.execute("BEGIN")

        with pytest.raises(sqlite3.IntegrityError):
            copy_rows(source, new)

        assert not new.in_transaction
        assert new.execute("SELECT count(*) FROM account_owner").fetchone() == (0,)
        source.execute("DELETE FROM account_owner")
        copy_rows(source, new)
        assert source.in_transaction  # It's the caller's.
        assert not new.in_transaction
        assert new.execute("PRAGMA foreign_keys").fetchone() == (1,)


@pytest.mark.parametrize(
    ("passphrase", "code"),
    [
        ("", "too_short"),
        ("Short-57391", "too_short"),
        ("x" * 1025, "too_long"),
        ("PASSWORD1234", "too_common"),
        (f"{PASSPHRASE}\0", "invalid"),
        (f"{PASSPHRASE}\udcff", "invalid"),
    ],
)
def test_a_passphrase_that_cannot_be_used(passphrase, code):
    with pytest.raises(WeakPassword) as raised:
        make_household_backup(None, "a" * 16, passphrase)  # Before the household is even opened.

    assert raised.value.code == code
    assert raised.value.args == ()


@pytest.mark.parametrize("passphrase", [f"  {PASSPHRASE} ", "it's a 'made up' phrase e\u0301"])
def test_the_passphrase_is_used_as_it_was_typed(passphrase, install, tmp_path, caplog):
    caplog.set_level(logging.DEBUG)

    made = _make(install, passphrase)

    with closing(_opened(made, passphrase.replace("'", "''"), tmp_path)) as backup:
        assert backup.execute("SELECT name FROM household").fetchall() == [("Marmoset Family",)]
    assert passphrase.strip() not in caplog.text


@BOTH
def test_no_backup_without_its_log_row(passphrase, install):
    _ask(
        install,
        "CREATE TRIGGER refuse BEFORE INSERT ON security_event "
        "BEGIN SELECT RAISE(ABORT, 'synthetic'); END",
    )

    _refused(install, "copy_failed", passphrase)
