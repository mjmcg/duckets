"""The Backup page's addresses: what's there, making one, handing one out and deleting one."""

import logging
import os
import shutil
import threading
import zipfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from duckets import jobs as jobs_module
from duckets.api import backups as backups_api
from duckets.backups import status
from duckets.backups.archive import ACCOUNTS, Manifest, Why, list_backups, write_archive
from duckets.backups.check import check_backups
from duckets.backups.full import BackupFailed
from duckets.backups.state import read_state, remember_folder, save_bad
from duckets.households.errors import HouseholdBusy
from duckets.jobs import JobKind, daily_backup
from tests.api.conftest import _signed_client
from tests.api.test_admin_api import _break_household, _dump, _HeldLock
from tests.api.test_security_log_api import REFUSE_ROWS
from tests.backups.test_check import _change_byte, _rebuild

NOW = datetime(2027, 1, 4, 3, tzinfo=UTC)
DAY = timedelta(days=1)
GONE = "b" * 16


@pytest.fixture(autouse=True)
def _nothing_private_in_duckets_log(caplog):
    """The folder and a household are called Marmoset here, and neither may reach the log."""
    caplog.set_level(logging.DEBUG, logger="duckets")
    yield
    assert "marmoset" not in caplog.text.casefold()
    assert "example household" not in caplog.text.casefold()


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
@pytest.mark.parametrize("path", ["", "/keep/preview?daily=1&weekly=0"], ids=["list", "preview"])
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


# Every address, with a body that an Admin could send.
ADDRESSES = [
    *(("GET", path, None) for path in ("", "/doing", "/warning", "/keep/preview?daily=1&weekly=0")),
    ("POST", "", None),
    ("GET", "/{name}/file", None),
    ("DELETE", "/{name}", None),
    ("PUT", "/keep", {"daily": 1, "weekly": 0}),
]


@pytest.mark.parametrize(
    ("method", "path", "body"), ADDRESSES, ids=[" ".join(each[:2]) for each in ADDRESSES]
)
def test_only_an_admin_gets_in(method, path, body, api_app, client_as, anon_client, make):
    path = f"/api/backups{path.format(name=make(why=Why.HAND).name)}"
    people = [client_as("editor"), client_as("viewer"), anon_client]
    before = _everything(api_app)

    answers = [_error(person.request(method, path, json=body)) for person in people]

    assert answers == [*[(403, "not_allowed")] * 2, (401, "signed_out")]
    assert _everything(api_app) == before
    assert client_as("admin").request(method, path, json=body).status_code in (200, 201, 204)


def _events(app):
    """What was logged about backups: who, what and its detail."""
    with app.state.directory.read() as connection:
        rows = connection.exec_driver_sql(
            "SELECT actor_kind, actor_id, action, outcome, detail FROM security_event "
            "WHERE action LIKE 'backup%' ORDER BY id"
        )
        return [tuple(row) for row in rows]


def _by(client_or_id, action, detail):
    return ("user", getattr(client_or_id, "user_id", client_or_id), action, "ok", detail)


@contextmanager
def _maintenance_held(app, monkeypatch):
    """Another backup is under way. Gives a count of who has come to wait for it."""
    lock = _HeldLock()
    with monkeypatch.context() as patch:
        patch.setattr(app.state.households, "_maintenance_lock", lock)
        yield lock


def _during_the_wait(app, monkeypatch, act):
    """Do something while the next request waits to write to the accounts file."""
    directory = app.state.directory
    real = directory.transaction

    @contextmanager
    def waited():
        monkeypatch.setattr(directory, "transaction", real)
        act()
        with real() as connection:
            yield connection

    monkeypatch.setattr(directory, "transaction", waited)


def _refuse_log_rows(app):
    with app.state.directory.transaction() as connection:
        connection.exec_driver_sql(REFUSE_ROWS)


# Back up now.


