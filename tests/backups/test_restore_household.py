import errno
import logging
import os
import shutil
import threading
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, date, datetime
from decimal import Decimal
from types import SimpleNamespace

import pytest
from alembic import command
from sqlalchemy import select, text

from duckets.api.access import household_read_authority
from duckets.auth.directory import DatabaseBusy, UserDirectory
from duckets.auth.sessions import SessionStore
from duckets.backups import full, restore
from duckets.backups.archive import (
    ACCOUNTS,
    Backup,
    Manifest,
    Why,
    extract,
    list_backups,
    read_backup,
    write_archive,
)
from duckets.backups.full import BackupFailed, make_full_backup
from duckets.backups.restore import (
    RestoredNotOpened,
    RestoredPerson,
    RestoreRefused,
    prepare_household,
    restore_household,
    take_out,
)
from duckets.db.engine import alembic_config, connect_encrypted, open_existing_engine
from duckets.households import registry as registry_module
from duckets.households.errors import HouseholdBusy, HouseholdUnavailable, UnknownHousehold
from duckets.households.registry import HouseholdRegistry
from duckets.households.store import HouseholdList
from duckets.models.access import Invite, Membership, Principal
from duckets.models.household import Account, Household, Person
from duckets.models.portfolio import Activity
from duckets.models.security_log import SecurityEvent
from duckets.services import people_access
from duckets.services.people_access import (
    InvalidInvite,
    accept_household_invite,
    change_user,
    create_invite,
    delete_account,
    list_people,
    read_household_invite,
    remove_household_user,
    set_admin,
)
from duckets.services.security_log import MAINTENANCE, record_household
from duckets.settings import Settings
from tests.backups.test_update import make_older
from tests.conftest import write_key_file

MADE_AT = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
LAST_DAY = date(2999, 1, 1)
FIRST_NAME, SECOND_NAME = "Example household", "Second household"
EDITOR, EDITOR_EMAIL = "Invited Person", "invited@example.test"
VIEWER, VIEWER_EMAIL = "Test Person", "viewer@example.test"
NEW, NEW_EMAIL = "Invited Again", "new@example.test"


@pytest.fixture(scope="module")
def made_once(tmp_path_factory):
    """Two households. The Editor is in both, the Viewer in the first. Each test gets a copy."""
    root = tmp_path_factory.mktemp("install")
    settings = Settings(data_dir=root / "data", key_file=write_key_file(root / "server.key"))

    def fill(session):
        account = _account("Test Cash")
        session.add(account)
        session.flush()
        session.add(
            Activity(
                account_id=account.id,
                date=date(2026, 1, 1),
                activity_type="deposit",
                amount=Decimal(100),
                source="manual",
            )
        )

    with (
        closing(HouseholdRegistry(settings)) as registry,
        closing(UserDirectory(settings)) as directory,
    ):
        install = SimpleNamespace(
            settings=settings,
            registry=registry,
            directory=directory,
            admin=directory.create_user("admin@example.test", "Admin"),
            first=registry.create(FIRST_NAME, fill),
            second=registry.create(SECOND_NAME),
        )
        install.editor = _join(install, EDITOR_EMAIL, EDITOR)
        install.viewer = _join(install, VIEWER_EMAIL, VIEWER, "viewer", LAST_DAY)
        _join(install, EDITOR_EMAIL, EDITOR, household_id=install.second)
    return install


@pytest.fixture
def install(made_once, settings, tmp_path):
    """An install that's running, and a folder for its backups."""
    shutil.copytree(made_once.settings.data_dir, settings.data_dir)
    settings.key_file = made_once.settings.key_file
    settings.backup_dir = tmp_path / "nas"
    settings.backup_dir.mkdir()
    with (
        closing(HouseholdRegistry(settings)) as registry,
        closing(UserDirectory(settings)) as directory,
    ):
        running = {"settings": settings, "registry": registry, "directory": directory}
        yield SimpleNamespace(**{**vars(made_once), **running})


def _account(name):
    return Account(name=name, account_type="CASH", tracking_mode="transactions", source="manual")


def _write(install, change, household_id=None):
    """Save one change the way the app does."""
    household = install.registry.open(household_id or install.first)
    with household.writing(), household.factory() as session:
        result = change(session)
        session.commit()
    return result


