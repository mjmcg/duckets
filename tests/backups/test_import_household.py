"""Bring a Household export into another install. Every hostile file here is a good one, changed."""

import errno
import hashlib
import io
import logging
import os
import shutil
import sqlite3
import stat
import time
import zipfile
from contextlib import closing, suppress
from decimal import InvalidOperation
from pathlib import Path
from types import SimpleNamespace

import pytest
from alembic import command
from sqlcipher3 import dbapi2 as sqlcipher

from duckets.auth.directory import UserDirectory
from duckets.backups import importing
from duckets.backups.full import BackupFailed
from duckets.backups.household import copy_rows, make_household_export
from duckets.backups.importing import ImportRefused, import_household, needs_passphrase
from duckets.db.engine import (
    alembic_config,
    connect_encrypted,
    connect_passphrase,
    engine_on,
    migrate,
)
from duckets.dev.demo import DEMO_TODAY
from duckets.households.registry import HouseholdRegistry
from duckets.households.store import HouseholdList
from duckets.services.standing import where_you_stand
from duckets.settings import Settings
from tests.backups import test_household_backup as scene
from tests.backups.test_household_backup import BOTH, PASSPHRASE, _stored
from tests.backups.test_restore_household import (
    EDITOR,
    EDITOR_EMAIL,
    SECOND_NAME,
    _can_open,
    _join,
    _links,
)
from tests.conftest import write_key_file

NAME = "Marmoset Family"
ODD_PASSPHRASE = "  it's a 'made up' phrase e\u0301 "
FAILS = "abs(-9223372036854775808)"  # SQLite can't work it out, so it fails whenever it's run.
made_once, large_once, large = scene.made_once, scene.large_once, scene.large


@pytest.fixture(scope="module")
def taken_out(made_once):
    """The full household as a Household export, plain and encrypted, and what's in it."""
    settings, id_ = made_once
    with closing(HouseholdRegistry(settings)) as registry:
        files = {
            phrase: make_household_export(registry, id_, phrase)
            for phrase in (None, PASSPHRASE, ODD_PASSPHRASE)
        }
        with closing(scene._source(registry, id_)) as source:
            rows = _stored(source)
        with registry.open(id_).factory() as session:
            standing = where_you_stand(session, DEMO_TODAY)
    assert standing.net_worth != 0
    return SimpleNamespace(files=files, rows=rows, standing=standing)


@pytest.fixture(scope="module")
def there_once(tmp_path_factory):
    """Another install, with its own key, an Admin, and a household with an Editor."""
    root = tmp_path_factory.mktemp("there")
    settings = Settings(data_dir=root / "data", key_file=write_key_file(root / "server.key"))
    with (
        closing(HouseholdRegistry(settings)) as registry,
        closing(UserDirectory(settings)) as directory,
    ):
        there = SimpleNamespace(
            settings=settings,
            registry=registry,
            directory=directory,
            admin=directory.create_user("admin@example.test", "Admin"),
            first=registry.create(SECOND_NAME),
        )
        there.editor = _join(there, EDITOR_EMAIL, EDITOR)
    return there


@pytest.fixture
def there(there_once, tmp_path):
    settings = Settings(data_dir=tmp_path / "there", key_file=there_once.settings.key_file)
    shutil.copytree(there_once.settings.data_dir, settings.data_dir)
    with (
        closing(HouseholdRegistry(settings)) as registry,
        closing(UserDirectory(settings)) as directory,
    ):
        running = {"settings": settings, "registry": registry, "directory": directory}
        yield SimpleNamespace(**{**vars(there_once), **running})


def _ask(there, id_, query):
    with closing(scene._source(there.registry, id_)) as connection, connection:
        return connection.execute(query).fetchall()


def _files(there):
    """Every file in the data folder, and the households that are listed."""
    folder = there.settings.data_dir
    files = {path: path.read_bytes() for path in folder.rglob("*") if path.is_file()}
    return files, there.registry.households()


