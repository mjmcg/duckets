"""What each sign-in, change and refusal writes to the two security logs, and who reads them."""

import asyncio
import base64
import hashlib
import hmac
import io
import logging
import re
import socket
import struct
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime, timedelta
from functools import partial

import pytest
import uvicorn
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from duckets.app import _BackgroundState, _read_households, create_app
from duckets.auth import directory as directory_module
from duckets.auth.directory import DatabaseBusy, UserDirectory, record_install
from duckets.auth.passkeys import CeremonyStore
from duckets.cli import main
from duckets.services.security_log import MAINTENANCE, record_household
from tests.api.conftest import _signed_client, was
from tests.api.test_admin_api import _dump, _HeldLock
from tests.auth.software_authenticator import SoftwareAuthenticator
from tests.test_cli import _distinctive_bundle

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
    """A signed-in, confirmed person. The first one made is an Admin."""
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
        json={"email": "new@example.test", "role": "editor"},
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


def _refused(person, detail, *, action="signed_in"):
    """The row for a refused try at a sign-in; `person` is None for a name nobody has."""
    return {
        **INSTALL_EMPTY,
        "actor_kind": "user",
        "actor_id": person.user_id if person else None,
        "actor_email": person.email if person else None,
        "device": REQUEST_DEVICE,
        "address": ADDRESS,
        "action": action,
        "outcome": "refused",
        "detail": detail,
    }


def _try_password(app, email, password="Not-the-password-4821!"):
    return _browser(app).post("/api/auth/sign-in", json={"email": email, "password": password})


def _try_passkey(app, authenticator, *, origin="https://elsewhere.example.test"):
    """Sign in with a passkey made for another site, which is refused."""
    browser = _browser(app)
    options = browser.post("/api/auth/passkey/sign-in/options").json()
    body = {
        "challenge_id": options["challenge_id"],
        "passkey": authenticator.authenticate(options, origin=origin),
    }
    return browser.post("/api/auth/passkey/sign-in", json=body)


@pytest.mark.parametrize(
    ("method", "known"),
    [
        ("password", True),
        ("password", False),
        ("code", True),  # It needs a ticket, and only an account gets one.
        ("passkey", True),
        ("passkey", False),
    ],
)
def test_failed_sign_in_logged_to_install_log(api_app, method, known):
    person = _person(api_app, password=PASSWORD)
    if method == "password":
        email = person.email if known else "nobody@example.test"
        answer, rows = _new_rows(api_app, lambda: _try_password(api_app, email))
    elif method == "code":
        secret, finish = _turn_on_code(person)
        assert finish().status_code == 204
        browser = _browser(api_app)
        wrong = f"{(int(_code(secret)) + 500_000) % 1_000_000:06d}"
        body = {"ticket": _need_code(browser, person.email), "code": wrong}
        answer, rows = _new_rows(api_app, lambda: browser.post("/api/auth/sign-in/code", json=body))
    else:
        authenticator, add = _add_passkey(person)
        passkey_id = add().json()["id"]
        if not known:
            removed = person.delete(f"/api/auth/passkeys/{passkey_id}")
            assert removed.status_code == 204
        answer, rows = _new_rows(api_app, lambda: _try_passkey(api_app, authenticator))

    assert answer.status_code == 401
    assert rows == [_refused(person if known else None, method)]


@pytest.mark.parametrize("method", ["password", "passkey", "current-password"])
def test_failed_confirm_logged(api_app, method):
    person = _person(api_app, password=PASSWORD)
    if method == "passkey":
        authenticator, add = _add_passkey(person)
        assert add().status_code == 201
        options = person.post("/api/auth/confirm/options").json()
        passkey = authenticator.authenticate(options, origin="https://elsewhere.example.test")
        body = {"challenge_id": options["challenge_id"], "passkey": passkey}
        path = "/api/auth/confirm"
    elif method == "password":
        path, body = "/api/auth/confirm", {"password": "Not-the-password-4821!"}
    else:
        path = "/api/auth/password"
        body = {"current": "Not-the-password-4821!", "new": NEW_PASSWORD}

    answer, rows = _new_rows(api_app, lambda: person.post(path, json=body))

    assert answer.status_code == 401
    due = _by(
        person,
        "confirm",
        outcome="refused",
        address=ADDRESS,
        detail="passkey" if method == "passkey" else "password",
    )
    assert rows == [due]


def test_signing_out_does_not_lose_a_refused_confirm(api_app, monkeypatch):
    person = _person(api_app, password=PASSWORD)
    directory = api_app.state.directory
    real_verify = directory.verify_password

    def sign_out_meanwhile(*args):
        api_app.state.sessions.end(person.session_id, by=person.session_id)
        return real_verify(*args)

    monkeypatch.setattr(directory, "verify_password", sign_out_meanwhile)
    body = {"password": "Not-the-password-4821!"}
    answer, rows = _new_rows(api_app, lambda: person.post("/api/auth/confirm", json=body))

    assert answer.status_code == 401
    assert rows == [
        _by(person, "signed_out"),
        _refused(person, "password", action="confirm"),
    ]


def test_right_password_without_the_code_logged(api_app):
    person = _person(api_app, password=PASSWORD)
    secret, finish = _turn_on_code(person)
    assert finish().status_code == 204
    browser = _browser(api_app)

    ticket, rows = _new_rows(api_app, lambda: _need_code(browser, person.email))
    assert rows == [_refused(person, "code_needed")]

    body = {"ticket": ticket, "code": _code(secret, later=30)}
    answer, rows = _new_rows(api_app, lambda: browser.post("/api/auth/sign-in/code", json=body))
    assert answer.status_code == 200
    assert rows == [_signed_in(api_app, browser, person.email, "code")]


def test_a_code_prompt_that_cannot_be_logged_still_works(api_app, caplog):
    person = _person(api_app, password=PASSWORD)
    secret, finish = _turn_on_code(person)
    assert finish().status_code == 204
    browser = _browser(api_app)
    with api_app.state.directory.transaction() as connection:
        connection.exec_driver_sql(REFUSE_ROWS)

    ticket, rows = _new_rows(api_app, lambda: _need_code(browser, person.email))

    assert rows == []
    [warning] = [record for record in caplog.records if record.name == "duckets"]
    assert warning.getMessage() == "Skipped logging a refused try: IntegrityError"
    with api_app.state.directory.transaction() as connection:
        connection.exec_driver_sql("DROP TRIGGER refuse_rows")
    body = {"ticket": ticket, "code": _code(secret, later=30)}
    assert browser.post("/api/auth/sign-in/code", json=body).status_code == 200


def test_right_passwords_without_the_code_bring_on_no_wait(api_app):
    person = _person(api_app, password=PASSWORD)
    assert _turn_on_code(person)[1]().status_code == 204

    for _try in range(8):  # Five wrong tries bring on a wait.
        _need_code(_browser(api_app), person.email)

    assert _try_password(api_app, person.email).status_code == 401


