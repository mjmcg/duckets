import os
import shutil
import stat
import threading
import time
from contextlib import closing

import pytest
from alembic import command
from sqlcipher3 import dbapi2 as sqlcipher

from duckets.auth.directory import INSTALL_MIGRATIONS, UserDirectory
from duckets.backups import databases
from duckets.backups.databases import (
    DamagedDatabase,
    DatabaseVersion,
    check_database,
    copy_database,
    database_version,
)
from duckets.db.engine import MIGRATIONS, alembic_config, connect_encrypted, make_engine, migrate
from duckets.keys import load_server_key

PAGE = 4096


@pytest.fixture
def key():
    return os.urandom(32)


def _make_notes(path, key, rows=20):
    """Text this long is on pages of its own, where SQLite's check alone can miss damage."""
    with closing(connect_encrypted(str(path), key)) as connection, connection:
        connection.execute("CREATE TABLE note (id INTEGER PRIMARY KEY, words TEXT)")
        connection.executemany("INSERT INTO note (words) VALUES (?)", [("q" * 4500,)] * rows)
    return path


def _notes(path, key):
    with closing(connect_encrypted(str(path), key)) as connection:
        return connection.execute("SELECT id, words FROM note ORDER BY id").fetchall()


def _change_a_byte(path, position):
    with path.open("r+b") as file:
        file.seek(position)
        byte = file.read(1)
        file.seek(position)
        file.write(bytes([byte[0] ^ 1]))


def test_copy_opens_with_the_same_key(tmp_path, key):
    source = _make_notes(tmp_path / "source ?#%.sqlite3", key)
    before = source.read_bytes()
    target = tmp_path / "copy ?#%.sqlite3"

    copy_database(source, target, key)

    assert _notes(target, key) == _notes(source, key) != []
    assert source.read_bytes() == before
    assert b"SQLite format 3" not in target.read_bytes()
    if os.name != "nt":
        assert stat.S_IMODE(target.stat().st_mode) == 0o600


def test_copy_never_writes_over_a_file(tmp_path, key):
    source = _make_notes(tmp_path / "source.sqlite3", key)
    target = tmp_path / "copy.sqlite3"
    target.write_bytes(b"kept")

    with pytest.raises(FileExistsError):
        copy_database(source, target, key)

    assert target.read_bytes() == b"kept"


def test_copy_never_makes_a_missing_source(tmp_path, key):
    with pytest.raises(sqlcipher.OperationalError):
        copy_database(tmp_path / "missing.sqlite3", tmp_path / "copy.sqlite3", key)

    assert not (tmp_path / "missing.sqlite3").exists()


def test_copy_while_another_connection_writes(tmp_path, key):
    source = _make_notes(tmp_path / "source.sqlite3", key)
    stop, writing, failures = threading.Event(), threading.Event(), []

    def write():
        try:
            with closing(connect_encrypted(str(source), key, timeout=30)) as connection:
                while not stop.is_set():
                    with connection:
                        # Two rows at a time, so a copy of half a save would have an odd number.
                        connection.executemany(
                            "INSERT INTO note (words) VALUES (?)", [("w" * 4500,)] * 2
                        )
                    writing.set()
        except Exception as error:
            failures.append(error)

    writer = threading.Thread(target=write)
    writer.start()
    try:
        assert writing.wait(5)
        for number in range(3):
            target = tmp_path / f"copy-{number}.sqlite3"
            copy_database(source, target, key)
            check_database(target, key)
            assert len(_notes(target, key)) % 2 == 0
    finally:
        stop.set()
        writer.join(10)

    assert failures == []
    check_database(source, key)


