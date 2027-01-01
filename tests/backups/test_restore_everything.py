"""Put everything back into a new data folder, from a backup and the server key."""

import errno
import logging
import os
import shutil
import zipfile
from contextlib import closing, contextmanager, nullcontext
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from duckets.app import create_app
from duckets.auth.directory import UserDirectory, email_key
from duckets.backups import restore
from duckets.backups.archive import (
    ACCOUNTS,
    Why,
    extract,
    list_backups,
    read_backup,
    write_archive,
)
from duckets.backups.full import BackupFailed, make_full_backup, write_full_backup
from duckets.backups.restore import (
    RestoredInstall,
    RestoreRefused,
    restore_everything,
    restore_household,
)
from duckets.backups.state import remember_folder, save_bad
from duckets.cli import _close_unserved_app
from duckets.db.engine import connect_encrypted
from duckets.dev.demo import seed_demo
from duckets.households.registry import HouseholdRegistry
from duckets.households.settings import set_finnhub_api_key, set_quicken_path
from duckets.households.store import HouseholdList, valid_listed_name, valid_name
from duckets.jobs import JobKind, JobStore
from duckets.keys import load_server_key
from duckets.models.household import Household
from duckets.settings import Settings
from tests.api.test_security_log_api import (
    ADMIN_EMAIL,
    PASSWORD,
    _add_passkey,
    _admin_invite,
    _browser,
    _code,
    _need_code,
    _person,
    _reset_path,
    _turn_on_code,
    _use_passkey,
)
from tests.backups.test_update import VERSION, ask, ask_backup, file_and_key, make_older
from tests.conftest import write_key_file

MADE_AT = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
STAMP = "20260102T030405Z"
FIRST_NAME, SECOND_NAME = "Example household", "Second household"
EDITOR_EMAIL, VIEWER_EMAIL = "invited@example.test", "viewer@example.test"
NEW_EMAIL = "new@example.test"
MARKS = {"duckets-full-20250101T000000Z-daily.zip": "damaged"}


@pytest.fixture(scope="module")
def made(tmp_path_factory):
    """An install that people used through its API, and its backup. Tests only read it.

    The Editor is in the first household, the Viewer in the second.
    """
    root = tmp_path_factory.mktemp("install")
    settings = Settings(
        data_dir=root / "data",
        key_file=write_key_file(root / "server.key"),
        backup_dir=root / "nas",
        prices_enabled=False,
    )
    settings.backup_dir.mkdir()

    def fill(session):
        seed_demo(session)
        set_finnhub_api_key(session, "made-up-price-key")
        set_quicken_path(session, root / "Absent.quicken")

    with _running(settings) as app:
        registry, directory = app.state.households, app.state.directory
        admin = _person(app, password=PASSWORD)
        secret, finish = _turn_on_code(admin)
        assert finish().status_code == 204
        first = registry.create(FIRST_NAME, fill)
        second = registry.create(SECOND_NAME)
        editor = _join(app, admin, first, EDITOR_EMAIL, "editor")
        authenticator, add_passkey = _add_passkey(editor)
        assert add_passkey().status_code == 201
        viewer = _join(app, admin, second, VIEWER_EMAIL, "viewer")
        viewer.user_id = directory.find(VIEWER_EMAIL).id

        # What had ended, or wasn't finished, when the backup was made.
        _turn_on_code(editor)
        links = {
            "reset": _reset_path(admin, viewer),
            "admin invite": f"/api/auth{_admin_invite(admin, NEW_EMAIL)['link']}",
            "household invite": _invite(admin, first, NEW_EMAIL, "editor"),
        }
        for link in links.values():
            assert _browser(app).get(link).status_code == 200
        assert viewer.get("/api/auth/me").status_code == 200
        JobStore(directory).started(JobKind.BACKUP, "", MADE_AT, retry=False)
        directory.add_household(viewer.user_id, "a" * 16)  # Left from one that's gone.
        with directory.transaction() as connection:
            connection.exec_driver_sql("UPDATE backup_state SET keep_daily = 14, keep_weekly = 5")
            connection.exec_driver_sql(
                "UPDATE user SET wrong_tries = 3 WHERE email = ?", (email_key(EDITOR_EMAIL),)
            )
            remember_folder(connection, settings.backup_dir)
            save_bad(connection, MARKS)

        with registry.maintaining():
            backup = make_full_backup(registry, directory, Why.HAND, now=MADE_AT)
    assert backup.manifest.problems == {}
    return SimpleNamespace(
        settings=settings,
        backup=backup,
        first=first,
        second=second,
        secret=secret,
        authenticator=authenticator,
        viewer=viewer.user_id,
        editor=ask(settings, ACCOUNTS, f"SELECT id FROM user WHERE email = '{EDITOR_EMAIL}'")[0][0],
        cookie=viewer.cookies["duckets_session"],
        links=links,
        tables={id_: _tables(settings, id_) for id_ in (ACCOUNTS, first, second)},
    )