def _is_whole(there, made, taken_out):
    with closing(scene._source(there.registry, made.id)) as household:
        assert _stored(household) == {
            **taken_out.rows,
            "household": [(1, made.name, *row[2:]) for row in taken_out.rows["household"]],
        }
    with there.registry.open(made.id).factory() as session:
        assert where_you_stand(session, DEMO_TODAY) == taken_out.standing
    return True


LOGGED = "SELECT action, actor_kind, detail FROM security_event"


@BOTH
def test_a_large_household_in_time(passphrase, large, there):
    data = make_household_export(large.registry, large.id, passphrase)
    started = time.monotonic()

    made = import_household(there.registry, data, name="New household", passphrase=passphrase)

    assert time.monotonic() - started < 30
    for table, count in (("activity", 16_000), ("price", 150_004)):
        assert _ask(there, made.id, f"SELECT count(*) FROM {table}") == [(count,)]


# There and back


@BOTH
def test_a_household_comes_back_whole(passphrase, taken_out, there, caplog):
    caplog.set_level(logging.DEBUG)
    data = taken_out.files[passphrase]
    assert needs_passphrase(data) is (passphrase is not None)

    made = import_household(there.registry, data, passphrase=passphrase)

    assert made.name == NAME
    assert made in there.registry.households()
    assert _is_whole(there, made, taken_out)
    assert _ask(there, made.id, "SELECT uid FROM household") == [(made.id,)]
    detail = "not_encrypted" if passphrase is None else "encrypted"
    assert _ask(there, made.id, LOGGED) == [("household_imported", "maintenance", detail)]
    assert _can_open(there, there.admin, made.id)
    assert not _can_open(there, there.editor, made.id)
    assert _links(there, made.id) == set()
    assert list(there.settings.work_dir.iterdir()) == []
    for private in (NAME, PASSPHRASE, str(there.settings.data_dir), made.id):
        assert private not in caplog.text


@BOTH
def test_nothing_plain_is_on_the_disk_meanwhile(passphrase, taken_out, there, monkeypatch):
    """The working folder is gone afterward, so this looks just before it goes."""
    real, found = importing.check_database, {}

    def look(*args):
        for file in there.settings.work_dir.rglob("*.sqlite3"):
            found[file.name] = (file.read_bytes(), stat.S_IMODE(file.stat().st_mode))
        real(*args)

    monkeypatch.setattr(importing, "check_database", look)

    import_household(there.registry, taken_out.files[passphrase], passphrase=passphrase)

    given = set() if passphrase is None else {"given.sqlite3"}
    assert set(found) == {"prepared.sqlite3", *given}
    for data, mode in found.values():
        assert needs_passphrase(data) and NAME.encode() not in data
        assert os.name == "nt" or mode == 0o600


@pytest.mark.parametrize("kind", ["zip", "damaged-plain", "wrong-passphrase"])
def test_a_file_that_does_not_open_is_never_on_the_disk(kind, taken_out, there, monkeypatch):
    """The working folder is emptied either way, so this looks just before that."""
    passphrase = PASSPHRASE
    if kind == "zip":
        made = io.BytesIO()
        with zipfile.ZipFile(made, "w") as archive:
            archive.writestr("accounts.csv", NAME * 1000)
        data = made.getvalue()
    elif kind == "damaged-plain":
        data = b"\xff" * 16 + taken_out.files[None][16:]
    else:
        data, passphrase = taken_out.files[PASSPHRASE], f"{PASSPHRASE} "
    real, found = shutil.rmtree, {}

    def look(folder, **kwargs):
        found.update({file.name: file.read_bytes() for file in folder.iterdir()})
        real(folder, **kwargs)

    monkeypatch.setattr(importing.shutil, "rmtree", look)

    _refused(there, "wrong_passphrase", data, passphrase=passphrase)

    assert found == {"prepared.sqlite3": b""}


def test_a_passphrase_for_a_plain_file_is_ignored(taken_out, there):
    made = import_household(there.registry, taken_out.files[None], passphrase=PASSPHRASE)

    assert _ask(there, made.id, LOGGED) == [("household_imported", "maintenance", "not_encrypted")]


