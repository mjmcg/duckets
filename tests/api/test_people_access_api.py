import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from duckets.api import auth as auth_api
from duckets.api import deps
from duckets.api.access import household_read_authority
from duckets.auth.directory import DatabaseBusy, UnknownUser
from duckets.households.errors import HouseholdBusy, UnknownHousehold
from duckets.services import people_access
from duckets.services.people_access import set_admin
from tests.api.conftest import _signed_client, was
from tests.api.test_access import _stored, _waiting
from tests.api.test_admin_api import _dump, _session_id
from tests.conftest import connect_accounts
from tests.households.test_store import HIDDEN, VARIATION_MARKS


def test_get_users_lists_people_and_trusted_admin(api_client, hh, admin_user_id):
    response = api_client.get(f"{hh}/access/users")
    assert response.status_code == 200
    assert response.json()["users"] == [
        {
            "id": admin_user_id,
            "email": "admin@example.test",
            "display_name": "Admin",
            "role": "admin",
            "viewer_until": None,
        }
    ]


@pytest.mark.parametrize(
    "path",
    ["/access/users", "/access/invites", "/access/users/{user_id}/sessions", "/security-log"],
)
def test_an_admin_demoted_while_the_household_opens_reads_nothing(
    api_app, client_as, household_id, hh, admin_user_id, monkeypatch, path
):
    _admin_with_role(api_app, household_id, None)  # The last Admin can't stop being one.
    client = client_as("admin")
    url = f"{hh}{path.format(user_id=client_as('viewer').user_id)}"
    assert client.get(url).status_code == 200
    open_household = api_app.state.households.open

    def open_and_demote(opened_id):
        household = open_household(opened_id)
        api_app.state.directory.set_admin(admin_user_id, False)
        return household

    monkeypatch.setattr(api_app.state.households, "open", open_and_demote)

    response = client.get(url)

    assert response.status_code == 403
    assert response.json()["error"]["code"] == "not_allowed"


@pytest.mark.parametrize("path", ["/accounts", "/imports", "/settings/household"])
def test_a_viewer_still_reads_what_viewers_may(client_as, hh, path):
    assert client_as("viewer").get(f"{hh}{path}").status_code == 200


@pytest.mark.parametrize("path", ["/accounts", "/imports", "/prices/status"])
@pytest.mark.parametrize(
    ("role", "lost", "status", "code"),
    [
        ("editor", "signed out", 401, "signed_out"),
        ("viewer", "signed out", 401, "signed_out"),
        ("editor", "removed", 404, "unknown_household"),
        ("viewer", "removed", 404, "unknown_household"),
        ("admin", "made an ordinary user", 404, "unknown_household"),
    ],
)
def test_access_lost_while_the_household_opens_reads_nothing(
    api_app, client_as, household_id, hh, monkeypatch, path, role, lost, status, code
):
    _admin_with_role(api_app, household_id, None)  # The last Admin can't stop being one.
    client = client_as(role)
    directory = api_app.state.directory
    registry = api_app.state.households
    open_household = registry.open
    opened = []

    def lose_access(household):
        if lost == "signed out":
            [session] = api_app.state.sessions.list(client.user_id)
            api_app.state.sessions.end(session.id, by=session.id)
        elif lost == "removed":
            directory.remove_household(client.user_id, household_id)
            with household.engine.begin() as connection:
                connection.execute(
                    text("DELETE FROM membership WHERE user_id = :id"), {"id": client.user_id}
                )
        else:
            directory.set_admin(client.user_id, False)

    def open_slowly(opened_id):
        household = open_household(opened_id)
        opened.append(opened_id)
        if len(opened) == 2:  # The first is the route's own check; this one is for its session.
            lose_access(household)
        return household

    monkeypatch.setattr(registry, "open", open_slowly)

    response = client.get(f"{hh}{path}")

    assert response.status_code == status
    assert response.json()["error"]["code"] == code


@pytest.mark.parametrize("role", ["admin", "editor", "viewer"])
def test_a_read_checked_twice_counts_as_one_use(api_app, client_as, hh, monkeypatch, role):
    client = client_as(role)
    lookup = api_app.state.sessions.lookup
    touches = []

    def recorded(token, now, *, touch=True):
        touches.append(touch)
        return lookup(token, now, touch=touch)

    monkeypatch.setattr(api_app.state.sessions, "lookup", recorded)

    assert client.get(f"{hh}/imports").status_code == 200
    assert touches == [True, False]


def test_people_with_one_name_are_told_apart_by_email(api_app, api_client, household_id, hh):
    directory = api_app.state.directory
    editor_id = _person_with(api_app, household_id, *EDITOR)
    admin_id = directory.create_user("namesake@example.test", "Person")
    directory.set_admin(admin_id, True)

    people = api_client.get(f"{hh}/access/users").json()["users"]

    assert {
        person["id"]: person["email"] for person in people if person["display_name"] == "Person"
    } == {editor_id: "person@example.test", admin_id: "namesake@example.test"}


@pytest.mark.parametrize(
    ("asked", "message"),
    [
        ({"role": "editor", "viewer_until": "2999-01-01"}, "Only a Viewer can have a last day."),
        ({"role": "viewer", "viewer_until": "2000-01-01"}, "The last day can't be in the past."),
    ],
    ids=["not-a-viewer", "past"],
)
def test_a_refused_last_day_says_why(api_app, api_client, household_id, hh, asked, message):
    user_id = _person_with(api_app, household_id, *EDITOR)

    invited = api_client.post(f"{hh}/access/invites", json={"email": "sam@example.test", **asked})
    changed = api_client.patch(f"{hh}/access/users/{user_id}", json={**asked, **was(*EDITOR)})

    for refused in (invited, changed):
        assert refused.status_code == 422
        assert refused.json() == {"error": {"code": "invalid", "message": message}}


def _admin_with_role(api_app, household_id, role):
    """A second Admin, with a household role too when `role` is given."""
    user_id = api_app.state.directory.create_user("second-admin@example.test", "Second Admin")
    api_app.state.directory.set_admin(user_id, True)
    if role is not None:
        api_app.state.directory.add_household(user_id, household_id)
        with api_app.state.households.open(household_id).factory() as session:
            session.execute(
                text(
                    """
                    INSERT INTO membership (user_id, role, viewer_until, created_at)
                    VALUES (:user_id, :role, NULL, '2026-12-23')
                    """
                ),
                {"user_id": user_id, "role": role},
            )
            session.commit()
    return user_id


@pytest.mark.parametrize("role", [None, "editor"])
def test_people_list_shows_every_admin_as_admin(
    api_app, api_client, household_id, hh, admin_user_id, role
):
    second_id = _admin_with_role(api_app, household_id, role)

    listed = api_client.get(f"{hh}/access/users").json()["users"]

    assert [(person["id"], person["role"]) for person in listed] == [
        (admin_user_id, "admin"),
        (second_id, "admin"),
    ]


def test_removing_an_admin_from_a_household_keeps_them_an_admin(
    api_app, api_client, household_id, hh
):
    target_id = _admin_with_role(api_app, household_id, "editor")

    removed = api_client.delete(f"{hh}/access/users/{target_id}")

    assert removed.status_code == 204
    assert api_app.state.directory.get(target_id).is_admin is True
    assert api_app.state.directory.household_ids(target_id) == []
    with api_app.state.households.open(household_id).factory() as session:
        assert session.execute(text("SELECT user_id FROM membership")).all() == []
    with closing(_signed_client(api_app, target_id)) as target:
        assert target.get(f"{hh}/accounts").status_code == 200


def test_removing_an_admin_with_no_household_role_is_404(api_app, api_client, hh):
    target_id = api_app.state.directory.create_user("no-role@example.test", "No Role")
    promoted = api_client.patch(f"/api/admin/users/{target_id}", json={"admin": True})
    assert promoted.status_code == 200

    refused = api_client.delete(f"{hh}/access/users/{target_id}")

    assert refused.status_code == 404
    assert refused.json()["error"]["code"] == "unknown_user"
    assert api_app.state.directory.get(target_id).is_admin is True


def test_household_link_add_reports_ownership(api_app, household_id):
    user_id = api_app.state.directory.create_user("link-report@example.test", "Link Report")

    assert api_app.state.directory.add_household(user_id, household_id) is True
    assert api_app.state.directory.add_household(user_id, household_id) is False


def test_household_invite_replaces_leftover_membership_without_link(
    api_app,
    client_as,
    hh,
    household_id,
):
    target_id = api_app.state.directory.create_user(
        "leftover-membership@example.test",
        "Leftover Membership",
    )
    household = api_app.state.households.open(household_id)
    with household.factory() as session:
        session.execute(
            text(
                """
                INSERT INTO membership (user_id, role, viewer_until, created_at)
                VALUES (:user_id, 'viewer', NULL, '2026-12-20T00:00:00+00:00')
                """
            ),
            {"user_id": target_id},
        )
        session.commit()
    admin = client_as("admin")
    invited = admin.post(
        f"{hh}/access/invites",
        json={"email": "leftover-membership@example.test", "role": "editor"},
    )
    assert invited.status_code == 201
    token = invited.json()["link"].removeprefix("/invite/")
    target = _signed_client(api_app, target_id)
    try:
        accepted = target.post(f"/api/auth/invite/{token}", json={})
    finally:
        target.close()

    assert accepted.status_code == 200
    assert api_app.state.directory.household_ids(target_id) == [household_id]
    with household.factory() as session:
        assert (
            session.execute(
                text("SELECT role FROM membership WHERE user_id = :user_id"),
                {"user_id": target_id},
            ).scalar_one()
            == "editor"
        )