@pytest.fixture
def new(made, tmp_path):
    """A new computer: no data yet, but the same server key and backups."""
    return Settings(
        data_dir=tmp_path / "data",
        key_file=made.settings.key_file,
        backup_dir=made.settings.backup_dir,
        prices_enabled=False,
    )


@contextmanager
def _running(settings):
    app = create_app(settings, web_dist=settings.data_dir.parent / "dist")
    try:
        yield app
    finally:
        _close_unserved_app(app)


def _invite(admin, household_id, email, role):
    path = f"/api/households/{household_id}/access/invites"
    return f"/api/auth{admin.post(path, json={'email': email, 'role': role}).json()['link']}"


def _join(app, admin, household_id, email, role):
    """Invite someone, and have them accept. They stay signed in."""
    browser = _browser(app)
    link = _invite(admin, household_id, email, role)
    answer = browser.post(link, json={"display_name": "Test Person", "password": PASSWORD})
    assert answer.status_code == 201
    return browser


def _tables(settings, id_):
    """Every row of every table in one file."""
    path, key = file_and_key(settings, id_)
    with closing(connect_encrypted(str(path), key)) as connection:
        names = connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
        return {
            name: connection.execute(f'SELECT * FROM "{name}" ORDER BY rowid').fetchall()
            for (name,) in names
        }


def _restore(settings, backup):
    with closing(HouseholdRegistry(settings)) as registry:
        return restore_everything(registry, backup)


def _refused(settings, backup):
    """The code a restore is refused with. It may leave its lock and working folder, no more."""
    before = _files(settings)
    with pytest.raises(RestoreRefused) as raised:
        _restore(settings, backup)
    assert raised.value.__cause__ is raised.value.__context__ is None
    assert _files(settings) == before
    return raised.value.code


def _files(settings):
    """Every file in the data folder but its lock, and what's in it."""
    return {
        path: path.read_bytes()
        for path in settings.data_dir.rglob("*")
        if path.is_file() and path.name != "duckets.lock"
    }


def _sql(statement):
    def change(path, key):
        with closing(connect_encrypted(str(path), key)) as connection, connection:
            connection.execute(statement)

    return change


def _damage(path, _key):
    """Change a byte of the last page: it opens, but it isn't sound."""
    data = bytearray(path.read_bytes())
    data[-2000] ^= 1
    path.write_bytes(data)


def _changed(made, folder, changes, problems=None, made_at=MADE_AT):
    """The same backup, if these files had been changed, or left out, before it was made."""
    folder.mkdir()
    problems = problems or {}
    files = {}
    for id_ in (ACCOUNTS, made.first, made.second):
        if id_ in problems:
            continue
        files[id_] = folder / id_
        extract(made.backup, id_, files[id_])
        if id_ in changes:
            changes[id_](files[id_], file_and_key(made.settings, id_)[1])
    manifest = replace(made.backup.manifest, made_at=made_at, problems=problems)
    return write_archive(folder, manifest, files)


def _households(client):
    return [household["name"] for household in client.get("/api/households").json()["households"]]


# The whole way round