def test_importing_twice_makes_two(taken_out, there):
    first = import_household(there.registry, taken_out.files[None])
    second = import_household(there.registry, taken_out.files[None], name="Third household")

    assert first.id != second.id
    assert second.name == "Third household"
    assert [entry.name for entry in there.registry.households()] == [
        SECOND_NAME,
        NAME,
        "Third household",
    ]
    assert _is_whole(there, first, taken_out)
    assert _is_whole(there, second, taken_out)


@BOTH
def test_the_other_households_are_untouched(passphrase, taken_out, there):
    before, listed = _files(there)
    before.pop(there.settings.list_path)

    made = import_household(there.registry, taken_out.files[passphrase], passphrase=passphrase)

    after, listed_after = _files(there)
    after.pop(there.settings.list_path)
    assert after.pop(there.settings.households_dir / f"{made.id}.sqlite3")
    assert after == before
    assert listed_after == [*listed, made]
    assert _can_open(there, there.editor)


def test_the_new_id_is_never_one_that_is_there(taken_out, there, monkeypatch):
    """Or the import would replace that household."""
    left = there.settings.households_dir / f"{'a' * 16}.sqlite3"
    left.write_bytes(b"left by a failed delete")
    before = _files(there)[0]
    ids = iter([there.first, "a" * 16, "b" * 16])
    monkeypatch.setattr(importing.secrets, "token_hex", lambda _size: next(ids))

    made = import_household(there.registry, taken_out.files[None])

    assert made.id == "b" * 16
    after = _files(there)[0]
    for path in (left, there.settings.households_dir / f"{there.first}.sqlite3"):
        assert after[path] == before[path]


def _at_version(version, rows_of=None):
    """A plain file made by an older Duckets, empty or with another file's rows."""
    with (
        closing(sqlite3.connect(":memory:", isolation_level=None)) as source,
        closing(sqlite3.connect(":memory:", isolation_level=None)) as older,
    ):
        migrate(engine_on(older), version)
        if rows_of is not None:
            source.deserialize(rows_of)
            source.execute("BEGIN")
            copy_rows(source, older)
        return older.serialize()


def test_an_older_file_is_brought_up_to_date(taken_out, there):
    older = _at_version("0013", taken_out.files[None])

    made = import_household(there.registry, older)

    assert _is_whole(there, made, taken_out)
    versions = _ask(there, made.id, "SELECT version_num FROM alembic_version")
    assert versions == _ask(there, there.first, "SELECT version_num FROM alembic_version")
    assert versions != [("0013",)]


def test_an_older_file_with_fewer_columns(taken_out, there):
    """0013 added columns to two tables, so this file must be compared with its own version."""
    older = _at_version("0012", taken_out.files[None])

    made = import_household(there.registry, older)

    with there.registry.open(made.id).factory() as session:
        assert where_you_stand(session, DEMO_TODAY).net_worth == taken_out.standing.net_worth


# Good files that look different


def _went_back(data):
    """The same file after an update was undone and done again: its rules are in another order."""
    with (
        closing(sqlite3.connect(":memory:", isolation_level=None)) as source,
        closing(sqlite3.connect(":memory:", isolation_level=None)) as other,
    ):
        engine = engine_on(other)
        migrate(engine)
        config = alembic_config()
        with engine.begin() as connection:
            config.attributes["connection"] = connection
            command.downgrade(config, "0012")
        migrate(engine)
        source.deserialize(data)
        query = "SELECT sql FROM sqlite_master WHERE name = 'account'"
        assert source.execute(query).fetchone() != other.execute(query).fetchone()
        source.execute("BEGIN")
        copy_rows(source, other)
        return other.serialize()


def _changed(data, passphrase, statements, folder):
    """Change a file as another tool could."""
    with closing(scene._opened(data, passphrase, folder)) as connection:
        connection.isolation_level = None
        for statement in statements:
            connection.execute(statement)
    return (folder / "made.sqlite3").read_bytes()