def test_admin_membership_without_directory_link_is_unknown(
    api_app,
    api_client,
    admin_user_id,
    household_id,
    hh,
):
    backup_id = api_app.state.directory.create_user("link-backup@example.test", "Link Backup")
    set_admin(
        api_app.state.households,
        api_app.state.directory,
        approver=admin_user_id,
        approver_session=_session_id(api_app, admin_user_id),
        user_id=backup_id,
        value=True,
    )
    household = api_app.state.households.open(household_id)
    with household.factory() as session:
        session.execute(
            text(
                """
                INSERT INTO membership (user_id, role, viewer_until, created_at)
                VALUES (:user_id, 'editor', NULL, '2026-12-20T00:00:00+00:00')
                """
            ),
            {"user_id": admin_user_id},
        )
        session.commit()
    api_app.state.directory.set_admin(admin_user_id, False)
    assert household_id not in api_app.state.directory.household_ids(admin_user_id)

    response = api_client.get(f"{hh}/accounts")

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "unknown_household"


def test_invite_once_expires_and_matches_email(api_app, anon_client, client_as, hh):
    admin = client_as("admin")
    invited = admin.post(
        f"{hh}/access/invites",
        json={"email": "invited@example.test", "role": "editor"},
    )
    assert invited.status_code == 201
    token = invited.json()["link"].removeprefix("/invite/")

    read = anon_client.get(f"/api/auth/invite/{token}")
    assert read.status_code == 200
    assert read.json() == {
        "household_name": "Example household",
        "email": "invited@example.test",
        "role": "editor",
    }

    accepted = anon_client.post(
        f"/api/auth/invite/{token}",
        json={
            "display_name": "Invited Person",
            "password": "Invite-uncommon-secret-57391!",
        },
    )
    assert accepted.status_code == 201
    assert (
        anon_client.post(
            f"/api/auth/invite/{token}",
            json={
                "display_name": "Invited Again",
                "password": "Invite-uncommon-secret-8472!",
            },
        ).status_code
        == 404
    )

    mismatched = (
        admin.post(
            f"{hh}/access/invites",
            json={"email": "bound@example.test", "role": "editor"},
        )
        .json()["link"]
        .removeprefix("/invite/")
    )
    wrong_session = client_as("editor")
    assert (
        wrong_session.post(
            f"/api/auth/invite/{mismatched}",
            json={
                "display_name": "Wrong Session",
                "password": "Invite-uncommon-secret-57391!",
            },
        ).json()["error"]["code"]
        == "sign_in_first"
    )

    expired = (
        admin.post(
            f"{hh}/access/invites",
            json={"email": "expired@example.test", "role": "viewer"},
        )
        .json()["link"]
        .removeprefix("/invite/")
    )
    household_id, code = expired.split(".", 1)
    household = api_app.state.households.open(household_id)
    with household.factory() as session:
        session.execute(
            text(
                """
                UPDATE invite
                SET expires_at = :expired_at
                WHERE code_hash = :code_hash
                """
            ),
            {
                "expired_at": (datetime.now(UTC) - timedelta(seconds=1)).isoformat(),
                "code_hash": __import__("hashlib").sha256(code.encode()).hexdigest(),
            },
        )
        session.commit()
    assert anon_client.get(f"/api/auth/invite/{expired}").status_code == 404


def test_invite_id_revokes_the_created_grant(anon_client, client_as, hh):
    created = client_as("admin").post(
        f"{hh}/access/invites",
        json={"email": "revoked@example.test", "role": "editor"},
    )
    assert created.status_code == 201
    token = created.json()["link"].removeprefix("/invite/")
    client = client_as("admin")
    response = client.delete(f"{hh}/access/invites/{created.json()['id']}")

    assert response.status_code == 204
    assert anon_client.get(f"/api/auth/invite/{token}").status_code == 404


def _change_invite(app, household_id, invite_id, **columns):
    """Change a stored invite: a household's, or an Admin's when there's no household ID."""
    table = "invite" if household_id else "admin_invite"
    engine = app.state.households.open(household_id).engine if household_id else None
    changes = ", ".join(f"{column} = :{column}" for column in columns)
    with engine.begin() if engine else app.state.directory.transaction() as connection:
        changed = connection.execute(
            text(f"UPDATE {table} SET {changes} WHERE id = :invite_id"),
            {**columns, "invite_id": invite_id},
        )
        assert changed.rowcount == 1


@pytest.mark.parametrize("kind", ["household", "admin"])
def test_waiting_invites_are_listed(
    api_app, api_client, anon_client, client_as, household_id, hh, kind
):
    admin_path, path = "/api/admin/invites", f"{hh}/access/invites"
    other_id = api_app.state.households.create("Other household")
    to_household = kind == "household"
    mine = path if to_household else admin_path
    stored_in = household_id if to_household else None
    assert api_client.get(mine).json() == {"invites": []}

    def invite(email, where=mine, **fields):
        fields = {"admin": True} if where == admin_path else {"role": "editor", **fields}
        answer = api_client.post(where, json={"email": email, **fields})
        assert answer.status_code == 201
        return answer.json()

    made = {
        "last": invite("last@example.test"),
        "tied": invite("tied@example.test", role="viewer", viewer_until="2999-01-01"),
        "first": invite("first@example.test", role="viewer"),
        "used": invite("used@example.test"),
        "expired": invite("expired@example.test"),
        "revoked": invite("revoked@example.test"),
    }
    # Neither kind shows the other's, or another household's.
    invite("elsewhere@example.test", admin_path if to_household else path)
    invite("elsewhere@example.test", f"/api/households/{other_id}/access/invites")
    assert api_client.delete(f"{mine}/{made['revoked']['id']}").status_code == 204
    used = anon_client.post(
        f"/api/auth{made['used']['link']}",
        json={"display_name": "Used", "password": "Invite-uncommon-secret-57391!"},
    )
    assert used.status_code == 201

    now = datetime.now(UTC)
    soon, late, past = (
        (now + timedelta(hours=hours)).isoformat(timespec="microseconds") for hours in (1, 3, -1)
    )
    ids = {"last": "b" * 16, "tied": "a" * 16, "first": "c" * 16}
    for name, expires_at in (("last", late), ("tied", late), ("first", soon)):
        _change_invite(api_app, stored_in, made[name]["id"], id=ids[name], expires_at=expires_at)
    _change_invite(api_app, stored_in, made["expired"]["id"], expires_at=past)

    listed = api_client.get(mine)

    due = [
        {"id": ids["first"], "email": "first@example.test", "role": "viewer", "viewer_until": None},
        {
            "id": ids["tied"],
            "email": "tied@example.test",
            "role": "viewer",
            "viewer_until": "2999-01-01",
        },
        {"id": ids["last"], "email": "last@example.test", "role": "editor", "viewer_until": None},
    ]
    keys = ("id", "email", "role", "viewer_until") if to_household else ("id", "email")
    assert listed.status_code == 200
    assert listed.json() == {
        "invites": [
            {**{key: item[key] for key in keys}, "expires_at": expires_at}
            for item, expires_at in zip(due, (soon, late, late), strict=True)
        ]
    }
    for role in ("editor", "viewer"):
        assert client_as(role).get(mine).status_code == 403
    anon_client.cookies.clear()
    assert anon_client.get(mine).status_code == 401


@pytest.mark.parametrize("kind", ["household", "admin"])
def test_a_new_invites_email_hides_nothing(api_app, api_client, household_id, hh, kind):
    path = f"{hh}/access/invites" if kind == "household" else "/api/admin/invites"
    kind_fields = {"role": "editor"} if kind == "household" else {"admin": True}
    before = _stored(api_app, household_id)

    for char in (*HIDDEN, *VARIATION_MARKS, " ", "\u00a0", "\u3000"):
        body = {"email": f"sam{char}@example.test", **kind_fields}
        refused = api_client.post(path, json=body)
        assert (refused.status_code, refused.json()["error"]["code"]) == (422, "invalid"), body

    assert _stored(api_app, household_id) == before
    body = {"email": " Sam@example.test ", **kind_fields}
    assert api_client.post(path, json=body).status_code == 201


def test_a_former_admins_household_invite_is_listed_until_revoked(
    api_app, api_client, household_id, hh
):
    maker_id = _admin_with_role(api_app, household_id, None)
    with closing(_signed_client(api_app, maker_id)) as maker:
        made = maker.post(
            f"{hh}/access/invites", json={"email": "new@example.test", "role": "editor"}
        )
        body = {"email": "new-admin@example.test", "admin": True}
        assert maker.post("/api/admin/invites", json=body).status_code == 201
    api_app.state.directory.set_admin(maker_id, False)

    [listed] = api_client.get(f"{hh}/access/invites").json()["invites"]

    assert listed["id"] == made.json()["id"]
    assert api_client.delete(f"{hh}/access/invites/{listed['id']}").status_code == 204
    assert api_client.get(f"{hh}/access/invites").json() == {"invites": []}
    # Someone who stops being an Admin loses their Admin invites at once, so none is waiting.
    assert api_client.get("/api/admin/invites").json() == {"invites": []}


def test_a_listed_invite_expires_when_its_link_said(api_client, hh):
    made = api_client.post(
        f"{hh}/access/invites", json={"email": "new@example.test", "role": "editor"}
    ).json()

    [listed] = api_client.get(f"{hh}/access/invites").json()["invites"]

    assert (listed["id"], listed["expires_at"]) == (made["id"], made["expires_at"])