def _read(install, query, household_id=None):
    with install.registry.open(household_id or install.first).factory() as session:
        return session.execute(query).all()


def _invite(install, email, role="editor", until=None, household_id=None):
    household_id = household_id or install.first
    principal = Principal(install.admin, "0" * 16, True, None)

    def invite(session):
        return create_invite(
            session, install.directory, household_id, principal, email, role, until
        )

    return _write(install, invite, household_id).token


def _accept(install, token, email, name):
    known = install.directory.find(email)
    user_id, _created = accept_household_invite(
        install.registry,
        install.directory,
        token,
        signed_user_id=known and known.id,
        session_id=None,
        device="Test browser",
        display_name=name,
        password_hash="synthetic-hash",
    )
    return user_id


def _join(install, email, name, role="editor", until=None, household_id=None):
    return _accept(install, _invite(install, email, role, until, household_id), email, name)


def _remove_member(install, user_id):
    _write(install, lambda session: remove_household_user(session, user_id))


def _change(install, user_id, role, until=None):
    def change(session):
        people = list_people(session, install.directory)
        person = next(person for person in people if person["id"] == user_id)
        was = person["viewer_until"] and date.fromisoformat(person["viewer_until"])
        change_user(
            session,
            person,
            was=(person["role"], was),
            role_value=role,
            role_supplied=True,
            viewer_until=until,
            viewer_until_supplied=until is not None,
        )

    _write(install, change)


def _make_admin(install, user_id):
    set_admin(
        install.registry,
        install.directory,
        approver=install.admin,
        approver_session=_session(install),
        user_id=user_id,
        value=True,
    )


def _session(install):
    _token, record = SessionStore(install.directory).start(
        install.admin, "browser", "Test browser", how="password", address="127.0.0.1"
    )
    return record.id


def _can_open(install, user_id, household_id=None):
    user = install.directory.get(user_id)
    try:
        household_read_authority(
            install.registry, install.directory, household_id or install.first, user
        )
    except UnknownHousehold:
        return False
    return True


def _members(install):
    return {row.user_id for row in _read(install, select(Membership.user_id))}


def _links(install, household_id=None):
    with install.directory.read() as connection:
        query = "SELECT user_id FROM user_household WHERE household_id = ?"
        rows = connection.exec_driver_sql(query, (household_id or install.first,)).all()
    return {row[0] for row in rows}


def _log(install):
    return [tuple(row) for row in _read(install, text("SELECT * FROM security_event ORDER BY id"))]


def _actions(install):
    query = select(SecurityEvent.action).order_by(SecurityEvent.id)
    return [row.action for row in _read(install, query)]


def _log_something(install):
    _write(install, lambda session: record_household(session, MAINTENANCE, "command_run"))


def _add_person(name="Filled Person"):
    born = date(1970, 1, 1)
    return lambda session: session.add(Person(household_id=1, name=name, birth_date=born))


def _back_up(install, why=Why.HAND):
    with install.registry.maintaining():
        return make_full_backup(install.registry, install.directory, why, now=MADE_AT)


def _restore(install, backup, household_id=None, **kwargs):
    return restore_household(
        install.registry, install.directory, backup, household_id or install.first, **kwargs
    )


def _safety_backup(install):
    """The one a restore made."""
    [made] = [each for each in list_backups(install.settings) if each.why is Why.RESTORE]
    return made


def _file(install, household_id=None):
    return install.settings.households_dir / f"{household_id or install.first}.sqlite3"


def _by_hand(install, path, sql):
    """Read or change the first household's file, past the app."""
    key = install.registry.server_key.for_household(install.first)
    with closing(connect_encrypted(str(path), key)) as connection, connection:
        return connection.execute(sql).fetchall()


def _in_backup(install, backup, sql, target):
    extract(backup, install.first, target)
    return _by_hand(install, target, sql)


def _everything(install):
    """Every file in the data folder and the backup folder."""
    folders = install.settings.data_dir, install.settings.backup_folder
    return {
        path: path.read_bytes()
        for folder in folders
        for path in folder.rglob("*")
        if path.is_file()
    }