def test_restore_everything(made, new):
    assert _restore(new, made.backup) == RestoredInstall(households=2, left_out=())

    for id_ in (made.first, made.second):
        before, after = dict(made.tables[id_]), _tables(new, id_)
        assert after.pop("security_event")[:-1] == before.pop("security_event")
        before.pop("invite"), after.pop("invite")
        assert after == before
        query = "SELECT action, detail FROM security_event ORDER BY id DESC LIMIT 1"
        assert ask(new, id_, query) == [("household_restored", STAMP)]
    query = "SELECT finnhub_api_key FROM household"
    assert ask(new, made.first, query) == [("made-up-price-key",)]
    with _running(new) as app:
        admin = _browser(app)
        body = {"ticket": _need_code(admin, ADMIN_EMAIL), "code": _code(made.secret, later=30)}
        assert admin.post("/api/auth/sign-in/code", json=body).status_code == 200
        assert _households(admin) == [FIRST_NAME, SECOND_NAME]

        editor, path = _browser(app), "/api/auth/passkey/sign-in"
        body = _use_passkey(editor, made.authenticator, path)
        assert editor.post(path, json=body).status_code == 200
        assert _households(editor) == [FIRST_NAME]

        viewer, body = _browser(app), {"email": VIEWER_EMAIL, "password": PASSWORD}
        assert viewer.post("/api/auth/sign-in", json=body).status_code == 200
        assert _households(viewer) == [SECOND_NAME]


def test_the_accounts_file_after(made, new):
    _restore(new, made.backup)

    before, after = made.tables[ACCOUNTS], _tables(new, ACCOUNTS)
    for table in ("user", "passkey", "totp_credential"):  # A lock by wrong tries is in `user`.
        assert after[table] == before[table] != []
    for table in ("session", "totp_pending", "job"):
        assert (before[table] != [], after[table]) == (True, [])
    assert after["security_event"][:-1] == before["security_event"]
    query = "SELECT actor_kind, action, detail FROM security_event ORDER BY id DESC LIMIT 1"
    assert ask(new, ACCOUNTS, query) == [("maintenance", "install_restored", STAMP)]
    links = {(made.editor, made.first), (made.viewer, made.second)}
    assert set(ask(new, ACCOUNTS, "SELECT user_id, household_id FROM user_household")) == links
    [(_id, keep_daily, keep_weekly, last_folder, bad)] = after["backup_state"]
    assert (keep_daily, keep_weekly, last_folder) == (14, 5, None)
    assert bad == before["backup_state"][0][-1] != "{}"


# What mustn't come back


def test_old_sign_ins_do_not_work(made, new):
    _restore(new, made.backup)

    with _running(new) as app:
        browser = _browser(app)
        browser.cookies.set("duckets_session", made.cookie)
        assert browser.get("/api/auth/me").status_code == 401
        for kind, link in made.links.items():
            body = {"password": PASSWORD}
            if kind != "reset":
                body["display_name"] = "Test Person"
            assert _browser(app).get(link).status_code == 404, kind
            assert _browser(app).post(link, json=body).status_code == 404, kind
    assert ask(new, made.first, "SELECT email_key FROM invite") == [(EDITOR_EMAIL,)]
    assert len(ask(new, ACCOUNTS, "SELECT id FROM user")) == 3


# Refusing


@pytest.mark.parametrize(
    "there",
    ["accounts", "empty-accounts", "accounts-journal", "list", "household", "household-journal"],
)
def test_restore_never_overwrites(there, made, new):
    new.households_dir.mkdir(parents=True)
    if there == "accounts":
        UserDirectory(new).close()
    elif there == "list":
        HouseholdList(new)._write([])
    else:
        file = {
            "empty-accounts": new.install_db_path,
            "accounts-journal": new.data_dir / "install.sqlite3-journal",
            "household": new.households_dir / f"{made.first}.sqlite3",
            "household-journal": new.households_dir / f"{made.first}.sqlite3-journal",
        }[there]
        file.write_bytes(b"" if there == "empty-accounts" else b"kept")
    assert len(_files(new)) == 1

    assert _refused(new, made.backup) == "not_empty"