@pytest.mark.parametrize("state", ["used", "expired"])
def test_revoking_a_used_invite_is_404(api_app, api_client, anon_client, household_id, hh, state):
    made = api_client.post(
        f"{hh}/access/invites", json={"email": "new@example.test", "role": "editor"}
    ).json()
    if state == "used":
        body = {"display_name": "New", "password": "Invite-uncommon-secret-57391!"}
        assert anon_client.post(f"/api/auth{made['link']}", json=body).status_code == 201
    else:
        past = (datetime.now(UTC) - timedelta(seconds=1)).isoformat(timespec="microseconds")
        _change_invite(api_app, household_id, made["id"], expires_at=past)
    household = api_app.state.households.open(household_id)
    before = _dump(household.engine)

    refused = api_client.delete(f"{hh}/access/invites/{made['id']}")

    assert refused.status_code == 404
    assert refused.json() == {"error": {"code": "unknown_invite", "message": "No such invite."}}
    assert _dump(household.engine) == before  # The invite stays, and nothing is logged.


@pytest.mark.parametrize("kind", ["household", "admin"])
def test_invite_signup_refuses_invalid_display_name(
    api_client,
    anon_client,
    household_id,
    kind,
):
    if kind == "admin":
        created = api_client.post(
            "/api/admin/invites",
            json={"email": "invalid-name@example.test", "admin": True},
        )
    else:
        created = api_client.post(
            f"/api/households/{household_id}/access/invites",
            json={"email": "invalid-name@example.test", "role": "editor"},
        )
    token = created.json()["link"].removeprefix("/invite/")

    refused = anon_client.post(
        f"/api/auth/invite/{token}",
        json={
            "display_name": " invalid ",
            "password": "Invite-invalid-secret-8472!",
        },
    )
    assert refused.status_code == 422
    assert refused.json()["error"]["code"] == "invalid"
    assert anon_client.get(f"/api/auth/invite/{token}").status_code == 200


@pytest.mark.parametrize("kind", ["household", "admin"])
def test_invite_signup_uses_argon_admission(
    api_app,
    api_client,
    anon_client,
    household_id,
    monkeypatch,
    kind,
):
    if kind == "admin":
        created = api_client.post(
            "/api/admin/invites",
            json={"email": f"argon-{kind}@example.test", "admin": True},
        )
    else:
        created = api_client.post(
            f"/api/households/{household_id}/access/invites",
            json={"email": f"argon-{kind}@example.test", "role": "editor"},
        )
    token = created.json()["link"].removeprefix("/invite/")

    async def exhausted(*_args, **_kwargs):
        raise TimeoutError

    monkeypatch.setattr("duckets.api.auth._run_argon", exhausted)
    response = anon_client.post(
        f"/api/auth/invite/{token}",
        json={
            "display_name": "Argon Invite",
            "password": "Invite-argon-secret-8472!",
        },
    )

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "busy_try_again"


@pytest.mark.parametrize("kind", ("household", "admin"))
def test_existing_invite_acceptance_ignores_password_without_hashing(
    api_app,
    api_client,
    client_as,
    hh,
    monkeypatch,
    kind,
):
    target_id = api_app.state.directory.create_user(
        f"existing-{kind}@example.test",
        "Existing Invitee",
    )
    if kind == "admin":
        created = api_client.post(
            "/api/admin/invites",
            json={"email": f"existing-{kind}@example.test", "admin": True},
        )
    else:
        created = client_as("admin").post(
            f"{hh}/access/invites",
            json={"email": f"existing-{kind}@example.test", "role": "editor"},
        )
    token = created.json()["link"].removeprefix("/invite/")
    client = _signed_client(api_app, target_id)
    calls = []
    real_hash = auth_api.hash_password

    def record_hash(password):
        calls.append(password)
        return real_hash(password)

    monkeypatch.setattr(auth_api, "hash_password", record_hash)
    try:
        response = client.post(
            f"/api/auth/invite/{token}",
            json={"password": "x"},
        )
    finally:
        client.close()

    assert response.status_code == 200
    assert calls == []


@pytest.mark.parametrize(
    "token",
    ("admin.not-a-real-code", "0123456789abcdef.not-a-real-code"),
)
def test_invalid_invite_precedes_password_validation(
    anon_client,
    monkeypatch,
    token,
):
    calls = []
    real_hash = auth_api.hash_password

    def record_hash(password):
        calls.append(password)
        return real_hash(password)

    monkeypatch.setattr(auth_api, "hash_password", record_hash)

    response = anon_client.post(
        f"/api/auth/invite/{token}",
        json={"display_name": "Invalid Invite", "password": "x"},
    )

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "invite_invalid"
    assert calls == []


def test_spent_invite_precedes_password_validation(
    api_client,
    anon_client,
    hh,
    monkeypatch,
):
    created = api_client.post(
        f"{hh}/access/invites",
        json={"email": "spent-order@example.test", "role": "editor"},
    )
    token = created.json()["link"].removeprefix("/invite/")
    first = anon_client.post(
        f"/api/auth/invite/{token}",
        json={
            "display_name": "Spent Order",
            "password": "Spent-order-secret-8472!",
        },
    )
    assert first.status_code == 201
    calls = []
    real_hash = auth_api.hash_password

    def record_hash(password):
        calls.append(password)
        return real_hash(password)

    monkeypatch.setattr(auth_api, "hash_password", record_hash)

    response = anon_client.post(
        f"/api/auth/invite/{token}",
        json={"display_name": "Spent Again", "password": "x"},
    )

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "invite_invalid"
    assert calls == []


@pytest.mark.parametrize("kind", ("household", "admin"))
def test_invite_race_maps_unknown_user_to_invalid_invite(
    api_app,
    api_client,
    client_as,
    hh,
    monkeypatch,
    kind,
):
    target_id = api_app.state.directory.create_user(
        f"missing-{kind}@example.test",
        "Missing Invite",
    )
    if kind == "admin":
        created = api_client.post(
            "/api/admin/invites",
            json={"email": f"missing-{kind}@example.test", "admin": True},
        )
        function_name = "accept_admin_invite"
    else:
        created = client_as("admin").post(
            f"{hh}/access/invites",
            json={"email": f"missing-{kind}@example.test", "role": "editor"},
        )
        function_name = "accept_household_invite"
    token = created.json()["link"].removeprefix("/invite/")
    client = _signed_client(api_app, target_id)

    def deleted(*_args, **_kwargs):
        raise UnknownUser()

    monkeypatch.setattr(auth_api, function_name, deleted)
    try:
        response = client.post(f"/api/auth/invite/{token}", json={})
    finally:
        client.close()

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "invite_invalid"


def test_invite_acceptance_releases_the_argon_permit_before_waiting_for_a_writer(
    api_app,
    api_client,
    anon_client,
    hh,
    monkeypatch,
):
    created = api_client.post(
        f"{hh}/access/invites",
        json={"email": "permit-release@example.test", "role": "editor"},
    )
    token = created.json()["link"].removeprefix("/invite/")
    api_app.state.sign_in_semaphore = asyncio.Semaphore(1)
    household = api_app.state.households.open(hh.rsplit("/", 1)[1])
    original_writing = household.writing
    attempted = threading.Event()

    @contextmanager
    def observe_wait(*args, **kwargs):
        attempted.set()
        with original_writing(*args, **kwargs):
            yield

    monkeypatch.setattr(household, "writing", observe_wait)
    pool = ThreadPoolExecutor(max_workers=1)
    try:
        with original_writing():
            future = pool.submit(
                anon_client.post,
                f"/api/auth/invite/{token}",
                json={
                    "display_name": "Permit Release",
                    "password": "Permit-release-secret-8472!",
                },
            )
            assert attempted.wait(2)
            assert not api_app.state.sign_in_semaphore.locked()

        assert future.result(timeout=3).status_code == 201
    finally:
        pool.shutdown()


def test_invite_acceptance_keeps_database_work_off_the_event_loop(
    api_app,
    api_client,
    anon_client,
    hh,
    monkeypatch,
):
    created = api_client.post(
        f"{hh}/access/invites",
        json={"email": "off-loop@example.test", "role": "editor"},
    )
    token = created.json()["link"].removeprefix("/invite/")
    observed = []

    def off_loop(name, function):
        def call(*args, **kwargs):
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                observed.append(name)
                return function(*args, **kwargs)
            raise AssertionError(f"{name} ran on the event-loop thread")

        return call

    monkeypatch.setattr(
        auth_api,
        "signed_in",
        off_loop("signed_in", auth_api.signed_in),
    )
    monkeypatch.setattr(
        auth_api,
        "accept_household_invite",
        off_loop("accept_household_invite", auth_api.accept_household_invite),
    )
    monkeypatch.setattr(
        api_app.state.sessions,
        "start",
        off_loop("session.start", api_app.state.sessions.start),
    )

    accepted = anon_client.post(
        f"/api/auth/invite/{token}",
        json={
            "display_name": "Off Loop",
            "password": "Off-loop-secret-8472!",
        },
    )

    assert accepted.status_code == 201
    assert observed == ["signed_in", "accept_household_invite", "session.start"]