@pytest.mark.parametrize("difference", ["order-of-rules", "looked-at-by-a-tool"])
def test_a_good_file_that_looks_different(difference, taken_out, there, tmp_path):
    data = taken_out.files[None]
    if difference == "order-of-rules":
        data = _went_back(data)
    else:  # Its notes on the indexes are tables named `sqlite_...`.
        data = _changed(data, None, ["ANALYZE", "VACUUM"], tmp_path)

    made = import_household(there.registry, data)

    assert _is_whole(there, made, taken_out)


def test_an_odd_passphrase_opens_its_file(taken_out, there):
    data = taken_out.files[ODD_PASSPHRASE]

    made = import_household(there.registry, data, passphrase=ODD_PASSPHRASE)

    assert _is_whole(there, made, taken_out)


@pytest.mark.parametrize("size", [32, 48], ids=["key", "key-and-salt"])
def test_a_passphrase_that_sqlcipher_takes_as_a_key(size, taken_out, there, tmp_path):
    """SQLCipher doesn't stretch one that's written like this, so neither may the first check."""
    passphrase, file = f"x'{'0F' * size}'", tmp_path / "made.sqlite3"
    with (
        closing(sqlite3.connect(":memory:", isolation_level=None)) as source,
        closing(connect_passphrase(str(file), passphrase)) as target,
    ):
        source.deserialize(taken_out.files[None])
        source.execute("BEGIN")
        migrate(engine_on(target))
        copy_rows(source, target)

    made = import_household(there.registry, file.read_bytes(), passphrase=passphrase)

    assert _is_whole(there, made, taken_out)


# Hostile files


def _refused(there, code, data, **kwargs):
    """It's refused with this code and nothing else, and the data folder is as it was."""
    before = _files(there)
    with pytest.raises(ImportRefused) as raised:
        import_household(there.registry, data, **kwargs)
    assert raised.value.code == code
    assert raised.value.args == (code,)
    assert raised.value.__cause__ is raised.value.__context__ is None
    assert _files(there) == before
    assert list(there.settings.work_dir.glob("*")) == []


def _schema(name, sql):
    """Change how a table or an index says it was made, and nothing else."""
    return ["PRAGMA writable_schema = ON", f"UPDATE sqlite_master SET {sql} WHERE name = '{name}'"]