def test_a_full_ticket_store_still_logs_the_try(api_app, monkeypatch):
    person = _person(api_app, password=PASSWORD)
    assert _turn_on_code(person)[1]().status_code == 204
    store = CeremonyStore(limit=1)
    in_use = store.create_ticket(
        user_id="0" * 16, email="other@example.test", expected_password_hash="synthetic-hash"
    )
    assert store.admit_ticket(in_use) is not None
    monkeypatch.setattr("duckets.api.auth.ceremonies", store)

    answer, rows = _new_rows(api_app, lambda: _try_password(api_app, person.email, PASSWORD))

    assert (answer.status_code, answer.json()["error"]["code"]) == (503, "busy_try_again")
    assert rows == [_refused(person, "code_needed")]


def test_code_prompts_for_one_account_stop_at_the_daily_limit(api_app):
    person = _person(api_app, password=PASSWORD)
    other = _person(api_app, "other@example.test", password=PASSWORD)
    for each in (person, other):
        assert _turn_on_code(each)[1]().status_code == 204
    directory = api_app.state.directory
    with directory.transaction() as connection:
        for detail, count in {"code_needed": 99, "password": 5, "code": 5}.items():
            for _try in range(count):  # Only the first kind counts towards the limit.
                record_install(
                    connection,
                    "signed_in",
                    by_user=person.user_id,
                    outcome="refused",
                    detail=detail,
                )

    def prompted(who):
        return _new_rows(api_app, lambda: _need_code(_browser(api_app), who.email))[1]

    assert prompted(person) == [_refused(person, "code_needed")]
    assert prompted(person) == []
    assert _new_rows(api_app, lambda: _try_password(api_app, person.email))[1] == [
        _refused(person, "password")
    ]
    assert prompted(other) == [_refused(other, "code_needed")]

    a_day_ago = datetime.now(UTC) - timedelta(hours=24)
    with directory.transaction() as connection:
        connection.exec_driver_sql(
            "UPDATE security_event SET at = ?", (a_day_ago.isoformat(timespec="microseconds"),)
        )
    assert prompted(person) == [_refused(person, "code_needed")]


def test_refused_passkeys_for_one_account_stop_at_the_daily_limit(api_app):
    person = _person(api_app, password=PASSWORD)
    other = _person(api_app, "other@example.test", password=PASSWORD)
    passkeys = {}
    for each in (person, other):
        assert _turn_on_code(each)[1]().status_code == 204
        passkeys[each], add = _add_passkey(each)
        assert add().status_code == 201
    directory = api_app.state.directory

    def tried(who, address=ADDRESS, origin="https://elsewhere.example.test"):
        def act():
            browser = TestClient(
                api_app,
                base_url=ORIGIN,
                client=(address, 50000),
                headers={"X-Duckets-Request": "1"},
            )
            options = browser.post("/api/auth/passkey/sign-in/options").json()
            body = {
                "challenge_id": options["challenge_id"],
                "passkey": passkeys[who].authenticate(options, origin=origin),
            }
            return browser.post("/api/auth/passkey/sign-in", json=body)

        answer, rows = _new_rows(api_app, act)
        return answer.status_code, rows

    with directory.transaction() as connection:
        for _try in range(5):  # Neither of these counts towards the limit.
            for action, detail in (("signed_in", "password"), ("confirm", "passkey")):
                record_install(
                    connection, action, by_user=person.user_id, outcome="refused", detail=detail
                )

    # From many addresses, so no address is stopped at its twentieth.
    for number in range(100):
        address = f"127.0.1.{number // 10}"
        due = {**_refused(person, "passkey"), "address": address}
        assert tried(person, address) == (401, [due])
    assert tried(person, "127.0.1.10") == (401, [])

    assert _new_rows(api_app, lambda: _try_password(api_app, person.email))[1] == [
        _refused(person, "password")
    ]
    assert _new_rows(api_app, lambda: _need_code(_browser(api_app), person.email))[1] == [
        _refused(person, "code_needed")
    ]
    assert tried(other) == (401, [_refused(other, "passkey")])
    status, [signed_in] = tried(person, origin=ORIGIN)
    assert (status, signed_in["outcome"], signed_in["detail"]) == (200, "ok", "passkey")

    a_day_ago = datetime.now(UTC) - timedelta(hours=24)
    with directory.transaction() as connection:
        connection.exec_driver_sql(
            "UPDATE security_event SET at = ?", (a_day_ago.isoformat(timespec="microseconds"),)
        )
    assert tried(person) == (401, [_refused(person, "passkey")])


def test_refusals_for_unknown_names_stop_at_the_daily_limit(api_app):
    person = _person(api_app, password=PASSWORD)
    directory = api_app.state.directory
    with directory.transaction() as connection:
        for _try in range(99):
            record_install(connection, "signed_in", outcome="refused", detail="password")
        for _try in range(5):  # Neither of these counts towards the limit.
            record_install(
                connection,
                "signed_in",
                by_user=person.user_id,
                outcome="refused",
                detail="password",
            )
            record_install(connection, "confirm", outcome="refused", detail="password")

    def tried(email):
        answer, rows = _new_rows(api_app, lambda: _try_password(api_app, email))
        assert answer.status_code == 401
        return rows

    assert tried("first@example.test") == [_refused(None, "password")]
    assert tried("second@example.test") == []
    assert tried(person.email) == [_refused(person, "password")]

    a_day_ago = datetime.now(UTC) - timedelta(hours=24)
    with directory.transaction() as connection:
        connection.exec_driver_sql(
            "UPDATE security_event SET at = ?", (a_day_ago.isoformat(timespec="microseconds"),)
        )
    assert tried("third@example.test") == [_refused(None, "password")]


@pytest.mark.parametrize("detail", ["password", "code_needed"])
def test_a_refusal_is_written_after_the_answer_and_off_the_event_loop(api_app, monkeypatch, detail):
    person = None
    email = "nobody@example.test"
    if detail == "code_needed":
        person = _person(api_app, password=PASSWORD)
        assert _turn_on_code(person)[1]().status_code == 204
        email = person.email
    seen = []

    async def watched(scope, receive, send):
        async def watched_send(message):
            await send(message)
            if message["type"] == "http.response.body" and not message.get("more_body"):
                seen.append(("answered", threading.get_ident()))

        await api_app(scope, receive, watched_send)

    def watched_record(*args, **kwargs):
        seen.append(("logged", threading.get_ident()))
        return record_install(*args, **kwargs)

    monkeypatch.setattr("duckets.auth.directory.record_install", watched_record)
    monkeypatch.setattr("duckets.auth.sessions.record_install", watched_record)
    body = {"email": email, "password": PASSWORD}
    answer, rows = _new_rows(
        api_app, lambda: _browser(watched).post("/api/auth/sign-in", json=body)
    )

    assert answer.status_code == 401
    assert rows == [_refused(person, detail)]
    [(first, event_loop), (second, writer)] = seen
    assert (first, second) == ("answered", "logged")
    assert writer != event_loop