def test_double_household_invite_acceptance_keeps_its_one_link(
    api_app,
    client_as,
    hh,
    monkeypatch,
):
    admin = client_as("admin")
    target_id = api_app.state.directory.create_user("double-invite@example.test", "Double Invite")
    created = admin.post(
        f"{hh}/access/invites",
        json={"email": "double-invite@example.test", "role": "editor"},
    )
    token = created.json()["link"].removeprefix("/invite/")
    first = _signed_client(api_app, target_id)
    second = _signed_client(api_app, target_id)
    household_id = hh.rsplit("/", 1)[1]
    household = api_app.state.households.open(household_id)
    original_writing = household.writing
    original_add = api_app.state.directory.add_household
    active_writers = 0
    add_inside_writer = []
    state_lock = threading.Lock()

    @contextmanager
    def observe_writing(*args, **kwargs):
        nonlocal active_writers
        with original_writing(*args, **kwargs):
            with state_lock:
                active_writers += 1
            try:
                yield
            finally:
                with state_lock:
                    active_writers -= 1

    def observe_add(*args, **kwargs):
        with state_lock:
            add_inside_writer.append(active_writers > 0)
        return original_add(*args, **kwargs)

    monkeypatch.setattr(household, "writing", observe_writing)
    monkeypatch.setattr(api_app.state.directory, "add_household", observe_add)
    both = threading.Barrier(2, timeout=3)
    original_read = people_access.read_household_invite

    def read_together(*args):
        """Each request looks twice. One that ended between the other's looks would be a 404."""
        invite = original_read(*args)
        both.wait()
        return invite

    monkeypatch.setattr(people_access, "read_household_invite", read_together)

    def submit(client):
        return client.post(f"/api/auth/invite/{token}", json={})

    pool = ThreadPoolExecutor(max_workers=2)
    try:
        futures = [pool.submit(submit, first), pool.submit(submit, second)]
        responses = [future.result(timeout=3) for future in futures]
    finally:
        pool.shutdown()
        first.close()
        second.close()

    assert sorted(response.status_code for response in responses) == [200, 409]
    assert add_inside_writer == [True]
    assert api_app.state.directory.household_ids(target_id) == [household_id]
    with household.factory() as session:
        assert (
            session.execute(
                text("SELECT 1 FROM membership WHERE user_id = :user_id"),
                {"user_id": target_id},
            ).first()
            is not None
        )


def test_failed_double_accept_cleans_its_link_before_releasing_the_writer(
    api_app,
    client_as,
    hh,
    monkeypatch,
):
    admin = client_as("admin")
    target_id = api_app.state.directory.create_user(
        "failed-double-invite@example.test",
        "Failed Double",
    )
    created = admin.post(
        f"{hh}/access/invites",
        json={"email": "failed-double-invite@example.test", "role": "editor"},
    )
    token = created.json()["link"].removeprefix("/invite/")
    first = _signed_client(api_app, target_id)
    second = _signed_client(api_app, target_id)
    household_id = hh.rsplit("/", 1)[1]
    household = api_app.state.households.open(household_id)
    original_factory = household.factory
    original_writing = household.writing
    original_remove = api_app.state.directory.remove_household
    active_writers = 0
    cleanup_inside_writer = []
    failed_commit = False
    commit_attempted = threading.Event()
    release_commit = threading.Event()
    second_done = threading.Event()
    state_lock = threading.Lock()

    @contextmanager
    def observe_writing(*args, **kwargs):
        nonlocal active_writers
        with original_writing(*args, **kwargs):
            with state_lock:
                active_writers += 1
            try:
                yield
            finally:
                with state_lock:
                    active_writers -= 1

    @contextmanager
    def fail_first_commit():
        with original_factory() as session:
            original_commit = session.commit

            def commit():
                nonlocal failed_commit
                with state_lock:
                    fail = not failed_commit
                    failed_commit = True
                if fail:
                    commit_attempted.set()
                    assert release_commit.wait(2)
                    raise HouseholdBusy("synthetic first accept failure")
                original_commit()

            monkeypatch.setattr(session, "commit", commit)
            yield session

    def observe_remove(*args, **kwargs):
        with state_lock:
            inside_writer = active_writers > 0
            cleanup_inside_writer.append(inside_writer)
        if not inside_writer:
            second_done.wait(2)
        return original_remove(*args, **kwargs)

    monkeypatch.setattr(household, "writing", observe_writing)
    monkeypatch.setattr(household, "factory", fail_first_commit)
    monkeypatch.setattr(api_app.state.directory, "remove_household", observe_remove)

    def submit_second():
        try:
            return second.post(f"/api/auth/invite/{token}", json={})
        finally:
            second_done.set()

    pool = ThreadPoolExecutor(max_workers=2)
    try:
        first_future = pool.submit(first.post, f"/api/auth/invite/{token}", json={})
        assert commit_attempted.wait(2)
        second_future = pool.submit(submit_second)
        release_commit.set()
        responses = [first_future.result(timeout=3), second_future.result(timeout=3)]
    finally:
        release_commit.set()
        pool.shutdown()
        first.close()
        second.close()

    assert sorted(response.status_code for response in responses) == [200, 503]
    assert cleanup_inside_writer == [True]
    assert api_app.state.directory.household_ids(target_id) == [household_id]


def test_household_invite_acceptance_retries_after_directory_busy(
    api_app,
    anon_client,
    client_as,
    hh,
    monkeypatch,
):
    admin = client_as("admin")
    created = admin.post(
        f"{hh}/access/invites",
        json={"email": "retry-invite@example.test", "role": "editor"},
    )
    token = created.json()["link"].removeprefix("/invite/")
    original_add = api_app.state.directory.add_household
    failed = False

    def fail_once(*args, **kwargs):
        nonlocal failed
        if not failed:
            failed = True
            raise DatabaseBusy()
        return original_add(*args, **kwargs)

    monkeypatch.setattr(api_app.state.directory, "add_household", fail_once)
    first = anon_client.post(
        f"/api/auth/invite/{token}",
        json={
            "display_name": "Retry Invite",
            "password": "Invite-retry-secret-8472!",
        },
    )
    assert first.status_code == 503
    assert api_app.state.directory.find("retry-invite@example.test") is None
    assert anon_client.get(f"/api/auth/invite/{token}").status_code == 200

    second = anon_client.post(
        f"/api/auth/invite/{token}",
        json={
            "display_name": "Retry Invite",
            "password": "Invite-retry-secret-8472!",
        },
    )
    assert second.status_code == 201


def test_invite_preview_masks_household_numbers(
    api_client,
    anon_client,
):
    household_id = api_client.post(
        "/api/households",
        json={"name": "Preview household 123456"},
    ).json()["id"]
    created = api_client.post(
        f"/api/households/{household_id}/access/invites",
        json={"email": "preview@example.test", "role": "editor"},
    )
    token = created.json()["link"].removeprefix("/invite/")

    preview = anon_client.get(f"/api/auth/invite/{token}")

    assert preview.status_code == 200
    assert preview.json()["household_name"] == "Preview household …3456"


def test_an_admin_cannot_be_invited_to_a_household(
    api_app,
    api_client,
    hh,
):
    admin_id = api_app.state.directory.create_user(
        "invited-admin@example.test",
        "Invited Admin",
    )
    api_app.state.directory.set_admin(admin_id, True)

    response = api_client.post(
        f"{hh}/access/invites",
        json={"email": "invited-admin@example.test", "role": "editor"},
    )

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "already_in_household"


@pytest.mark.parametrize("role", ["admin", "owner", "member", "view_only", "Editor", ""])
def test_an_invite_is_for_an_editor_or_a_viewer(api_client, hh, role):
    refused = api_client.post(
        f"{hh}/access/invites", json={"email": "new@example.test", "role": role}
    )

    assert refused.status_code == 422
    assert refused.json()["error"]["code"] == "invalid"


def test_household_invite_refuses_an_admin_promoted_after_creation(
    api_app,
    client_as,
    hh,
):
    admin = client_as("admin")
    invited = admin.post(
        f"{hh}/access/invites",
        json={"email": "promoted@example.test", "role": "editor"},
    )
    token = invited.json()["link"].removeprefix("/invite/")
    user_id = api_app.state.directory.create_user(
        "promoted@example.test",
        "Promoted Admin",
    )
    api_app.state.directory.set_admin(user_id, True)
    client = _signed_client(api_app, user_id)
    try:
        response = client.post(f"/api/auth/invite/{token}", json={})
        assert response.status_code == 409
        assert response.json()["error"]["code"] == "already_in_household"
        assert api_app.state.directory.household_ids(user_id) == []
        household = api_app.state.households.open(hh.rsplit("/", 1)[1])
        with household.factory() as session:
            assert (
                session.execute(
                    text("SELECT 1 FROM membership WHERE user_id = :user_id"),
                    {"user_id": user_id},
                ).first()
                is None
            )
    finally:
        client.close()


def test_revocations_take_effect_next_request(
    api_app,
    client_as,
    hh,
):
    admin = client_as("admin")
    member = client_as("editor")
    user_id = member.user_id

    removed = admin.delete(f"{hh}/access/users/{user_id}")
    assert removed.status_code == 204
    assert member.get(f"{hh}/accounts").status_code == 404
    household_id = hh.rsplit("/", 1)[1]
    assert household_id not in api_app.state.directory.household_ids(user_id)
    assert api_app.state.directory.get(user_id) is not None