def test_backups_and_working_files_may_be_there(made, new):
    for folder in (new.default_backup_folder, new.work_dir, new.households_dir):
        folder.mkdir(parents=True)
    kept = new.default_backup_folder / "kept"
    kept.write_bytes(b"kept")
    (new.work_dir / "left").write_bytes(b"left by a crash")

    assert _restore(new, made.backup).households == 2

    assert kept.read_bytes() == b"kept"
    assert os.listdir(new.work_dir) == []


def test_the_wrong_key(made, new, tmp_path):
    new.key_file = write_key_file(tmp_path / "other.key")

    assert _refused(new, made.backup) == "other_key"
    assert _files(new) == {}

    new.key_file = made.settings.key_file  # The folder is still empty, so this is all it takes.
    assert _restore(new, made.backup).households == 2


@pytest.mark.parametrize("problem", ["damaged", "missing", "page", "byte", "no-version"])
def test_a_damaged_accounts_file(problem, made, new, tmp_path):
    if problem in ("damaged", "missing"):
        backup = _changed(made, tmp_path / "crafted", {}, {ACCOUNTS: problem})
    elif problem == "page":
        backup = _changed(made, tmp_path / "crafted", {ACCOUNTS: _damage})
    elif problem == "no-version":
        change = _sql("DELETE FROM alembic_version")
        backup = _changed(made, tmp_path / "crafted", {ACCOUNTS: change})
    else:  # In the ZIP, whose checksum then doesn't match.
        backup = _changed(made, tmp_path / "crafted", {})
        with zipfile.ZipFile(backup.path) as written:
            start = written.getinfo("install.sqlite3").header_offset
        data = bytearray(backup.path.read_bytes())
        data[start + 200] ^= 1  # On its first page: with that changed, no key opens it.
        backup.path.write_bytes(data)

    assert _refused(new, backup) == "accounts_damaged"
    assert _files(new) == {}


@pytest.mark.parametrize("which", [ACCOUNTS, "second"])
def test_a_newer_backup(which, made, new, tmp_path):
    id_ = made.second if which == "second" else ACCOUNTS
    change = _sql("UPDATE alembic_version SET version_num = '9999'")
    backup = _changed(made, tmp_path / "crafted", {id_: change})

    assert _refused(new, backup) == "newer"
    assert _files(new) == {}


def test_a_backup_that_cannot_be_read(made, new, tmp_path):
    """It's read again: what was listed a while ago may be another file by now."""
    backup = _changed(made, tmp_path / "crafted", {})
    backup.path.write_bytes(b"half a backup")

    assert _refused(new, backup) == "unreadable"


def test_a_backup_in_the_working_folder_is_refused_and_kept(made, new):
    """A restore empties that folder first."""
    new.work_dir.mkdir(parents=True)
    path = new.work_dir / made.backup.name
    shutil.copyfile(made.backup.path, path)

    assert _refused(new, read_backup(path)) == "unreadable"
    assert path.exists()


# Partly damaged, and interrupted


@pytest.mark.parametrize("problem", ["damaged", "missing", "page", "another-id"])
def test_a_damaged_household_is_left_out_and_named(problem, made, new, tmp_path):
    if problem in ("damaged", "missing"):
        backup = _changed(made, tmp_path / "crafted", {}, {made.first: problem})
    else:
        change = _damage if problem == "page" else _sql(f"UPDATE household SET uid = '{'b' * 16}'")
        backup = _changed(made, tmp_path / "crafted", {made.first: change})

    assert _restore(new, backup) == RestoredInstall(households=1, left_out=(made.first,))

    assert os.listdir(new.households_dir) == [f"{made.second}.sqlite3"]
    assert os.listdir(new.work_dir) == []
    query = "SELECT user_id, household_id FROM user_household"
    assert ask(new, ACCOUNTS, query) == [(made.viewer, made.second)]
    with _running(new) as app:
        viewer, body = _browser(app), {"email": VIEWER_EMAIL, "password": PASSWORD}
        assert viewer.post("/api/auth/sign-in", json=body).status_code == 200
        assert _households(viewer) == [SECOND_NAME]