def test_back_up_now(api_app, api_client, admin_user_id, nas, household_id):
    jobs = api_app.state.jobs
    jobs.started(JobKind.BACKUP, "", NOW)
    jobs.finished(JobKind.BACKUP, "", NOW, "no_space")
    api_app.state.backup_warning.refresh()
    assert api_client.get("/api/backups/warning").json() == {"warning": "none_yet"}

    answer = api_client.post("/api/backups")  # Into a folder that's suddenly empty, on purpose.

    [made] = list_backups(api_app.state.settings)
    assert (answer.status_code, answer.json()) == (201, {"name": made.name, "left_out": []})
    assert (made.path.parent, made.why, made.manifest.problems) == (nas, Why.HAND, {})
    assert made.manifest.households == (household_id,)
    assert _events(api_app) == [_by(admin_user_id, "backup_made", "hand")]
    last = api_app.state.hand_work.last()
    assert (last.what, last.household_id, last.result) == ("backup", None, "ok")
    assert api_app.state.hand_work.current() is None
    assert api_client.get("/api/backups/warning").json() == {"warning": None}


def test_back_up_now_says_who_was_left_out(api_app, api_client, nas, household_id):
    _break_household(api_app, household_id)

    answer = api_client.post("/api/backups")

    assert answer.status_code == 201
    assert answer.json()["left_out"] == [{"id": household_id, "name": "Example household"}]
    assert api_app.state.hand_work.last().result == "ok"


def test_a_backup_that_cannot_be_logged_still_counts(api_app, api_client, nas, caplog):
    _refuse_log_rows(api_app)

    answer = api_client.post("/api/backups")

    assert answer.status_code == 201
    assert [backup.name for backup in list_backups(api_app.state.settings)] == [
        answer.json()["name"]
    ]
    assert _events(api_app) == []
    assert [record.getMessage() for record in caplog.records] == [
        "Backup not logged: IntegrityError"
    ]


@pytest.mark.parametrize(
    "code", ["folder_missing", "folder_empty", "folder_unusable", "no_space", "copy_failed"]
)
def test_back_up_now_fails(code, api_app, api_client, nas, monkeypatch):
    if code == "folder_missing":
        nas.rmdir()
    else:

        def fail(*_args):
            raise BackupFailed(code)

        monkeypatch.setattr(backups_api, "make_full_backup", fail)

    answer = api_client.post("/api/backups")

    assert _error(answer) == (409, code)
    assert "nas" not in answer.text
    assert _events(api_app) == []
    assert api_app.state.hand_work.last().result == code
    assert list_backups(api_app.state.settings) == []


def test_back_up_now_waits_then_says_busy(api_app, api_client, nas, monkeypatch):
    registry, hand_work = api_app.state.households, api_app.state.hand_work
    with _maintenance_held(api_app, monkeypatch) as lock, ThreadPoolExecutor(1) as pool:
        waiting = pool.submit(api_client.post, "/api/backups")
        assert lock.arrived.acquire(timeout=5)
        assert api_client.get("/api/backups/doing").json()["doing"] == {
            "what": "backup",
            "step": "backing_up",
            "household_id": None,
        }
        # A second press doesn't wait its turn.
        assert _error(api_client.post("/api/backups")) == (503, "maintenance_busy")
        assert hand_work.last() is None
        lock.release()
        assert waiting.result(timeout=10).status_code == 201
        assert lock._lock.acquire(blocking=False)  # Under way again.

        monkeypatch.setattr(registry, "maintaining", partial(registry.maintaining, 0.05))
        assert _error(api_client.post("/api/backups")) == (503, "maintenance_busy")
        assert hand_work.last().result == "busy"
        [by_hand] = list_backups(api_app.state.settings)
        answer = api_client.delete(f"/api/backups/{by_hand.name}")
        assert _error(answer) == (503, "maintenance_busy")
    assert by_hand.path.exists()


def test_someone_saving_is_not_another_backup(api_app, api_client, nas, monkeypatch):
    def fail(*_args):
        raise HouseholdBusy("synthetic")

    monkeypatch.setattr(backups_api, "make_full_backup", fail)

    assert _error(api_client.post("/api/backups")) == (503, "household_busy")
    assert api_app.state.hand_work.last().result == "busy"


