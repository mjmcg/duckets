from contextlib import contextmanager
from datetime import date

import pytest
from sqlalchemy import text

from duckets.auth.directory import SignedOut, UserDirectory
from duckets.auth.sessions import SessionStore
from duckets.models.access import NotAllowed, Principal, Role
from duckets.services.people_access import (
    InvalidAccessInput,
    change_user,
    create_admin_invite,
    create_reset,
    revoke_admin_invite,
)

OWNER_ID = "aaaaaaaaaaaaaaaa"
MEMBER_ID = "bbbbbbbbbbbbbbbb"


@pytest.fixture
def directory(settings):
    directory = UserDirectory(settings)
    yield directory
    directory.close()


def test_role_change_to_member_clears_viewer_date(session, directory):
    session.execute(
        text(
            """
            INSERT INTO membership (user_id, role, viewer_until, created_at)
            VALUES (:owner, 'owner', NULL, '2026-12-20'),
                   (:member, 'view_only', '2030-01-01', '2026-12-20')
            """
        ),
        {"owner": OWNER_ID, "member": MEMBER_ID},
    )
    change_user(
        session,
        directory,
        Principal(OWNER_ID, "cccccccccccccccc", False, Role.OWNER),
        MEMBER_ID,
        role_value="member",
        role_supplied=True,
        viewer_until=None,
        viewer_until_supplied=False,
    )
    assert session.execute(
        text(
            """
            SELECT role, viewer_until
            FROM membership
            WHERE user_id = :user_id
            """
        ),
        {"user_id": MEMBER_ID},
    ).one() == ("member", None)


def test_role_edit_on_dated_viewer_keeps_the_date(session, directory):
    session.execute(
        text(
            """
            INSERT INTO membership (user_id, role, viewer_until, created_at)
            VALUES (:member, 'view_only', '2030-01-01', '2026-12-20')
            """
        ),
        {"member": MEMBER_ID},
    )
    change_user(
        session,
        directory,
        Principal(OWNER_ID, "cccccccccccccccc", False, Role.OWNER),
        MEMBER_ID,
        role_value=None,
        role_supplied=False,
        viewer_until=None,
        viewer_until_supplied=False,
    )
    assert (
        session.execute(
            text("SELECT viewer_until FROM membership WHERE user_id = :user_id"),
            {"user_id": MEMBER_ID},
        ).scalar_one()
        == "2030-01-01"
    )


def test_explicit_null_clears_date_when_a_viewer_becomes_member(session, directory):
    session.execute(
        text(
            """
            INSERT INTO membership (user_id, role, viewer_until, created_at)
            VALUES (:member, 'view_only', '2030-01-01', '2026-12-20')
            """
        ),
        {"member": MEMBER_ID},
    )
    change_user(
        session,
        directory,
        Principal(OWNER_ID, "cccccccccccccccc", False, Role.OWNER),
        MEMBER_ID,
        role_value="member",
        role_supplied=True,
        viewer_until=None,
        viewer_until_supplied=True,
    )
    assert session.execute(
        text("SELECT role, viewer_until FROM membership WHERE user_id = :user_id"),
        {"user_id": MEMBER_ID},
    ).one() == ("member", None)


def test_past_viewer_date_is_refused(session, directory):
    session.execute(
        text(
            """
            INSERT INTO membership (user_id, role, viewer_until, created_at)
            VALUES (:owner, 'owner', NULL, '2026-12-20'),
                   (:member, 'member', NULL, '2026-12-20')
            """
        ),
        {"owner": OWNER_ID, "member": MEMBER_ID},
    )
    with pytest.raises(InvalidAccessInput, match="past"):
        change_user(
            session,
            directory,
            Principal(OWNER_ID, "cccccccccccccccc", False, Role.OWNER),
            MEMBER_ID,
            role_value="view_only",
            role_supplied=True,
            viewer_until=date(2000, 1, 1),
            viewer_until_supplied=True,
        )


def test_change_user_says_whether_the_end_date_changed(session, directory):
    session.execute(
        text(
            """
            INSERT INTO membership (user_id, role, viewer_until, created_at)
            VALUES (:member, 'member', NULL, '2026-12-20')
            """
        ),
        {"member": MEMBER_ID},
    )

    def change(role, until, *, sends_date=True):
        return change_user(
            session,
            directory,
            Principal(OWNER_ID, "cccccccccccccccc", False, Role.OWNER),
            MEMBER_ID,
            role_value=role,
            role_supplied=role is not None,
            viewer_until=until,
            viewer_until_supplied=sends_date,
        )

    assert change("view_only", date(2999, 1, 1)) == (True, True)
    assert change("view_only", date(2999, 1, 1)) == (True, False)
    assert change(None, date(2999, 2, 2)) == (True, True)
    assert change("view_only", None, sends_date=False) == (True, False)
    assert change("view_only", None) == (True, True)
    assert change("view_only", None) == (True, False)
    assert change("view_only", date(2999, 1, 1)) == (True, True)
    assert change("member", None, sends_date=False) == (True, True)


@pytest.mark.parametrize("loss", ["signed-out", "demoted"])
@pytest.mark.parametrize("action", ["invite", "revoke", "reset"])
def test_admin_links_are_refused_after_the_wait(directory, monkeypatch, action, loss):
    sessions = SessionStore(directory)
    admin_id = directory.create_user("admin@example.test", "Admin")
    other_id = directory.create_user("other@example.test", "Other Admin")
    directory.set_admin(other_id, True)
    _token, record = sessions.start(
        admin_id, kind="browser", how="password", address="127.0.0.1", device="Admin browser"
    )
    _token, other = sessions.start(
        other_id, kind="browser", how="password", address="127.0.0.1", device="Other browser"
    )
    approver = {"approver": admin_id, "approver_session": record.id}
    by_other = {"approver": other_id, "approver_session": other.id}
    waiting = create_admin_invite(directory, **by_other, email="waiting@example.test")
    create_reset(directory, **by_other, user_id=other_id)

    def links():
        with directory.read() as connection:
            return [
                connection.exec_driver_sql(f"SELECT * FROM {table} ORDER BY id").all()
                for table in ("admin_invite", "reset_token")
            ]

    act = {
        "invite": lambda: create_admin_invite(directory, **approver, email="new@example.test"),
        "revoke": lambda: revoke_admin_invite(directory, **approver, invite_id=waiting.id),
        "reset": lambda: create_reset(directory, **approver, user_id=other_id),
    }[action]
    before = links()
    original = directory.transaction

    @contextmanager
    def lose_it_while_waiting():
        with original() as connection:
            if loss == "signed-out":
                connection.exec_driver_sql("DELETE FROM session WHERE id = ?", (record.id,))
            else:
                connection.exec_driver_sql("UPDATE user SET is_admin = 0 WHERE id = ?", (admin_id,))
        with original() as connection:
            yield connection

    monkeypatch.setattr(directory, "transaction", lose_it_while_waiting)

    with pytest.raises(SignedOut if loss == "signed-out" else NotAllowed):
        act()

    assert links() == before