def test_hanging_up_before_the_answer_does_not_hide_a_refusal(api_app, monkeypatch):
    directory = api_app.state.directory
    real_verify = directory.verify_password_snapshot
    checking, hung_up = threading.Event(), threading.Event()

    def slow_verify(*args):
        checking.set()
        assert hung_up.wait(5)
        return real_verify(*args)

    monkeypatch.setattr(directory, "verify_password_snapshot", slow_verify)
    listener = socket.create_server(("127.0.0.1", 0))
    config = uvicorn.Config(api_app, lifespan="off", log_config=None, access_log=False)
    server = uvicorn.Server(config)
    serving = threading.Thread(target=server.run, kwargs={"sockets": [listener]})
    serving.start()
    try:
        body = b'{"email": "nobody@example.test", "password": "Not-the-password-4821!"}'
        with socket.create_connection(listener.getsockname(), timeout=5) as caller:
            caller.sendall(
                b"POST /api/auth/sign-in HTTP/1.1\r\nHost: localhost\r\nX-Duckets-Request: 1\r\n"
                b"Content-Type: application/json\r\nContent-Length: %d\r\n\r\n" % len(body) + body
            )
            assert checking.wait(5)
        deadline = time.monotonic() + 5
        while server.server_state.connections and time.monotonic() < deadline:
            time.sleep(0.01)
        assert not server.server_state.connections  # The server knows the caller has gone.
        hung_up.set()
        while not (rows := _install_rows(api_app)) and time.monotonic() < deadline:
            time.sleep(0.01)
    finally:
        hung_up.set()
        server.should_exit = True
        serving.join(timeout=10)
        listener.close()

    assert [(row["action"], row["outcome"], row["detail"]) for row in rows] == [
        ("signed_in", "refused", "password")
    ]


def test_unknown_name_is_not_stored(api_app, settings, caplog):
    caplog.set_level(logging.DEBUG)
    _person(api_app)
    typed = "My-secret-in-the-wrong-box-9034!"

    for name in (typed, f"{typed}@example.test"):
        answer, rows = _new_rows(api_app, lambda name=name: _try_password(api_app, name))
        assert answer.status_code == 401
        assert rows == [_refused(None, "password")]
        assert typed.casefold() not in answer.text.casefold()

    assert typed.casefold() not in str(_install_rows(api_app)).casefold()
    assert typed.casefold() not in caplog.text.casefold()


def test_a_refusal_that_cannot_be_logged_is_still_401(api_app, caplog):
    person = _person(api_app, password=PASSWORD)
    logged = {email: _try_password(api_app, email) for email in (person.email, "no@example.test")}
    with api_app.state.directory.transaction() as connection:
        connection.exec_driver_sql(REFUSE_ROWS)

    for email, before in logged.items():
        caplog.clear()
        answer, rows = _new_rows(api_app, lambda email=email: _try_password(api_app, email))

        assert rows == []
        assert (answer.status_code, answer.content) == (401, before.content)
        assert answer.headers == before.headers
        [warning] = [record for record in caplog.records if record.name == "duckets"]
        assert (warning.levelname, warning.getMessage()) == (
            "WARNING",
            "Skipped logging a refused try: IntegrityError",
        )
        assert warning.exc_info is None


def test_other_refusals_leave_no_row(api_app):
    person = _person(api_app, password=PASSWORD)
    browser = _browser(api_app)
    assert person.post("/api/auth/totp/start").status_code == 200

    def refused():
        code = {"ticket": "expired", "code": "000000"}
        assert browser.post("/api/auth/sign-in/code", json=code).status_code == 401
        assert person.post("/api/auth/totp/finish", json={"code": "nope"}).status_code == 401
        new = {"password": NEW_PASSWORD}
        assert browser.post("/api/auth/reset/made-up", json=new).status_code == 404
        assert browser.post("/api/auth/invite/admin.made-up", json={}).status_code == 404
        for _try in range(5):
            api_app.state.sign_in_limiter.failed(person.email, ADDRESS, datetime.now(UTC))
        assert _try_password(api_app, person.email).status_code == 429

    _nothing, rows = _new_rows(api_app, refused)

    assert rows == []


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
        api_app.state.sessions.end("0" * 16, by=admin.session_id)
        assert admin.patch(f"{users}/{second.user_id}", json={"admin": True}).status_code == 200
        assert admin.patch(f"{users}/{member.user_id}", json={"admin": False}).status_code == 200
        assert admin.delete(f"/api/admin/invites/{invite_id}").status_code == 404
        assert admin.delete(everywhere).status_code == 204
        assert admin.delete("/api/auth/totp").status_code == 204
        assert member.delete("/api/auth/password").status_code == 204
        assert admin.delete("/api/auth/passkeys/AAAA").status_code == 404
        assert admin.delete(f"/api/auth/sessions/{second.session_id}").status_code == 404

    _nothing, rows = _new_rows(api_app, nothing)

    assert rows == []


HOUSEHOLD_EMPTY = dict.fromkeys(("subject_id", "subject_name", "detail"))


def _household_rows(app, household_id):
    with app.state.households.open(household_id).factory() as session:
        rows = session.execute(text("SELECT * FROM security_event ORDER BY id")).mappings()
        return [dict(row) for row in rows]


def _new_household_rows(app, household_id, act):
    """As `_new_rows`, for a household's log; the change must add nothing to the install's."""
    before = len(_household_rows(app, household_id))
    started = datetime.now(UTC).isoformat(timespec="microseconds")
    answer, installs = _new_rows(app, act)
    rows = _household_rows(app, household_id)[before:]
    for row in rows:
        row.pop("id")
        assert started <= row.pop("at") <= datetime.now(UTC).isoformat(timespec="microseconds")
    return answer, rows, installs


def _name(person):
    return f"{person.email.split('@')[0]} name"


def _in_household(client, action, **fields):
    return {
        **HOUSEHOLD_EMPTY,
        "actor_kind": "user",
        "actor_id": client.user_id,
        "actor_name": _name(client),
        "session_id": client.session_id,
        "device": SIGNED_CLIENT_DEVICE,
        "action": action,
        **fields,
    }


def _to(person):
    return {"subject_id": person.user_id, "subject_name": _name(person)}


def _household(app):
    """A household with an Editor, and two Admins."""
    admin = _person(app)
    household_id = app.state.households.create("Example household")
    other_admin = _person(app, "other_admin@example.test", admin=True)
    editor = _join(app, household_id, _person(app, "editor@example.test"), "editor")
    return household_id, f"/api/households/{household_id}/access", admin, other_admin, editor


