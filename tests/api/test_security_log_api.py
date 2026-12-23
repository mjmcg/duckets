"""What each sign-in, change and refusal writes to the two security logs, and who reads them."""

import base64
import hashlib
import hmac
import struct
from contextlib import closing
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import IntegrityError

from tests.api.conftest import _signed_client
from tests.auth.software_authenticator import SoftwareAuthenticator

ADMIN_EMAIL = "admin@example.test"
ORIGIN = "https://localhost"
PASSWORD = "A-very-uncommon-secret-57391!"
NEW_PASSWORD = "Another-uncommon-secret-8472!"
ADDRESS = "127.0.0.1"
SIGNED_CLIENT_DEVICE = "API test browser"  # What `_signed_client` calls its session.
REQUEST_DEVICE = "Browser on Unknown platform"  # What a request from TestClient looks like.

INSTALL_EMPTY = dict.fromkeys(
    (
        "actor_id",
        "actor_email",
        "session_id",
        "device",
        "address",
        "subject_id",
        "subject_email",
        "detail",
    )
)
REFUSE_ROWS = """
    CREATE TRIGGER refuse_rows BEFORE INSERT ON security_event
    BEGIN SELECT RAISE(ABORT, 'synthetic failure'); END
"""


def _install_rows(app):
    with app.state.directory.read() as connection:
        rows = connection.exec_driver_sql("SELECT * FROM security_event ORDER BY id").mappings()
        return [dict(row) for row in rows]


def _new_rows(app, act):
    """Run `act`, and return its answer with every column but the id and time of the rows added."""
    before = len(_install_rows(app))
    started = datetime.now(UTC).isoformat(timespec="microseconds")
    answer = act()
    rows = _install_rows(app)[before:]
    for row in rows:
        row.pop("id")
        assert started <= row.pop("at") <= datetime.now(UTC).isoformat(timespec="microseconds")
    return answer, rows


def _browser(app):
    return TestClient(
        app,
        base_url=ORIGIN,
        client=(ADDRESS, 50000),
        headers={"X-Duckets-Request": "1"},
    )


def _person(app, email=ADMIN_EMAIL, *, password=None, admin=False):
    """A signed-in, confirmed person. The first one made is a Duckets Admin."""
    directory = app.state.directory
    user_id = directory.create_user(email, f"{email.split('@')[0]} name", password)
    if admin:
        directory.set_admin(user_id, True)
    client = _signed_client(app, user_id)
    client.user_id, client.email = user_id, email
    client.session_id = app.state.sessions.list(user_id)[0].id
    return client


def _by(client, action, **fields):
    return {
        **INSTALL_EMPTY,
        "actor_kind": "user",
        "actor_id": client.user_id,
        "actor_email": client.email,
        "session_id": client.session_id,
        "device": SIGNED_CLIENT_DEVICE,
        "action": action,
        "outcome": "ok",
        **fields,
    }


def _about(person):
    return {"subject_id": person.user_id, "subject_email": person.email}


def _signed_in(app, browser, email, how):
    record = app.state.sessions.lookup(browser.cookies["duckets_session"], datetime.now(UTC))
    return {
        **INSTALL_EMPTY,
        "actor_kind": "user",
        "actor_id": app.state.directory.find(email).id,
        "actor_email": email,
        "session_id": record.id,
        "device": REQUEST_DEVICE,
        "address": ADDRESS,
        "action": "signed_in",
        "outcome": "ok",
        "detail": how,
    }


