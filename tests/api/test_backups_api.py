"""The Backup page's addresses: what's there, making one, handing one out and deleting one."""

import os
import shutil
from contextlib import closing
from datetime import UTC, datetime, timedelta

import pytest

from duckets.api import backups as backups_api
from duckets.backups import status
from duckets.backups.archive import ACCOUNTS, Manifest, Why, write_archive
from duckets.backups.state import read_state, remember_folder, save_bad
from duckets.jobs import JobKind
from tests.api.conftest import _signed_client
from tests.api.test_admin_api import _dump

NOW = datetime(2027, 1, 4, 3, tzinfo=UTC)
DAY = timedelta(days=1)
GONE = "b" * 16


@pytest.fixture
def nas(api_app, tmp_path):
    """A set folder that held backups last time."""
    folder = api_app.state.settings.backup_dir = tmp_path / "Marmoset nas"
    folder.mkdir()
    with api_app.state.directory.transaction() as connection:
        remember_folder(connection, folder)
    return folder


@pytest.fixture
def make(tmp_path, nas, household_id):
    """Write a backup of made-up bytes: nothing here looks inside a database."""

    def make(days_ago=0, why=Why.DAILY, *, problems=None, into=nas, now=NOW, readable=True):
        problems = problems or {}
        listed = tuple(dict.fromkeys([household_id, *(problems.keys() - {ACCOUNTS})]))
        files = {}
        for id_ in {ACCOUNTS, *listed} - problems.keys():
            files[id_] = tmp_path / f"{id_}.copy"
            files[id_].write_bytes(b"made up " * 20)
        into.mkdir(exist_ok=True)
        made_at = (now - days_ago * DAY).replace(microsecond=0)
        made = write_archive(into, Manifest(made_at, why, "0.1.0", listed, problems), files)
        if not readable:
            made.path.write_bytes(b"not a ZIP")
        return made

    return make


def _mark(app, **marks):
    """Mark backups as the weekly check does: damaged=[...], other_key=[...]."""
    bad = {backup.name: mark for mark, backups in marks.items() for backup in backups}
    with app.state.directory.transaction() as connection:
        save_bad(connection, bad)


def _state(app):
    with app.state.directory.read() as connection:
        return read_state(connection)


def _error(answer):
    return answer.status_code, answer.json()["error"]["code"]


def _everything(app):
    """The accounts file, and every file in both backup folders."""
    settings = app.state.settings
    return _dump(app.state.directory._engine), [
        sorted(os.listdir(folder)) if folder.is_dir() else None
        for folder in (settings.backup_folder, settings.default_backup_folder)
    ]


@pytest.fixture
def other_admin(api_app, admin_user_id):
    """An Admin beside the first one, so this one can stop being one."""
    user_id = api_app.state.directory.create_user("waiting@example.test", "Waiting")
    api_app.state.directory.set_admin(user_id, True)
    with closing(_signed_client(api_app, user_id)) as client:
        client.user_id = user_id
        yield client


def _demote(app, user_id):
    app.state.directory.set_admin(user_id, False)


def _sign_out(app, user_id):
    sessions = app.state.sessions
    sessions.end_all(user_id, by=sessions.list(user_id)[0].id)


LOST_ACCESS = pytest.mark.parametrize(
    ("change", "refused"),
    [(_demote, (403, "not_allowed")), (_sign_out, (401, "signed_out"))],
    ids=["demoted", "signed-out"],
)


def _after(monkeypatch, owner, name, act):
    """Do something right after the first call to `owner.name`, as if it took that long."""
    real, left = getattr(owner, name), [act]

    def slow(*args, **kwargs):
        answer = real(*args, **kwargs)
        if left:
            left.pop()()
        return answer

    monkeypatch.setattr(owner, name, slow)


def test_backups_page_answer(api_app, api_client, nas, make, household_id):
    good = make(0)
    left_out = make(1, Why.UPDATE, problems={household_id: "damaged", GONE: "missing"})
    no_accounts = make(2, Why.RESTORE, problems={ACCOUNTS: "damaged"})
    damaged = make(3)
    other_key = make(4, Why.HAND)
    unreadable = make(5, Why.HAND, readable=False)
    unreadable_daily = make(6, readable=False)
    by_hand = make(7, Why.HAND, into=api_app.state.settings.default_backup_folder)
    other_key_unreadable = make(8, Why.HAND, readable=False)
    _mark(api_app, damaged=[damaged], other_key=[other_key, other_key_unreadable])
    jobs = api_app.state.jobs
    jobs.started(JobKind.BACKUP, "", NOW - DAY)
    jobs.finished(JobKind.BACKUP, "", NOW - DAY, "ok")
    jobs.started(JobKind.BACKUP, "", NOW)
    jobs.finished(JobKind.BACKUP, "", NOW, "household_damaged")
    jobs.started(JobKind.BACKUP, "", NOW)

    answer = api_client.get("/api/backups")

    def row(made, state, can_delete, left_out=()):
        return {
            "name": made.name,
            "made_at": made.made_at.isoformat(),
            "why": made.why.value,
            "size": made.path.stat().st_size,
            "state": state,
            "can_delete": can_delete,
            "left_out": list(left_out),
        }

    assert answer.status_code == 200
    assert answer.headers["cache-control"] == "no-store"
    assert answer.json() == {
        "folder": {"path": str(nas), "is_default": False, "same_disk": True, "problem": None},
        "backups": [
            row(good, "good", False),
            row(
                left_out,
                "incomplete",
                False,
                [{"id": household_id, "name": "Example household"}, {"id": GONE, "name": None}],
            ),
            row(no_accounts, "incomplete", False),
            row(damaged, "damaged", True),
            row(other_key, "other_key", False),
            row(unreadable, "damaged", True),
            row(unreadable_daily, "damaged", False),
            row(by_hand, "good", True),
            row(other_key_unreadable, "other_key", False),
        ],
        "keep": {"daily": 7, "weekly": 3},
        "daily": {
            "running": True,
            "result": "household_damaged",
            "ended_at": NOW.isoformat(),
            "worked_at": (NOW - DAY).isoformat(),
            "tries": 1,
        },
        "check": None,
    }