def _join(app, household_id, person, role, *, linked=True):
    if linked:
        app.state.directory.add_household(person.user_id, household_id)
    with app.state.households.open(household_id).factory() as session:
        session.execute(
            text(
                "INSERT INTO membership (user_id, role, viewer_until, created_at) "
                "VALUES (:user_id, :role, NULL, '2026-12-20T00:00:00+00:00')"
            ),
            {"user_id": person.user_id, "role": role},
        )
        session.commit()
    return person


def _roles(app, household_id):
    with app.state.households.open(household_id).factory() as session:
        rows = session.execute(text("SELECT user_id, role FROM membership"))
        return {user_id: role for user_id, role in rows}


def _invited(client, access, email, role="editor"):
    answer = client.post(f"{access}/invites", json={"email": email, "role": role})
    assert answer.status_code == 201
    return answer.json()


@pytest.mark.parametrize(
    "action",
    [
        "invite_created",
        "invite_removed",
        "accepted_by_someone_new",
        "accepted_by_someone_signed_in",
        "role_changed",
        "added_by_an_admin",
        "viewer_until",
        "user_removed",
    ],
)
def test_each_household_action_logged(api_app, action):
    household_id, access, admin, other_admin, member = _household(api_app)
    installs_due = []
    if action == "invite_created":
        answer, rows, installs = _new_household_rows(
            api_app,
            household_id,
            lambda: other_admin.post(
                f"{access}/invites", json={"email": "new@example.test", "role": "viewer"}
            ),
        )
        invite_id = answer.json()["id"]
        due = _in_household(other_admin, "invite_created", subject_id=invite_id, detail="viewer")
    elif action == "invite_removed":
        invite_id = _invited(other_admin, access, "new@example.test")["id"]
        answer, rows, installs = _new_household_rows(
            api_app, household_id, lambda: other_admin.delete(f"{access}/invites/{invite_id}")
        )
        due = _in_household(other_admin, "invite_removed", subject_id=invite_id)
    elif action == "accepted_by_someone_new":
        invite = _invited(other_admin, access, "new@example.test")
        browser = _browser(api_app)
        body = {"display_name": "new name", "password": PASSWORD}
        answer, rows, installs = _new_household_rows(
            api_app,
            household_id,
            lambda: browser.post(f"/api/auth{invite['link']}", json=body),
        )
        due = {
            **HOUSEHOLD_EMPTY,
            "actor_kind": "user",
            "actor_id": answer.json()["id"],
            "actor_name": "new name",
            "session_id": None,
            "device": REQUEST_DEVICE,
            "action": "invite_accepted",
            "subject_id": invite["id"],
            "detail": "editor",
        }
        installs_due = [_signed_in(api_app, browser, "new@example.test", "invite")]
    elif action == "accepted_by_someone_signed_in":
        guest = _person(api_app, "guest@example.test")
        invite = _invited(admin, access, guest.email, "viewer")
        answer, rows, installs = _new_household_rows(
            api_app, household_id, lambda: guest.post(f"/api/auth{invite['link']}", json={})
        )
        due = _in_household(guest, "invite_accepted", subject_id=invite["id"], detail="viewer")
    elif action == "role_changed":
        answer, rows, installs = _new_household_rows(
            api_app,
            household_id,
            lambda: other_admin.patch(
                f"{access}/users/{member.user_id}", json={"role": "viewer", **was("editor")}
            ),
        )
        due = _in_household(other_admin, "role_changed", **_to(member), detail="viewer")
    elif action == "added_by_an_admin":
        other = _person(api_app, "other@example.test", admin=True)
        answer, rows, installs = _new_household_rows(
            api_app,
            household_id,
            lambda: admin.patch(
                f"{access}/users/{other.user_id}", json={"role": "editor", **was("admin")}
            ),
        )
        due = _in_household(admin, "role_changed", **_to(other), detail="editor")
    elif action == "viewer_until":
        viewer = _join(api_app, household_id, _person(api_app, "viewer@example.test"), "viewer")
        answer, rows, installs = _new_household_rows(
            api_app,
            household_id,
            lambda: other_admin.patch(
                f"{access}/users/{viewer.user_id}",
                json={"viewer_until": "2999-01-01", **was("viewer")},
            ),
        )
        due = _in_household(other_admin, "role_changed", **_to(viewer), detail="viewer_until")
    else:
        answer, rows, installs = _new_household_rows(
            api_app, household_id, lambda: other_admin.delete(f"{access}/users/{member.user_id}")
        )
        due = _in_household(other_admin, "user_removed", **_to(member))

    assert answer.status_code in {200, 201, 204}
    assert rows == [due]
    assert installs == installs_due


def _membership(app, household_id, user_id):
    with app.state.households.open(household_id).factory() as session:
        row = session.execute(
            text("SELECT role, viewer_until FROM membership WHERE user_id = :user_id"),
            {"user_id": user_id},
        ).one()
        return tuple(row)


def _end_on(app, household_id, person, day):
    with app.state.households.open(household_id).factory() as session:
        session.execute(
            text("UPDATE membership SET viewer_until = :day WHERE user_id = :user_id"),
            {"day": day, "user_id": person.user_id},
        )
        session.commit()


_VIEWER_TWO = ["viewer", "viewer_until"]


# The bodies the People page sends.
@pytest.mark.parametrize(
    ("role", "day", "body", "details"),
    [
        (
            "viewer",
            "2999-01-01",
            {"role": "viewer", "viewer_until": "2999-02-02"},
            _VIEWER_TWO,
        ),
        ("viewer", "2999-01-01", {"role": "viewer", "viewer_until": None}, _VIEWER_TWO),
        ("editor", None, {"role": "viewer", "viewer_until": "2999-01-01"}, _VIEWER_TWO),
        (
            "viewer",
            "2999-01-01",
            {"role": "viewer", "viewer_until": "2999-01-01"},
            ["viewer"],
        ),
        ("viewer", None, {"role": "viewer", "viewer_until": None}, ["viewer"]),
        ("viewer", "2999-01-01", {"role": "editor", "viewer_until": None}, ["editor"]),
    ],
    ids=[
        "new-date",
        "date-cleared",
        "editor-to-viewer",
        "same-date",
        "still-no-date",
        "viewer-to-editor",
    ],
)
def test_an_end_date_sent_with_a_role_is_logged(api_app, role, day, body, details):
    household_id, access, _admin, other_admin, _member = _household(api_app)
    person = _join(api_app, household_id, _person(api_app, "viewer@example.test"), role)
    _end_on(api_app, household_id, person, day)

    answer, rows, installs = _new_household_rows(
        api_app,
        household_id,
        lambda: other_admin.patch(
            f"{access}/users/{person.user_id}", json={**body, **was(role, day)}
        ),
    )

    assert answer.status_code == 200
    assert rows == [
        _in_household(other_admin, "role_changed", **_to(person), detail=detail)
        for detail in details
    ]
    assert installs == []


