"""Everything Duckets stores is encrypted, and only with the right key does it open."""

import shutil
import sqlite3
from contextlib import closing

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import URL, create_engine, text

from duckets.app import create_app
from duckets.auth.directory import UserDirectory
from duckets.db import migrate
from duckets.households.registry import HouseholdRegistry, HouseholdUnavailable
from duckets.settings import Settings
from tests.api.conftest import sign_in_admin
from tests.conftest import connect_accounts, write_key_file
from tests.test_keys import WRONG_KEY, _everything_said_by, assert_refused, snapshot

SQLITE_HEADER = b"SQLite format 3\x00"
PLAIN = (
    "This data folder was made before Duckets encrypted its files. Start with a new data folder."
)
PASSWORD = "A-very-uncommon-secret-57391!"


def _close(app):
    app.state.households.close()
    app.state.directory.close()


def _make_plain_household(path, household_id):
    engine = create_engine(URL.create("sqlite+pysqlite", database=str(path)))
    migrate(engine)
    with engine.begin() as connection:
        connection.exec_driver_sql("UPDATE household SET uid = ? WHERE id = 1", (household_id,))
    engine.dispose()


def _assert_nothing_plain(settings, markers):
    files = [path for path in settings.data_dir.rglob("*") if path.is_file()]
    for path in files:
        contents = path.read_bytes()
        assert not contents.startswith(SQLITE_HEADER), path.name
        found = [marker for marker in markers if marker.encode() in contents]
        assert found == ([markers[0]] if path == settings.list_path else []), path.name
    return files


def test_no_plain_bytes_on_disk(settings, tmp_path):
    household_name, account_name, email = "Zanzibar", "Quokka fund", "marmoset@example.test"
    markers = [household_name, account_name, email]
    app = create_app(settings, web_dist=tmp_path / "dist")
    try:
        admin, admin_id = sign_in_admin(app)
        app.state.directory.create_user(email, "Example person")
        household_id = admin.post("/api/households", json={"name": household_name}).json()["id"]
        household = app.state.households.open(household_id)
        with household.writing(), household.factory() as session:
            from duckets.dev.demo import seed_demo

            account_id = seed_demo(session).checking
            session.commit()
        url = f"/api/households/{household_id}/accounts"
        rows = admin.get(url).json()["accounts"]
        version = next(row["version"] for row in rows if row["id"] == account_id)
        fields = {"version": version, "name": account_name}
        renamed = admin.patch(f"{url}/{account_id}", json=fields)
        assert renamed.json()["name"] == account_name

        with app.state.directory.transaction() as accounts, household.factory() as session:
            # Change every marked row, so each journal holds the page it was on.
            accounts.exec_driver_sql("UPDATE user SET display_name = 'Changed'")
            session.execute(text("UPDATE household SET concentration_threshold = '0.5'"))
            session.execute(text("UPDATE account SET notes = 'Changed'"))
            session.flush()
            open_files = _assert_nothing_plain(settings, markers)
            assert len([path for path in open_files if path.name.endswith("-journal")]) == 2
        admin.close()
    finally:
        _close(app)

    assert {settings.install_db_path, settings.list_path} < set(
        _assert_nothing_plain(settings, markers)
    )


def test_temporary_data_stays_in_memory(settings, engine):
    """SQLite's temporary files must never put anything readable on the disk."""
    directory = UserDirectory(settings)
    try:
        for each in (engine, directory._engine):
            with each.connect() as connection:
                assert connection.exec_driver_sql("PRAGMA temp_store").scalar_one() == 2
    finally:
        directory.close()


def test_wrong_key_refuses_to_start(settings, tmp_path, monkeypatch, capfd):
    app = create_app(settings, web_dist=tmp_path / "dist")
    app.state.directory.create_user("person@example.test", "A person")
    app.state.households.create("Example household")
    _close(app)
    (settings.data_dir / "duckets.lock").unlink()
    settings.data_dir.chmod(0o755)
    settings.households_dir.chmod(0o755)
    settings.install_db_path.chmod(0o644)
    before = snapshot(settings.data_dir)
    monkeypatch.setenv("DUCKETS_KEY_FILE", str(write_key_file(tmp_path / "other.key")))
    capfd.readouterr()

    assert_refused(Settings(data_dir=settings.data_dir), WRONG_KEY)

    assert snapshot(settings.data_dir) == before
    assert not (settings.data_dir / "duckets.lock").exists()
    assert capfd.readouterr() == ("", "")