def test_a_household_left_out_comes_back_from_an_older_backup(made, new, tmp_path):
    """Before Duckets starts, as the command says to."""
    new.backup_dir = tmp_path / "nas"
    newest = _changed(made, new.backup_dir, {}, {made.first: "damaged"})
    older = _changed(made, tmp_path / "crafted", {}, made_at=MADE_AT - timedelta(days=1))
    older = read_backup(older.path.rename(new.backup_dir / older.name))
    assert _restore(new, newest).left_out == (made.first,)

    with (
        closing(HouseholdRegistry(new)) as registry,
        closing(UserDirectory(new)) as directory,
    ):
        restore_household(registry, directory, older, made.first)

    assert sorted(_listed(new)) == [(FIRST_NAME, FIRST_NAME), (SECOND_NAME, SECOND_NAME)]
    query = "SELECT finnhub_api_key FROM household"
    assert ask(new, made.first, query) == [("made-up-price-key",)]


def _fail(error):
    def fail(*_args, **_kwargs):
        raise error

    return fail


def _on_call(number, real, failing):
    """Work as usual until the call that should fail."""
    calls = []

    def run(*args, **kwargs):
        calls.append(args)
        return (failing if len(calls) == number else real)(*args, **kwargs)

    return run


FULL_DISK = OSError(errno.ENOSPC, "synthetic", "/private/path")


@pytest.mark.parametrize(
    ("step", "error"),
    [
        ("take-out", FULL_DISK),
        ("prepare-household", RuntimeError("synthetic")),
        ("prepare-accounts", RuntimeError("synthetic")),
        ("first-household", FULL_DISK),
        ("second-household", FULL_DISK),
        ("list", FULL_DISK),
        ("second-in-list", FULL_DISK),
        ("accounts", FULL_DISK),
        ("accounts", KeyboardInterrupt()),
        ("after-accounts", KeyboardInterrupt()),
    ],
)
def test_a_failure_at_each_step_leaves_an_empty_folder(step, error, made, new, monkeypatch):
    fail = _fail(error)
    expected = BackupFailed if error is FULL_DISK else type(error)
    with monkeypatch.context() as patch:
        if step == "take-out":  # After the accounts file, which is taken out twice.
            patch.setattr(restore, "extract", _on_call(4, restore.extract, fail))
        elif step == "prepare-household":
            patch.setattr(restore, "migrate", _on_call(2, restore.migrate, fail))
        elif step == "prepare-accounts":
            patch.setattr(restore, "record_install", fail)
        else:
            # Each household, the list once for each of them, then the accounts file.
            steps = ["first-household", "second-household", "list", "second-in-list", "accounts"]
            if step == "after-accounts":  # A Ctrl-C can come right after the file is in place.
                steps.append(step)
                real = os.replace

                def fail_after(*args):
                    real(*args)
                    raise error

                patch.setattr(os, "replace", _on_call(5, os.replace, fail_after))
            else:
                patch.setattr(os, "replace", _on_call(steps.index(step) + 1, os.replace, fail))

        with pytest.raises(expected) as raised:
            _restore(new, made.backup)

    if expected is BackupFailed:
        assert raised.value.code == "no_space"
        assert raised.value.__cause__ is raised.value.__context__ is None
    assert _files(new) == {}
    assert _restore(new, made.backup).households == 2


def test_the_accounts_file_goes_in_last(made, new, monkeypatch):
    """If the computer stops part-way, nobody can sign in to what would look whole."""
    placed, real = [], os.replace

    def place(source, target):
        real(source, target)
        placed.append(Path(target))

    monkeypatch.setattr(os, "replace", place)

    _restore(new, made.backup)

    households = [new.households_dir / f"{id_}.sqlite3" for id_ in made.backup.manifest.households]
    assert placed == [*households, new.list_path, new.list_path, new.install_db_path]


def _listed(settings):
    """Each household's name in the list, and in its own file."""
    return [
        (entry.name, ask(settings, entry.id, "SELECT name FROM household")[0][0])
        for entry in HouseholdList(settings).entries()
    ]


