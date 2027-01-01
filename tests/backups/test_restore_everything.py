"""Put everything back into a new data folder, from a backup and the server key."""

from contextlib import closing, contextmanager
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from duckets.app import create_app
from duckets.auth.directory import email_key
from duckets.backups.archive import ACCOUNTS, Why
from duckets.backups.full import make_full_backup
from duckets.backups.restore import RestoredInstall, restore_everything
from duckets.backups.state import remember_folder, save_bad
from duckets.cli import _close_unserved_app
from duckets.db.engine import connect_encrypted
from duckets.dev.demo import seed_demo
from duckets.households.registry import HouseholdRegistry
from duckets.households.settings import set_finnhub_api_key, set_quicken_path
from duckets.jobs import JobKind, JobStore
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
from tests.backups.test_update import ask, file_and_key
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