@pytest.mark.parametrize(
    "damage", ["first-page", "middle", "last-page", "cut-in-half", "empty", "wrong-key"]
)
def test_check_finds_damage(tmp_path, key, damage):
    path = _make_notes(tmp_path / "source.sqlite3", key)
    check_database(path, key)
    size = path.stat().st_size
    if damage == "wrong-key":
        key = os.urandom(32)
    elif damage in ("cut-in-half", "empty"):
        os.truncate(path, size // 2 if damage == "cut-in-half" else 0)
    else:
        places = {"first-page": 2000, "middle": size // 2 + 5, "last-page": size - 2000}
        _change_a_byte(path, places[damage])

    with pytest.raises(DamagedDatabase) as raised:
        check_database(path, key)

    assert raised.value.args == ()
    assert raised.value.__cause__ is raised.value.__context__ is None


def test_locked_is_not_damaged(tmp_path, key, monkeypatch):
    source = _make_notes(tmp_path / "source.sqlite3", key)
    monkeypatch.setattr(databases, "WAIT_SECONDS", 0.2)
    with closing(connect_encrypted(str(source), key, isolation_level=None)) as blocker:
        blocker.execute("BEGIN EXCLUSIVE")

        started = time.monotonic()
        with pytest.raises(sqlcipher.OperationalError):
            check_database(source, key)
        with pytest.raises(sqlcipher.OperationalError):
            copy_database(source, tmp_path / "copy.sqlite3", key)
        assert time.monotonic() - started < 4


def test_a_copy_that_cannot_start_gives_up(tmp_path, key, monkeypatch):
    """SQLite's backup call waits for ever on a lock, and closing the file waits with it."""
    source = _make_notes(tmp_path / "source.sqlite3", key)
    target = tmp_path / "copy.sqlite3"
    monkeypatch.setattr(databases, "WAIT_SECONDS", 0.2)
    real, blockers = connect_encrypted, []

    def lock_the_target(database, key, **kwargs):
        connection = real(database, key, **kwargs)
        if "copy.sqlite3" in database:
            blocker = real(str(target), key, isolation_level=None, check_same_thread=False)
            blocker.execute("BEGIN EXCLUSIVE")
            blockers.append(blocker)
        return connection

    monkeypatch.setattr(databases, "connect_encrypted", lock_the_target)
    outcome = []

    def copy():
        try:
            copy_database(source, target, key)
        except Exception as error:
            outcome.append(type(error))

    copying = threading.Thread(target=copy, daemon=True)
    copying.start()
    copying.join(5)
    gave_up = not copying.is_alive()
    for blocker in blockers:
        blocker.close()
    assert gave_up
    assert outcome == [sqlcipher.OperationalError]


def test_a_damaged_source_never_gives_a_good_copy(tmp_path, key):
    """A damaged page can be copied as blanks, and then the copy passes every check."""
    source = _make_notes(tmp_path / "source.sqlite3", key)
    good = source.read_bytes()
    pages = len(good) // PAGE
    assert pages >= 20

    passed = []
    for page in range(pages):
        source.write_bytes(good)
        _change_a_byte(source, page * PAGE + 2000)
        target = tmp_path / f"copy-{page}.sqlite3"
        try:
            copy_database(source, target, key)
        except DamagedDatabase:
            continue
        passed.append(page)

    assert passed == []


def test_a_bad_copy_of_a_good_source_is_not_called_damaged(tmp_path, key, monkeypatch):
    """`DamagedDatabase` means the source, whose raw bytes are then the best there is."""
    source = _make_notes(tmp_path / "source.sqlite3", key)
    target = tmp_path / "copy.sqlite3"
    real = databases.check_database

    def damage_then_check(path, key):
        _change_a_byte(path, PAGE + 2000)
        real(path, key)

    monkeypatch.setattr(databases, "check_database", damage_then_check)

    with pytest.raises(sqlcipher.OperationalError):
        copy_database(source, target, key)


def test_copy_after_a_crash(tmp_path, key):
    source = _make_notes(tmp_path / "source.sqlite3", key)
    before = _notes(source, key)
    crashed = tmp_path / "crashed.sqlite3"
    with closing(connect_encrypted(str(source), key, isolation_level=None)) as writer:
        writer.execute("PRAGMA cache_size = 2")  # Too small to hold the write, so it reaches disk.
        writer.execute("BEGIN IMMEDIATE")
        writer.execute("UPDATE note SET words = 'Unfinished'")
        writer.execute("CREATE TABLE unfinished (filler BLOB)")
        for _ in range(50):
            writer.execute("INSERT INTO unfinished VALUES (randomblob(1000))")
        shutil.copyfile(source, crashed)
        shutil.copyfile(f"{source}-journal", f"{crashed}-journal")
        writer.execute("ROLLBACK")

    copy_database(crashed, tmp_path / "copy.sqlite3", key)

    assert _notes(tmp_path / "copy.sqlite3", key) == before


def test_database_version(settings, key, tmp_path):
    household = tmp_path / "household.sqlite3"
    engine = make_engine(household, key)
    migrate(engine)

    def version():
        return database_version(household, key, MIGRATIONS)

    try:
        assert version() is DatabaseVersion.CURRENT

        config = alembic_config()
        with engine.begin() as connection:
            config.attributes["connection"] = connection
            command.downgrade(config, "0013")
        assert version() is DatabaseVersion.OLDER

        for change, expected in (
            ("UPDATE alembic_version SET version_num = '9999'", DatabaseVersion.NEWER),
            ("INSERT INTO alembic_version VALUES ('0013')", DatabaseVersion.NONE),
            ("DELETE FROM alembic_version", DatabaseVersion.NONE),
            ("DROP TABLE alembic_version", DatabaseVersion.NONE),
        ):
            with engine.begin() as connection:
                connection.exec_driver_sql(change)
            assert version() is expected
    finally:
        engine.dispose()

    UserDirectory(settings).close()
    accounts = load_server_key(settings).for_accounts()
    path = settings.install_db_path
    assert database_version(path, accounts, INSTALL_MIGRATIONS) is DatabaseVersion.CURRENT
    assert database_version(path, accounts, MIGRATIONS) is DatabaseVersion.NEWER
    with pytest.raises(DamagedDatabase):
        database_version(path, key, INSTALL_MIGRATIONS)