def test_wrong_key_after_a_crash_loses_nothing(settings, tmp_path, monkeypatch):
    directory = UserDirectory(settings)
    directory.create_user("person@example.test", "A person")
    directory.close()
    before = settings.install_db_path.read_bytes()
    crashed = Settings(data_dir=tmp_path / "crashed")
    crashed.data_dir.mkdir(mode=0o700)
    journal = f"{settings.install_db_path.name}-journal"

    with closing(connect_accounts(settings, isolation_level=None)) as writer:
        users = writer.execute("SELECT * FROM user").fetchall()
        writer.execute("PRAGMA cache_size = 2")  # Too small to hold the write, so it reaches disk.
        writer.execute("BEGIN IMMEDIATE")
        writer.execute("UPDATE user SET display_name = 'Unfinished'")
        writer.execute("CREATE TABLE unfinished (filler BLOB)")
        for _ in range(50):
            writer.execute("INSERT INTO unfinished VALUES (randomblob(1000))")
        shutil.copyfile(settings.install_db_path, crashed.install_db_path)
        shutil.copyfile(settings.data_dir / journal, crashed.data_dir / journal)
        writer.execute("ROLLBACK")
    assert crashed.install_db_path.read_bytes()[: len(before)] != before

    with monkeypatch.context() as wrong:
        wrong.setenv("DUCKETS_KEY_FILE", str(write_key_file(tmp_path / "other.key")))
        assert_refused(Settings(data_dir=crashed.data_dir), WRONG_KEY)

    UserDirectory(crashed).close()
    with closing(connect_accounts(crashed)) as connection:
        assert connection.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert connection.execute("SELECT * FROM user").fetchall() == users
        unfinished = "SELECT name FROM sqlite_master WHERE name = 'unfinished'"
        assert connection.execute(unfinished).fetchall() == []


def test_plain_accounts_file_refused(settings):
    settings.data_dir.mkdir(mode=0o755)
    plain = sqlite3.connect(settings.install_db_path)
    plain.execute("CREATE TABLE user (id TEXT)")
    plain.commit()
    plain.close()
    before = snapshot(settings.data_dir)

    assert_refused(settings, PLAIN)

    assert snapshot(settings.data_dir) == before


@pytest.mark.parametrize("read_only", [False, True])
@pytest.mark.parametrize("replacement", ["another-household", "plain"])
def test_swapped_or_plain_household_is_unavailable(settings, replacement, read_only, caplog):
    registry = HouseholdRegistry(settings)
    try:
        first, second, third = (registry.create(name) for name in ("First", "Second", "Third"))
        path = settings.households_dir / f"{first}.sqlite3"
        if replacement == "plain":
            path.unlink()
            _make_plain_household(path, first)
            path.chmod(0o600)
        else:
            shutil.copyfile(settings.households_dir / f"{second}.sqlite3", path)
        before = path.read_bytes()
        opener = HouseholdRegistry(settings, read_only=True) if read_only else registry
        try:
            with pytest.raises(HouseholdUnavailable):
                opener.open(first)
            assert caplog.messages == ["Household unavailable: DatabaseError"]
            assert path.read_bytes() == before
            for household_id in (second, third):
                with opener.open(household_id).engine.connect() as connection:
                    uid = connection.exec_driver_sql("SELECT uid FROM household").scalar_one()
                assert uid == household_id
        finally:
            opener.close()
    finally:
        registry.close()


def test_restart_opens_everything(settings, tmp_path):
    def client(app):
        return TestClient(
            app,
            base_url="https://localhost",
            client=("127.0.0.1", 50000),
            headers={"X-Duckets-Request": "1"},
        )

    app = create_app(settings, web_dist=tmp_path / "dist")
    email = "admin@example.test"
    with client(app) as first:
        setup = {
            "code": app.state.setup_code.code,
            "email": email,
            "display_name": "Test Admin",
            "password": PASSWORD,
        }
        assert first.post("/api/auth/setup", json=setup).status_code == 201
        confirmed = first.post("/api/auth/confirm", json={"password": PASSWORD})
        assert confirmed.status_code == 204
        household_id = first.post("/api/households", json={"name": "Example"}).json()["id"]

    again = create_app(Settings(data_dir=settings.data_dir, prices_enabled=False))
    with client(again) as second:
        signed_in = second.post("/api/auth/sign-in", json={"email": email, "password": PASSWORD})
        assert signed_in.status_code == 200
        assert second.get(f"/api/households/{household_id}/accounts").json() == {"accounts": []}