def _back_up_after(install, change, why=Why.HAND):
    """Back up the first household with its file changed, and put today's back."""
    today = _file(install).read_bytes()
    change(_file(install))
    backup = _back_up(install, why)
    _file(install).write_bytes(today)
    return backup


def _back_up_with(sql):
    return lambda install: _back_up_after(install, lambda path: _by_hand(install, path, sql))


def _back_up_older(install, why=Why.HAND):
    """Back up the first household as the version before this one left it."""

    def downgrade(path):
        engine = open_existing_engine(
            path, install.registry.server_key.for_household(install.first)
        )
        config = alembic_config()
        with engine.connect() as connection:
            connection.connection.driver_connection.execute("PRAGMA foreign_keys=OFF")
            with connection.begin():
                config.attributes["connection"] = connection
                command.downgrade(config, "0013")
        engine.dispose()

    return _back_up_after(install, downgrade, why)


# Putting it back


def test_restore_brings_back_the_data(install, tmp_path):
    backup = _back_up(install)
    other = _file(install, install.second).read_bytes()

    def change(session):
        session.scalars(select(Activity)).one().amount = Decimal(999)
        session.add(_account("Test Brokerage"))

    _write(install, change)

    restored = _restore(install, backup)

    assert _read(install, select(Activity.amount)) == [(Decimal(100),)]
    assert _read(install, select(Account.name)) == [("Test Cash",)]
    assert restored.people == [
        RestoredPerson(EDITOR, "editor", None),
        RestoredPerson(VIEWER, "viewer", LAST_DAY),
    ]
    assert restored.kept_out == []
    made = _safety_backup(install)
    assert made.manifest.problems == {}
    query = "SELECT name FROM account ORDER BY id"
    assert _in_backup(install, made, query, tmp_path / "copy.sqlite3") == [
        ("Test Cash",),
        ("Test Brokerage",),
    ]
    assert _file(install, install.second).read_bytes() == other
    assert [entry.name for entry in install.registry.households()] == [FIRST_NAME, SECOND_NAME]
    assert list(install.settings.work_dir.iterdir()) == []
    _write(install, _add_person())


def test_an_older_backup_is_brought_up_to_date(install):
    backup = _back_up_older(install)

    restored = _restore(install, backup)

    assert [person.role for person in restored.people] == ["editor", "viewer"]
    assert _can_open(install, install.editor)


def test_a_household_the_start_could_not_back_up_can_be_restored(install, tmp_path):
    """It's older and can't be opened, so it isn't updated. What's restored is up to date."""
    backup = _back_up_older(install)
    install.registry.close()
    make_older(install.settings, install.first)
    aside = _file(install).rename(tmp_path / "aside")
    with closing(HouseholdRegistry(install.settings)) as install.registry:
        aside.rename(_file(install))
        with pytest.raises(HouseholdUnavailable):
            install.registry.open(install.first)

        restored = _restore(install, backup)

        assert [person.name for person in restored.people] == [EDITOR, VIEWER]
        assert _read(install, select(Account.name)) == [("Test Cash",)]
        _write(install, _add_person())


def test_todays_log_stays(install):
    backup = _back_up(install)
    _log_something(install)
    today = _log(install)

    _restore(install, backup)

    assert _log(install)[:-1] == today
    query = select(SecurityEvent).order_by(SecurityEvent.id.desc()).limit(1)
    [(event,)] = _read(install, query)
    assert (event.actor_kind, event.action) == ("maintenance", "household_restored")
    assert event.detail == "20260102T030405Z"


def test_unused_invites_stop_working(install):
    token = _invite(install, NEW_EMAIL)
    backup = _back_up(install)
    assert read_household_invite(install.registry, token)

    _restore(install, backup)

    with pytest.raises(InvalidInvite):
        read_household_invite(install.registry, token)
    used = _read(install, select(Invite.email_key).order_by(Invite.email_key))
    assert used == [(EDITOR_EMAIL,), (VIEWER_EMAIL,)]