def test_a_date_change_that_cannot_be_logged_is_not_saved(api_app):
    household_id, access, _admin, other_admin, member = _household(api_app)
    with api_app.state.households.open(household_id).factory() as session:
        session.execute(
            text(
                """
                CREATE TRIGGER refuse_date_rows BEFORE INSERT ON security_event
                WHEN NEW.detail = 'viewer_until'
                BEGIN SELECT RAISE(ABORT, 'synthetic failure'); END
                """
            )
        )
        session.commit()
    before = _membership(api_app, household_id, member.user_id)

    try:
        answer = other_admin.patch(
            f"{access}/users/{member.user_id}",
            json={"role": "viewer", "viewer_until": "2999-01-01", **was("editor")},
        )
        assert answer.status_code >= 500
    except IntegrityError:
        pass  # A 500 outside the tests.

    assert _membership(api_app, household_id, member.user_id) == before == ("editor", None)
    assert _household_rows(api_app, household_id) == []


def test_a_new_household_is_logged_in_itself(api_app):
    admin = _person(api_app)

    answer, installs = _new_rows(
        api_app, lambda: admin.post("/api/households", json={"name": "Example household"})
    )

    assert answer.status_code == 201
    [row] = _household_rows(api_app, answer.json()["id"])
    assert row.pop("id") == 1
    assert row.pop("at") <= datetime.now(UTC).isoformat(timespec="microseconds")
    assert row == _in_household(admin, "household_created")
    assert installs == []


@pytest.mark.parametrize("link_works", [True, False], ids=["linked", "busy"])
def test_same_role_with_a_missing_link_is_logged(api_app, monkeypatch, link_works):
    household_id, access, _admin, other_admin, member = _household(api_app)
    directory = api_app.state.directory
    directory.remove_household(member.user_id, household_id)
    if not link_works:

        def busy(*_args):
            raise DatabaseBusy()

        monkeypatch.setattr(directory, "add_household", busy)

    answer, rows, installs = _new_household_rows(
        api_app,
        household_id,
        lambda: other_admin.patch(
            f"{access}/users/{member.user_id}", json={"role": "editor", **was("editor")}
        ),
    )

    assert answer.status_code == (200 if link_works else 503)
    assert (household_id in directory.household_ids(member.user_id)) is link_works
    assert _roles(api_app, household_id)[member.user_id] == "editor"
    assert rows == [_in_household(other_admin, "role_changed", **_to(member), detail="editor")]
    assert installs == []


def test_deleting_an_account_logs_in_both(api_app):
    first_id, _access, admin, _other_admin, member = _household(api_app)
    second_id = api_app.state.households.create("Second household")
    _join(api_app, second_id, member, "viewer")
    link_only_id = api_app.state.households.create("Third household")
    api_app.state.directory.add_household(member.user_id, link_only_id)

    answer, installs = _new_rows(
        api_app, lambda: admin.delete(f"/api/admin/users/{member.user_id}")
    )

    assert answer.status_code == 204
    assert installs == [_by(admin, "account_deleted", **_about(member))]
    for household_id in (first_id, second_id):
        [row] = _household_rows(api_app, household_id)
        assert (row.pop("id"), len(row.pop("at"))) == (1, 32)
        assert row == _in_household(admin, "user_removed", **_to(member))
    assert _household_rows(api_app, link_only_id) == []


def test_names_outlive_the_account(api_app):
    household_id, access, admin, other_admin, member = _household(api_app)
    changed = other_admin.patch(
        f"{access}/users/{member.user_id}", json={"role": "viewer", **was("editor")}
    )
    assert changed.status_code == 200
    assert admin.post(f"/api/admin/users/{member.user_id}/reset").status_code == 201
    household_log, install_log = _household_rows(api_app, household_id), _install_rows(api_app)

    for person in (member, other_admin):
        assert admin.delete(f"/api/admin/users/{person.user_id}").status_code == 204

    assert _household_rows(api_app, household_id)[: len(household_log)] == household_log
    assert _install_rows(api_app)[: len(install_log)] == install_log
    assert (household_log[0]["actor_name"], household_log[0]["subject_name"]) == (
        "other_admin name",
        "editor name",
    )
    assert install_log[-1]["subject_email"] == "editor@example.test"


def _refused_changes(app, household_id, access, admin, other_admin, member):
    """Each refused change as its answer's status and how to ask for it."""
    users, invites = f"{access}/users", f"{access}/invites"
    guest = _person(app, "guest@example.test")
    # Their old membership outlived its link, and the invite's maker loses the right to invite.
    _join(app, household_id, guest, "editor", linked=False)
    helper = _person(app, "helper@example.test", admin=True)
    stale = _invited(helper, access, guest.email, "editor")
    app.state.directory.set_admin(helper.user_id, False)
    mine, theirs = f"{users}/{other_admin.user_id}", f"{users}/{member.user_id}"
    return {
        "a-role-nobody-has": (
            422,
            lambda: other_admin.patch(theirs, json={"role": "chief", **was("editor")}),
        ),
        "a-last-day-for-an-editor": (
            422,
            lambda: other_admin.patch(theirs, json={"viewer_until": "2999-01-01", **was("editor")}),
        ),
        "an-old-page": (
            409,
            lambda: other_admin.patch(theirs, json={"role": "viewer", **was("viewer")}),
        ),
        "nothing-sent": (200, lambda: other_admin.patch(theirs, json=was("editor"))),
        "a-stranger": (404, lambda: other_admin.delete(f"{users}/{'0' * 16}")),
        "themselves": (404, lambda: other_admin.delete(mine)),
        "an-editor-asking": (403, lambda: member.delete(mine)),
        "no-such-invite": (404, lambda: other_admin.delete(f"{invites}/{'0' * 16}")),
        "already-here": (
            409,
            lambda: other_admin.post(invites, json={"email": member.email, "role": "editor"}),
        ),
        "no-such-account": (404, lambda: admin.delete(f"/api/admin/users/{'0' * 16}")),
        "leftover-membership": (403, lambda: guest.post(f"/api/auth{stale['link']}", json={})),
    }


REFUSED_CHANGES = (
    "a-role-nobody-has",
    "a-last-day-for-an-editor",
    "an-old-page",
    "nothing-sent",
    "a-stranger",
    "themselves",
    "an-editor-asking",
    "no-such-invite",
    "already-here",
    "no-such-account",
    "leftover-membership",
)


@pytest.mark.parametrize("change", REFUSED_CHANGES)
def test_a_refused_change_leaves_no_row(api_app, change):
    household_id, access, admin, other_admin, member = _household(api_app)
    status, act = _refused_changes(api_app, household_id, access, admin, other_admin, member)[
        change
    ]

    answer, rows, installs = _new_household_rows(api_app, household_id, act)

    assert answer.status_code == status
    assert (rows, installs) == ([], [])