def test_the_page_of_a_new_install(api_app, api_client):
    settings = api_app.state.settings

    answer = api_client.get("/api/backups").json()

    assert answer == {
        "folder": {
            "path": str(settings.default_backup_folder),
            "is_default": True,
            "same_disk": None,  # It isn't made until there's a backup for it.
            "problem": None,
        },
        "backups": [],
        "keep": {"daily": 7, "weekly": 3},
        "daily": None,
        "check": None,
    }
    api_app.state.jobs.started(JobKind.CHECK, "", NOW)
    assert api_client.get("/api/backups").json()["check"] == {
        "running": True,
        "result": None,
        "ended_at": None,
        "worked_at": None,
        "tries": 0,
    }


def test_a_folder_that_is_away_is_never_an_empty_list(api_app, api_client, nas, make):
    old = make(5, into=api_app.state.settings.default_backup_folder)
    shutil.rmtree(nas)

    answer = api_client.get("/api/backups").json()

    assert answer["folder"] == {
        "path": str(nas),
        "is_default": False,
        "same_disk": None,
        "problem": "folder_missing",
    }
    assert [backup["name"] for backup in answer["backups"]] == [old.name]


def test_numbers_in_a_name_are_masked(api_app, api_client, make):
    household_id = api_app.state.households.create("Marmoset Family 12345678")
    make(problems={household_id: "damaged"})

    [backup] = api_client.get("/api/backups").json()["backups"]

    assert backup["left_out"] == [{"id": household_id, "name": "Marmoset Family …5678"}]


def test_a_file_that_goes_away_meanwhile_is_left_out(api_client, make, monkeypatch):
    newest, oldest = make(0), make(1)
    _after(monkeypatch, backups_api, "look", newest.path.unlink)

    answer = api_client.get("/api/backups").json()

    assert [backup["name"] for backup in answer["backups"]] == [oldest.name]


@LOST_ACCESS
@pytest.mark.parametrize("path", [""], ids=["list"])
def test_what_was_read_is_not_sent_to_someone_who_lost_access(
    path, change, refused, api_app, other_admin, make, monkeypatch
):
    make()
    _after(monkeypatch, backups_api, "look", lambda: change(api_app, other_admin.user_id))

    assert _error(other_admin.get(f"/api/backups{path}")) == refused


def test_what_is_being_done_now(api_app, api_client, household_id):
    def ask():
        answer = api_client.get("/api/backups/doing")
        assert answer.status_code == 200
        return answer.json()

    nothing = {"doing": None, "last": None, "daily_running": False}
    assert ask() == nothing

    with api_app.state.hand_work.doing("restore", household_id) as step:
        doing = {"what": "restore", "step": "backing_up", "household_id": household_id}
        assert ask() == {**nothing, "doing": doing}
        step("restoring")
        assert ask() == {**nothing, "doing": {**doing, "step": "restoring"}}

    api_app.state.jobs.started(JobKind.BACKUP, "", NOW)
    assert ask() == {
        "doing": None,
        "last": {
            "what": "restore",
            "household_id": household_id,
            "result": "ok",
            "ended_at": api_app.state.hand_work.last().ended_at.isoformat(),
        },
        "daily_running": True,
    }


def test_warning_and_doing_never_read_the_folder(api_app, api_client, make, monkeypatch):
    """Every page asks for the warning, and a page that waits asks for the other all the time."""
    _mark(api_app, damaged=[make()])
    assert api_client.get("/api/backups/warning").json() == {"warning": None}  # Nobody's looked.
    api_app.state.backup_warning.refresh()

    def fail(*_args):
        raise AssertionError("the folder was read")

    monkeypatch.setattr(status, "look", fail)
    monkeypatch.setattr(backups_api, "look", fail)
    monkeypatch.setattr(os, "scandir", fail)

    assert api_client.get("/api/backups/warning").json() == {"warning": "damaged"}
    assert api_client.get("/api/backups/doing").status_code == 200


POLLED = ["/api/backups", "/api/backups/doing", "/api/backups/warning"]


def test_polling_does_not_count_as_use(api_app, api_client, admin_user_id):
    """Otherwise a page left open would keep its sign-in alive for good."""
    old = (datetime.now(UTC) - timedelta(minutes=5)).isoformat(timespec="microseconds")
    with api_app.state.directory.transaction() as connection:
        connection.exec_driver_sql("UPDATE session SET last_used_at = ?", (old,))

    def last_used():
        with api_app.state.directory.read() as connection:
            return connection.exec_driver_sql("SELECT last_used_at FROM session").scalar_one()

    for path in POLLED:
        assert api_client.get(path).status_code == 200
        assert last_used() == old
    assert api_client.get("/api/admin/users").status_code == 200
    assert last_used() > old  # So this would have shown it.
