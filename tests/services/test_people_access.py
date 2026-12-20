from datetime import date

import pytest
from sqlalchemy import text

from duckets.auth.directory import UserDirectory
from duckets.models.access import Principal, Role
from duckets.services.people_access import (
    InvalidAccessInput,
    UnknownPerson,
    change_user,
    ensure_household_user,
)

OWNER_ID = "aaaaaaaaaaaaaaaa"
MEMBER_ID = "bbbbbbbbbbbbbbbb"


def test_role_change_to_member_clears_viewer_date(session):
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


def test_past_viewer_date_is_refused(session):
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
            Principal(OWNER_ID, "cccccccccccccccc", False, Role.OWNER),
            MEMBER_ID,
            role_value="view_only",
            role_supplied=True,
            viewer_until=date(2000, 1, 1),
            viewer_until_supplied=True,
        )


def test_install_admin_row_alone_does_not_make_a_session_manageable(
    session,
    settings,
):
    directory = UserDirectory(settings)
    try:
        directory.create_user("real-admin@example.test", "Real Admin")
        user_id = directory.create_user("stale-admin@example.test", "Stale Admin")
        session.execute(
            text(
                """
                INSERT INTO install_admin (user_id, added_at)
                VALUES (:user_id, '2026-12-20')
                """
            ),
            {"user_id": user_id},
        )
        with pytest.raises(UnknownPerson):
            ensure_household_user(session, directory, user_id)
    finally:
        directory.close()