def test_new_membership_link_tracks_household_commit(
    api_app,
    api_client,
    admin_user_id,
    household_id,
    hh,
    monkeypatch,
):
    target_id = api_app.state.directory.create_user("commit-link@example.test", "Commit Link")
    set_admin(
        api_app.state.households,
        api_app.state.directory,
        approver=admin_user_id,
        approver_session=_session_id(api_app, admin_user_id),
        user_id=target_id,
        value=True,
    )
    household = api_app.state.households.open(household_id)
    original_factory = household.factory
    link_at_commit = []
    failed = False

    @contextmanager
    def fail_commit_once():
        with original_factory() as session:
            original_commit = session.commit

            def commit():
                nonlocal failed
                link_at_commit.append(
                    household_id in api_app.state.directory.household_ids(target_id)
                )
                if not failed:
                    failed = True
                    raise HouseholdBusy("synthetic role commit failure")
                original_commit()

            monkeypatch.setattr(session, "commit", commit)
            yield session

    monkeypatch.setattr(household, "factory", fail_commit_once)

    refused = api_client.patch(
        f"{hh}/access/users/{target_id}",
        json={"role": "editor", **was("admin")},
    )
    assert refused.status_code == 503
    assert household_id not in api_app.state.directory.household_ids(target_id)

    accepted = api_client.patch(
        f"{hh}/access/users/{target_id}",
        json={"role": "editor", **was("admin")},
    )

    assert accepted.status_code == 200
    assert link_at_commit == [True, True]
    assert api_app.state.directory.household_ids(target_id) == [household_id]


def test_role_edit_repairs_unlinked_membership(
    api_app,
    api_client,
    household_id,
    hh,
    monkeypatch,
):
    target_id = api_app.state.directory.create_user("unlinked-edit@example.test", "Unlinked Edit")
    household = api_app.state.households.open(household_id)
    with household.factory() as session:
        session.execute(
            text(
                """
                INSERT INTO membership (user_id, role, viewer_until, created_at)
                VALUES (:user_id, 'editor', NULL, '2026-12-20T00:00:00+00:00')
                """
            ),
            {"user_id": target_id},
        )
        session.commit()
    original_factory = household.factory
    link_at_commit = []
    access_at_commit = []
    failed = False

    @contextmanager
    def fail_commit_once():
        with original_factory() as session:
            original_commit = session.commit

            def commit():
                nonlocal failed
                link_at_commit.append(
                    household_id in api_app.state.directory.household_ids(target_id)
                )
                target = api_app.state.directory.get(target_id)
                assert target is not None
                try:
                    household_read_authority(
                        api_app.state.households,
                        api_app.state.directory,
                        household_id,
                        target,
                    )
                except UnknownHousehold:
                    access_at_commit.append(False)
                else:
                    access_at_commit.append(True)
                if not failed:
                    failed = True
                    raise HouseholdBusy("synthetic linked role edit failure")
                original_commit()

            monkeypatch.setattr(session, "commit", commit)
            yield session

    monkeypatch.setattr(household, "factory", fail_commit_once)

    refused = api_client.patch(
        f"{hh}/access/users/{target_id}",
        json={"role": "viewer", **was("editor")},
    )
    assert refused.status_code == 503
    assert household_id not in api_app.state.directory.household_ids(target_id)
    with household.factory() as session:
        assert (
            session.execute(
                text("SELECT role FROM membership WHERE user_id = :user_id"),
                {"user_id": target_id},
            ).scalar_one()
            == "editor"
        )

    changed = api_client.patch(
        f"{hh}/access/users/{target_id}",
        json={"role": "viewer", **was("editor")},
    )

    assert changed.status_code == 200
    assert link_at_commit == [False, False]
    assert access_at_commit == [False, False]
    assert api_app.state.directory.household_ids(target_id) == [household_id]
    with household.factory() as session:
        assert (
            session.execute(
                text("SELECT role FROM membership WHERE user_id = :user_id"),
                {"user_id": target_id},
            ).scalar_one()
            == "viewer"
        )


def test_role_edit_target_lookup_failure_answers_503_without_change(
    api_app,
    client_as,
    household_id,
    hh,
    monkeypatch,
):
    admin = client_as("admin")
    target_id = api_app.state.directory.create_user(
        "lookup-failure@example.test",
        "Lookup Failure",
    )
    household = api_app.state.households.open(household_id)
    with household.factory() as session:
        session.execute(
            text(
                """
                    INSERT INTO membership (user_id, role, viewer_until, created_at)
                    VALUES (:user_id, 'editor', NULL, '2026-12-20T00:00:00+00:00')
                    """
            ),
            {"user_id": target_id},
        )
        session.commit()
    original_get = api_app.state.directory.get

    def fail_target(user_id):
        if user_id == target_id:
            raise OSError("synthetic target directory read")
        return original_get(user_id)

    monkeypatch.setattr(api_app.state.directory, "get", fail_target)
    refused = admin.patch(
        f"{hh}/access/users/{target_id}",
        json={"role": "viewer", **was("editor")},
    )

    assert refused.status_code == 503
    assert refused.json()["error"]["code"] == "busy_try_again"
    with household.factory() as session:
        assert (
            session.execute(
                text("SELECT role FROM membership WHERE user_id = :user_id"),
                {"user_id": target_id},
            ).scalar_one()
            == "editor"
        )


def test_role_edit_link_lookup_failure_rolls_back_and_answers_503(
    api_app,
    client_as,
    household_id,
    hh,
    monkeypatch,
):
    admin = client_as("admin")
    target_id = api_app.state.directory.create_user(
        "link-lookup-failure@example.test",
        "Link Lookup Failure",
    )
    household = api_app.state.households.open(household_id)
    with household.factory() as session:
        session.execute(
            text(
                """
                    INSERT INTO membership (user_id, role, viewer_until, created_at)
                    VALUES (:user_id, 'editor', NULL, '2026-12-20T00:00:00+00:00')
                    """
            ),
            {"user_id": target_id},
        )
        session.commit()
    original_household_ids = api_app.state.directory.household_ids

    def fail_target_link(user_id):
        if user_id == target_id:
            raise OSError("synthetic household link directory read")
        return original_household_ids(user_id)

    monkeypatch.setattr(api_app.state.directory, "household_ids", fail_target_link)
    refused = admin.patch(
        f"{hh}/access/users/{target_id}",
        json={"role": "viewer", **was("editor")},
    )

    assert refused.status_code == 503
    assert refused.json()["error"]["code"] == "busy_try_again"
    assert original_household_ids(target_id) == []
    with household.factory() as session:
        assert (
            session.execute(
                text("SELECT role FROM membership WHERE user_id = :user_id"),
                {"user_id": target_id},
            ).scalar_one()
            == "editor"
        )


def test_role_edit_link_failure_answers_503(
    api_app,
    api_client,
    household_id,
    hh,
    monkeypatch,
):
    target_id = api_app.state.directory.create_user(
        "link-failure@example.test",
        "Link Failure",
    )
    household = api_app.state.households.open(household_id)
    with household.factory() as session:
        session.execute(
            text(
                """
                INSERT INTO membership (user_id, role, viewer_until, created_at)
                VALUES (:user_id, 'editor', NULL, '2026-12-20T00:00:00+00:00')
                """
            ),
            {"user_id": target_id},
        )
        session.commit()

    original_add = api_app.state.directory.add_household

    def fail_link(_user_id, _household_id):
        raise OSError("synthetic directory link failure")

    with monkeypatch.context() as failing:
        failing.setattr(api_app.state.directory, "add_household", fail_link)
        refused = api_client.patch(
            f"{hh}/access/users/{target_id}",
            json={"role": "viewer", **was("editor")},
        )

    assert refused.status_code == 503
    assert refused.json()["error"]["code"] == "busy_try_again"
    assert api_app.state.directory.household_ids(target_id) == []
    with household.factory() as session:
        assert (
            session.execute(
                text("SELECT role FROM membership WHERE user_id = :user_id"),
                {"user_id": target_id},
            ).scalar_one()
            == "viewer"
        )

    retried = api_client.patch(
        f"{hh}/access/users/{target_id}",
        json={"role": "viewer", **was("editor")},
    )
    assert retried.status_code == 200
    assert original_add(target_id, household_id) is False
    assert api_app.state.directory.household_ids(target_id) == [household_id]


def test_empty_role_edit_does_not_repair_unlinked_membership(
    api_app,
    api_client,
    household_id,
    hh,
    monkeypatch,
):
    target_id = api_app.state.directory.create_user("empty-edit@example.test", "Empty Edit")
    household = api_app.state.households.open(household_id)
    with household.factory() as session:
        session.execute(
            text(
                """
                INSERT INTO membership (user_id, role, viewer_until, created_at)
                VALUES (:user_id, 'editor', NULL, '2026-12-20T00:00:00+00:00')
                """
            ),
            {"user_id": target_id},
        )
        session.commit()

    original_household_ids = api_app.state.directory.household_ids

    def refuse_link_lookup(user_id):
        if user_id == target_id:
            raise OSError("empty edit must not read household links")
        return original_household_ids(user_id)

    with monkeypatch.context() as failing:
        failing.setattr(api_app.state.directory, "household_ids", refuse_link_lookup)
        changed = api_client.patch(
            f"{hh}/access/users/{target_id}",
            json=was("editor"),
        )

    assert changed.status_code == 200
    assert original_household_ids(target_id) == []
    target = api_app.state.directory.get(target_id)
    assert target is not None
    with pytest.raises(UnknownHousehold):
        household_read_authority(
            api_app.state.households,
            api_app.state.directory,
            household_id,
            target,
        )