@LOST_ACCESS
@pytest.mark.parametrize(
    ("method", "path"),
    [("POST", ""), ("DELETE", "/{name}"), ("DELETE", "/not-there")],
    ids=["backup", "delete", "delete-unknown"],
)
def test_an_admin_who_loses_access_while_waiting_for_another_backup(
    method, path, change, refused, api_app, other_admin, make, monkeypatch
):
    path = f"/api/backups{path.format(name=make(why=Why.HAND).name)}"
    with _maintenance_held(api_app, monkeypatch) as lock, ThreadPoolExecutor(1) as pool:
        waiting = pool.submit(other_admin.request, method, path)
        assert lock.arrived.acquire(timeout=5)
        change(api_app, other_admin.user_id)
        before = _everything(api_app)
        lock.release()
        answer = waiting.result(timeout=10)

    assert _error(answer) == refused
    assert _everything(api_app) == before


@LOST_ACCESS
@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("GET", "/{name}/file", None),
        ("DELETE", "/{name}", None),
        ("PUT", "/keep", {"daily": 1, "weekly": 0}),
    ],
    ids=["download", "delete", "keep"],
)
def test_an_admin_who_loses_access_while_waiting_for_the_accounts_file(
    method, path, body, change, refused, api_app, other_admin, make, monkeypatch
):
    path = f"/api/backups{path.format(name=make(why=Why.HAND).name)}"
    before = []

    def act():
        change(api_app, other_admin.user_id)
        before.append(_everything(api_app))

    _during_the_wait(api_app, monkeypatch, act)

    answer = other_admin.request(method, path, json=body)

    assert _error(answer) == refused
    assert before == [_everything(api_app)]


@LOST_ACCESS
def test_an_admin_who_loses_access_during_the_backup(
    change, refused, api_app, other_admin, nas, monkeypatch
):
    """It's made by then, so it stays, but the answer has names in it."""
    _after(
        monkeypatch,
        backups_api,
        "make_full_backup",
        lambda: change(api_app, other_admin.user_id),
    )

    answer = other_admin.post("/api/backups")

    assert _error(answer) == refused
    assert len(list_backups(api_app.state.settings)) == 1
    assert api_app.state.hand_work.last().result == "ok"
    assert _events(api_app) == [_by(other_admin, "backup_made", "hand")]
    with api_app.state.directory.read() as connection:
        columns = "SELECT actor_email, session_id, device FROM security_event WHERE action = ?"
        email, *session = connection.exec_driver_sql(columns, ("backup_made",)).one()
    assert email == "waiting@example.test"
    # Of a sign-in that has ended, nothing is left to name.
    assert [value is None for value in session] == [change is _sign_out] * 2


# Download.


@pytest.mark.parametrize("state", ["good", "incomplete", "damaged", "other_key", "unreadable"])
def test_download(state, api_app, api_client, admin_user_id, make, household_id):
    problems = {household_id: "damaged"} if state == "incomplete" else None
    made = make(problems=problems, readable=state != "unreadable")
    if state in ("damaged", "other_key"):
        _mark(api_app, **{state: [made]})

    answer = api_client.get(f"/api/backups/{made.name}/file")

    assert answer.status_code == 200
    assert answer.content == made.path.read_bytes()
    headers = answer.headers
    assert headers["content-type"] == "application/zip"
    assert headers["content-disposition"] == f'attachment; filename="{made.name}"'
    assert headers["content-length"] == str(made.path.stat().st_size)
    assert headers["cache-control"] == "no-store"
    assert _events(api_app) == [_by(admin_user_id, "backup_downloaded", "20270104T030000Z")]


def test_a_big_download_comes_in_pieces(api_client, make, monkeypatch):
    monkeypatch.setattr(backups_api, "_PIECE", 100)
    made = make()
    assert made.path.stat().st_size > 300

    with api_client.stream("GET", f"/api/backups/{made.name}/file") as answer:
        pieces = list(answer.iter_raw())

    assert b"".join(pieces) == made.path.read_bytes()