def test_prepare_leaves_people_and_the_log_when_not_given_any(install, tmp_path):
    """Restoring everything uses it so: the accounts file comes from the same backup."""
    backup = _back_up(install)
    today = _log(install)
    target, key = tmp_path / "copy.sqlite3", install.registry.server_key

    assert take_out(backup, install.first, target, key) == FIRST_NAME
    dropped = prepare_household(target, install.first, key, backup.made_at)

    assert dropped == []
    members = _by_hand(install, target, "SELECT user_id FROM membership")
    assert {row[0] for row in members} == {install.editor, install.viewer}
    log = _by_hand(install, target, "SELECT * FROM security_event ORDER BY id")
    assert log[:-1] == today
    assert _by_hand(install, target, "SELECT name FROM household") == [(FIRST_NAME,)]


# Who gets in


@pytest.mark.parametrize("link_left", [False, True])
def test_someone_removed_since_stays_out(link_left, install):
    backup = _back_up(install)
    _remove_member(install, install.editor)
    if not link_left:
        install.directory.remove_household(install.editor, install.first)
    assert not _can_open(install, install.editor)

    restored = _restore(install, backup)

    assert not _can_open(install, install.editor)
    assert _members(install) == _links(install) == {install.viewer}
    assert [person.name for person in restored.people] == [VIEWER]
    assert restored.kept_out == [EDITOR]
    assert _can_open(install, install.editor, install.second)
    assert _links(install, install.second) == {install.editor}


def test_access_that_ran_out_stays_out(install, monkeypatch):
    backup = _back_up(install)
    with monkeypatch.context() as patch:
        patch.setattr(people_access, "household_today", lambda _session: date(2020, 1, 1))
        _change(install, install.editor, "viewer", date(2020, 1, 2))
    assert not _can_open(install, install.editor)

    restored = _restore(install, backup)

    assert not _can_open(install, install.editor)
    assert _members(install) == _links(install) == {install.viewer}
    assert restored.kept_out == [EDITOR]


def test_the_last_day_still_counts(install):
    """Until the day ends in the household's own time zone, which is behind UTC here."""
    now = datetime(2099, 1, 1, 3, tzinfo=UTC)
    backup = _back_up(install)
    _change(install, install.editor, "viewer", date(2098, 12, 31))

    assert _restore(install, backup, now=now).kept_out == []


def test_a_last_day_in_the_backup_that_has_passed_is_named(install):
    """They could open it today and can't after, though their membership and link both stay."""
    backup = _back_up_with(
        "UPDATE membership SET viewer_until = '2020-01-01' WHERE role = 'viewer'"
    )(install)
    assert _can_open(install, install.viewer)

    restored = _restore(install, backup)

    assert [person.name for person in restored.people] == [EDITOR]
    assert restored.kept_out == [VIEWER]
    assert not _can_open(install, install.viewer)
    assert install.viewer in _members(install) & _links(install)


def test_someone_added_since_needs_a_new_invite(install):
    backup = _back_up(install)
    added = _join(install, NEW_EMAIL, NEW)
    admin = _join(install, "second-admin@example.test", "Second Admin")
    _make_admin(install, admin)

    restored = _restore(install, backup)

    assert not _can_open(install, added)
    assert _can_open(install, admin)
    assert _members(install) == _links(install) == {install.editor, install.viewer}
    assert restored.kept_out == [NEW]
    assert [person.name for person in restored.people] == [EDITOR, VIEWER]
    assert _can_open(install, _join(install, NEW_EMAIL, NEW))


def test_undoing_a_restore_names_who_is_left_out(install):
    backup = _back_up(install)
    added = _join(install, NEW_EMAIL, NEW)
    _write(install, _add_person())
    _restore(install, backup)
    undo = _safety_backup(install)

    restored = _restore(install, undo)

    assert _read(install, select(Person.name)) == [("Filled Person",)]
    assert restored.kept_out == [NEW]
    assert not _can_open(install, added)
    assert _actions(install)[-2:] == ["household_restored"] * 2


def test_a_deleted_account_does_not_come_back(install):
    backup = _back_up(install)
    delete_account(
        install.registry,
        install.directory,
        approver=install.admin,
        approver_session=_session(install),
        user_id=install.editor,
        confirmed=True,
    )

    restored = _restore(install, backup)

    assert install.directory.get(install.editor) is None
    assert _members(install) == _links(install) == {install.viewer}
    assert restored.kept_out == []  # There's no account to name.