RULES_OFF = "PRAGMA ignore_check_constraints = ON"
NO_VERSION = "DROP TABLE alembic_version"
COMPUTED = "CREATE TABLE planted (id INTEGER PRIMARY KEY, name TEXT NOT NULL AS ('Quokka'))"
AS_SQLITES = (
    "name = 'sqlite_planted', tbl_name = 'sqlite_planted', "
    "sql = replace(sql, 'planted', 'sqlite_planted')"
)
HOSTILE = {
    "trigger": ["CREATE TRIGGER planted AFTER INSERT ON tag BEGIN DELETE FROM tag; END"],
    "view": ["CREATE VIEW planted AS SELECT 1"],
    "view-with-a-tables-name": [
        "DROP TABLE tag",
        "CREATE VIEW tag AS SELECT 1 AS id, 'Quokka' AS name",
    ],
    "extra-table": ["CREATE TABLE planted (id INTEGER PRIMARY KEY)"],
    "extra-index": ["CREATE INDEX planted ON tag (name)"],
    "missing-table": ["DROP TABLE key_date"],
    "missing-index": ["DROP INDEX uq_holding_snapshot_key"],
    "extra-column": ["ALTER TABLE tag ADD COLUMN planted TEXT"],
    "renamed-column": ["ALTER TABLE key_date RENAME COLUMN label TO planted"],
    "virtual-table": ["DROP TABLE tag", "CREATE VIRTUAL TABLE tag USING fts5(id, name)"],
    "generated-column": [
        "CREATE TABLE planted (id INTEGER PRIMARY KEY, name TEXT AS ('Quokka'))",
        "INSERT INTO planted (id) SELECT id FROM tag",
        "DROP TABLE tag",
        "ALTER TABLE planted RENAME TO tag",
    ],
    # A name that's SQLite's own doesn't get past the checks. SQLite reads the type in any case.
    "generated-column-in-a-table-of-sqlites": [COMPUTED, *_schema("planted", AS_SQLITES)],
    "the-same-in-capitals": [COMPUTED, *_schema("planted", f"{AS_SQLITES}, type = 'TABLE'")],
    "view-with-a-name-of-sqlites": [
        "CREATE VIEW planted AS SELECT 1",
        *_schema("planted", AS_SQLITES),
    ],
    "second-household": [RULES_OFF, "INSERT INTO household (id, name) VALUES (2, 'Example')"],
    "points-at-nothing": ["INSERT INTO activity_tag VALUES (999999, 999999, 'quicken')"],
    "forbidden-value": [RULES_OFF, "UPDATE account SET kind = 'planted'"],
    "not-text": ["UPDATE tag SET name = CAST(x'ff41' AS TEXT)"],
    "unknown-time-zone": ["UPDATE household SET time_zone = 'Nowhere/Planted'"],
    "not-a-number": ["UPDATE household SET concentration_threshold = 'planted'"],
    "no-version": ["DELETE FROM alembic_version"],
    "no-version-table": [NO_VERSION],
    "two-versions": ["INSERT INTO alembic_version VALUES ('0013')"],
    # These say 9999, so they'd be called newer if Duckets read them.
    "version-in-a-view": [NO_VERSION, "CREATE VIEW alembic_version AS SELECT '9999' version_num"],
    "version-in-a-virtual-table": [
        NO_VERSION,
        "CREATE VIRTUAL TABLE alembic_version USING fts5(version_num)",
        "INSERT INTO alembic_version VALUES ('9999')",
    ],
    "version-generated": [
        NO_VERSION,
        "CREATE TABLE alembic_version (planted TEXT, version_num TEXT AS ('9999'))",
        "INSERT INTO alembic_version VALUES ('planted')",
    ],
}


