"""Delete a household from a running install, once it's in a backup."""

import asyncio
import errno
import logging
import shutil
import threading
import time
from collections import namedtuple
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from types import SimpleNamespace

import pytest
from sqlalchemy import event, select

from duckets import app as app_module
from duckets.auth.directory import DatabaseBusy
from duckets.backups import delete, full, restore
from duckets.backups.archive import UnreadableBackup, Why, list_backups
from duckets.backups.delete import delete_household
from duckets.backups.full import BackupFailed
from duckets.households.errors import HouseholdBusy, HouseholdUnavailable, UnknownHousehold
from duckets.households.store import HouseholdList
from duckets.importers import pipeline
from duckets.jobs import JobKind, JobStore
from duckets.models.household import Account, Person
from duckets.prices.service import PriceRefresh
from duckets.services.people_access import delete_account
from tests.backups import test_restore_household as scene
from tests.backups.test_restore_household import (
    EDITOR,
    FIRST_NAME,
    MADE_AT,
    NEW,
    NEW_EMAIL,
    SECOND_NAME,
    VIEWER,
    _accept,
    _add_person,
    _back_up,
    _can_open,
    _damage,
    _fail,
    _file,
    _in_backup,
    _invite,
    _links,
    _members,
    _read,
    _restore,
    _session,
    _write,
)
from tests.conftest import connect_accounts

# Two households. The Editor is in both, the Viewer in the first.
made_once, install = scene.made_once, scene.install


def _delete(install, household_id=None, **kwargs):
    return delete_household(
        install.registry, install.directory, household_id or install.first, **kwargs
    )


def _delete_backups(install):
    return [backup for backup in list_backups(install.settings) if backup.why is Why.DELETE]


def _log(install):
    with install.directory.read() as connection:
        query = "SELECT actor_kind, action, outcome, detail FROM security_event ORDER BY id"
        return [tuple(row) for row in connection.exec_driver_sql(query)]


def _deleted_row(install):
    return ("maintenance", "household_deleted", "ok", install.first)


def _all_of_it(install):
    """Everything a delete could change, but for the backups."""
    return (
        {path: path.read_bytes() for path in install.settings.households_dir.iterdir()},
        install.registry.households(),
        [_links(install, id_) for id_ in (install.first, install.second)],
        _log(install),
    )


def _is_gone(install):
    """The first household is, and the second is as it was."""
    assert list(install.settings.households_dir.iterdir()) == [_file(install, install.second)]
    assert [entry.name for entry in install.registry.households()] == [SECOND_NAME]
    assert _links(install) == set()
    assert _links(install, install.second) == {install.editor}
    assert not any(map(lambda id_: _can_open(install, id_), (install.admin, install.editor)))
    assert _can_open(install, install.editor, install.second)
    return True


def _before_the_backup(monkeypatch, module, act):
    """Do something once a delete or a restore has its locks, before it makes its backup."""
    real = module.make_full_backup

    def make(*args, **kwargs):
        act()
        return real(*args, **kwargs)

    monkeypatch.setattr(module, "make_full_backup", make)


def _waiting(executor, work, *args):
    """Start something that has to wait for what this thread is doing."""
    started = executor.submit(work, *args)
    with pytest.raises(TimeoutError):
        started.result(timeout=0.3)
    return started


# Deleting