def test_an_old_role_comes_back_and_is_shown(install):
    backup = _back_up(install)
    _change(install, install.editor, "viewer")

    restored = _restore(install, backup)

    assert restored.people[0] == RestoredPerson(EDITOR, "editor", None)
    query = select(Membership.role).where(Membership.user_id == install.editor)
    assert _read(install, query) == [("editor",)]


def test_an_admin_who_was_taken_out_gets_no_role_back(install):
    """Only being an Admin lets them in, so when that ends they must be out."""
    backup = _back_up(install)
    _make_admin(install, install.editor)
    _remove_member(install, install.editor)

    restored = _restore(install, backup)

    assert _can_open(install, install.editor)
    assert install.editor not in _members(install) | _links(install)
    assert restored.kept_out == []
    install.directory.set_admin(install.editor, False)
    assert not _can_open(install, install.editor)


@pytest.mark.parametrize("file_kept", [True, False])
def test_a_household_not_listed_opens_only_for_admins(file_kept, install):
    backup = _back_up(install)
    _log_something(install)
    HouseholdList(install.settings).remove(install.first)
    if not file_kept:
        _file(install).unlink()

    restored = _restore(install, backup)

    assert restored.people == []
    assert restored.kept_out == [EDITOR, VIEWER]
    assert _members(install) == _links(install) == set()
    assert _can_open(install, install.admin)
    assert not _can_open(install, install.editor)
    assert _can_open(install, install.editor, install.second)
    names = {entry.id: entry.name for entry in install.registry.households()}
    assert names == {install.first: FIRST_NAME, install.second: SECOND_NAME}
    assert _safety_backup(install).good_for(install.first) is file_kept
    assert ("command_run" in _actions(install)) is file_kept


def test_a_household_not_listed_can_take_a_new_name(install):
    backup = _back_up(install)
    HouseholdList(install.settings).remove(install.first)
    install.registry.create(FIRST_NAME.upper())

    _restore(install, backup, name="Another household")

    assert install.registry.households()[-1].name == "Another household"
    assert _read(install, select(Household.name)) == [("Another household",)]