@pytest.mark.parametrize(
    ("first", "second", "expected"),
    [
        (FIRST_NAME, FIRST_NAME.upper(), [FIRST_NAME, "Household 1"]),
        ("\u200b", SECOND_NAME, ["Household 1", SECOND_NAME]),
        ("\u200b", " ", ["Household 1", "Household 2"]),
        # A name that's fine stays, even if it's read after one that needs a new name.
        ("", "household 1", ["Household 2", "household 1"]),
    ],
)
def test_names_that_clash(first, second, expected, made, new, tmp_path):
    changes = {
        id_: _sql(f"UPDATE household SET name = '{name}'")
        for id_, name in ((made.first, first), (made.second, second))
    }

    assert _restore(new, _changed(made, tmp_path / "crafted", changes)).households == 2

    assert _listed(new) == [(name, name) for name in expected]


def test_an_old_name_is_kept(made, new, tmp_path):
    """One that a new household couldn't have any more."""
    old = "Sam\u3164ple"
    assert valid_listed_name(old) and not valid_name(old)
    change = _sql(f"UPDATE household SET name = '{old}'")

    _restore(new, _changed(made, tmp_path / "crafted", {made.first: change}))

    assert _listed(new) == [(old, old), (SECOND_NAME, SECOND_NAME)]


def _copy_of(made, folder):
    """The install itself, for a test that changes it."""
    shutil.copytree(made.settings.data_dir, folder / "data")
    return Settings(data_dir=folder / "data", key_file=made.settings.key_file)


def test_an_older_backup_is_brought_up_to_date(made, new, tmp_path):
    """And the sign-ins it holds are as dead as in any other."""
    older = _copy_of(made, tmp_path / "older")
    for id_ in (ACCOUNTS, made.first):
        make_older(older, id_)
    key = load_server_key(older)
    backup = write_full_backup(
        older, key, [made.first, made.second], Why.HAND, folder=tmp_path, hold=nullcontext
    )
    assert ask_backup(older, backup, ACCOUNTS, VERSION) == [("i0006",)]

    assert _restore(new, backup).households == 2

    assert ask(new, ACCOUNTS, VERSION) == [("i0008",)]
    assert ask(new, made.first, VERSION) == ask(new, made.second, VERSION) == [("0014",)]
    assert ask(new, ACCOUNTS, "SELECT * FROM session") == []
    with _running(new) as app:
        admin = _browser(app)
        body = {"ticket": _need_code(admin, ADMIN_EMAIL), "code": _code(made.secret, later=30)}
        assert admin.post("/api/auth/sign-in/code", json=body).status_code == 200
        assert _households(admin) == [FIRST_NAME, SECOND_NAME]


# Going back after an update


def test_going_back_uses_the_update_backup(made, new, tmp_path, monkeypatch):
    """The newer version makes that backup before it changes anything, so the older one reads it."""
    updated = _copy_of(made, tmp_path / "updated")
    for id_ in (ACCOUNTS, made.first):
        make_older(updated, id_)
    monkeypatch.setattr("duckets.backups.full.__version__", "9999")
    with closing(HouseholdRegistry(updated)) as registry:
        UserDirectory(updated).close()
        household = registry.open(made.first)
        with household.writing(), household.factory() as session:
            session.get(Household, 1).name = "Changed since"
            session.commit()
    assert ask(updated, ACCOUNTS, VERSION) == [("i0008",)]
    [backup] = list_backups(updated)
    assert (backup.why, backup.manifest.duckets) == (Why.UPDATE, "9999")
    assert ask_backup(updated, backup, ACCOUNTS, VERSION) == [("i0006",)]
    assert ask_backup(updated, backup, made.first, VERSION) == [("0013",)]

    assert _restore(new, backup) == RestoredInstall(households=2, left_out=())

    assert _listed(new) == [(FIRST_NAME, FIRST_NAME), (SECOND_NAME, SECOND_NAME)]


def test_nothing_private_is_logged(made, new, caplog):
    caplog.set_level(logging.DEBUG)

    _restore(new, made.backup)

    for private in (FIRST_NAME, "example.test", "made-up-price-key", str(new.data_dir)):
        assert private not in caplog.text