def test_nothing_is_sent_when_the_download_cannot_be_logged(api_app, api_client, make):
    made = make()
    _refuse_log_rows(api_app)

    quiet = TestClient(
        api_app,
        base_url="https://localhost",
        client=("127.0.0.1", 50000),
        cookies=api_client.cookies,
        raise_server_exceptions=False,
    )
    with closing(quiet):
        answer = quiet.get(f"/api/backups/{made.name}/file")

    assert (answer.status_code, answer.text) == (500, "Internal Server Error")
    assert _events(api_app) == []


def test_a_download_sends_the_file_it_logged(api_client, make, monkeypatch, tmp_path):
    """Whatever is put at that path after the log is written doesn't go out."""
    made = make()
    contents = made.path.read_bytes()
    (tmp_path / "private").write_bytes(b"not a backup at all")

    def swap():
        made.path.unlink()
        made.path.symlink_to(tmp_path / "private")

    _after(monkeypatch, backups_api, "record_install", swap)

    answer = api_client.get(f"/api/backups/{made.name}/file")

    assert answer.content == contents


@pytest.mark.parametrize("becomes", ["a-link", "nothing"])
def test_a_file_that_changes_before_it_is_opened(
    becomes, api_app, api_client, make, monkeypatch, tmp_path
):
    made = make()
    (tmp_path / "private").write_bytes(b"not a backup at all")

    def swap():
        made.path.unlink()
        if becomes == "a-link":
            made.path.symlink_to(tmp_path / "private")

    _after(monkeypatch, backups_api, "find_backup", swap)

    answer = api_client.get(f"/api/backups/{made.name}/file")

    assert _error(answer) == (404, "unknown_backup")
    assert _events(api_app) == []


@pytest.mark.parametrize("method", ["GET", "DELETE"])
def test_a_name_is_never_a_path(method, api_app, api_client, nas, make):
    real = make(why=Why.HAND)
    (nas / "notes.txt").write_bytes(b"not a backup")
    (nas / f"{real.name}.part").write_bytes(b"half a backup")
    linked = real.name.replace("20270104", "20270105")
    (nas / linked).symlink_to(real.path)
    unknown = real.name.replace("20270104", "20270106")
    before = _everything(api_app)

    def ask(name):
        end = "/file" if method == "GET" else ""
        return api_client.request(method, f"/api/backups/{name}{end}")

    for name in (unknown, "notes.txt", f"{real.name}.part", linked, "x", "keep", "doing"):
        assert _error(ask(name)) == (404, "unknown_backup"), name
    for name in ("%2E%2E%2Fx", f"%2E%2E%2F{nas.name}%2F{real.name}", str(real.path)):
        assert ask(name.replace("/", "%2F").replace(" ", "%20")).status_code == 404, name
    assert _everything(api_app) == before


@pytest.mark.parametrize("method", ["GET", "DELETE"])
@pytest.mark.parametrize("code", ["folder_missing", "folder_unusable"])
def test_a_folder_that_is_away_is_not_an_unknown_backup(
    code, method, api_app, api_client, nas, make
):
    made = make(why=Why.HAND)
    shutil.rmtree(nas)
    if code == "folder_unusable":
        nas.write_bytes(b"a file")

    end = "/file" if method == "GET" else ""
    answer = api_client.request(method, f"/api/backups/{made.name}{end}")

    assert _error(answer) == (409, code)
    assert "nas" not in answer.text
    assert _events(api_app) == []


# Delete.


def test_delete_a_manual_one(api_app, api_client, admin_user_id, make):
    by_hand, other = make(why=Why.HAND), make(1)
    _mark(api_app, damaged=[other])

    answer = api_client.delete(f"/api/backups/{by_hand.name}")

    assert (answer.status_code, answer.content) == (204, b"")
    assert [backup.name for backup in list_backups(api_app.state.settings)] == [other.name]
    assert _events(api_app) == [_by(admin_user_id, "backup_deleted", "20270104T030000Z")]
    assert _state(api_app).bad == {other.name: "damaged"}
    assert _error(api_client.delete(f"/api/backups/{by_hand.name}")) == (404, "unknown_backup")


