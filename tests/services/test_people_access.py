from datetime import date

import pytest
from sqlalchemy import text

from duckets.auth.directory import UserDirectory
from duckets.models.access import Principal, Role
from duckets.services.people_access import InvalidAccessInput, change_user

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