def test_failed_key_statement_hides_the_key(tmp_path, caplog, capfd):
    from sqlcipher3 import dbapi2 as sqlcipher

    from duckets.db.engine import connect_encrypted

    key = bytes(range(32))
    refused, closed = [], []

    class RefusesKey(sqlcipher.Connection):
        def execute(self, statement, *args):
            if statement.startswith("PRAGMA key"):
                refused.append(statement)
                raise sqlcipher.OperationalError(f"near {statement}")
            return super().execute(statement, *args)

        def close(self):
            closed.append(True)
            super().close()

    with caplog.at_level("DEBUG"), pytest.raises(sqlcipher.OperationalError) as raised:
        connect_encrypted(str(tmp_path / "test.sqlite3"), key, factory=RefusesKey)

    assert len(refused) == 1 and key.hex() in refused[0]
    assert closed == [True]
    printed = capfd.readouterr()
    said = _everything_said_by(raised.value) + caplog.text + printed.out + printed.err
    assert key.hex() not in said.casefold()


PASSPHRASES = [PASSWORD, f" {PASSWORD} ", 'it\'s a "made up" phrase é']


@pytest.mark.parametrize("passphrase", PASSPHRASES)
def test_a_passphrase_file_opens_with_standard_settings(passphrase, tmp_path):
    """Any SQLCipher 4 tool opens it, given the passphrase as it was typed and nothing else."""
    from sqlcipher3 import dbapi2 as sqlcipher

    from duckets.db.engine import connect_passphrase

    path = tmp_path / "test.sqlite3"
    with closing(connect_passphrase(str(path), passphrase)) as made, made:
        made.execute("CREATE TABLE note (words TEXT)")
        made.execute("INSERT INTO note VALUES ('Quokka fund')")
        assert made.execute("PRAGMA temp_store").fetchone() == (2,)

    def read(typed):
        with closing(sqlcipher.connect(str(path))) as connection:
            quoted = typed.replace("'", "''")
            connection.execute(f"PRAGMA key = '{quoted}'")
            return connection.execute("SELECT words FROM note").fetchall()

    assert read(passphrase) == [("Quokka fund",)]
    for another in (f"{passphrase} ", passphrase.replace("-", "").replace("é", "e")):
        with pytest.raises(sqlcipher.DatabaseError, match="file is not a database"):
            read(another)
    assert b"Quokka" not in path.read_bytes()
    with closing(sqlite3.connect(path)) as plain, pytest.raises(sqlite3.DatabaseError):
        plain.execute("SELECT words FROM note")


@pytest.mark.parametrize("passphrase", [*PASSPHRASES, f"{PASSWORD}\0"])
def test_a_passphrase_is_never_in_an_error(passphrase, tmp_path, caplog, capfd):
    from sqlcipher3 import dbapi2 as sqlcipher

    from duckets.db.engine import connect_passphrase

    class RefusesKey(sqlcipher.Connection):
        def execute(self, statement, *args):
            if statement.startswith("PRAGMA key"):
                assert passphrase.replace("'", "''") in statement
                super().execute(statement, *args)  # It refuses a NUL itself.
                raise sqlcipher.OperationalError(f"near {statement}")
            return super().execute(statement, *args)

    with caplog.at_level("DEBUG"), pytest.raises(sqlcipher.OperationalError) as raised:
        connect_passphrase(str(tmp_path / "test.sqlite3"), passphrase, factory=RefusesKey)

    assert raised.value.args == ("The database's encryption couldn't be set up.",)
    printed = capfd.readouterr()
    said = _everything_said_by(raised.value) + caplog.text + printed.out + printed.err
    for part in (PASSWORD, "made up"):
        assert part not in said


def test_accounts_and_households_have_their_own_keys(settings):
    """No two files share a key, so one file's key opens nothing else."""
    from sqlcipher3 import dbapi2 as sqlcipher

    from duckets.db.engine import connect_encrypted
    from duckets.keys import load_server_key

    UserDirectory(settings).close()
    key = load_server_key(settings)
    keys = {key.for_accounts(), key.for_household("a" * 16), key.for_household("b" * 16)}
    assert len(keys) == 3
    connection = connect_encrypted(str(settings.install_db_path), key.for_household("a" * 16))
    with pytest.raises(sqlcipher.DatabaseError, match="file is not a database"):
        connection.execute("SELECT count(*) FROM sqlite_master")
    connection.close()