def test_delete(install, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    other, logged = _file(install, install.second).read_bytes(), _log(install)
    file, real = _file(install), delete.make_full_backup

    def leave_a_journal(*args, **kwargs):
        made = real(*args, **kwargs)
        file.with_name(f"{file.name}-journal").write_bytes(b"left by a crash")
        return made

    monkeypatch.setattr(delete, "make_full_backup", leave_a_journal)
    install.registry.open(install.first)

    deleted = _delete(install, now=MADE_AT)

    assert _is_gone(install)
    assert deleted.file_left is False
    assert _delete_backups(install) == [deleted.backup]
    assert deleted.backup.made_at == MADE_AT
    assert deleted.backup.manifest.households == (install.first, install.second)
    assert deleted.backup.manifest.problems == {}
    assert _log(install) == [*logged, _deleted_row(install)]
    assert _file(install, install.second).read_bytes() == other
    assert list(install.settings.work_dir.iterdir()) == []
    assert install.directory.get(install.viewer) is not None  # They keep their account.
    assert install.directory.household_ids(install.viewer) == []
    _write(install, _add_person(), install.second)
    for private in (FIRST_NAME, EDITOR, "example.test", str(install.settings.data_dir)):
        assert private not in caplog.text


def test_it_comes_back_from_the_backup(install):
    _write(install, _add_person())
    deleted = _delete(install)

    restored = _restore(install, deleted.backup)

    assert _read(install, select(Person.name)) == [("Filled Person",)]
    assert _read(install, select(Account.name)) == [("Test Cash",)]
    assert (restored.people, restored.kept_out) == ([], [EDITOR, VIEWER])
    assert _can_open(install, install.admin)
    assert not _can_open(install, install.editor)
    assert _members(install) == _links(install) == set()
    _write(install, _add_person())


@pytest.mark.parametrize(
    "code", ["folder_missing", "folder_empty", "folder_unusable", "no_space", "copy_failed"]
)
def test_a_failed_backup_deletes_nothing(code, install, monkeypatch):
    folder = install.settings.backup_folder
    if code == "folder_empty":
        _back_up(install).path.unlink()
    elif code == "no_space":
        usage = namedtuple("Usage", "total used free")(1, 1, 0)
        monkeypatch.setattr(full.shutil, "disk_usage", lambda _path: usage)
    elif code == "copy_failed":
        monkeypatch.setattr(full, "write_archive", _fail(UnreadableBackup()))
    else:
        folder.rmdir()
        if code == "folder_unusable":
            folder.write_bytes(b"not a folder")
    before = _all_of_it(install)

    with pytest.raises(BackupFailed) as raised:
        _delete(install)

    assert raised.value.code == code
    assert _all_of_it(install) == before
    _write(install, _add_person())


@pytest.mark.parametrize(
    ("step", "expected"), [("busy", DatabaseBusy), ("log", OSError), ("list", OSError)]
)
def test_a_failure_before_it_is_off_the_list_changes_nothing(step, expected, install, monkeypatch):
    before = _all_of_it(install)
    failure = _fail(OSError(errno.EIO, "synthetic", "/private/path"))
    with (
        monkeypatch.context() as patch,
        closing(connect_accounts(install.settings, isolation_level=None)) as other,
    ):
        if step == "busy":
            _wait_briefly(install)
            other.execute("BEGIN IMMEDIATE")
        elif step == "log":
            patch.setattr(delete, "record_install", failure)
        else:  # By now the log's row and the links' removal are waiting to be saved.
            patch.setattr(install.registry._households, "remove", failure)

        with pytest.raises(expected):
            _delete(install)

    assert _all_of_it(install) == before
    assert _can_open(install, install.editor)
    _write(install, _add_person())
    assert _delete(install).file_left is False  # Nothing is in the way of another try.
    assert _is_gone(install)


def _wait_briefly(install):
    """Give up on a busy accounts file much sooner than after its usual second."""

    @event.listens_for(install.directory._engine, "connect")
    def _shorter(connection, _record):
        connection.execute("PRAGMA busy_timeout=50")


@pytest.mark.parametrize("step", ["dispose", "file", "commit", "commit-twice"])
def test_a_failure_after_it_is_off_the_list_still_counts(step, install, monkeypatch, caplog):
    registry, file, logged = install.registry, _file(install), _log(install)
    private = str(install.settings.data_dir)
    failure = _fail(OSError(errno.EIO, "synthetic", private))
    with (
        monkeypatch.context() as patch,
        closing(connect_accounts(install.settings, isolation_level=None)) as reader,
    ):
        if step == "dispose":
            patch.setattr(registry.open(install.first).engine, "dispose", failure)
        elif step == "file":
            unlink = type(file).unlink
            patch.setattr(
                type(file),
                "unlink",
                lambda path, **kwargs: (failure if path == file else unlink)(path, **kwargs),
            )
        else:  # Someone is reading the accounts file, so what was written can't be saved.
            _wait_briefly(install)
            remove, record = registry.remove, delete.record_install

            def remove_then_read(household_id):
                gone = remove(household_id)
                reader.execute("BEGIN")
                reader.execute("SELECT count(*) FROM user").fetchall()
                return gone

            def finish_reading(*args, **kwargs):
                if reader.in_transaction and step == "commit":
                    reader.execute("COMMIT")
                record(*args, **kwargs)

            patch.setattr(registry, "remove", remove_then_read)
            patch.setattr(delete, "record_install", finish_reading)

        deleted = _delete(install)

    assert registry.ids() == [install.second]
    assert deleted.file_left is file.exists() is (step == "file")
    assert deleted.backup.good_for(install.first)
    assert private not in caplog.text
    if step == "commit-twice":
        assert "Links not removed after a delete: DatabaseBusy" in caplog.messages
        assert _log(install) == logged
        assert _links(install) == {install.editor, install.viewer}
        assert not _can_open(install, install.editor)
        _restore(install, deleted.backup)  # Which clears them.
        assert _links(install) == set()
        assert not _can_open(install, install.editor)
        return
    assert _links(install) == set()
    assert _log(install) == [*logged, _deleted_row(install)]
    if step == "file":
        again = _delete(install)
        assert again.file_left is False
        assert again.backup.good_for(install.first)
    assert _is_gone(install)
    with pytest.raises(UnknownHousehold):
        _delete(install)


def test_delete_what_an_older_remove_left(install):
    """Before, removing one only took it off the list: its file and its people's links stayed."""
    _write(install, _add_person())
    HouseholdList(install.settings).remove(install.first)
    assert _links(install) == {install.editor, install.viewer}

    deleted = _delete(install)

    assert deleted.backup.good_for(install.first)
    assert _is_gone(install)
    _restore(install, deleted.backup)
    assert _read(install, select(Person.name)) == [("Filled Person",)]


@pytest.mark.parametrize("state", ["damaged", "missing", "gone", "another-is-damaged"])
def test_a_household_that_cannot_be_opened_can_be_deleted(state, install, tmp_path, monkeypatch):
    problems = {}
    if state == "damaged":
        _damage(install)
        problems = {install.first: "damaged"}
    elif state == "missing":
        _file(install).unlink()
        problems = {install.first: "missing"}
    elif state == "gone":
        install.registry.open(install.first)
        shutil.copyfile(_file(install), tmp_path / "by-hand.sqlite3")
        shutil.move(tmp_path / "by-hand.sqlite3", _file(install))
        with pytest.raises(HouseholdUnavailable):
            install.registry.open(install.first)
    else:
        _damage(SimpleNamespace(settings=install.settings, first=install.second))
        problems = {install.second: "damaged"}
    with monkeypatch.context() as patch:
        patch.setattr(install.registry, "open", _fail(AssertionError("it was opened")))

        deleted = _delete(install)

    assert deleted.file_left is False
    assert deleted.backup.manifest.problems == problems
    assert list(install.settings.households_dir.iterdir()) == [_file(install, install.second)]
    assert install.registry.ids() == [install.second]
    assert _links(install) == set()
    assert _links(install, install.second) == {install.editor}


@pytest.mark.parametrize("household_id", ["a" * 16, "../x"])
def test_what_is_not_there_is_not_deleted(household_id, install):
    before = _all_of_it(install)

    with pytest.raises(UnknownHousehold):
        _delete(install, household_id)

    assert _all_of_it(install) == before
    assert list_backups(install.settings) == []


# At the same time as other work


def test_saves_during_a_delete(install, tmp_path, monkeypatch):
    """Every save that said it worked is in the backup."""
    saved, remove = [], install.registry.remove

    def keep_saving():
        while True:
            name = f"Filled Person {len(saved) + 1}"
            try:
                _write(install, _add_person(name))
            except (HouseholdBusy, HouseholdUnavailable):
                continue
            except UnknownHousehold:
                return
            saved.append(name)

    def remove_slowly(household_id):  # So a save has time to come between the backup and this.
        time.sleep(0.2)
        return remove(household_id)

    monkeypatch.setattr(install.registry, "remove", remove_slowly)
    with ThreadPoolExecutor(max_workers=1) as executor:
        saving = executor.submit(keep_saving)
        deadline = time.monotonic() + 10
        try:
            while len(saved) < 3 and time.monotonic() < deadline:
                time.sleep(0.01)
        finally:
            deleted = _delete(install)  # Which ends the saving, too.
        saving.result(timeout=10)

    query = "SELECT name FROM person ORDER BY id"
    rows = _in_backup(install, deleted.backup, query, tmp_path / "copy.sqlite3")
    assert len(saved) >= 3
    assert [row[0] for row in rows] == saved
    assert _is_gone(install)


def test_a_delete_waits_for_a_backup_under_way(install):
    """Without holding anything that the backup still has to take."""
    with ThreadPoolExecutor(max_workers=1) as executor:
        with install.registry.maintaining():
            deleting = _waiting(executor, _delete, install)
            with install.registry.changing_admins(0.1):
                with install.registry.holding(install.first, timeout=0.1):
                    pass
        assert deleting.result(timeout=10).file_left is False

    assert _is_gone(install)


@pytest.mark.parametrize("has_account", [False, True])
def test_an_invite_accepted_during_a_delete(has_account, install, monkeypatch):
    if has_account:
        install.directory.create_user(NEW_EMAIL, NEW)
    token = _invite(install, NEW_EMAIL)
    accepting = []
    with ThreadPoolExecutor(max_workers=1) as executor:
        _before_the_backup(
            monkeypatch,
            delete,
            lambda: accepting.append(_waiting(executor, _accept, install, token, NEW_EMAIL, NEW)),
        )
        _delete(install)

        with pytest.raises(HouseholdUnavailable):
            accepting[0].result(timeout=10)

    assert _is_gone(install)
    assert (install.directory.find(NEW_EMAIL) is not None) is has_account


def test_an_account_deleted_during_a_delete(install, monkeypatch):
    session, deleting = _session(install), []

    def delete_the_editor():
        delete_account(
            install.registry,
            install.directory,
            approver=install.admin,
            approver_session=session,
            user_id=install.editor,
            confirmed=True,
        )

    with ThreadPoolExecutor(max_workers=1) as executor:
        _before_the_backup(
            monkeypatch, delete, lambda: deleting.append(_waiting(executor, delete_the_editor))
        )
        _delete(install)
        deleting[0].result(timeout=10)

    assert install.directory.get(install.editor) is None
    assert install.registry.ids() == [install.second]
    assert _links(install) == _links(install, install.second) == set()
    assert list(install.settings.households_dir.iterdir()) == [_file(install, install.second)]


@pytest.mark.parametrize("first", ["prices", "delete"])
def test_a_price_run_during_a_delete(first, install, monkeypatch):
    """One under way finishes first. One that has to wait is refused, and goes on to the next."""
    settings = install.settings.model_copy(update={"prices_enabled": True})
    jobs, asked = JobStore(install.directory), []
    under_way, go_on = threading.Event(), threading.Event()

    def refresh(*_args, **_kwargs):
        asked.append(True)
        under_way.set()
        assert go_on.wait(10)
        return PriceRefresh(1, [], False, asked=1)

    def run():
        state = app_module._BackgroundState(threading.Event())
        ids = [install.first, install.second]
        asyncio.run(app_module._refresh_households(state, settings, install.registry, ids, jobs))

    monkeypatch.setattr(pipeline, "refresh_prices", refresh)
    with ThreadPoolExecutor(max_workers=2) as executor:
        try:
            if first == "prices":
                running = executor.submit(run)
                assert under_way.wait(10)
                deleting = _waiting(executor, _delete, install)
                go_on.set()
                deleting.result(timeout=10)
            else:
                go_on.set()
                started = []
                _before_the_backup(
                    monkeypatch, delete, lambda: started.append(_waiting(executor, run))
                )
                _delete(install)
                [running] = started
            running.result(timeout=10)
        finally:
            go_on.set()

    assert _is_gone(install)
    assert len(asked) == (2 if first == "prices" else 1)
    results = [jobs.get(JobKind.PRICES, id_).result for id_ in (install.first, install.second)]
    assert results == ["ok" if first == "prices" else "unavailable", "ok"]


def test_two_deletes_at_once(install, monkeypatch):
    logged, second = _log(install), []
    with ThreadPoolExecutor(max_workers=1) as executor:
        _before_the_backup(
            monkeypatch, delete, lambda: second.append(_waiting(executor, _delete, install))
        )
        deleted = _delete(install)
        with pytest.raises(UnknownHousehold):
            second[0].result(timeout=10)

    assert _is_gone(install)
    assert _delete_backups(install) == [deleted.backup]
    assert _log(install) == [*logged, _deleted_row(install)]


@pytest.mark.parametrize("first", ["delete", "restore"])
def test_a_delete_and_a_restore_at_once(first, install, tmp_path, monkeypatch):
    """The household is whole or gone, and it's in the delete's backup."""
    backup = _back_up(install)
    _write(install, _add_person())
    later = []
    with ThreadPoolExecutor(max_workers=1) as executor:
        if first == "delete":
            _before_the_backup(
                monkeypatch,
                delete,
                lambda: later.append(_waiting(executor, _restore, install, backup)),
            )
            deleted = _delete(install)
            assert later[0].result(timeout=10).people == []
        else:
            _before_the_backup(
                monkeypatch, restore, lambda: later.append(_waiting(executor, _delete, install))
            )
            _restore(install, backup)
            deleted = later[0].result(timeout=10)

    query = "SELECT name FROM person"
    people = _in_backup(install, deleted.backup, query, tmp_path / "copy.sqlite3")
    if first == "delete":
        assert people == [("Filled Person",)]
        assert {entry.name for entry in install.registry.households()} == {FIRST_NAME, SECOND_NAME}
        assert _read(install, select(Account.name)) == [("Test Cash",)]
        assert _read(install, select(Person.name)) == []
        _write(install, _add_person())
    else:
        assert people == []  # As the restore left it.
        assert deleted.backup.good_for(install.first)
        assert _is_gone(install)