def test_viewer_until_edit_restores_missing_link(
    api_app,
    api_client,
    household_id,
    hh,
):
    target_id = api_app.state.directory.create_user(
        "viewer-link@example.test",
        "Viewer Link",
    )
    household = api_app.state.households.open(household_id)
    with household.factory() as session:
        session.execute(
            text(
                """
                INSERT INTO membership (user_id, role, viewer_until, created_at)
                VALUES (:user_id, 'viewer', NULL, '2026-12-20T00:00:00+00:00')
                """
            ),
            {"user_id": target_id},
        )
        session.commit()

    changed = api_client.patch(
        f"{hh}/access/users/{target_id}",
        json={"viewer_until": "2030-01-01", **was("viewer")},
    )

    assert changed.status_code == 200
    assert api_app.state.directory.household_ids(target_id) == [household_id]
    with household.factory() as session:
        assert (
            session.execute(
                text("SELECT viewer_until FROM membership WHERE user_id = :user_id"),
                {"user_id": target_id},
            ).scalar_one()
            == "2030-01-01"
        )


def test_failed_role_edit_preserves_existing_link(
    api_app,
    api_client,
    household_id,
    hh,
    monkeypatch,
):
    target_id = api_app.state.directory.create_user(
        "preserve-linked-edit@example.test",
        "Preserve Linked Edit",
    )
    household = api_app.state.households.open(household_id)
    with household.factory() as session:
        session.execute(
            text(
                """
                INSERT INTO membership (user_id, role, viewer_until, created_at)
                VALUES (:user_id, 'editor', NULL, '2026-12-20T00:00:00+00:00')
                """
            ),
            {"user_id": target_id},
        )
        session.commit()
    api_app.state.directory.add_household(target_id, household_id)
    original_factory = household.factory

    @contextmanager
    def fail_commit():
        with original_factory() as session:

            def fail():
                raise HouseholdBusy("synthetic linked role edit failure")

            monkeypatch.setattr(session, "commit", fail)
            yield session

    monkeypatch.setattr(household, "factory", fail_commit)

    refused = api_client.patch(
        f"{hh}/access/users/{target_id}",
        json={"role": "viewer", **was("editor")},
    )

    assert refused.status_code == 503
    assert api_app.state.directory.household_ids(target_id) == [household_id]
    with household.factory() as session:
        assert (
            session.execute(
                text("SELECT role FROM membership WHERE user_id = :user_id"),
                {"user_id": target_id},
            ).scalar_one()
            == "editor"
        )


def test_role_edit_reports_missing_account_as_unknown(
    api_app,
    api_client,
    household_id,
    hh,
):
    missing_id = "deadbeefdeadbeef"
    household = api_app.state.households.open(household_id)
    with household.factory() as session:
        session.execute(
            text(
                """
                INSERT INTO membership (user_id, role, viewer_until, created_at)
                VALUES (:user_id, 'viewer', '2030-01-01', '2026-12-20T00:00:00+00:00')
                """
            ),
            {"user_id": missing_id},
        )
        session.commit()

    changed = api_client.patch(
        f"{hh}/access/users/{missing_id}",
        json={"role": "editor", **was("viewer", "2030-01-01")},
    )

    assert changed.status_code == 404
    assert changed.json()["error"]["code"] == "unknown_user"
    with household.factory() as session:
        assert session.execute(
            text("SELECT role, viewer_until, created_at FROM membership WHERE user_id = :user_id"),
            {"user_id": missing_id},
        ).one() == ("viewer", "2030-01-01", "2026-12-20T00:00:00+00:00")


@pytest.mark.parametrize(
    "body",
    [
        pytest.param({}, id="empty"),
        pytest.param({"role": "viewer"}, id="role"),
    ],
)
def test_role_edit_of_deleted_account_row_answers_404(
    api_app,
    api_client,
    household_id,
    hh,
    monkeypatch,
    body,
):
    target_id = api_app.state.directory.create_user(
        f"deleted-edit-{len(str(body))}@example.test",
        "Deleted Edit",
    )
    api_app.state.directory.delete_user(target_id)
    household = api_app.state.households.open(household_id)
    with household.factory() as session:
        session.execute(
            text(
                """
                INSERT INTO membership (user_id, role, viewer_until, created_at)
                VALUES (:user_id, 'editor', NULL, '2026-12-20T00:00:00+00:00')
                """
            ),
            {"user_id": target_id},
        )
        session.commit()

    commits = []
    original_factory = household.factory

    @contextmanager
    def record_commits():
        with original_factory() as session:
            original_commit = session.commit

            def commit():
                commits.append(True)
                original_commit()

            monkeypatch.setattr(session, "commit", commit)
            yield session

    monkeypatch.setattr(household, "factory", record_commits)
    changed = api_client.patch(f"{hh}/access/users/{target_id}", json={**body, **was("editor")})

    assert changed.status_code == 404
    assert changed.json()["error"]["code"] == "unknown_user"
    assert commits == []
    with household.factory() as session:
        assert (
            session.execute(
                text("SELECT role FROM membership WHERE user_id = :user_id"),
                {"user_id": target_id},
            ).scalar_one()
            == "editor"
        )


def test_membership_removal_drops_link_after_commit_and_tolerates_failure(
    api_app,
    client_as,
    household_id,
    hh,
    monkeypatch,
):
    admin = client_as("admin")
    target = client_as("editor")
    household = api_app.state.households.open(household_id)
    removed_after_commit = []

    def fail_remove(user_id, current_household_id):
        with household.factory() as session:
            membership_exists = (
                session.execute(
                    text("SELECT 1 FROM membership WHERE user_id = :user_id"),
                    {"user_id": user_id},
                ).first()
                is not None
            )
        removed_after_commit.append(not membership_exists)
        raise DatabaseBusy("synthetic link cleanup failure")

    monkeypatch.setattr(api_app.state.directory, "remove_household", fail_remove)

    removed = admin.delete(f"{hh}/access/users/{target.user_id}")

    assert removed.status_code == 204
    assert removed_after_commit == [True]
    assert household_id in api_app.state.directory.household_ids(target.user_id)
    with household.factory() as session:
        assert (
            session.execute(
                text("SELECT 1 FROM membership WHERE user_id = :user_id"),
                {"user_id": target.user_id},
            ).first()
            is None
        )


def test_an_admin_can_end_a_household_users_install_session(
    api_app,
    client_as,
    hh,
):
    admin = client_as("admin")
    member = client_as("editor")
    user_id = member.user_id

    listed = admin.get(f"{hh}/access/users/{user_id}/sessions")
    assert listed.status_code == 200
    session_id = listed.json()["sessions"][0]["id"]
    ended = admin.delete(f"{hh}/access/sessions/{session_id}")
    assert ended.status_code == 204
    assert member.get("/api/auth/me").status_code == 401


def test_sessions_of_someone_outside_the_household_are_404(api_app, api_client, client_as, hh):
    other_id = api_app.state.households.create("Second session household")
    stranger = client_as("editor", other_id)
    session_id = stranger.get("/api/auth/sessions").json()["sessions"][0]["id"]

    listed = api_client.get(f"{hh}/access/users/{stranger.user_id}/sessions")
    ended = api_client.delete(f"{hh}/access/sessions/{session_id}")

    assert (listed.status_code, listed.json()["error"]["code"]) == (404, "unknown_user")
    assert (ended.status_code, ended.json()["error"]["code"]) == (404, "unknown_session")
    assert stranger.get("/api/auth/me").status_code == 200


def _still_signed_in(*clients):
    return [client.get("/api/auth/me").status_code for client in clients] == [200] * len(clients)


@pytest.mark.parametrize("role", ["editor", "viewer"])
def test_an_admin_signs_someone_out_everywhere_in_one_request(api_app, client_as, hh, role):
    admin = client_as("admin")
    other_member = client_as("editor")
    laptop = client_as(role)
    with (
        closing(_signed_client(api_app, laptop.user_id)) as phone,
        closing(_signed_client(api_app, laptop.user_id)) as tablet,
    ):
        assert _still_signed_in(laptop, phone, tablet)

        response = admin.delete(f"{hh}/access/users/{laptop.user_id}/sessions")

        assert response.status_code == 204
        assert response.content == b""
        assert "set-cookie" not in response.headers
        for client in (laptop, phone, tablet):
            assert client.get("/api/auth/me").status_code == 401
    assert _still_signed_in(admin, other_member)


def test_signing_out_everywhere_refuses_someone_outside_the_household(
    api_app,
    api_client,
    client_as,
    hh,
):
    second_id = api_app.state.households.create("Second sign-out household")
    stranger = client_as("editor", second_id)

    for user_id in ("deadbeefdeadbeef", stranger.user_id):
        response = api_client.delete(f"{hh}/access/users/{user_id}/sessions")
        assert response.status_code == 404
        assert response.json() == {"error": {"code": "unknown_user", "message": "No such person."}}

    assert _still_signed_in(api_client, stranger)


def test_signing_out_everywhere_needs_sign_in_and_the_request_header(anon_client, client_as, hh):
    admin = client_as("admin")
    member = client_as("editor")
    path = f"{hh}/access/users/{member.user_id}/sessions"

    signed_out = anon_client.delete(path)
    no_header = admin.delete(path, headers={"X-Duckets-Request": ""})

    assert signed_out.status_code == 401
    assert no_header.status_code == 403
    assert no_header.json()["error"]["code"] == "missing_request_header"
    assert _still_signed_in(member)