@pytest.mark.parametrize("change", ["role", "removal", "invite", "acceptance", "account"])
def test_a_household_change_that_cannot_be_logged_is_not_saved(api_app, change):
    household_id, access, admin, other_admin, member = _household(api_app)
    guest = _person(api_app, "guest@example.test")
    invite = _invited(other_admin, access, guest.email)
    path = f"{access}/users/{member.user_id}"
    act = {
        "role": lambda: other_admin.patch(path, json={"role": "viewer", **was("editor")}),
        "removal": lambda: other_admin.delete(path),
        "invite": lambda: other_admin.delete(f"{access}/invites/{invite['id']}"),
        "acceptance": lambda: guest.post(f"/api/auth{invite['link']}", json={}),
        "account": lambda: admin.delete(f"/api/admin/users/{member.user_id}"),
    }[change]
    with api_app.state.households.open(household_id).factory() as session:
        session.execute(text(REFUSE_ROWS))
        session.commit()
    roles, installs = _roles(api_app, household_id), _install_rows(api_app)

    try:
        assert act().status_code >= 500
    except IntegrityError:
        pass  # A 500 outside the tests.

    assert _roles(api_app, household_id) == roles
    assert _install_rows(api_app) == installs
    assert api_app.state.directory.get(member.user_id) is not None
    assert api_app.state.directory.household_ids(guest.user_id) == []
    assert _browser(api_app).get(f"/api/auth{invite['link']}").status_code == 200


@pytest.mark.parametrize(
    "invited", ["household", "leftover-membership", "new-admin", "already-an-admin"]
)
def test_signed_out_while_accepting_an_invite_is_refused(api_app, monkeypatch, invited):
    household_id, access, admin, other_admin, _member = _household(api_app)
    registry, directory = api_app.state.households, api_app.state.directory
    household = registry.open(household_id)
    guest = _person(api_app, "guest@example.test")
    to_household = invited in {"household", "leftover-membership"}
    if to_household:
        if invited == "leftover-membership":
            _join(api_app, household_id, guest, "viewer", linked=False)
        path = f"/api/auth{_invited(other_admin, access, guest.email)['link']}"
        waits_for = (household, "write_lock")
    else:
        path = f"/api/auth{_admin_invite(admin, guest.email)['link']}"
        directory.set_admin(guest.user_id, invited == "already-an-admin")
        waits_for = (registry, "_admin_changes_lock")

    def stored():
        return _dump(directory._engine), _dump(household.engine)

    lock = _HeldLock()
    with monkeypatch.context() as held, ThreadPoolExecutor(max_workers=1) as pool:
        held.setattr(*waits_for, lock)
        try:
            waiting = pool.submit(guest.post, path, json={})
            assert lock.arrived.acquire(timeout=5)
            api_app.state.sessions.end(guest.session_id, by=guest.session_id)
            before = stored()
        finally:
            lock.release()
        answer = waiting.result(timeout=5)

    assert answer.status_code == 401
    assert answer.json()["error"]["code"] == "signed_out"
    assert stored() == before  # No role, link, Admin or row, and the invite is unused.
    left = "viewer" if invited == "leftover-membership" else None
    assert _roles(api_app, household_id).get(guest.user_id) == left

    again = _signed_client(api_app, guest.user_id)
    assert again.post(path, json={}).status_code == 200
    if to_household:
        assert _roles(api_app, household_id)[guest.user_id] == "editor"
        assert directory.household_ids(guest.user_id) == [household_id]
    else:
        assert directory.get(guest.user_id).is_admin is True
    assert again.post(path, json={}).status_code == 404


class _LockThatRuns:
    """A lock that first does something else, as if it happened while waiting."""

    def __init__(self, lock, meanwhile):
        self._lock, self._meanwhile = lock, meanwhile

    def acquire(self, *args, **kwargs):
        self._meanwhile()
        return self._lock.acquire(*args, **kwargs)

    def release(self):
        self._lock.release()


def _wait_while(app, monkeypatch, waiting, meanwhile):
    """Return the answer to an action, and what's stored just after `meanwhile` ran in its wait."""
    household_id, access, admin, other_admin, member = _household(app)
    registry, directory = app.state.households, app.state.directory
    household = registry.open(household_id)
    guest = _person(app, "guest@example.test", password=PASSWORD)
    before = []

    def stored():
        return _dump(directory._engine), _dump(household.engine)

    def in_the_wait(session_id):
        def act():
            if not before:
                meanwhile(session_id)
                before.append(stored())

        return act

    who, act, place = {
        "household-invite": lambda: (
            guest,
            partial(
                guest.post,
                f"/api/auth{_invited(other_admin, access, guest.email)['link']}",
                json={},
            ),
            (household, "write_lock"),
        ),
        "admin-invite": lambda: (
            guest,
            partial(guest.post, f"/api/auth{_admin_invite(admin, guest.email)['link']}", json={}),
            (registry, "_admin_changes_lock"),
        ),
        "making-an-admin": lambda: (
            admin,
            partial(admin.patch, f"/api/admin/users/{member.user_id}", json={"admin": True}),
            (registry, "_admin_changes_lock"),
        ),
        "reset-link": lambda: (
            admin,
            partial(admin.post, f"/api/admin/users/{member.user_id}/reset"),
            (directory, "transaction"),
        ),
        "new-password": lambda: (
            guest,
            partial(
                guest.post, "/api/auth/password", json={"current": PASSWORD, "new": NEW_PASSWORD}
            ),
            (directory_module, "hash_password"),
        ),
    }[waiting]()
    target, name = place
    real, run = getattr(target, name), in_the_wait(who.session_id)

    def after_the_wait(*args, **kwargs):
        run()
        return real(*args, **kwargs)

    with monkeypatch.context() as held:
        held.setattr(target, name, after_the_wait if callable(real) else _LockThatRuns(real, run))
        answer = act()
    assert len(before) == 1
    return answer, before[0], stored()


def _age_session(app, column, age):
    def act(session_id):
        # Not `directory.transaction`: one of the waits is for that.
        with app.state.directory._transaction() as connection:
            at = (datetime.now(UTC) - age).isoformat(timespec="microseconds")
            connection.exec_driver_sql(
                f"UPDATE session SET {column} = ? WHERE id = ?", (at, session_id)
            )

    return act


WAITING = ("household-invite", "admin-invite", "making-an-admin", "reset-link", "new-password")
SESSION_LIMITS = [("started_at", timedelta(days=30)), ("last_used_at", timedelta(hours=12))]


@pytest.mark.parametrize("waiting", WAITING)
@pytest.mark.parametrize(("column", "limit"), SESSION_LIMITS, ids=["30-days", "12-hours"])
def test_a_sign_in_that_runs_out_during_the_wait_is_refused(
    api_app, monkeypatch, waiting, column, limit
):
    answer, before, after = _wait_while(
        api_app, monkeypatch, waiting, _age_session(api_app, column, limit)
    )

    assert answer.status_code == 401
    assert answer.json()["error"]["code"] == "signed_out"
    assert after == before