def _damage(install):
    data = _file(install).read_bytes()
    _file(install).write_bytes(data[: len(data) // 2])


@pytest.mark.parametrize("problem", ["damaged", "missing"])
def test_a_damaged_household_can_be_restored(problem, install):
    """Only for Admins: it can't say who had access, and a link may be left from someone removed."""
    backup = _back_up(install)
    _remove_member(install, install.viewer)
    assert _links(install) == {install.editor, install.viewer}
    _write(install, _add_person())
    if problem == "damaged":
        _damage(install)
    else:
        _file(install).unlink()

    restored = _restore(install, backup)

    assert _safety_backup(install).manifest.problems == {install.first: problem}
    assert _read(install, select(Account.name)) == [("Test Cash",)]
    assert _members(install) == _links(install) == set()
    assert restored.people == []
    assert restored.kept_out == [EDITOR, VIEWER]
    assert not _can_open(install, install.editor)
    assert not _can_open(install, install.viewer)
    assert _can_open(install, install.admin)
    assert _can_open(install, install.editor, install.second)
    assert _actions(install)[-1] == "household_restored"


def test_a_damaged_household_keeps_its_links_when_the_restore_fails(install, monkeypatch):
    backup = _back_up(install)
    _damage(install)
    links = _links(install)
    monkeypatch.setattr(install.registry, "replace_file", _fail(RuntimeError("synthetic")))

    with pytest.raises(RuntimeError):
        _restore(install, backup)

    assert _links(install) == links == {install.editor, install.viewer}


def test_a_busy_accounts_file_does_not_matter_with_nobody_to_unlink(install, monkeypatch, caplog):
    backup = _back_up(install)
    monkeypatch.setattr(install.directory, "transaction", _fail(DatabaseBusy()))

    assert _restore(install, backup).kept_out == []

    assert "Links not removed" not in caplog.text


def test_a_household_in_gone_keeps_todays_log(install, tmp_path):
    backup = _back_up(install)
    install.registry.open(install.first)
    replacement = tmp_path / "replacement.sqlite3"
    shutil.copyfile(_file(install), replacement)
    columns = "(at, actor_kind, action)"
    values = "('2026-12-20', 'maintenance', 'command_run')"
    _by_hand(install, replacement, f"INSERT INTO security_event {columns} VALUES {values}")
    os.replace(replacement, _file(install))
    with pytest.raises(HouseholdUnavailable):
        install.registry.open(install.first)

    _restore(install, backup)

    assert _actions(install)[-2:] == ["command_run", "household_restored"]


# Refusing and failing


def _write_damaged_archive(install):
    """A backup that says it's sound, with a household whose pages aren't."""
    data = bytearray(_file(install).read_bytes())
    data[-2000] ^= 1
    path = install.settings.data_dir.parent / "copy.sqlite3"
    path.write_bytes(data)
    manifest = Manifest(MADE_AT, Why.HAND, "0.1.0", (install.first,), {ACCOUNTS: "missing"})
    return write_archive(install.settings.backup_folder, manifest, {install.first: path})


def _back_up_damaged(install):
    return _back_up_after(install, lambda path: path.write_bytes(path.read_bytes()[:5000]))


def _change_an_entry(install):
    """Change one byte of the household in the ZIP, whose checksum then doesn't match."""
    backup = _back_up(install)
    with zipfile.ZipFile(backup.path) as written:
        start = written.getinfo(f"households/{install.first}.sqlite3").header_offset
    data = bytearray(backup.path.read_bytes())
    data[start + 5000] ^= 1
    backup.path.write_bytes(data)
    return backup


def _half_a_backup(install):
    backup = _back_up(install)
    backup.path.write_bytes(b"half a backup")
    return backup


def _from_another_server(install):
    root = install.settings.data_dir.parent / "other"
    root.mkdir()
    settings = Settings(
        data_dir=root / "data",
        key_file=write_key_file(root / "other.key"),
        backup_dir=install.settings.backup_folder,
    )
    with (
        closing(HouseholdRegistry(settings)) as registry,
        closing(UserDirectory(settings)) as directory,
    ):
        install.asked = registry.create("Other household")
        return _back_up(SimpleNamespace(registry=registry, directory=directory))


REFUSALS = {
    "unreadable": ("unreadable", _half_a_backup),
    "not-there": ("not_in_backup", _back_up),
    "marked-damaged": ("damaged", _back_up_damaged),
    "damaged-page": ("damaged", _write_damaged_archive),
    "changed-byte": ("damaged", _change_an_entry),
    "another-id": ("damaged", _back_up_with(f"UPDATE household SET uid = '{'a' * 16}'")),
    "no-version": ("damaged", _back_up_with("DELETE FROM alembic_version")),
    "another-key": ("other_key", _from_another_server),
    "newer": ("newer", _back_up_with("UPDATE alembic_version SET version_num = '9999'")),
    "name-listed": ("name_not_needed", _back_up),
    "name-invalid": ("name_invalid", _back_up),
    "own-name-invalid": (
        "name_invalid",
        _back_up_with("UPDATE household SET name = char(8203)"),
    ),
    "name-taken": ("name_taken", _back_up),
    "own-name-taken": (
        "name_taken",
        _back_up_with(f"UPDATE household SET name = '{SECOND_NAME.upper()}'"),
    ),
}
ASKED_NAMES = {
    "name-listed": "Another household",
    "name-invalid": "\u2028",
    "name-taken": SECOND_NAME.upper(),
}


@pytest.mark.parametrize("case", REFUSALS)
def test_refusals_change_nothing(case, install):
    code, make = REFUSALS[case]
    install.asked = "a" * 16 if case == "not-there" else install.first
    backup = make(install)
    if code in ("name_invalid", "name_taken"):
        HouseholdList(install.settings).remove(install.first)
    before = _everything(install)

    with pytest.raises(RestoreRefused) as raised:
        _restore(install, backup, install.asked, name=ASKED_NAMES.get(case))

    assert raised.value.code == code
    assert raised.value.args == (code,)
    assert raised.value.__cause__ is raised.value.__context__ is None
    assert _everything(install) == before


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


@pytest.mark.parametrize("step", ["safety-backup", "extract", "check", "update", "swap"])
def test_a_failure_at_each_step_changes_nothing(step, install, monkeypatch):
    backup = _back_up(install)
    _write(install, _add_person())
    files = {path: path.read_bytes() for path in (_file(install), _file(install, install.second))}
    listed, links = install.registry.households(), _links(install)
    full_disk = _fail(OSError(errno.ENOSPC, "synthetic", "/private/path"))
    expected = BackupFailed
    with monkeypatch.context() as patch:
        if step == "safety-backup":
            patch.setattr(full, "write_archive", full_disk)
        elif step == "extract":  # After the accounts file, which shows whether the key fits.
            patch.setattr(restore, "extract", _on_call(2, restore.extract, full_disk))
        elif step == "check":  # The last one, of the file that's ready.
            damaged = _fail(restore.DamagedDatabase())
            patch.setattr(restore, "check_database", _on_call(2, restore.check_database, damaged))
        elif step == "update":
            patch.setattr(restore, "migrate", _fail(RuntimeError("synthetic")))
            expected = RuntimeError
        else:  # After the one that names the safety backup.
            patch.setattr(registry_module.os, "replace", _on_call(2, os.replace, full_disk))

        with pytest.raises(expected) as raised:
            _restore(install, backup)

    if expected is BackupFailed:
        assert raised.value.code == ("copy_failed" if step == "check" else "no_space")
        assert raised.value.__cause__ is raised.value.__context__ is None
    assert {path: path.read_bytes() for path in files} == files
    assert (install.registry.households(), _links(install)) == (listed, links)
    assert list(install.settings.work_dir.iterdir()) == []
    assert _can_open(install, install.editor)
    _write(install, _add_person())


def test_a_failure_after_the_swap_still_counts(install, monkeypatch, caplog):
    backup = _back_up(install)
    added = _join(install, NEW_EMAIL, NEW)
    real = restore._unlink

    def busy_after_the_swap(directory, household_id, user_ids):
        if added in user_ids:
            raise DatabaseBusy
        real(directory, household_id, user_ids)

    monkeypatch.setattr(restore, "_unlink", busy_after_the_swap)

    restored = _restore(install, backup)

    assert "household_restored" in _actions(install)
    assert restored.kept_out == [NEW]
    assert "DatabaseBusy" in caplog.text
    assert added in _links(install)
    assert not _can_open(install, added)


@pytest.mark.parametrize("step", ["list", "open"])
def test_a_restore_that_cannot_be_opened_says_it_happened(step, install, monkeypatch):
    backup = _back_up(install)
    _write(install, _add_person())
    if step == "list":
        HouseholdList(install.settings).remove(install.first)
        monkeypatch.setattr(install.registry._households, "add", _fail(OSError("synthetic")))
    else:
        monkeypatch.setattr(registry_module, "migrate", _fail(RuntimeError("synthetic")))

    with pytest.raises(RestoredNotOpened) as raised:
        _restore(install, backup)

    assert raised.value.__cause__ is raised.value.__context__ is None
    assert _by_hand(install, _file(install), "SELECT name FROM person") == []


def test_an_update_backup_of_older_files_is_accepted(install, monkeypatch):
    """The newer version makes it, before it changes the files."""
    monkeypatch.setattr(full, "__version__", "9999")
    backup = _back_up_older(install, Why.UPDATE)
    assert backup.manifest.duckets == "9999"

    assert len(_restore(install, backup).people) == 2


def test_the_backup_is_read_again(install):
    """What was listed a while ago may be another file by now."""
    backup = _back_up(install)
    listed = Backup(backup.path, backup.made_at, backup.why, None)

    assert _restore(install, listed).kept_out == []
    assert read_backup(backup.path) == backup


def test_what_was_checked_is_what_is_restored(install, tmp_path, monkeypatch):
    """Another good backup may take its place meanwhile."""
    backup = _back_up(install)
    checked, other = tmp_path / "checked.zip", tmp_path / "other.zip"
    backup.path.rename(checked)
    _write(install, _add_person())
    assert _back_up(install).path == backup.path
    backup.path.rename(other)
    checked.rename(backup.path)
    real = restore.make_full_backup

    def change_places(*args, **kwargs):
        other.replace(backup.path)
        return real(*args, **kwargs)

    monkeypatch.setattr(restore, "make_full_backup", change_places)

    _restore(install, backup)

    assert not other.exists()
    assert _read(install, select(Person.name)) == []


def test_a_backup_in_the_working_folder_is_refused_and_kept(install):
    """A restore empties that folder first."""
    settings = install.settings
    backup = _back_up(install)
    settings.work_dir.mkdir(exist_ok=True)
    path = settings.households_dir / ".." / settings.work_dir.name / backup.path.name
    backup.path.rename(path)

    with pytest.raises(RestoreRefused) as raised:
        _restore(install, read_backup(path))

    assert raised.value.code == "unreadable"
    assert path.exists()


def test_nothing_private_is_logged(install, caplog):
    caplog.set_level(logging.DEBUG)
    backup = _back_up(install)
    _join(install, NEW_EMAIL, NEW)

    _restore(install, backup)

    for private in (FIRST_NAME, EDITOR, NEW, "example.test", str(install.settings.data_dir)):
        assert private not in caplog.text


# At the same time as other work


def test_saves_wait_during_a_restore(install, tmp_path):
    """Every save that said it worked is in the safety backup or in the restored household."""
    backup = _back_up(install)
    saved, stop = [], threading.Event()

    def keep_saving():
        number = 0
        while not stop.is_set():
            number += 1
            try:
                _write(install, _add_person(f"Filled Person {number}"))
            except (HouseholdBusy, HouseholdUnavailable):
                continue
            saved.append(f"Filled Person {number}")

    def wait_for_saves(more):
        enough, deadline = len(saved) + more, time.monotonic() + 10
        while len(saved) < enough and time.monotonic() < deadline:
            time.sleep(0.01)
        assert len(saved) >= enough

    with ThreadPoolExecutor(max_workers=1) as executor:
        saving = executor.submit(keep_saving)
        try:
            wait_for_saves(3)
            _restore(install, backup)
            wait_for_saves(3)
        finally:
            stop.set()
        saving.result(timeout=10)

    query = "SELECT name FROM person"
    rows = _in_backup(install, _safety_backup(install), query, tmp_path / "copy.sqlite3")
    before = {row[0] for row in rows}
    after = {row[0] for row in _read(install, text(query))}
    assert before and after
    assert set(saved) == before | after
    assert not before & after


@pytest.mark.parametrize("has_account", [False, True])
def test_an_invite_accepted_during_a_restore(has_account, install, monkeypatch):
    if has_account:
        install.directory.create_user(NEW_EMAIL, NEW)
    token = _invite(install, NEW_EMAIL)
    backup = _back_up(install)
    real = restore.prepare_household

    with ThreadPoolExecutor(max_workers=1) as executor:
        accepting = []

        def prepare(*args, **kwargs):
            accepting.append(executor.submit(_accept, install, token, NEW_EMAIL, NEW))
            with pytest.raises(TimeoutError):
                accepting[0].result(timeout=0.3)
            return real(*args, **kwargs)

        monkeypatch.setattr(restore, "prepare_household", prepare)
        _restore(install, backup)

        with pytest.raises(HouseholdBusy):
            accepting[0].result(timeout=5)

    assert _links(install) == _members(install) == {install.editor, install.viewer}
    assert (install.directory.find(NEW_EMAIL) is not None) is has_account
    with pytest.raises(InvalidInvite):
        _accept(install, token, NEW_EMAIL, NEW)


def test_admin_changes_wait_during_a_restore(install, monkeypatch):
    monkeypatch.setattr(people_access, "ADMIN_CHANGE_WAIT_SECONDS", 0.1)
    backup = _back_up(install)
    real = restore.prepare_household
    tried = []

    def prepare(*args, **kwargs):
        with pytest.raises(HouseholdBusy):
            _make_admin(install, install.editor)
        tried.append(True)
        return real(*args, **kwargs)

    monkeypatch.setattr(restore, "prepare_household", prepare)

    _restore(install, backup)

    assert tried
    assert not install.directory.get(install.editor).is_admin