def test_an_admin_signing_themselves_out_everywhere_clears_the_cookie(
    api_app,
    api_client,
    client_as,
    hh,
    admin_user_id,
):
    other_browser = client_as("admin")
    member = client_as("editor")

    response = api_client.delete(f"{hh}/access/users/{admin_user_id}/sessions")

    assert response.status_code == 204
    cookie = response.headers["set-cookie"].casefold()
    assert cookie.startswith('duckets_session="";')
    for attribute in ("httponly", "max-age=0", "path=/", "samesite=strict", "secure"):
        assert attribute in cookie.split("; ")
    assert other_browser.get("/api/auth/me").status_code == 401
    assert api_app.state.sessions.list(admin_user_id) == []
    assert _still_signed_in(member)


def test_signing_out_everywhere_twice_is_204(client_as, hh):
    admin = client_as("admin")
    member = client_as("editor")
    path = f"{hh}/access/users/{member.user_id}/sessions"

    assert [admin.delete(path).status_code for _ in range(2)] == [204, 204]
    assert member.get("/api/auth/me").status_code == 401


def test_signing_out_everywhere_answers_503_when_it_cannot_finish(
    api_app,
    client_as,
    household_id,
    hh,
    settings,
    monkeypatch,
):
    admin = client_as("admin")
    laptop = client_as("editor")
    household = api_app.state.households.open(household_id)
    directory = api_app.state.directory
    original_get = directory.get

    def refused_with():
        response = admin.delete(f"{hh}/access/users/{laptop.user_id}/sessions")
        assert response.status_code == 503
        return response.json()["error"]["code"]

    with closing(_signed_client(api_app, laptop.user_id)) as phone:
        with closing(connect_accounts(settings, isolation_level=None)) as blocker:
            blocker.execute("BEGIN IMMEDIATE")
            assert refused_with() == "busy_try_again"
        assert _still_signed_in(laptop, phone)

        for error in (OSError("synthetic"), SQLAlchemyError("synthetic")):

            def fail_target(user_id, error=error):
                if user_id == laptop.user_id:
                    raise error
                return original_get(user_id)

            def fail_end_all(_user_id, *, by, error=error):
                raise error

            with monkeypatch.context() as failing:
                failing.setattr(directory, "get", fail_target)
                assert refused_with() == "busy_try_again"
            assert _still_signed_in(laptop, phone)

            with monkeypatch.context() as failing:
                failing.setattr(api_app.state.sessions, "end_all", fail_end_all)
                assert refused_with() == "busy_try_again"
            assert _still_signed_in(laptop, phone)

        with monkeypatch.context() as failing:
            failing.setattr(deps, "WRITE_WAIT_SECONDS", 0.05)
            with household.writing():
                assert refused_with() == "household_busy"
        assert _still_signed_in(laptop, phone)

        # The database refuses one of the two sessions, so the other must survive too.
        kept_id = api_app.state.sessions.list(laptop.user_id)[-1].id
        with directory.transaction() as connection:
            connection.exec_driver_sql(
                f"""
                CREATE TRIGGER refuse_one_session BEFORE DELETE ON session
                WHEN OLD.id = '{kept_id}'
                BEGIN SELECT RAISE(ABORT, 'synthetic'); END
                """
            )
        assert refused_with() == "busy_try_again"
        assert _still_signed_in(laptop, phone)


def _person_with(app, household_id, role, viewer_until=None, *, admin=False):
    """Someone with this household role, or none; an Admin too when asked."""
    user_id = app.state.directory.create_user("person@example.test", "Person")
    app.state.directory.set_admin(user_id, admin)
    if role is not None:
        app.state.directory.add_household(user_id, household_id)
        with app.state.households.open(household_id).engine.begin() as connection:
            connection.execute(
                text("INSERT INTO membership VALUES (:user_id, :role, :until, '2026-12-20')"),
                {"user_id": user_id, "role": role, "until": viewer_until},
            )
    return user_id


def _change_behind_the_page(app, household_id, user_id, role, viewer_until, *, admin=False):
    with app.state.households.open(household_id).engine.begin() as connection:
        connection.execute(
            text(
                "UPDATE membership SET role = :role, viewer_until = :until WHERE user_id = :user_id"
            ),
            {"user_id": user_id, "role": role, "until": viewer_until},
        )
    app.state.directory.set_admin(user_id, admin)


def _saved(app, household_id, user_id):
    with app.state.households.open(household_id).engine.connect() as connection:
        row = connection.execute(
            text("SELECT role, viewer_until FROM membership WHERE user_id = :user_id"),
            {"user_id": user_id},
        ).one()
        return tuple(row)


EDITOR, VIEWER = ("editor", None), ("viewer", None)
ADMIN_EDITOR, ADMIN_VIEWER = (*EDITOR, True), (*VIEWER, True)
UNTIL_JANUARY, UNTIL_FEBRUARY = ("viewer", "2999-01-01"), ("viewer", "2999-02-02")


@pytest.mark.parametrize(
    ("opened", "newer", "body"),
    [
        pytest.param(EDITOR, VIEWER, {"role": "viewer", "viewer_until": "2999-01-01"}, id="role"),
        pytest.param(
            UNTIL_JANUARY, UNTIL_FEBRUARY, {"role": "editor", "viewer_until": None}, id="last-day"
        ),
        pytest.param(UNTIL_JANUARY, VIEWER, {"viewer_until": "2999-03-03"}, id="last-day-removed"),
        pytest.param(
            EDITOR, UNTIL_FEBRUARY, {"role": "viewer", "viewer_until": None}, id="role-and-last-day"
        ),
        pytest.param(VIEWER, ADMIN_VIEWER, {"role": "editor"}, id="made-an-admin"),
        pytest.param(ADMIN_VIEWER, VIEWER, {"role": "editor"}, id="stopped-being-an-admin"),
    ],
)
def test_role_change_from_an_old_page_is_refused(
    api_app, api_client, household_id, hh, opened, newer, body
):
    user_id = _person_with(api_app, household_id, *opened[:2], admin=len(opened) == 3)
    shown = next(
        person
        for person in api_client.get(f"{hh}/access/users").json()["users"]
        if person["id"] == user_id
    )
    _change_behind_the_page(api_app, household_id, user_id, *newer[:2], admin=len(newer) == 3)
    before = _stored(api_app, household_id)

    refused = api_client.patch(
        f"{hh}/access/users/{user_id}", json={**body, **was(shown["role"], shown["viewer_until"])}
    )

    assert refused.status_code == 409
    assert refused.json() == {
        "error": {
            "code": "access_changed",
            "message": "This person's role or last day has changed. Nothing was saved.",
        }
    }
    assert _stored(api_app, household_id) == before  # Nothing is logged either.


def test_a_role_changed_during_the_wait_is_not_overwritten(
    api_app, api_client, household_id, hh, monkeypatch
):
    user_id = _person_with(api_app, household_id, *EDITOR)
    body = {"role": "viewer", "viewer_until": None, **was(*EDITOR)}

    def send():
        return api_client.patch(f"{hh}/access/users/{user_id}", json=body)

    with _waiting(api_app, household_id, monkeypatch, send) as answer:
        _change_behind_the_page(api_app, household_id, user_id, *UNTIL_JANUARY)
        before = _stored(api_app, household_id)
    refused = answer.result(timeout=5)

    assert (refused.status_code, refused.json()["error"]["code"]) == (409, "access_changed")
    assert _stored(api_app, household_id) == before


@pytest.mark.parametrize(
    ("opened", "body", "saved"),
    [
        (EDITOR, {"role": "viewer", "viewer_until": "2999-01-01"}, UNTIL_JANUARY),
        (UNTIL_JANUARY, {"role": "editor", "viewer_until": None}, EDITOR),
        (UNTIL_JANUARY, {"role": "editor"}, EDITOR),
        (VIEWER, {"viewer_until": "2999-01-01"}, UNTIL_JANUARY),
        (UNTIL_JANUARY, {"viewer_until": None}, VIEWER),
    ],
)
def test_a_role_change_sent_twice_works_twice(
    api_app, api_client, household_id, hh, opened, body, saved
):
    user_id = _person_with(api_app, household_id, *opened)
    body = {**body, **was(*opened)}

    for _try in range(2):
        answer = api_client.patch(f"{hh}/access/users/{user_id}", json=body)
        assert (answer.status_code, answer.json()) == (200, {"id": user_id})
        assert _saved(api_app, household_id, user_id) == saved


@pytest.mark.parametrize(
    "body", [{"role": "viewer", "viewer_until": "2999-01-01"}, {"role": "viewer"}, {}]
)
def test_asking_for_what_a_newer_change_saved_works(api_app, api_client, household_id, hh, body):
    user_id = _person_with(api_app, household_id, *EDITOR)
    _change_behind_the_page(api_app, household_id, user_id, *UNTIL_JANUARY)

    answer = api_client.patch(f"{hh}/access/users/{user_id}", json={**body, **was(*EDITOR)})

    assert answer.status_code == 200
    assert _saved(api_app, household_id, user_id) == UNTIL_JANUARY


_JANUARY_AGAIN = {"role": "viewer", "viewer_until": "2999-01-01"}