def test_deleting_a_damaged_one_ends_its_warning(api_app, api_client, make):
    damaged, other_key = make(), make(1)
    _mark(api_app, damaged=[damaged], other_key=[other_key])
    api_app.state.backup_warning.refresh()
    assert api_client.get("/api/backups/warning").json() == {"warning": "damaged"}

    assert api_client.delete(f"/api/backups/{damaged.name}").status_code == 204

    assert _state(api_app).bad == {other_key.name: "other_key"}
    assert api_client.get("/api/backups/warning").json() == {"warning": None}


def test_what_cannot_be_deleted(api_app, api_client, make):
    other_key, unreadable = make(3), make(4, readable=False)
    automatic = [make(), make(1, Why.UPDATE), make(2, Why.DELETE), other_key, unreadable]
    _mark(api_app, other_key=[other_key])
    before = _everything(api_app)

    for backup in automatic:
        answer = api_client.delete(f"/api/backups/{backup.name}")
        assert _error(answer) == (409, "not_deletable"), backup.name
    assert _everything(api_app) == before

    by_hand = make(5, Why.HAND, readable=False)
    assert api_client.delete(f"/api/backups/{by_hand.name}").status_code == 204


def test_a_manual_one_with_another_key_stays(api_app, api_client, make, monkeypatch):
    """Also when the weekly check finds that out while this waits."""
    marked, marked_meanwhile = make(why=Why.HAND), make(1, Why.HAND)
    _mark(api_app, other_key=[marked])
    assert _error(api_client.delete(f"/api/backups/{marked.name}")) == (409, "not_deletable")

    _during_the_wait(
        api_app, monkeypatch, lambda: _mark(api_app, other_key=[marked, marked_meanwhile])
    )
    answer = api_client.delete(f"/api/backups/{marked_meanwhile.name}")

    assert _error(answer) == (409, "not_deletable")
    assert marked.path.exists() and marked_meanwhile.path.exists()
    assert _events(api_app) == []


def test_one_made_by_hand_that_is_in_both_folders_takes_two_presses(
    api_app, api_client, admin_user_id, make
):
    default = api_app.state.settings.default_backup_folder
    first, second = make(why=Why.HAND), make(why=Why.HAND, into=default)
    row = _by(admin_user_id, "backup_deleted", "20270104T030000Z")

    assert api_client.delete(f"/api/backups/{first.name}").status_code == 204
    assert (first.path.exists(), second.path.exists()) == (False, True)
    assert _events(api_app) == [row]

    assert api_client.delete(f"/api/backups/{first.name}").status_code == 204
    assert not second.path.exists()
    assert _events(api_app) == [row, row]

    assert _error(api_client.delete(f"/api/backups/{first.name}")) == (404, "unknown_backup")
    assert _events(api_app) == [row, row]


@pytest.fixture
def daily_copies(api_app, make):
    """A real daily backup, in the set folder and in the default one."""
    settings = api_app.state.settings
    earlier = make()  # With none there, it would look like a drive that's away.
    assert _daily(api_app) == "ok"
    earlier.path.unlink()
    [made] = list_backups(settings)
    settings.default_backup_folder.mkdir()
    copy = replace(made, path=settings.default_backup_folder / made.name)
    shutil.copy2(made.path, copy.path)
    return made, copy


def _check(app):
    check_backups(app.state.households, app.state.directory, threading.Event())


def _listed(client):
    return [
        (backup["name"], backup["state"], backup["can_delete"])
        for backup in client.get("/api/backups").json()["backups"]
    ]