@pytest.mark.parametrize("waiting", WAITING)
@pytest.mark.parametrize(("column", "limit"), SESSION_LIMITS, ids=["30-days", "12-hours"])
def test_a_sign_in_with_a_minute_left_still_finishes(api_app, monkeypatch, waiting, column, limit):
    a_minute_left = _age_session(api_app, column, limit - timedelta(minutes=1))
    answer, before, after = _wait_while(api_app, monkeypatch, waiting, a_minute_left)

    assert answer.status_code == (201 if waiting == "reset-link" else 200)
    assert after != before


def test_household_log_holds_no_email(api_app):
    household_id, access, admin, other_admin, member = _household(api_app)
    guest = _person(api_app, "guest@example.test")
    invite = _invited(other_admin, access, guest.email)
    assert guest.post(f"/api/auth{invite['link']}", json={}).status_code == 200
    removed = _invited(other_admin, access, "never@example.test")
    assert other_admin.delete(f"{access}/invites/{removed['id']}").status_code == 204
    changed = other_admin.patch(
        f"{access}/users/{member.user_id}", json={"role": "viewer", **was("editor")}
    )
    assert changed.status_code == 200
    assert other_admin.delete(f"{access}/users/{member.user_id}").status_code == 204
    assert admin.delete(f"/api/admin/users/{guest.user_id}").status_code == 204

    rows = _household_rows(api_app, household_id)

    assert [row["action"] for row in rows] == [
        "invite_created",
        "invite_accepted",
        "invite_created",
        "invite_removed",
        "role_changed",
        "user_removed",
        "user_removed",
    ]
    assert "@" not in str(rows)


INSTALL_LOG = "/api/admin/security-log"


def _household_log(household_id):
    return f"/api/households/{household_id}/security-log"


def test_only_admins_read_a_household_log(api_app):
    household_id, access, admin, other_admin, member = _household(api_app)
    viewer = _join(api_app, household_id, _person(api_app, "viewer@example.test"), "viewer")
    outsider = _person(api_app, "outsider@example.test")
    _invited(other_admin, access, "new@example.test")
    log = _household_log(household_id)

    for reader in (admin, other_admin):
        answer = reader.get(log)
        assert answer.status_code == 200
        assert answer.json() == {"events": _household_rows(api_app, household_id), "next": None}
    refused = ((member, 403), (viewer, 403), (outsider, 403), (_browser(api_app), 401))
    for reader, status in refused:
        for query in ("", "?before=1", "?before=x"):
            answer = reader.get(f"{log}{query}")
            assert (answer.status_code, set(answer.json())) == (status, {"error"})


def test_only_admins_read_the_install_log(api_app):
    household_id, _access, admin, _other_admin, member = _household(api_app)
    viewer = _join(api_app, household_id, _person(api_app, "viewer@example.test"), "viewer")
    assert admin.post(f"/api/admin/users/{member.user_id}/reset").status_code == 201

    answer = admin.get(INSTALL_LOG)
    assert answer.status_code == 200
    assert answer.json() == {"events": _install_rows(api_app)[::-1], "next": None}
    for reader, status in ((viewer, 403), (member, 403), (_browser(api_app), 401)):
        answer = reader.get(INSTALL_LOG)
        assert (answer.status_code, set(answer.json())) == (status, {"error"})


@pytest.mark.parametrize("log", ["household", "install"])
def test_log_pages(api_app, log):
    household_id, _access, admin, _other_admin, _member = _household(api_app)
    if log == "household":
        path = _household_log(household_id)
        with api_app.state.households.open(household_id).factory() as session:
            for _row in range(250):
                record_household(session, MAINTENANCE, "command_run", detail="accounts")
            session.commit()
        due = _household_rows(api_app, household_id)[::-1]
    else:
        path = INSTALL_LOG
        with api_app.state.directory.transaction() as connection:
            for _row in range(250):
                record_install(connection, "household_removed", maintenance=True)
        due = _install_rows(api_app)[::-1]
    assert len(due) >= 250

    seen, query, sizes = [], "", []
    while True:
        page = admin.get(f"{path}{query}").json()
        seen += page["events"]
        sizes.append(len(page["events"]))
        if page["next"] is None:
            break
        query = f"?before={page['next']}"
    assert seen == due
    assert sizes == [100, 100, len(due) - 200]

    # Exactly one page left: nothing follows it.
    last = admin.get(f"{path}?before={due[-1]['id'] + 100}").json()
    assert (len(last["events"]), last["next"]) == (100, None)
    assert admin.get(f"{path}?before=1").json() == {"events": [], "next": None}
    assert admin.get(f"{path}?before={2**63 - 1}").json()["events"] == due[:100]
    for bad in ("0", "-1", "text", "", "1.5", str(2**63), "9" * 5000):
        assert admin.get(path, params={"before": bad}).status_code == 422


_ID = re.compile(r"[0-9a-f]{16}")
_DETAILS = {
    *("password", "passkey", "code", "invite", "reset", "setup", "code_needed"),
    *("editor", "viewer", "viewer_until"),
    *("quicken_file_set", "quicken_file_cleared", "price_key_set", "price_key_cleared"),
    *("read-quicken", "import-snapshot", "refresh-prices", "accounts", "automatic", "hand"),
}
# A backup's time, or how many were kept and now are.
_BACKUP_DETAIL = re.compile(r"[0-9]{8}T[0-9]{6}Z|[0-9]{1,2}(,[0-9]{1,2}){3}")
_INSTALL_ACTIONS = {
    *("signed_in", "signed_out", "session_ended", "signed_out_everywhere", "confirm"),
    *("password_set", "password_removed", "passkey_added", "passkey_removed"),
    *("code_turned_on", "code_turned_off", "admin_invite_created", "admin_invite_removed"),
    *("admin_added", "admin_removed", "reset_link_created", "account_deleted"),
    *("household_deleted", "backup_made", "backup_downloaded", "backup_deleted"),
    "backup_keep_changed",
}
_HOUSEHOLD_ACTIONS = {
    *("household_created", "setting_changed", "command_run"),
    *("invite_created", "invite_removed", "invite_accepted", "role_changed", "user_removed"),
    *("quicken_sync_started", "household_renamed"),
}


def _only_expected_values(row, people):
    """Every column holds one of the few things it may: an amount or a name can't hide in one."""
    allowed = {
        "id": isinstance(row["id"], int),
        "at": datetime.fromisoformat(row["at"]).tzinfo is not None,
        "actor_kind": row["actor_kind"] in {"user", "maintenance"},
        "device": row["device"] in {None, SIGNED_CLIENT_DEVICE, REQUEST_DEVICE},
        "address": row.get("address") in {None, ADDRESS},
        "action": row["action"] in _INSTALL_ACTIONS | _HOUSEHOLD_ACTIONS,
        "outcome": row.get("outcome", "ok") in {"ok", "refused"},
        **{
            name: row[name] is None or bool(_ID.fullmatch(row[name]))
            for name in ("actor_id", "session_id", "subject_id")
        },
        "detail": row["detail"] in {None, *_DETAILS}
        or any(shape.fullmatch(row["detail"]) for shape in (_ID, _BACKUP_DETAIL)),
        **{
            name: row.get(name) in {None, *people}
            for name in ("actor_email", "actor_name", "subject_email", "subject_name")
        },
    }
    return set(row) <= set(allowed) and all(allowed.values())