@BOTH
@pytest.mark.parametrize("change", HOSTILE)
def test_a_hostile_file_is_refused(change, passphrase, taken_out, there, tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    data = _changed(taken_out.files[passphrase], passphrase, HOSTILE[change], tmp_path)

    _refused(there, "unreadable", data, passphrase=passphrase)

    for private in ("planted", NAME, str(there.settings.data_dir)):
        assert private not in caplog.text


@BOTH
def test_a_newer_file_is_refused(passphrase, taken_out, there, tmp_path):
    newer = ["UPDATE alembic_version SET version_num = '9999'"]
    data = _changed(taken_out.files[passphrase], passphrase, newer, tmp_path)

    _refused(there, "newer", data, passphrase=passphrase)


def test_an_older_file_that_cannot_be_updated(there, tmp_path):
    """The update itself finds the second household, and says so with a plain RuntimeError."""
    second = ["INSERT INTO household (id, name) VALUES (2, 'Example')"]

    _refused(there, "unreadable", _changed(_at_version("0008"), None, second, tmp_path))


def test_damage_in_a_plain_file(taken_out, there):
    data = taken_out.files[None]

    for damaged in (b"", data[:100], data[: len(data) // 2]):
        _refused(there, "unreadable", damaged)
    page = bytearray(data)
    middle = len(data) // scene.PAGE // 2 * scene.PAGE
    page[middle : middle + scene.PAGE] = b"\xff" * scene.PAGE
    _refused(there, "unreadable", bytes(page))


def _flipped(data, page):
    damaged = bytearray(data)
    damaged[page * scene.PAGE + 2000] ^= 1
    return bytes(damaged)


def _missed_by_sqlite(data, path):
    """A page whose damage SQLite's own check doesn't find."""
    # SQLCipher's own way from a passphrase to a key. With the key, opening it is quick.
    key = hashlib.pbkdf2_hmac("sha512", PASSPHRASE.encode(), data[:16], 256_000, 32)
    for page in range(1, len(data) // scene.PAGE):
        path.write_bytes(_flipped(data, page))
        with closing(connect_encrypted(str(path), key)) as connection, suppress(sqlcipher.Error):
            if connection.execute("PRAGMA quick_check").fetchall() == [("ok",)]:
                return page
    raise AssertionError("It found them all.")


def test_damage_in_an_encrypted_file(taken_out, there, tmp_path):
    unused = [  # It leaves pages that are in the file, and in no table.
        "CREATE TABLE planted (words TEXT)",
        "INSERT INTO planted VALUES (replace(hex(zeroblob(9000)), '0', 'q'))",
        "DROP TABLE planted",
    ]
    data = _changed(taken_out.files[PASSPHRASE], PASSPHRASE, unused, tmp_path)
    missed = _missed_by_sqlite(data, tmp_path / "damaged.sqlite3")

    def flipped(page):
        return _flipped(data, page)

    pages = len(data) // scene.PAGE
    for page in (1, missed, pages // 2, pages - 1):
        _refused(there, "unreadable", flipped(page), passphrase=PASSPHRASE)
    # Its first page is read first, and says how long the file should be.
    for damaged in (flipped(0), data[: len(data) // 2], data[:100]):
        _refused(there, "wrong_passphrase", damaged, passphrase=PASSPHRASE)
    _refused(there, "unreadable", b"", passphrase=PASSPHRASE)


@pytest.mark.parametrize(
    "passphrase",
    ["", "Old-uncommon-secret-57391!", f"{PASSPHRASE} ", f"{PASSPHRASE}\0", f"{PASSPHRASE}\udcff"],
    ids=["empty", "another", "a-space-more", "nul", "not-text"],
)
def test_the_wrong_passphrase(passphrase, taken_out, there):
    _refused(there, "wrong_passphrase", taken_out.files[PASSPHRASE], passphrase=passphrase)


def test_no_passphrase(taken_out, there):
    _refused(there, "passphrase_needed", taken_out.files[PASSPHRASE])


def test_a_zip_is_not_a_household_export(there):
    made = io.BytesIO()
    with zipfile.ZipFile(made, "w") as archive:
        archive.writestr("manifest.json", "{}")

    _refused(there, "passphrase_needed", made.getvalue())
    _refused(there, "wrong_passphrase", made.getvalue(), passphrase=PASSPHRASE)


def test_a_file_that_is_too_large(taken_out, there, monkeypatch):
    data = taken_out.files[None]
    assert importing.MAX_IMPORT_BYTES == 200_000_000
    monkeypatch.setattr(importing, "MAX_IMPORT_BYTES", len(data) - 1)
    _refused(there, "too_large", data)

    monkeypatch.setattr(importing, "MAX_IMPORT_BYTES", len(data))
    assert import_household(there.registry, data).name == NAME


@pytest.mark.parametrize(
    ("inside", "asked", "code"),
    [
        (SECOND_NAME.upper(), None, "name_taken"),
        (NAME, SECOND_NAME, "name_taken"),
        (f"{NAME}\u202e", None, "name_invalid"),
        (" ", None, "name_invalid"),
        (NAME, "", "name_invalid"),
        (NAME, "x" * 101, "name_invalid"),
    ],
)
def test_a_name_that_cannot_be_used(inside, asked, code, taken_out, there, tmp_path):
    named = [f"UPDATE household SET name = '{inside}'"]
    data = _changed(taken_out.files[None], None, named, tmp_path)

    _refused(there, code, data, name=asked)

    assert import_household(there.registry, data, name="Example").name == "Example"


@pytest.mark.parametrize("source", ["file", "update"])
def test_what_stays_is_cleared(source, taken_out, there, tmp_path, monkeypatch):
    """Whoever made the file can't get in, and no key or path comes from it or from an update."""
    statements = [
        "UPDATE household SET uid = 'f00df00df00df00d', quicken_path = '/private/synthetic', "
        "finnhub_api_key = 'synthetic-price-key'",
        f"INSERT INTO membership VALUES ('{there.editor}', 'editor', NULL, '2026-12-20')",
        f"INSERT INTO invite VALUES ('{'2' * 16}', '{'3' * 64}', 'new@example.test', 'editor', "
        f"NULL, '{'4' * 16}', '2999-01-01', NULL)",
        "INSERT INTO security_event (at, actor_kind, action) "
        "VALUES ('2026-12-20', 'maintenance', 'planted')",
    ]
    data = taken_out.files[None]
    if source == "file":
        data = _changed(data, None, statements, tmp_path)
    else:
        real = importing.migrate

        def fill(engine, *version):
            real(engine, *version)
            if not version:
                with engine.begin() as connection:
                    for statement in statements:
                        connection.exec_driver_sql(statement)

        monkeypatch.setattr(importing, "migrate", fill)

    made = import_household(there.registry, data)

    query = "SELECT uid, quicken_path, finnhub_api_key FROM household"
    assert _ask(there, made.id, query) == [(made.id, None, None)]
    for table in ("membership", "invite"):
        assert _ask(there, made.id, f"SELECT * FROM {table}") == []
    assert _ask(there, made.id, LOGGED) == [("household_imported", "maintenance", "not_encrypted")]
    assert not _can_open(there, there.editor, made.id)


@BOTH
def test_nothing_in_the_file_is_run(passphrase, taken_out, there, tmp_path):
    planted = [
        *_schema("tag", f"sql = substr(sql, 1, length(sql) - 1) || ', CHECK ({FAILS} = 1))'"),
        *_schema("uq_holding_snapshot_key", f"sql = replace(sql, 'date', '{FAILS}')"),
    ]
    data = _changed(taken_out.files[passphrase], passphrase, planted, tmp_path)
    with (
        closing(scene._opened(data, passphrase, tmp_path)) as connection,
        pytest.raises((sqlite3.OperationalError, sqlcipher.OperationalError)),
    ):
        connection.execute("PRAGMA quick_check").fetchall()  # It's there, and it would run.

    made = import_household(there.registry, data, passphrase=passphrase)

    assert _is_whole(there, made, taken_out)


@BOTH
def test_the_files_own_rules_are_off(passphrase, taken_out, there, monkeypatch):
    """An encrypted file is opened read-only, where SQLite skips them anyway: nothing else tells."""
    real, read_back = importing._begin_reading, []

    def begin_then_ask(source):
        real(source)
        read_back.extend(source.execute("PRAGMA ignore_check_constraints").fetchall())

    monkeypatch.setattr(importing, "_begin_reading", begin_then_ask)

    import_household(there.registry, taken_out.files[passphrase], passphrase=passphrase)

    assert read_back == [(1,)]


# Failing


def _fail(monkeypatch, target, name, error, call=1):
    """Make one step of an import fail, the first or a later time it's run."""
    real, calls = getattr(target, name), []

    def run(*args, **kwargs):
        calls.append(name)
        if len(calls) == call:
            raise error
        return real(*args, **kwargs)

    monkeypatch.setattr(target, name, run)
    return calls


def _failed(there, error, code, data):
    """It fails with this code and nothing else, and the data folder is as it was."""
    before = _files(there)
    with pytest.raises(error) as raised:
        import_household(there.registry, data, passphrase=PASSPHRASE)
    assert raised.value.code == code
    assert raised.value.args == (code,)
    assert raised.value.__cause__ is raised.value.__context__ is None
    assert _files(there) == before
    assert list(there.settings.work_dir.glob("*")) == []


FULL = OSError(errno.ENOSPC, "synthetic", "/private/synthetic")
OTHER = RuntimeError("synthetic")


@pytest.mark.parametrize("error", [FULL, OTHER], ids=["full", "other"])
@pytest.mark.parametrize(
    ("step", "call"),
    [
        ("_new_work_folder", 1),
        ("write_bytes", 1),  # The file that was given, for SQLCipher to open.
        ("migrate", 1),
        ("copy_rows", 1),
        ("migrate", 2),
        ("record_household", 1),
        ("check_database", 1),
        ("replace_file", 1),
        ("open", 1),
        ("add", 1),  # To the list. Only a log line says so, and then it can't be opened.
    ],
)
def test_a_failure_at_each_step_leaves_nothing(step, call, error, taken_out, there, monkeypatch):
    targets = {
        "write_bytes": Path,
        "replace_file": there.registry,
        "open": there.registry,
        "add": HouseholdList,
    }
    calls = _fail(monkeypatch, targets.get(step, importing), step, error, call)
    data = taken_out.files[PASSPHRASE]

    if error is FULL and step != "add":
        _failed(there, BackupFailed, "no_space", data)
    elif step in ("replace_file", "open", "add"):
        _failed(there, BackupFailed, "copy_failed", data)
    else:
        _failed(there, ImportRefused, "unreadable", data)

    assert len(calls) == call
    made = import_household(there.registry, data, passphrase=PASSPHRASE)
    assert _is_whole(there, made, taken_out)


@pytest.mark.parametrize(
    "error",
    [
        sqlite3.DatabaseError("synthetic"),
        sqlcipher.DatabaseError("synthetic"),
        scene._around(sqlite3.DatabaseError("synthetic")),
        scene._around(sqlcipher.DatabaseError("synthetic")),
        InvalidOperation("synthetic"),
        TypeError("synthetic"),
    ],
    ids=lambda error: type(getattr(error, "orig", error)).__module__ + type(error).__name__,
)
def test_every_kind_of_error_is_unreadable(error, taken_out, there, monkeypatch):
    _fail(monkeypatch, importing, "migrate", error, 2)

    _failed(there, ImportRefused, "unreadable", taken_out.files[PASSPHRASE])


@pytest.mark.parametrize("when", ["making-it", "filling-it"])
def test_the_disk_fills_up(when, taken_out, there, tmp_path, monkeypatch):
    """A file that may not grow gets SQLite's own error for a full disk."""
    real_connect, real_copy = importing._connect, importing.copy_rows

    def small(*args):
        connection = real_connect(*args)
        connection.execute("PRAGMA max_page_count = 20")
        return connection

    def fill(source, target):
        target.execute("PRAGMA max_page_count = 1")  # No more than it has now.
        real_copy(source, target)

    if when == "making-it":
        monkeypatch.setattr(importing, "_connect", small)
    else:
        monkeypatch.setattr(importing, "copy_rows", fill)
    long = ["UPDATE activity SET memo = hex(zeroblob(500000))"]

    data = _changed(taken_out.files[PASSPHRASE], PASSPHRASE, long, tmp_path)
    _failed(there, BackupFailed, "no_space", data)


def test_stopping_it_leaves_nothing(taken_out, there, monkeypatch):
    before = _files(there)
    _fail(monkeypatch, there.registry, "open", KeyboardInterrupt())

    with pytest.raises(KeyboardInterrupt):
        import_household(there.registry, taken_out.files[None])

    assert _files(there) == before
    assert list(there.settings.work_dir.glob("*")) == []


def test_a_name_taken_during_the_import(taken_out, there, monkeypatch):
    real, created = importing.check_database, []

    def check_then_create(*args):  # The last thing before it's put in place.
        real(*args)
        created.append(there.registry.create(NAME.upper()))

    monkeypatch.setattr(importing, "check_database", check_then_create)

    with pytest.raises(ImportRefused) as raised:
        import_household(there.registry, taken_out.files[None])

    assert raised.value.code == "name_taken"
    assert raised.value.__cause__ is raised.value.__context__ is None
    assert there.registry.ids() == [there.first, *created]
    assert {path.stem for path in there.settings.households_dir.iterdir()} == {
        there.first,
        *created,
    }
    assert list(there.settings.work_dir.iterdir()) == []
    assert _ask(there, created[0], "SELECT name FROM household") == [(NAME.upper(),)]