def test_a_damaged_copy_in_the_set_folder(api_app, api_client, daily_copies):
    """What's listed is what's sent and deleted, so the good copy is still there after it."""
    damaged, good = daily_copies
    # Its manifest still reads, so only the check can tell.
    with zipfile.ZipFile(damaged.path) as written:
        offset = written.getinfo("install.sqlite3").header_offset
    _change_byte(damaged.path, offset + 1000)
    contents = damaged.path.read_bytes()
    _check(api_app)

    assert _listed(api_client) == [(good.name, "damaged", True)]
    assert api_client.get(f"/api/backups/{good.name}/file").content == contents
    assert api_client.delete(f"/api/backups/{good.name}").status_code == 204

    assert (damaged.path.exists(), good.path.exists()) == (False, True)
    assert _listed(api_client) == [(good.name, "good", False)]
    assert _state(api_app).bad == {}
    sent = api_client.get(f"/api/backups/{good.name}/file")
    assert sent.content == good.path.read_bytes() != contents
    assert _error(api_client.delete(f"/api/backups/{good.name}")) == (409, "not_deletable")


def test_a_damaged_copy_in_the_default_folder(api_app, api_client, daily_copies):
    good, damaged = daily_copies
    damaged.path.write_bytes(b"not a ZIP")
    _check(api_app)

    assert _listed(api_client) == [(good.name, "good", False)]
    sent = api_client.get(f"/api/backups/{good.name}/file")
    assert sent.content == good.path.read_bytes()
    assert _error(api_client.delete(f"/api/backups/{good.name}")) == (409, "not_deletable")
    assert good.path.exists() and damaged.path.exists()


def test_a_copy_with_another_key_in_the_set_folder(api_app, api_client, daily_copies, tmp_path):
    other_key, good = daily_copies
    _rebuild(other_key, ACCOUNTS, lambda path: _change_byte(path, 1000), tmp_path)
    _check(api_app)

    assert _listed(api_client) == [(good.name, "other_key", False)]
    assert _error(api_client.delete(f"/api/backups/{good.name}")) == (409, "not_deletable")
    assert other_key.path.exists() and good.path.exists()


def test_one_folder_by_two_paths_takes_one_press(api_app, api_client, make, tmp_path):
    settings = api_app.state.settings
    made = make(why=Why.HAND, into=settings.default_backup_folder)
    settings.backup_dir = tmp_path / "link"
    settings.backup_dir.symlink_to(settings.default_backup_folder)
    assert _listed(api_client) == [(made.name, "good", True)]

    assert api_client.delete(f"/api/backups/{made.name}").status_code == 204

    assert not made.path.exists()
    assert _error(api_client.delete(f"/api/backups/{made.name}")) == (404, "unknown_backup")


def test_one_already_gone_counts_as_deleted(api_app, api_client, make, monkeypatch):
    made = make(why=Why.HAND)
    _after(monkeypatch, backups_api, "find_backup", made.path.unlink)

    assert api_client.delete(f"/api/backups/{made.name}").status_code == 204
    assert len(_events(api_app)) == 1