def test_log_has_no_household_data(settings, tmp_path, monkeypatch, capsys):
    name, key = "Marmoset Family", "synthetic-price-key"
    bundle = _distinctive_bundle(tmp_path)
    snapshot = tmp_path / "Wombat holdings.csv"
    snapshot.write_text(
        "account,security,units,cost_basis,price,as_of,lot_acquired,lot_units,lot_cost_basis\n"
        "Wombat Retirement Plan,abc,10,4321.09,765.43,2026-06-30,,,\n"
    )
    monkeypatch.setenv("DUCKETS_DATA_DIR", str(settings.data_dir))
    monkeypatch.setenv("DUCKETS_DENYLIST", str(settings.denylist))
    monkeypatch.setenv("DUCKETS_PRICES_ENABLED", "false")
    settings.denylist.write_text("", encoding="utf-8")

    def run(*argv):
        assert main([str(part) for part in argv]) == 0
        return capsys.readouterr().out.strip()

    household_id = run("households", "create", name)
    change = ("households", "set", household_id)
    run(*change, "--no-quicken-file", "--no-price-key")
    monkeypatch.setattr(sys, "stdin", io.StringIO(f"{key}\n"))
    run(*change, "--quicken-file", bundle, "--price-key-stdin")
    run("read-quicken")
    run("import-snapshot", snapshot, "--commit")
    run("refresh-prices")
    assert "Zanzibar Quokka Brokerage" in run("accounts")
    written = run("accounts", "--opening-mode", "1", "quicken_lots")  # Quicken's, by transactions
    assert written == "Account 1: opening mode quicken_lots."

    app = create_app(settings, web_dist=tmp_path / "dist")
    try:
        admin = _person(app, password=PASSWORD)
        other = _person(app, "other@example.test", password=PASSWORD)
        access = f"/api/households/{household_id}/access"
        user, everywhere = f"/api/admin/users/{other.user_id}", f"{access}/users/{admin.user_id}"
        second = admin.post("/api/households", json={"name": f"{name} 2"}).json()["id"]
        accepted = _invited(admin, access, other.email)["link"]
        removed = _invited(admin, access, "never@example.test")["id"]
        admin_invite = _admin_invite(admin, "never@example.test")["id"]
        passkeys = [_add_passkey(other)[1]().json()["id"] for _passkey in range(2)]
        spare = _signed_client(app, other.user_id)
        [spare_id] = [
            record.id
            for record in app.state.sessions.list(other.user_id)
            if record.id != other.session_id
        ]
        asyncio.run(
            _read_households(
                _BackgroundState(threading.Event()), settings, app.state.households, [household_id]
            )
        )
        backup = f"/api/backups/{admin.post('/api/backups').json()['name']}"
        answers = [
            admin.get(f"{backup}/file"),
            admin.delete(backup),
            admin.put("/api/backups/keep", json={"daily": 5, "weekly": 2}),
            admin.post(f"/api/households/{household_id}/imports/quicken"),
            admin.patch(f"/api/households/{household_id}", json={"name": f"{name} 3"}),
            other.post(f"/api/auth{accepted}", json={}),
            admin.delete(f"{access}/invites/{removed}"),
            admin.patch(
                f"{access}/users/{other.user_id}", json={"role": "viewer", **was("editor")}
            ),
            admin.delete(f"{access}/users/{other.user_id}"),
            other.delete(f"/api/auth/sessions/{spare_id}"),
            other.delete(f"/api/auth/passkeys/{passkeys[0]}"),
            _turn_on_code(other)[1](),
            other.delete("/api/auth/totp"),
            other.delete("/api/auth/password"),
            admin.delete(f"/api/admin/invites/{admin_invite}"),
            admin.patch(user, json={"admin": True}),
            admin.patch(user, json={"admin": False}),
            admin.post(f"{user}/reset"),
            other.post("/api/auth/sign-out"),
            admin.delete(user),
            admin.post("/api/auth/password", json={"current": PASSWORD, "new": NEW_PASSWORD}),
            admin.delete(f"{everywhere}/sessions"),
        ]
        assert [answer.status_code for answer in answers if answer.status_code >= 300] == []
        assert spare.get("/api/auth/me").status_code == 401
        again = _signed_client(app, admin.user_id)
        wrong = {"password": f"{name} 1234.56"}
        assert again.post("/api/auth/confirm", json=wrong).status_code == 401
        for typed in (name, key, "Zanzibar Quokka Brokerage", str(bundle), ADMIN_EMAIL):
            assert _try_password(app, typed, f"{name} 1234.56").status_code == 401
        household_rows = [
            *_household_rows(app, household_id),
            *_household_rows(app, second),
        ]
        with app.state.households.open(household_id).factory() as session:
            stored = str(session.execute(text("SELECT name FROM account")).all())
        assert "Zanzibar Quokka Brokerage" in stored and "Wombat Retirement Plan" in stored
    finally:
        app.state.households.close()
        app.state.directory.close()

    run("reset-admin", ADMIN_EMAIL)
    run("households", "remove", household_id, "--yes")
    with closing(UserDirectory(settings)) as directory, directory.read() as connection:
        query = "SELECT * FROM security_event ORDER BY id"
        install_rows = [dict(row) for row in connection.exec_driver_sql(query).mappings()]

    assert {row["action"] for row in household_rows} == _HOUSEHOLD_ACTIONS
    syncs = [row["detail"] for row in household_rows if row["action"] == "quicken_sync_started"]
    assert syncs == ["automatic", None]
    assert {row["action"] for row in install_rows} == _INSTALL_ACTIONS
    emails = {ADMIN_EMAIL, "other@example.test", "never@example.test"}
    names = {f"{email.split('@')[0]} name" for email in emails}
    assert [row for row in household_rows if not _only_expected_values(row, names)] == []
    assert [row for row in install_rows if not _only_expected_values(row, emails)] == []
    logged = str(household_rows + install_rows).casefold()
    for private in (
        *("Marmoset", "Zanzibar", "Quokka", "000000987654", "Wombat", "1234.56", "4321.09"),
        *("765.43", key, str(tmp_path), PASSWORD, NEW_PASSWORD),
    ):
        assert private.casefold() not in logged


def test_log_is_never_cached(api_app):
    household_id, _access, admin, _other_admin, _member = _household(api_app)

    for path in (_household_log(household_id), INSTALL_LOG):
        answer = admin.get(path)
        assert (answer.status_code, answer.headers["cache-control"]) == (200, "no-store")