@pytest.mark.parametrize(
    ("hidden", "body", "shown"),
    [
        pytest.param(EDITOR, {"role": "editor"}, EDITOR, id="editor"),
        pytest.param(EDITOR, {}, EDITOR, id="editor-nothing-asked"),
        pytest.param(UNTIL_JANUARY, _JANUARY_AGAIN, UNTIL_JANUARY, id="viewer"),
        pytest.param(UNTIL_JANUARY, {"role": "viewer"}, UNTIL_JANUARY, id="viewer-role-only"),
        # The list never shows an Admin with a last day.
        pytest.param(
            UNTIL_JANUARY, _JANUARY_AGAIN, ("admin", "2999-01-01"), id="admin-with-a-last-day"
        ),
    ],
)
def test_an_admins_hidden_role_is_never_already_saved(
    api_app, api_client, household_id, hh, hidden, body, shown
):
    user_id = _person_with(api_app, household_id, *hidden, admin=True)
    api_app.state.directory.remove_household(user_id, household_id)  # A link it could add.
    before = _stored(api_app, household_id)

    refused = api_client.patch(f"{hh}/access/users/{user_id}", json={**body, **was(*shown)})

    links = api_app.state.directory.household_ids(user_id)
    assert (refused.status_code, links) == (409, [])
    assert refused.json()["error"]["code"] == "access_changed"
    assert _stored(api_app, household_id) == before  # No role or log entry either.


@pytest.mark.parametrize("hidden", [EDITOR, UNTIL_JANUARY], ids=["editor", "viewer"])
def test_an_admins_hidden_role_can_be_asked_for_from_a_current_page(
    api_app, api_client, household_id, hh, hidden
):
    user_id = _person_with(api_app, household_id, *hidden, admin=True)
    api_app.state.directory.remove_household(user_id, household_id)
    role, viewer_until = hidden

    answer = api_client.patch(
        f"{hh}/access/users/{user_id}",
        json={"role": role, "viewer_until": viewer_until, **was("admin")},
    )

    assert answer.status_code == 200
    assert _saved(api_app, household_id, user_id) == hidden
    assert api_app.state.directory.household_ids(user_id) == [household_id]


@pytest.mark.parametrize(
    ("shown", "status"), [(("admin", None), 200), (EDITOR, 409), (("admin", "2999-01-01"), 409)]
)
def test_an_admin_with_no_hidden_role_is_changed_only_from_a_current_page(
    api_app, api_client, household_id, hh, shown, status
):
    user_id = _person_with(api_app, household_id, None, admin=True)
    before = _stored(api_app, household_id)

    answer = api_client.patch(
        f"{hh}/access/users/{user_id}", json={"role": "editor", **was(*shown)}
    )

    assert answer.status_code == status
    linked = [household_id] if status == 200 else []
    assert api_app.state.directory.household_ids(user_id) == linked
    if status == 200:
        assert _saved(api_app, household_id, user_id) == EDITOR
    else:
        assert _stored(api_app, household_id) == before  # No role or log entry either.


_LONG_AGO = {"role": "viewer", "viewer_until": "2000-01-01"}


@pytest.mark.parametrize(
    ("body", "shown", "status", "code"),
    [
        # A page that's out of date is told so before anything else about its request.
        ({"role": "chief"}, VIEWER, 409, "access_changed"),
        (_LONG_AGO, VIEWER, 409, "access_changed"),
        ({"viewer_until": "2999-01-01"}, VIEWER, 409, "access_changed"),
        ({"role": "chief"}, EDITOR, 422, "invalid"),
        (_LONG_AGO, EDITOR, 422, "invalid"),
        ({"viewer_until": "2999-01-01"}, EDITOR, 422, "invalid"),
    ],
)
def test_an_old_page_is_refused_before_a_bad_request(
    api_app, api_client, household_id, hh, body, shown, status, code
):
    user_id = _person_with(api_app, household_id, *EDITOR)
    before = _stored(api_app, household_id)

    refused = api_client.patch(f"{hh}/access/users/{user_id}", json={**body, **was(*shown)})
    unknown = api_client.patch(f"{hh}/access/users/{'0' * 16}", json={**body, **was(*shown)})

    assert (refused.status_code, refused.json()["error"]["code"]) == (status, code)
    assert (unknown.status_code, unknown.json()["error"]["code"]) == (404, "unknown_user")
    assert _stored(api_app, household_id) == before


def test_a_last_day_that_has_passed_is_refused_again(api_app, api_client, household_id, hh):
    user_id = _person_with(api_app, household_id, "viewer", "2000-01-01")

    refused = api_client.patch(
        f"{hh}/access/users/{user_id}", json={**_LONG_AGO, **was("viewer", "2000-01-01")}
    )

    assert (refused.status_code, refused.json()["error"]["code"]) == (422, "invalid")


@pytest.mark.parametrize(
    "said",
    [
        {},
        {"was": None},
        {"was": {}},
        {"was": {"role": "editor"}},
        {"was": {"viewer_until": None}},
        {"was": {"role": "editor", "viewer_until": None, "email": "person@example.test"}},
        {"was": {"role": None, "viewer_until": None}},
        {"was": {"role": "member", "viewer_until": None}},
        {"was": {"role": "viewer", "viewer_until": "soon"}},
    ],
)
def test_a_role_change_must_say_what_it_started_from(api_app, api_client, household_id, hh, said):
    user_id = _person_with(api_app, household_id, *EDITOR)
    before = _stored(api_app, household_id)

    refused = api_client.patch(f"{hh}/access/users/{user_id}", json={"role": "viewer", **said})

    assert (refused.status_code, refused.json()["error"]["code"]) == (422, "invalid")
    assert _stored(api_app, household_id) == before


@pytest.mark.parametrize(
    ("role", "viewer_until", "admin", "asked"),
    [
        ("editor", None, False, "viewer"),
        ("viewer", None, False, "editor"),
        ("viewer", "2999-01-01", False, "editor"),
        (None, None, True, "editor"),
        ("editor", None, True, "viewer"),
        ("viewer", "2999-01-01", True, "editor"),
    ],
    ids=["editor", "viewer", "dated-viewer", "admin", "admin-and-editor", "admin-and-viewer"],
)
def test_was_matches_the_list(
    api_app, api_client, household_id, hh, role, viewer_until, admin, asked
):
    user_id = _person_with(api_app, household_id, role, viewer_until, admin=admin)
    people = api_client.get(f"{hh}/access/users").json()["users"]
    [shown] = [person for person in people if person["id"] == user_id]
    if admin:
        assert (shown["role"], shown["viewer_until"]) == ("admin", None)

    answer = api_client.patch(
        f"{hh}/access/users/{user_id}",
        json={"role": asked, **was(shown["role"], shown["viewer_until"])},
    )

    assert answer.status_code == 200
    assert _saved(api_app, household_id, user_id) == (asked, None)


def test_role_change_to_viewer_takes_effect_next_request(client_as, hh):
    admin = client_as("admin")
    member = client_as("editor")
    employer = {"name": "Example employer", "symbol": None}
    assert member.post(f"{hh}/employers", json=employer).status_code == 201
    changed = admin.patch(
        f"{hh}/access/users/{member.user_id}",
        json={"role": "viewer", **was("editor")},
    )
    assert changed.status_code == 200
    assert member.get(f"{hh}/accounts").status_code == 200
    assert member.post(f"{hh}/employers", json=employer).status_code == 403


def test_explicit_null_changes_a_viewer_to_editor(
    api_app,
    client_as,
    hh,
):
    admin = client_as("admin")
    member = client_as("editor")
    made_viewer = admin.patch(
        f"{hh}/access/users/{member.user_id}",
        json={"role": "viewer", "viewer_until": "2030-01-01", **was("editor")},
    )
    assert made_viewer.status_code == 200

    changed = admin.patch(
        f"{hh}/access/users/{member.user_id}",
        json={"role": "editor", "viewer_until": None, **was("viewer", "2030-01-01")},
    )

    assert changed.status_code == 200
    household_id = hh.rsplit("/", 1)[1]
    with api_app.state.households.open(household_id).factory() as session:
        assert session.execute(
            text(
                """
                SELECT role, viewer_until
                FROM membership
                WHERE user_id = :user_id
                """
            ),
            {"user_id": member.user_id},
        ).one() == ("editor", None)


def test_viewer_invite_refuses_a_past_last_day_at_acceptance(
    api_app,
    anon_client,
    client_as,
    hh,
):
    admin = client_as("admin")
    invited = admin.post(
        f"{hh}/access/invites",
        json={
            "email": "past-viewer@example.test",
            "role": "viewer",
            "viewer_until": "2030-01-01",
        },
    )
    token = invited.json()["link"].removeprefix("/invite/")
    household_id, code = token.split(".", 1)
    household = api_app.state.households.open(household_id)
    with household.factory() as session:
        session.execute(
            text(
                """
                UPDATE invite
                SET viewer_until = '2000-01-01'
                WHERE code_hash = :code_hash
                """
            ),
            {"code_hash": __import__("hashlib").sha256(code.encode()).hexdigest()},
        )
        session.commit()

    accepted = anon_client.post(
        f"/api/auth/invite/{token}",
        json={
            "display_name": "Past Viewer",
            "password": "Invite-past-secret-57391!",
        },
    )
    assert accepted.status_code == 422
    assert accepted.json() == {
        "error": {"code": "invalid", "message": "The last day can't be in the past."}
    }


def test_cannot_remove_the_last_admin_from_a_household(
    api_app,
    api_client,
    hh,
    admin_user_id,
):
    response = api_client.delete(f"{hh}/access/users/{admin_user_id}")

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "unknown_user"
    assert api_app.state.directory.get(admin_user_id).is_admin is True
    assert api_client.get(f"{hh}/accounts").status_code == 200