def _code(secret, *, later=0):
    now = datetime.now(UTC) + timedelta(seconds=later)
    digest = hmac.new(
        base64.b32decode(secret), struct.pack(">Q", int(now.timestamp()) // 30), hashlib.sha1
    ).digest()
    offset = digest[-1] & 0x0F
    value = int.from_bytes(digest[offset : offset + 4], "big") & 0x7FFFFFFF
    return f"{value % 1_000_000:06d}"


def _add_passkey(client):
    """Return the authenticator, and the request that adds its passkey."""
    options = client.post("/api/auth/passkeys/options").json()
    authenticator = SoftwareAuthenticator()
    body = {
        "challenge_id": options["challenge_id"],
        "name": "Test passkey",
        "passkey": authenticator.register(options, origin=ORIGIN),
    }
    return authenticator, lambda: client.post("/api/auth/passkeys", json=body)


def _use_passkey(client, authenticator, path):
    options = client.post(f"{path}/options").json()
    return {
        "challenge_id": options["challenge_id"],
        "passkey": authenticator.authenticate(options, origin=ORIGIN),
    }


def _turn_on_code(client):
    secret = client.post("/api/auth/totp/start").json()["secret"]
    return secret, lambda: client.post("/api/auth/totp/finish", json={"code": _code(secret)})


def _need_code(browser, email):
    answer = browser.post("/api/auth/sign-in", json={"email": email, "password": PASSWORD})
    assert answer.json()["error"]["code"] == "code_needed"
    return answer.json()["ticket"]


def _reset_path(admin, person):
    return f"/api/auth{admin.post(f'/api/admin/users/{person.user_id}/reset').json()['link']}"


def _admin_invite(admin, email):
    return admin.post("/api/admin/invites", json={"email": email, "admin": True}).json()


# Each case acts through the API and returns the answer's status, the rows added and the rows due.


def _case_setup(app):
    browser = _browser(app)
    app.state.setup_code = type("Code", (), {"check": lambda *_: True, "clear": lambda _: None})()
    body = {"code": "x", "email": ADMIN_EMAIL, "display_name": "First", "password": PASSWORD}
    answer, rows = _new_rows(app, lambda: browser.post("/api/auth/setup", json=body))
    return answer, 201, rows, [_signed_in(app, browser, ADMIN_EMAIL, "setup")]


def _case_password(app):
    _person(app, password=PASSWORD)
    browser = _browser(app)
    body = {"email": f" {ADMIN_EMAIL.upper()} ", "password": PASSWORD}
    answer, rows = _new_rows(app, lambda: browser.post("/api/auth/sign-in", json=body))
    return answer, 200, rows, [_signed_in(app, browser, ADMIN_EMAIL, "password")]


def _case_passkey(app):
    authenticator, add = _add_passkey(_person(app))
    assert add().status_code == 201
    browser = _browser(app)
    path = "/api/auth/passkey/sign-in"
    body = _use_passkey(browser, authenticator, path)
    answer, rows = _new_rows(app, lambda: browser.post(path, json=body))
    return answer, 200, rows, [_signed_in(app, browser, ADMIN_EMAIL, "passkey")]


def _case_code(app):
    secret, finish = _turn_on_code(_person(app, password=PASSWORD))
    assert finish().status_code == 204
    browser = _browser(app)
    body = {"ticket": _need_code(browser, ADMIN_EMAIL), "code": _code(secret, later=30)}
    answer, rows = _new_rows(app, lambda: browser.post("/api/auth/sign-in/code", json=body))
    return answer, 200, rows, [_signed_in(app, browser, ADMIN_EMAIL, "code")]


def _case_household_invite(app):
    household_id = app.state.households.create("Example household")
    invited = _person(app).post(
        f"/api/households/{household_id}/access/invites",
        json={"email": "new@example.test", "role": "member"},
    )
    browser = _browser(app)
    body = {"display_name": "New", "password": PASSWORD}
    answer, rows = _new_rows(
        app, lambda: browser.post(f"/api/auth{invited.json()['link']}", json=body)
    )
    return answer, 201, rows, [_signed_in(app, browser, "new@example.test", "invite")]


def _case_admin_invite_new_person(app):
    invite = _admin_invite(_person(app), "new@example.test")
    browser = _browser(app)
    body = {"display_name": "New", "password": PASSWORD}
    answer, rows = _new_rows(app, lambda: browser.post(f"/api/auth{invite['link']}", json=body))
    signed_in = _signed_in(app, browser, "new@example.test", "invite")
    added = {
        **signed_in,
        "session_id": None,
        "address": None,
        "action": "admin_added",
        "subject_id": signed_in["actor_id"],
        "subject_email": "new@example.test",
    }
    return answer, 201, rows, [added, signed_in]


def _case_admin_invite_existing_person(app):
    invite = _admin_invite(_person(app), "existing@example.test")
    existing = _person(app, "existing@example.test")
    answer, rows = _new_rows(app, lambda: existing.post(f"/api/auth{invite['link']}", json={}))
    due = _by(existing, "admin_added", **_about(existing), detail="invite")
    return answer, 200, rows, [due]


def _case_reset_by_password(app):
    path = _reset_path(_person(app), _person(app, "lost@example.test", password=PASSWORD))
    browser = _browser(app)
    answer, rows = _new_rows(app, lambda: browser.post(path, json={"password": NEW_PASSWORD}))
    return answer, 200, rows, [_signed_in(app, browser, "lost@example.test", "reset")]


def _case_reset_by_passkey(app):
    path = _reset_path(_person(app), _person(app, "lost@example.test", password=PASSWORD))
    browser = _browser(app)
    options = browser.post(f"{path}/passkey-options").json()
    body = {
        "challenge_id": options["challenge_id"],
        "passkey": SoftwareAuthenticator().register(options, origin=ORIGIN),
    }
    answer, rows = _new_rows(app, lambda: browser.post(path, json=body))
    return answer, 200, rows, [_signed_in(app, browser, "lost@example.test", "reset")]


def _case_signed_out(app):
    person = _person(app)
    answer, rows = _new_rows(app, lambda: person.post("/api/auth/sign-out"))
    return answer, 204, rows, [_by(person, "signed_out")]


def _case_signed_out_from_the_list(app):
    person = _person(app)
    path = f"/api/auth/sessions/{person.session_id}"
    answer, rows = _new_rows(app, lambda: person.delete(path))
    return answer, 204, rows, [_by(person, "signed_out")]


def _case_own_other_session_ended(app):
    person = _person(app)
    with closing(_signed_client(app, person.user_id)):
        [other] = [
            record.id
            for record in app.state.sessions.list(person.user_id)
            if record.id != person.session_id
        ]
        answer, rows = _new_rows(app, lambda: person.delete(f"/api/auth/sessions/{other}"))
    return answer, 204, rows, [_by(person, "session_ended", **_about(person), detail=other)]


def _case_another_persons_session_ended(app):
    admin, member = _person(app), _person(app, "other@example.test", admin=True)
    household_id = app.state.households.create("Example household")
    path = f"/api/households/{household_id}/access/sessions/{member.session_id}"
    answer, rows = _new_rows(app, lambda: admin.delete(path))
    due = _by(admin, "session_ended", **_about(member), detail=member.session_id)
    return answer, 204, rows, [due]


def _case_signed_out_everywhere(app):
    admin, member = _person(app), _person(app, "other@example.test", admin=True)
    _signed_client(app, member.user_id).close()
    household_id = app.state.households.create("Example household")
    path = f"/api/households/{household_id}/access/users/{member.user_id}/sessions"
    answer, rows = _new_rows(app, lambda: admin.delete(path))
    return answer, 204, rows, [_by(admin, "signed_out_everywhere", **_about(member))]


def _case_signed_themselves_out_everywhere(app):
    admin = _person(app)
    household_id = app.state.households.create("Example household")
    path = f"/api/households/{household_id}/access/users/{admin.user_id}/sessions"
    answer, rows = _new_rows(app, lambda: admin.delete(path))
    return answer, 204, rows, [_by(admin, "signed_out_everywhere", **_about(admin))]


def _case_password_set(app):
    person = _person(app, password=PASSWORD)
    _signed_client(app, person.user_id).close()  # Ending this one writes no row of its own.
    body = {"current": PASSWORD, "new": NEW_PASSWORD}
    answer, rows = _new_rows(app, lambda: person.post("/api/auth/password", json=body))
    return answer, 200, rows, [_by(person, "password_set")]


def _case_password_removed(app):
    person = _person(app, password=PASSWORD)
    assert _add_passkey(person)[1]().status_code == 201
    assert _turn_on_code(person)[1]().status_code == 204
    answer, rows = _new_rows(app, lambda: person.delete("/api/auth/password"))
    return answer, 204, rows, [_by(person, "password_removed")]


def _case_passkey_added(app):
    person = _person(app)
    _authenticator, add = _add_passkey(person)
    answer, rows = _new_rows(app, add)
    return answer, 201, rows, [_by(person, "passkey_added")]


def _case_passkey_removed(app):
    person = _person(app, password=PASSWORD)
    passkey_id = _add_passkey(person)[1]().json()["id"]
    answer, rows = _new_rows(app, lambda: person.delete(f"/api/auth/passkeys/{passkey_id}"))
    return answer, 204, rows, [_by(person, "passkey_removed")]


def _case_code_turned_on(app):
    person = _person(app, password=PASSWORD)
    _secret, finish = _turn_on_code(person)
    answer, rows = _new_rows(app, finish)
    return answer, 204, rows, [_by(person, "code_turned_on")]


def _case_code_turned_off(app):
    person = _person(app, password=PASSWORD)
    assert _turn_on_code(person)[1]().status_code == 204
    answer, rows = _new_rows(app, lambda: person.delete("/api/auth/totp"))
    return answer, 204, rows, [_by(person, "code_turned_off")]


def _case_admin_invite_created(app):
    admin = _person(app)
    body = {"email": " New@Example.test ", "admin": True}
    answer, rows = _new_rows(app, lambda: admin.post("/api/admin/invites", json=body))
    due = _by(admin, "admin_invite_created", subject_email="new@example.test")
    return answer, 201, rows, [due]


def _case_admin_invite_removed(app):
    admin = _person(app)
    invite_id = _admin_invite(admin, "new@example.test")["id"]
    answer, rows = _new_rows(app, lambda: admin.delete(f"/api/admin/invites/{invite_id}"))
    due = _by(admin, "admin_invite_removed", subject_email="new@example.test")
    return answer, 204, rows, [due]


def _case_admin_added(app):
    admin, other = _person(app), _person(app, "other@example.test")
    path = f"/api/admin/users/{other.user_id}"
    answer, rows = _new_rows(app, lambda: admin.patch(path, json={"admin": True}))
    return answer, 200, rows, [_by(admin, "admin_added", **_about(other))]


def _case_admin_removed(app):
    admin, other = _person(app), _person(app, "other@example.test", admin=True)
    path = f"/api/admin/users/{other.user_id}"
    answer, rows = _new_rows(app, lambda: admin.patch(path, json={"admin": False}))
    return answer, 200, rows, [_by(admin, "admin_removed", **_about(other))]


def _case_reset_link_created(app):
    admin, other = _person(app), _person(app, "other@example.test")
    path = f"/api/admin/users/{other.user_id}/reset"
    answer, rows = _new_rows(app, lambda: admin.post(path))
    return answer, 201, rows, [_by(admin, "reset_link_created", **_about(other))]


def _case_account_deleted(app):
    admin, other = _person(app), _person(app, "other@example.test")
    answer, rows = _new_rows(app, lambda: admin.delete(f"/api/admin/users/{other.user_id}"))
    return answer, 204, rows, [_by(admin, "account_deleted", **_about(other))]


INSTALL_CASES = {
    name.removeprefix("_case_"): case
    for name, case in list(globals().items())
    if name.startswith("_case_")
}


@pytest.mark.parametrize("name", INSTALL_CASES)
def test_each_install_action_logged(api_app, name):
    answer, status, rows, due = INSTALL_CASES[name](api_app)

    assert answer.status_code == status
    assert rows == due


@pytest.mark.parametrize("change", ["password", "role", "reset-link", "sign-in"])
def test_a_change_that_cannot_be_logged_is_not_saved(api_app, change):
    admin = _person(api_app, password=PASSWORD)
    old_reset = _reset_path(admin, _person(api_app, "lost@example.test"))
    directory = api_app.state.directory
    lost_id = directory.find("lost@example.test").id
    act = {
        "password": lambda: admin.post(
            "/api/auth/password", json={"current": PASSWORD, "new": NEW_PASSWORD}
        ),
        "role": lambda: admin.patch(f"/api/admin/users/{lost_id}", json={"admin": True}),
        "reset-link": lambda: admin.post(f"/api/admin/users/{lost_id}/reset"),
        "sign-in": lambda: _browser(api_app).post(
            "/api/auth/sign-in", json={"email": ADMIN_EMAIL, "password": PASSWORD}
        ),
    }[change]
    with directory.transaction() as connection:
        connection.exec_driver_sql(REFUSE_ROWS)

    with pytest.raises(IntegrityError):  # A 500 outside the tests.
        act()

    assert directory.verify_password(admin.user_id, PASSWORD) is True
    assert directory.get(lost_id).is_admin is False
    assert _browser(api_app).get(old_reset).status_code == 200
    assert [record.id for record in api_app.state.sessions.list(admin.user_id)] == [
        admin.session_id
    ]


def test_no_row_when_nothing_changed(api_app):
    admin = _person(api_app, password=PASSWORD)
    second = _person(api_app, "second@example.test", admin=True)
    member = _person(api_app, "member@example.test")
    invite_id = _admin_invite(admin, "new@example.test")["id"]
    household_id = api_app.state.households.create("Example household")
    assert admin.delete(f"/api/admin/invites/{invite_id}").status_code == 204
    everywhere = f"/api/households/{household_id}/access/users/{second.user_id}/sessions"
    assert admin.delete(everywhere).status_code == 204

    def nothing():
        users = "/api/admin/users"
        sessions = api_app.state.sessions
        assert admin.patch(f"{users}/{second.user_id}", json={"admin": True}).status_code == 200
        assert admin.patch(f"{users}/{member.user_id}", json={"admin": False}).status_code == 200
        assert admin.delete(f"/api/admin/invites/{invite_id}").status_code == 404
        assert admin.delete(everywhere).status_code == 204
        assert admin.delete("/api/auth/totp").status_code == 204
        assert member.delete("/api/auth/password").status_code == 204
        assert admin.delete("/api/auth/passkeys/AAAA").status_code == 404
        assert admin.delete(f"/api/auth/sessions/{second.session_id}").status_code == 404
        return sessions

    _sessions, rows = _new_rows(api_app, nothing)

    assert rows == []