def _fail_to_delete(monkeypatch, *paths):
    real = Path.unlink

    def unlink(path, *args, **kwargs):
        if path in paths:
            raise PermissionError("synthetic Marmoset")
        real(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", unlink)


def test_a_delete_that_fails_undoes_its_log(api_app, api_client, make, monkeypatch):
    made = make()
    _mark(api_app, damaged=[made])
    before = _everything(api_app)
    _fail_to_delete(monkeypatch, made.path)

    answer = api_client.delete(f"/api/backups/{made.name}")

    assert _error(answer) == (409, "folder_unusable")
    assert _everything(api_app) == before


def _daily(app):
    return daily_backup(app.state.households, app.state.directory)


def test_deleting_the_only_one_does_not_stop_the_daily_one(api_app, api_client, nas, make):
    """An emptied folder would otherwise look like a drive that's away."""
    first, last = make(why=Why.HAND), make(1, Why.HAND)
    make(2, Why.HAND, into=api_app.state.settings.default_backup_folder)
    assert api_client.delete(f"/api/backups/{first.name}").status_code == 204
    assert _state(api_app).last_folder == str(nas)  # One is left, so it's still worth watching.

    assert api_client.delete(f"/api/backups/{last.name}").status_code == 204

    assert _state(api_app).last_folder is None
    assert _daily(api_app) == "ok"


def test_a_folder_that_drops_out_after_a_delete(
    api_app, api_client, admin_user_id, nas, make, monkeypatch
):
    """The file is gone by then, so that it's the last one has to be known before."""
    made = make(why=Why.HAND)
    real_unlink, real_scandir = Path.unlink, os.scandir
    with monkeypatch.context() as patch:

        def scandir(path="."):
            if path == nas:
                raise OSError("synthetic")
            return real_scandir(path)

        def unlink(path, *args, **kwargs):
            real_unlink(path, *args, **kwargs)
            if path == made.path:
                patch.setattr(os, "scandir", scandir)

        patch.setattr(Path, "unlink", unlink)
        assert api_client.delete(f"/api/backups/{made.name}").status_code == 204

    assert not made.path.exists()
    assert _events(api_app) == [_by(admin_user_id, "backup_deleted", "20270104T030000Z")]
    assert _state(api_app).last_folder is None
    assert _daily(api_app) == "ok"


def test_deleting_elsewhere_does_not_hide_a_drive_that_is_away(api_app, api_client, make):
    """The set folder is suddenly empty, and not because of this."""
    default = api_app.state.settings.default_backup_folder
    make().path.unlink()
    elsewhere = make(1, Why.HAND, into=default)

    assert api_client.delete(f"/api/backups/{elsewhere.name}").status_code == 204

    assert _daily(api_app) == "folder_empty"


def test_the_last_one_of_the_set_folder_may_be_elsewhere_too(
    api_app, api_client, make, monkeypatch
):
    """Its copy in the default folder stays, and the set folder is still empty on purpose."""
    default = api_app.state.settings.default_backup_folder
    made, copy = make(why=Why.HAND), make(why=Why.HAND, into=default)
    with monkeypatch.context() as patch:
        _fail_to_delete(patch, made.path)
        answer = api_client.delete(f"/api/backups/{made.name}")
        assert _error(answer) == (409, "folder_unusable")
    assert made.path.exists() and copy.path.exists()
    assert _events(api_app) == []

    assert api_client.delete(f"/api/backups/{made.name}").status_code == 204

    assert (made.path.exists(), copy.path.exists()) == (False, True)
    assert _state(api_app).last_folder is None
    assert _daily(api_app) == "ok"


# How many are kept.


def test_change_how_many_are_kept(api_app, api_client, admin_user_id):
    answers = [
        api_client.put("/api/backups/keep", json={"daily": daily, "weekly": weekly})
        for daily, weekly in ((7, 3), (5, 2), (5, 2), (1, 0), (90, 52))
    ]

    assert [(answer.status_code, answer.json()) for answer in answers[1:3]] == [
        (200, {"daily": 5, "weekly": 2})
    ] * 2
    assert {answer.status_code for answer in answers} == {200}
    state = _state(api_app)
    assert (state.keep_daily, state.keep_weekly) == (90, 52)
    assert _events(api_app) == [
        _by(admin_user_id, "backup_keep_changed", detail)
        for detail in ("7,3,5,2", "5,2,1,0", "1,0,90,52")
    ]


@pytest.mark.parametrize(
    "body",
    [
        *({"daily": daily, "weekly": 3} for daily in (0, 91, -1, 7.0, 1.5, "7", True, None)),
        *({"daily": 7, "weekly": weekly} for weekly in (-1, 53, 3.0, "3", False, None)),
        {"daily": 7},
        {"weekly": 3},
        {"daily": 7, "weekly": 3, "hourly": 1},
        [],
    ],
)
def test_numbers_that_are_refused(body, api_app, api_client):
    before = _everything(api_app)

    assert _error(api_client.put("/api/backups/keep", json=body)) == (422, "invalid")

    assert _everything(api_app) == before


@pytest.mark.parametrize("query", ["daily=0&weekly=3", "daily=7&weekly=53", "daily=x&weekly=3", ""])
def test_a_preview_of_numbers_that_are_refused(query, api_client):
    assert api_client.get(f"/api/backups/keep/preview?{query}").status_code == 422


@pytest.fixture
def clock(monkeypatch):
    """A fixed time for the preview, and for what the next daily backup deletes."""
    now = [datetime(2027, 2, 3, 12).astimezone(UTC)]  # A Wednesday, noon for this computer.

    class Clock(datetime):
        @classmethod
        def now(cls, _tz=None):
            return now[0]

    real = jobs_module.make_full_backup
    monkeypatch.setattr(backups_api, "datetime", Clock)
    monkeypatch.setattr(jobs_module, "datetime", Clock)
    monkeypatch.setattr(jobs_module, "make_full_backup", lambda *args: real(*args, now=now[0]))
    return now


@pytest.mark.parametrize("days", [10, 35], ids=["ten-days", "five-weeks"])
@pytest.mark.parametrize("today", [True, False], ids=["one-today", "none-today"])
@pytest.mark.parametrize("numbers", [(3, 1), (1, 0), (7, 3), (90, 52)])
def test_lower_numbers_delete_nothing_yet(
    numbers, today, days, api_app, api_client, nas, make, clock, household_id
):
    """And the next daily backup deletes as many as the preview said."""
    first = 0 if today else 1
    for ago in range(first, days):
        # The good copy of a damaged household stays until there's a newer one: the next daily.
        make(ago, now=clock[0], problems={household_id: "damaged"} if ago < 6 else None)
    make(29.5, Why.UPDATE, now=clock[0])  # 30 days old before tomorrow's.
    make(20, Why.HAND, now=clock[0])
    daily, weekly = numbers
    before = set(os.listdir(nas))

    preview = api_client.get(f"/api/backups/keep/preview?daily={daily}&weekly={weekly}")
    saved = api_client.put("/api/backups/keep", json={"daily": daily, "weekly": weekly})

    assert (preview.status_code, saved.status_code) == (200, 200)
    assert set(os.listdir(nas)) == before
    if today:
        clock[0] += DAY
    assert _daily(api_app) == "ok"
    deleted = len(before - set(os.listdir(nas)))
    assert preview.json() == {"deletes": deleted}
    if numbers == (1, 0):  # All but the new one, and the update's when it's still too new.
        assert deleted == days - first + (1 if today else 0)
    if numbers == (90, 52):
        assert deleted == (1 if today else 0)


def test_a_preview_when_the_folder_is_away(api_client, nas, make):
    def preview():
        return api_client.get("/api/backups/keep/preview?daily=1&weekly=0")

    for days in range(4):
        make(days)
    assert preview().json() == {"deletes": 4}
    for file in nas.iterdir():
        file.unlink()
    assert (preview().status_code, preview().json()) == (200, {"deletes": 0})
    nas.rmdir()
    assert _error(preview()) == (409, "folder_missing")
    nas.write_bytes(b"a file")
    assert _error(preview()) == (409, "folder_unusable")


def test_everything_at_once_finishes(api_app, api_client, make):
    """Backups, deletes and every page's questions use the same two locks and one file."""
    by_hand = [make(days, Why.HAND) for days in range(4)]
    asks = [
        *(("DELETE", f"/{backup.name}") for backup in by_hand),
        *(("GET", path) for path in ("", "/doing", "/warning") * 4),
        ("POST", ""),
    ]
    with ThreadPoolExecutor(len(asks)) as pool:
        answers = [
            pool.submit(api_client.request, method, f"/api/backups{path}") for method, path in asks
        ]
        answers.append(pool.submit(_daily, api_app))
        *answers, daily = [answer.result(timeout=20) for answer in answers]

    assert daily == "ok"
    assert {answer.status_code for answer in answers[:4]} == {204}
    assert {answer.status_code for answer in answers[4:-1]} == {200}
    assert answers[-1].status_code == 201
