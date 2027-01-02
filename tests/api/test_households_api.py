import asyncio
import json
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from functools import partial
from pathlib import Path
from typing import Annotated

import pytest
from fastapi import Depends
from fastapi.testclient import TestClient
from sqlalchemy import func, select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from duckets import app as app_module
from duckets.api import deps
from duckets.api.access import needs
from duckets.app import create_app
from duckets.backups.archive import Why
from duckets.backups.full import make_full_backup
from duckets.backups.restore import restore_household
from duckets.db import engine as engine_module
from duckets.dev.demo import DEMO_TODAY
from duckets.households.errors import HouseholdUnavailable, UnknownHousehold
from duckets.households.registry import HouseholdRegistry
from duckets.households.settings import (
    household_today_in_zone,
    read_settings,
    set_finnhub_api_key,
    set_quicken_path,
    set_time_zone,
)
from duckets.households.store import HouseholdListError
from duckets.importers import pipeline
from duckets.models import (
    Account,
    EngineRun,
    HoldingSnapshot,
    Household,
    ImportRun,
    ReconciliationRow,
    SecurityEvent,
)
from duckets.models.access import Need
from duckets.prices.provider import Quote
from duckets.prices.registry import ProviderRegistry
from duckets.prices.service import PriceRefresh
from tests.api.conftest import _signed_client
from tests.api.test_access import (
    _demote,
    _during_each,
    _remove_person,
    _sign_out_everywhere,
    _waiting,
)
from tests.api.test_imports_api import _snapshot
from tests.api.test_security_log_api import REFUSE_ROWS
from tests.backups.test_update import ask_backup

DbSession = Annotated[Session, Depends(deps.get_session)]


def test_list_and_create_households(api_client):
    first = api_client.post("/api/households", json={"name": "North 123456"})
    second = api_client.post("/api/households", json={"name": "South"})

    assert first.status_code == second.status_code == 201
    first_id = first.json()["id"]
    second_id = second.json()["id"]

    response = api_client.get("/api/households")

    assert response.status_code == 200
    assert response.json() == {
        "households": [
            {"id": first_id, "name": "North …3456", "role": "admin"},
            {"id": second_id, "name": "South", "role": "admin"},
        ]
    }


def _give_role(app, household_id, user_id, role):
    with app.state.households.open(household_id).factory() as session:
        session.execute(
            text(
                "INSERT INTO membership (user_id, role, viewer_until, created_at)"
                " VALUES (:user_id, :role, NULL, '2026-12-20T00:00:00+00:00')"
            ),
            {"user_id": user_id, "role": role},
        )
        session.commit()


@pytest.mark.parametrize("role", ["admin", "editor", "viewer"])
def test_household_list_gives_the_persons_own_role(client_as, household_id, role):
    # Someone else's role there, which the answer must not hold.
    client_as("viewer" if role == "editor" else "editor")

    listed = client_as(role).get("/api/households")

    assert listed.json() == {
        "households": [{"id": household_id, "name": "Example household", "role": role}]
    }


def test_household_list_calls_an_admin_who_is_also_a_viewer_an_admin(
    api_app, api_client, admin_user_id, household_id
):
    _give_role(api_app, household_id, admin_user_id, "viewer")

    listed = api_client.get("/api/households").json()["households"]

    assert [household["role"] for household in listed] == ["admin"]


def test_household_list_gives_a_role_for_each_household(api_app, client_as, household_id):
    second_id = api_app.state.households.create("Second household")
    person = client_as("editor")
    api_app.state.directory.add_household(person.user_id, second_id)
    _give_role(api_app, second_id, person.user_id, "viewer")

    listed = person.get("/api/households").json()["households"]

    assert {household["id"]: household["role"] for household in listed} == {
        household_id: "editor",
        second_id: "viewer",
    }


def test_household_list_omits_expired_viewer_access(
    api_app,
    client_as,
    household_id,
):
    viewer = client_as("viewer")
    household = api_app.state.households.open(household_id)
    with household.factory() as session:
        session.execute(
            text("UPDATE membership SET viewer_until = '2020-01-01' WHERE user_id = :user_id"),
            {"user_id": viewer.user_id},
        )
        session.commit()

    listed = viewer.get("/api/households")
    opened = viewer.get(f"/api/households/{household_id}/accounts")

    assert listed.status_code == 200
    assert listed.json() == {"households": []}
    assert opened.status_code == 404


def _cannot_open(monkeypatch, app, failing_id, failure=HouseholdUnavailable, meanwhile=None):
    """Make one household fail to open, after whatever else happens in that time."""
    registry = app.state.households
    real_open = registry.open

    def open_household(household_id):
        if household_id != failing_id:
            return real_open(household_id)
        if meanwhile is not None:
            meanwhile()
        raise failure("synthetic list failure")

    monkeypatch.setattr(registry, "open", open_household)


@pytest.mark.parametrize("failure", [HouseholdUnavailable, OSError, SQLAlchemyError])
def test_household_list_marks_unreadable_for_an_admin(
    api_app, api_client, monkeypatch, caplog, failure
):
    create = api_app.state.households.create
    first_id, unreadable_id, last_id = create("Readable"), create("North 123456"), create("Last")
    _cannot_open(monkeypatch, api_app, unreadable_id, failure)

    listed = api_client.get("/api/households")

    assert listed.status_code == 200
    assert listed.json() == {
        "households": [
            {"id": first_id, "name": "Readable", "role": "admin"},
            {"id": unreadable_id, "name": "North …3456", "role": "admin", "unavailable": True},
            {"id": last_id, "name": "Last", "role": "admin"},
        ]
    }
    assert caplog.messages == [f"Skipped unreadable household while listing: {failure.__name__}"]


def test_a_household_that_cannot_be_opened_still_answers_503(api_app, api_client, monkeypatch, hh):
    _cannot_open(monkeypatch, api_app, hh.rsplit("/", 1)[1])

    opened = api_client.get(f"{hh}/accounts")

    assert opened.status_code == 503
    assert opened.json()["error"]["code"] == "household_unavailable"


@pytest.mark.parametrize("another_opens", [False, True])
def test_a_member_learns_only_that_one_cannot_be_opened(
    api_app, client_as, household_id, settings, another_opens
):
    unreadable_id = api_app.state.households.create("Unreadable")
    editor = client_as("editor", unreadable_id)
    if another_opens:
        api_app.state.directory.add_household(editor.user_id, household_id)
        _give_role(api_app, household_id, editor.user_id, "viewer")
    (settings.households_dir / f"{unreadable_id}.sqlite3").write_bytes(b"broken")

    listed = editor.get("/api/households")

    opens = {"id": household_id, "name": "Example household", "role": "viewer"}
    assert listed.status_code == 200
    assert listed.json() == {"households": [opens] if another_opens else [], "unavailable": True}


@pytest.mark.parametrize("linked", ["never", "until-just-now"])
def test_someone_without_a_link_learns_nothing(
    api_app, client_as, household_id, monkeypatch, linked
):
    unreadable_id = api_app.state.households.create("Unreadable")
    editor = client_as("editor")
    unlink = partial(api_app.state.directory.remove_household, editor.user_id, unreadable_id)
    if linked == "until-just-now":
        api_app.state.directory.add_household(editor.user_id, unreadable_id)
    _cannot_open(monkeypatch, api_app, unreadable_id, meanwhile=unlink)

    assert editor.get("/api/households").json() == {
        "households": [{"id": household_id, "name": "Example household", "role": "editor"}]
    }


@pytest.mark.parametrize("role", ["admin", "editor"])
def test_one_deleted_meanwhile_is_not_called_unavailable(
    api_app, client_as, household_id, monkeypatch, role
):
    person = client_as(role)
    _cannot_open(monkeypatch, api_app, household_id, UnknownHousehold)

    assert person.get("/api/households").json() == {"households": []}


def test_a_busy_household_is_not_marked(api_app, client_as, household_id, monkeypatch):
    admin, editor = client_as("admin"), client_as("editor")
    household = api_app.state.households.open(household_id)
    _cannot_open(monkeypatch, api_app, household_id)
    as_usual = {"id": household_id, "name": "Example household", "role": "admin"}

    with household.writing():
        assert admin.get("/api/households").json() == {"households": [as_usual]}
        assert editor.get("/api/households").json() == {"households": [], "unavailable": True}

    marked = {**as_usual, "unavailable": True}
    assert admin.get("/api/households").json() == {"households": [marked]}
    with household.writing(timeout=0):  # Looking didn't keep the writer's place.
        pass


@pytest.mark.parametrize("linked", [True, False])
def test_a_former_admin_is_told_as_a_member(
    api_app, client_as, household_id, monkeypatch, admin_user_id, linked
):
    admin = client_as("admin")
    directory = api_app.state.directory
    directory.set_admin(directory.create_user("other@example.test", "Other"), True)
    if linked:
        directory.add_household(admin_user_id, household_id)
    demote = partial(_demote, api_app, household_id, admin_user_id)
    _cannot_open(monkeypatch, api_app, household_id, meanwhile=demote)

    told = {"households": [], "unavailable": True} if linked else {"households": []}
    assert admin.get("/api/households").json() == told


def _make_admin(app, _household_id, user_id):
    app.state.directory.set_admin(user_id, True)


def _nothing(_app, _household_id, _user_id):
    pass


@pytest.fixture
def list_while(api_app, household_id, monkeypatch):
    """List someone's households while each change in turn happens as one is being opened.

    Return the answer, both households' IDs, and which were opened. The person is an Editor of
    the first `member_of` of them. Each change is given the first household.
    """
    second_id = api_app.state.households.create("Second household")
    ids = [household_id, second_id]

    def ask(*changes, member_of, admin=False):
        user_id = api_app.state.directory.create_user("person@example.test", "Person")
        api_app.state.directory.set_admin(user_id, admin)
        for current_id in ids[:member_of]:
            api_app.state.directory.add_household(user_id, current_id)
            _give_role(api_app, current_id, user_id, "editor")
        opened = _during_each(
            monkeypatch,
            api_app.state.households,
            "open",
            *(partial(change, api_app, household_id, user_id) for change in changes),
        )
        with closing(_signed_client(api_app, user_id)) as person:
            return person.get("/api/households"), ids, [current_id for (current_id,) in opened]

    return ask


def _listed(answer):
    assert answer.status_code == 200
    return {household["id"]: household["role"] for household in answer.json()["households"]}


@pytest.mark.parametrize("admin", [True, False], ids=["admin", "editor"])
def test_household_list_is_not_sent_to_someone_signed_out_meanwhile(list_while, admin):
    answer, _ids, _opened = list_while(_nothing, _sign_out_everywhere, member_of=2, admin=admin)

    assert (answer.status_code, set(answer.json())) == (401, {"error"})
    assert answer.json()["error"]["code"] == "signed_out"


@pytest.mark.parametrize("member_of", [1, 0], ids=["linked-to-one", "no-link"])
def test_household_list_leaves_out_what_a_former_admin_lost_meanwhile(list_while, member_of):
    answer, ids, _opened = list_while(_nothing, _demote, member_of=member_of, admin=True)

    assert _listed(answer) == dict.fromkeys(ids[:member_of], "editor")


def test_household_list_gives_a_new_admin_every_household(list_while):
    answer, ids, _opened = list_while(_make_admin, member_of=1)

    assert _listed(answer) == dict.fromkeys(ids, "admin")


def test_household_list_leaves_out_one_they_were_removed_from_meanwhile(list_while):
    # It had been gone through already: this happens as the second is opened.
    answer, [_removed_id, kept_id], _opened = list_while(_nothing, _remove_person, member_of=2)

    assert _listed(answer) == {kept_id: "editor"}


def test_household_list_follows_a_second_change_during_the_repeat(list_while):
    answer, [first_id, second_id], opened = list_while(_make_admin, _demote, member_of=1)

    assert _listed(answer) == {first_id: "editor"}
    # As an Editor, then as an Admin, then as an Editor again.
    assert opened == [first_id, first_id, second_id, first_id]


def test_household_list_is_not_sent_to_someone_signed_out_during_the_repeat(list_while):
    answer, _ids, _opened = list_while(_make_admin, _sign_out_everywhere, member_of=1)

    assert (answer.status_code, set(answer.json())) == (401, {"error"})
    assert answer.json()["error"]["code"] == "signed_out"


@pytest.fixture
def list_as_links_are_read(api_app, household_id, monkeypatch):
    """List an Admin's households while a change happens at the last read of their links."""
    second_id = api_app.state.households.create("Second household")

    def ask(change, *, role=None):
        user_id = api_app.state.directory.create_user("person@example.test", "Person")
        api_app.state.directory.set_admin(user_id, True)
        if role is not None:
            api_app.state.directory.add_household(user_id, household_id)
            _give_role(api_app, household_id, user_id, role)
        # Before the list is built, for each household, and after.
        last = 1 + len([household_id, second_id]) + 1
        _during_each(
            monkeypatch,
            api_app.state.directory,
            "household_ids",
            *[lambda: None] * (last - 1),
            partial(change, api_app, household_id, user_id),
        )
        with closing(_signed_client(api_app, user_id)) as person:
            return person.get("/api/households")

    return ask


def test_household_list_is_not_sent_to_someone_signed_out_as_links_are_read(list_as_links_are_read):
    answer = list_as_links_are_read(_sign_out_everywhere)

    assert (answer.status_code, set(answer.json())) == (401, {"error"})
    assert answer.json()["error"]["code"] == "signed_out"


@pytest.mark.parametrize("role", ["editor", None], ids=["now-an-editor", "no-way-in"])
def test_household_list_leaves_out_what_a_former_admin_lost_as_links_are_read(
    list_as_links_are_read, household_id, role
):
    answer = list_as_links_are_read(_demote, role=role)

    assert _listed(answer) == ({} if role is None else {household_id: role})


def test_household_list_leaves_out_one_they_were_added_to_and_removed_from_meanwhile(
    api_app, client_as, household_id, monkeypatch
):
    second_id = api_app.state.households.create("Second household")
    editor = client_as("editor")
    first, second = api_app.state.households.households()
    assert [first.id, second.id] == [household_id, second_id]
    passes = []

    def gone_through():
        passes.append("pass")
        yield first
        api_app.state.directory.add_household(editor.user_id, second_id)
        _give_role(api_app, second_id, editor.user_id, "editor")
        yield second
        _remove_person(api_app, second_id, editor.user_id)

    monkeypatch.setattr(api_app.state.households, "households", gone_through)

    assert _listed(editor.get("/api/households")) == {household_id: "editor"}
    assert passes == ["pass"]  # Their links look the same at the end, so nothing is repeated.


@pytest.mark.parametrize("admin", [True, False], ids=["admin", "editor"])
def test_household_list_goes_through_each_once_when_nothing_changed(list_while, admin):
    answer, ids, opened = list_while(member_of=2, admin=admin)

    assert _listed(answer) == dict.fromkeys(ids, "admin" if admin else "editor")
    assert opened == ids


def test_household_list_marks_unreadable_in_a_repeat_too(api_app, list_while, monkeypatch):
    unreadable_id = api_app.state.households.create("Unreadable")
    last_id = api_app.state.households.create("Last")
    _cannot_open(monkeypatch, api_app, unreadable_id)

    answer, ids, opened = list_while(_make_admin, member_of=1)

    assert _listed(answer) == dict.fromkeys([*ids, unreadable_id, last_id], "admin")
    marked = [each["id"] for each in answer.json()["households"] if "unavailable" in each]
    assert (marked, set(answer.json())) == ([unreadable_id], {"households"})
    assert unreadable_id in opened


def test_household_list_answers_503_when_directory_fails(
    api_app,
    api_client,
    household_id,
    monkeypatch,
):
    reads = 0

    def fail(_user_id):
        nonlocal reads
        reads += 1
        if reads == 1:
            raise SQLAlchemyError("synthetic directory read failure")
        return []

    monkeypatch.setattr(api_app.state.directory, "household_ids", fail)
    listed = api_client.get("/api/households")

    assert listed.status_code == 503
    assert listed.json() == {
        "error": {
            "code": "busy_try_again",
            "message": "Duckets is busy. Try again.",
        }
    }
    assert reads == 1


def test_household_list_answers_503_when_session_directory_read_fails(
    api_app,
    api_client,
    monkeypatch,
):
    def fail(_user_id):
        raise SQLAlchemyError("synthetic session directory failure")

    monkeypatch.setattr(api_app.state.directory, "get", fail)
    token = api_client.cookies.get("duckets_session")
    test_client = TestClient(
        api_app,
        base_url="https://localhost",
        client=("127.0.0.1", 50000),
        raise_server_exceptions=False,
    )
    test_client.cookies.set("duckets_session", token)
    try:
        listed = test_client.get("/api/households")
    finally:
        test_client.close()

    assert listed.status_code == 503
    assert listed.json() == {
        "error": {
            "code": "busy_try_again",
            "message": "Duckets is busy. Try again.",
        }
    }


def test_directory_failure_is_classified_at_access_read(
    api_app,
    admin_user_id,
    household_id,
    monkeypatch,
):
    from duckets.api.access import household_read_authority

    user = api_app.state.directory.get(admin_user_id)
    assert user is not None

    def fail(_user_id):
        raise SQLAlchemyError("synthetic authority directory failure")

    monkeypatch.setattr(api_app.state.directory, "household_ids", fail)
    with pytest.raises(Exception) as failure:
        household_read_authority(
            api_app.state.households,
            api_app.state.directory,
            household_id,
            user,
        )
    assert type(failure.value).__name__ == "DirectoryUnavailable"


@pytest.mark.parametrize(
    "payload",
    [
        {"name": ""},
        {"name": "   "},
        {"name": "x" * 101},
        {"name": "Sam\u3164ple"},
        {"name": "\ufe0f"},
        {"name": 123},
        {"name": "Valid", "extra": True},
    ],
)
def test_create_household_name_rules(api_client, payload):
    response = api_client.post("/api/households", json=payload)

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "invalid"


def test_create_household_name_taken(api_client):
    assert api_client.post("/api/households", json={"name": "Example"}).status_code == 201

    response = api_client.post("/api/households", json={"name": " example "})

    assert response.status_code == 409
    assert response.json() == {
        "error": {
            "code": "household_name_taken",
            "message": "A household with that name already exists.",
        }
    }
    listed = api_client.get("/api/households").json()["households"]
    assert listed == [{"id": listed[0]["id"], "name": "Example", "role": "admin"}]


def _named(registry, household_id):
    """A household's name in the list and inside it, and who its log says renamed it."""
    [listed] = [entry.name for entry in registry.households() if entry.id == household_id]
    with registry.open(household_id).factory() as session:
        renamed = select(SecurityEvent).where(SecurityEvent.action == "household_renamed")
        rows = session.scalars(renamed).all()
        assert {(row.subject_id, row.subject_name, row.detail) for row in rows} <= {(None,) * 3}
        return listed, session.get_one(Household, 1).name, [row.actor_id for row in rows]


@pytest.fixture
def answering_client(api_app, admin_user_id):
    """An Admin's client that gets the 500 a browser would."""
    with closing(_signed_client(api_app, admin_user_id)) as signed_in:
        client = TestClient(
            api_app,
            base_url="https://localhost",
            client=("127.0.0.1", 50000),
            headers={"X-Duckets-Request": "1"},
            cookies=signed_in.cookies,
            raise_server_exceptions=False,
        )
        with closing(client):
            yield client


def test_rename_household(api_app, api_client, hh, household_id, admin_user_id, settings):
    registry = api_app.state.households
    other_id = registry.create("Another household")

    renamed = api_client.patch(hh, json={"name": " North 123456 "})

    assert renamed.status_code == 200
    assert renamed.json() == {"id": household_id, "name": "North …3456"}
    after = ("North 123456", "North 123456", [admin_user_id])
    assert _named(registry, household_id) == after
    assert registry.ids() == [household_id, other_id]
    assert _named(registry, other_id) == ("Another household", "Another household", [])

    registry.close()
    with closing(HouseholdRegistry(settings)) as restarted:
        assert _named(restarted, household_id) == after


@pytest.mark.parametrize(
    "payload",
    [{"name": ""}, {"name": "x" * 101}, {"name": 123}, {}, {"name": "Valid", "extra": True}],
)
def test_rename_household_name_rules(api_app, api_client, hh, household_id, payload):
    refused = api_client.patch(hh, json=payload)

    assert (refused.status_code, refused.json()["error"]["code"]) == (422, "invalid")
    assert _named(api_app.state.households, household_id)[1:] == ("Example household", [])


def test_rename_household_refusals(api_app, api_client, hh, household_id, settings):
    registry = api_app.state.households
    broken_id = registry.create("Another household")
    (settings.households_dir / f"{broken_id}.sqlite3").write_bytes(b"broken")
    before = settings.list_path.read_bytes()

    for path, name, status, code in (
        (hh, "ANOTHER household", 409, "household_name_taken"),
        ("/api/households/0123456789abcdef", "Renamed household", 404, "unknown_household"),
        (f"/api/households/{broken_id}", "Renamed household", 503, "household_unavailable"),
    ):
        refused = api_client.patch(path, json={"name": name})
        assert (refused.status_code, refused.json()["error"]["code"]) == (status, code)

    assert settings.list_path.read_bytes() == before
    assert _named(registry, household_id) == ("Example household", "Example household", [])


@pytest.mark.parametrize("name", ["Example household", "Sam\u3164ple"], ids=["today", "older"])
def test_the_same_name_again_writes_nothing(api_app, api_client, hh, household_id, settings, name):
    registry = api_app.state.households
    with registry.open(household_id).factory() as session:
        session.get_one(Household, 1).name = name
        session.commit()
    listed = settings.list_path.read_text(encoding="utf-8").replace("Example household", name)
    settings.list_path.write_text(listed, encoding="utf-8")
    files = settings.list_path, settings.households_dir / f"{household_id}.sqlite3"
    before = [(file.stat().st_ino, file.stat().st_mtime_ns) for file in files]

    again = api_client.patch(hh, json={"name": name})

    assert (again.status_code, again.json()) == (200, {"id": household_id, "name": name})
    assert [(file.stat().st_ino, file.stat().st_mtime_ns) for file in files] == before
    assert _named(registry, household_id) == (name, name, [])


def test_a_rename_that_cannot_be_listed_changes_nothing(
    api_app, api_client, hh, household_id, admin_user_id, settings, monkeypatch
):
    before = settings.list_path.read_bytes()

    def fail(*_args):
        raise OSError("synthetic list failure")

    with monkeypatch.context() as patch:
        patch.setattr("duckets.households.store.os.replace", fail)
        refused = api_client.patch(hh, json={"name": "Renamed household"})

    assert refused.status_code == 503
    assert refused.json()["error"]["code"] == "household_unavailable"
    assert settings.list_path.read_bytes() == before
    registry = api_app.state.households
    assert _named(registry, household_id) == ("Example household", "Example household", [])
    assert api_client.patch(hh, json={"name": "Renamed household"}).status_code == 200
    renamed = ("Renamed household", "Renamed household", [admin_user_id])
    assert _named(registry, household_id) == renamed


def test_a_rename_that_cannot_be_logged_changes_nothing(
    api_app, answering_client, hh, household_id, settings
):
    registry = api_app.state.households
    with registry.open(household_id).factory() as session:
        session.execute(text(REFUSE_ROWS))
        session.commit()
    before = settings.list_path.read_bytes()

    assert answering_client.patch(hh, json={"name": "Renamed household"}).status_code == 500

    assert settings.list_path.read_bytes() == before
    assert _named(registry, household_id) == ("Example household", "Example household", [])


def test_a_rename_that_cannot_be_committed(
    api_app, answering_client, hh, household_id, admin_user_id, monkeypatch
):
    """Half of it has happened, and sending the same name again does the other half."""
    registry = api_app.state.households
    with registry.open(household_id).factory() as reader, monkeypatch.context() as patch:
        reader.get_one(Household, 1)
        connect = partial(engine_module.connect_encrypted, timeout=0.1)  # Else it waits 5 seconds.
        patch.setattr(engine_module, "connect_encrypted", connect)
        failed = answering_client.patch(hh, json={"name": "Renamed household"})

    assert failed.status_code == 500
    assert _named(registry, household_id) == ("Renamed household", "Example household", [])

    assert answering_client.patch(hh, json={"name": "Renamed household"}).status_code == 200
    renamed = ("Renamed household", "Renamed household", [admin_user_id])
    assert _named(registry, household_id) == renamed


def test_a_rename_waiting_for_a_reader_holds_up_no_other_household(
    api_app, api_client, hh, household_id
):
    registry = api_app.state.households
    other_id = registry.create("Another household")
    with ThreadPoolExecutor(max_workers=2) as executor:
        with registry.open(household_id).factory() as reader:
            reader.get_one(Household, 1)
            waiting = executor.submit(api_client.patch, hh, json={"name": "Renamed household"})
            deadline = time.monotonic() + 3
            while registry.households()[0].name != "Renamed household":
                assert time.monotonic() < deadline
                time.sleep(0.01)
            assert executor.submit(registry.open, other_id).result(timeout=1).id == other_id
            assert not waiting.done()
        assert waiting.result(timeout=5).status_code == 200


@pytest.mark.parametrize("role", ["editor", "viewer"])
def test_only_an_admin_renames_a_household(api_app, client_as, hh, household_id, role):
    refused = client_as(role).patch(hh, json={"name": "Renamed household"})

    assert (refused.status_code, refused.json()["error"]["code"]) == (403, "not_allowed")
    registry = api_app.state.households
    assert _named(registry, household_id) == ("Example household", "Example household", [])


def test_an_admin_demoted_while_a_rename_waits_changes_nothing(
    api_app, api_client, hh, household_id, admin_user_id, monkeypatch
):
    def rename():
        return api_client.patch(hh, json={"name": "Renamed household"})

    api_app.state.directory.set_admin(
        api_app.state.directory.create_user("other@example.test", "Other"), True
    )
    with _waiting(api_app, household_id, monkeypatch, rename) as answer:
        _demote(api_app, household_id, admin_user_id)

    refused = answer.result(timeout=5)
    assert (refused.status_code, refused.json()["error"]["code"]) == (403, "not_allowed")
    registry = api_app.state.households
    assert _named(registry, household_id) == ("Example household", "Example household", [])


def test_backups_and_a_renamed_household(
    api_app, api_client, hh, household_id, admin_user_id, settings
):
    registry, directory = api_app.state.households, api_app.state.directory

    def back_up():
        with registry.maintaining():
            return make_full_backup(registry, directory, Why.HAND)

    older = back_up()
    assert api_client.patch(hh, json={"name": "Renamed household"}).status_code == 200
    newer = back_up()

    inside = [
        ask_backup(settings, backup, household_id, "SELECT name FROM household")
        for backup in (older, newer)
    ]
    assert inside == [[("Example household",)], [("Renamed household",)]]

    restore_household(registry, directory, older, household_id)
    renamed = ("Renamed household", "Renamed household", [admin_user_id])
    assert _named(registry, household_id) == renamed


def test_two_households_never_mix(
    api_app, api_client, api_db, demo_ids, hh, household_id, monkeypatch
):
    monkeypatch.setattr("duckets.api.standing.today", lambda _session: DEMO_TODAY)
    created = api_client.post("/api/households", json={"name": "Empty household"})
    assert created.status_code == 201
    empty_hh = f"/api/households/{created.json()['id']}"

    assert api_app.state.households.open(household_id).id == household_id
    assert api_client.get(f"{hh}/accounts").json()["accounts"]
    assert api_client.get(f"{empty_hh}/accounts").json() == {"accounts": []}

    standing = api_client.get(f"{empty_hh}/standing").json()
    assert standing["net_worth"] == "0"
    assert all(not group["items"] for group in standing["groups"])
    assert api_client.get(f"{empty_hh}/prices/status").json()["securities"] == 0

    def interleave(index):
        populated = index % 2 == 0
        base = hh if populated else empty_hh
        endpoint = ("accounts", "standing", "prices/status")[index % 3]
        body = api_client.get(f"{base}/{endpoint}").json()
        if endpoint == "accounts":
            return bool(body["accounts"]) is populated
        if endpoint == "standing":
            return (body["net_worth"] != "0") is populated
        return (body["securities"] > 0) is populated

    with ThreadPoolExecutor(max_workers=8) as executor:
        results = list(executor.map(interleave, range(50)))

    assert all(results)


def test_bad_household_ids_touch_no_files(api_client, settings):
    before = sorted(path.relative_to(settings.data_dir) for path in settings.data_dir.rglob("*"))
    expected = {
        "ABCDEF0123456789": "unknown_household",
        "abc": "unknown_household",
        "%2e%2e": "unknown_household",
        "0123456789abcdef": "unknown_household",
    }

    for household_id, code in expected.items():
        response = api_client.get(f"/api/households/{household_id}/accounts")
        assert response.status_code == 404
        assert response.json() == {"error": {"code": code, "message": "No such household."}}

    for household_id in ("..%2Fx", "a%2Fb"):
        response = api_client.get(f"/api/households/{household_id}/accounts")
        assert response.status_code == 404
        assert response.json()["error"]["code"] == "not_found"

    redirected = api_client.get(
        "/api/households/deadbeefdeadbeef/snapshot-template/",
        follow_redirects=False,
    )
    assert redirected.status_code == 404
    assert redirected.headers.get("location") is None

    after = sorted(path.relative_to(settings.data_dir) for path in settings.data_dir.rglob("*"))
    assert after == before


@pytest.mark.parametrize("household_id", ["ABCDEF0123456789", "0123456789abcdef"])
def test_sessionless_route_checks_bad_household_ids(api_client, settings, household_id):
    before = sorted(path.relative_to(settings.data_dir) for path in settings.data_dir.rglob("*"))

    response = api_client.get(
        f"/api/households/{household_id}/snapshot-template",
    )

    assert response.status_code == 404
    assert response.json() == {
        "error": {
            "code": "unknown_household",
            "message": "No such household.",
        }
    }
    after = sorted(path.relative_to(settings.data_dir) for path in settings.data_dir.rglob("*"))
    assert after == before


def test_old_paths_are_gone(api_client):
    response = api_client.get("/api/accounts")

    assert response.status_code == 404
    assert response.json() == {"error": {"code": "not_found", "message": "Not Found"}}


def test_household_errors_are_fixed_and_private(api_app, api_client, monkeypatch):
    def unavailable(_household_id):
        raise HouseholdUnavailable("Private household path")

    monkeypatch.setattr(api_app.state.households, "open", unavailable)
    response = api_client.get("/api/households/0123456789abcdef/accounts")
    assert response.status_code == 503
    assert response.json() == {
        "error": {
            "code": "household_unavailable",
            "message": "This household can't be opened.",
        }
    }
    assert "Private" not in response.text

    def unreadable():
        raise HouseholdListError("Private list path")

    monkeypatch.setattr(api_app.state.households, "households", unreadable)
    response = api_client.get("/api/households")
    assert response.status_code == 503
    assert response.json() == {
        "error": {
            "code": "household_unavailable",
            "message": "This household can't be opened.",
        }
    }
    assert "Private" not in response.text


def test_write_waits_for_the_gate(api_app, api_client, hh, household_id, monkeypatch):
    household = api_app.state.households.open(household_id)
    monkeypatch.setattr(deps, "WRITE_WAIT_SECONDS", 0.1, raising=False)

    with ThreadPoolExecutor(max_workers=1) as executor, household.writing():
        response = executor.submit(
            api_client.put,
            f"{hh}/settings/household",
            json={"time_zone": "Europe/London"},
        ).result(timeout=3)
        assert response.status_code == 503
        assert response.json() == {
            "error": {
                "code": "household_busy",
                "message": "The household is busy. Try again.",
            }
        }
        assert api_client.get(f"{hh}/accounts").status_code == 200

    assert (
        api_client.put(f"{hh}/settings/household", json={"time_zone": "Europe/London"}).status_code
        == 200
    )


@pytest.mark.parametrize(
    ("method", "locked"),
    [
        ("POST", True),
        ("PUT", True),
        ("PATCH", True),
        ("DELETE", True),
        ("GET", False),
    ],
)
def test_write_holds_the_gate_from_its_first_read(
    api_app, api_client, hh, household_id, method, locked
):
    household = api_app.state.households.open(household_id)

    def gate(session: DbSession):
        locked = household.write_lock.locked()
        session.get(Household, 1)
        return {"locked": locked}

    path = "/api/households/{household_id}/test/gate"
    api_app.add_api_route(
        path,
        gate,
        methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
        dependencies=[needs(Need.WRITE)],
    )

    response = api_client.request(method, f"{hh}/test/gate")
    assert response.status_code == 200
    assert response.json() == {"locked": locked}


def test_settings_never_return_path_or_key(api_app, api_client, hh, household_id):
    household = api_app.state.households.open(household_id)
    private_path = Path("/synthetic/Private-Quicken.bundle")
    private_key = "test-key"
    with household.writing(), household.factory() as session:
        set_quicken_path(session, private_path)
        set_finnhub_api_key(session, private_key)
        session.commit()

    response = api_client.get(f"{hh}/settings/household")

    assert response.status_code == 200
    assert response.json() == {
        "concentration_threshold": "0.10",
        "time_zone": "America/New_York",
        "quicken_path_set": True,
        "finnhub_api_key_set": True,
    }
    assert str(private_path) not in response.text
    assert private_key not in response.text


def test_put_time_zone(api_app, api_client, hh, household_id):
    response = api_client.put(f"{hh}/settings/household", json={"time_zone": "Europe/London"})

    assert response.status_code == 200
    assert response.json()["time_zone"] == "Europe/London"
    household = api_app.state.households.open(household_id)
    with household.factory() as session:
        assert read_settings(session).time_zone == "Europe/London"

    refused = api_client.put(f"{hh}/settings/household", json={"time_zone": "Mars/Base"})
    assert refused.status_code == 422
    assert refused.json()["error"] == {"code": "invalid", "message": "unknown time zone"}

    assert (
        api_client.put(
            f"{hh}/settings/household", json={"time_zone": "UTC", "finnhub_api_key": "secret"}
        ).status_code
        == 422
    )
    assert (
        api_client.put(
            f"{hh}/settings/household", json={"concentration_threshold": None}
        ).status_code
        == 422
    )


def test_time_zone_change_reruns_engine(api_app, api_client, api_db, demo_ids, hh, household_id):
    from duckets.services.valuation import latest_engine_run

    old_zone = "Etc/GMT+12"
    new_zone = "Etc/GMT-14"
    old_today = household_today_in_zone(old_zone)
    new_today = household_today_in_zone(new_zone)
    assert old_today != new_today

    household = api_app.state.households.open(household_id)
    with household.writing():
        set_time_zone(api_db, old_zone)
        old_run = latest_engine_run(api_db)
        assert old_run is not None
        old_id = old_run.id
        old_run.as_of = old_today
        api_db.get(Account, demo_ids.joint_brokerage).tracking_mode = "transactions"
        created = datetime(2026, 6, 16, tzinfo=UTC)
        imported = ImportRun(
            source="quicken",
            started_at=created,
            finished_at=created,
            status="ok",
        )
        api_db.add(imported)
        api_db.flush()
        failed_import = ImportRun(
            source="quicken",
            started_at=created + timedelta(seconds=1),
            finished_at=created + timedelta(seconds=1),
            status="failed",
        )
        api_db.add(failed_import)
        failed = EngineRun(
            started_at=created,
            finished_at=created,
            as_of=old_today,
            status="failed",
            import_run_id=imported.id,
            summary='{"error": "EngineError"}',
        )
        api_db.add(failed)
        api_db.add(
            HoldingSnapshot(
                account_id=demo_ids.joint_brokerage,
                date=old_today,
                quantity=Decimal("5000"),
                origin="quicken",
            )
        )
        api_db.commit()

    changed = api_client.put(f"{hh}/settings/household", json={"time_zone": new_zone})

    assert changed.status_code == 200
    assert changed.json()["time_zone"] == new_zone
    api_db.expire_all()
    current = latest_engine_run(api_db)
    assert current is not None
    assert current.id != old_id
    assert current.as_of == new_today
    assert current.import_run_id == imported.id
    assert json.loads(current.summary)["reconcile"] == "unavailable"
    assert (
        api_db.scalar(
            select(func.count())
            .select_from(ReconciliationRow)
            .where(ReconciliationRow.engine_run_id == current.id)
        )
        == 0
    )

    run_count = api_db.scalar(select(func.count()).select_from(EngineRun))
    unchanged = api_client.put(f"{hh}/settings/household", json={"time_zone": new_zone})
    assert unchanged.status_code == 200
    api_db.expire_all()
    assert api_db.scalar(select(func.count()).select_from(EngineRun)) == run_count


def test_time_zone_same_zone_skips_rerun_for_stale_engine(
    api_app, api_client, api_db, demo_ids, hh, household_id
):
    from duckets.services.valuation import latest_engine_run

    time_zone = "Etc/GMT+12"
    household = api_app.state.households.open(household_id)
    with household.writing():
        set_time_zone(api_db, time_zone)
        run = latest_engine_run(api_db)
        assert run is not None
        run.as_of = household_today_in_zone(time_zone) - timedelta(days=1)
        old_id = run.id
        api_db.commit()

    response = api_client.put(f"{hh}/settings/household", json={"time_zone": time_zone})

    assert response.status_code == 200
    api_db.expire_all()
    assert latest_engine_run(api_db).id == old_id
    assert api_db.scalar(select(func.count()).select_from(EngineRun)) == 1


def test_time_zone_change_same_date_skips_rerun(
    api_app, api_client, api_db, demo_ids, hh, household_id
):
    from duckets.services.valuation import latest_engine_run

    old_zone = "UTC"
    new_zone = "Etc/UTC"
    today = household_today_in_zone(old_zone)
    assert today == household_today_in_zone(new_zone)
    household = api_app.state.households.open(household_id)
    with household.writing():
        set_time_zone(api_db, old_zone)
        run = latest_engine_run(api_db)
        assert run is not None
        run.as_of = today
        old_id = run.id
        api_db.commit()

    response = api_client.put(f"{hh}/settings/household", json={"time_zone": new_zone})

    assert response.status_code == 200
    assert response.json()["time_zone"] == new_zone
    api_db.expire_all()
    assert latest_engine_run(api_db).id == old_id
    assert api_db.scalar(select(func.count()).select_from(EngineRun)) == 1


def test_failed_time_zone_rerun_stores_sanitized_summary(
    api_app, api_client, api_db, demo_ids, hh, household_id, monkeypatch
):
    from duckets.engine.errors import EngineError
    from duckets.portfolio import runner
    from duckets.services.valuation import latest_engine_run

    old_zone = "Etc/GMT+12"
    new_zone = "Etc/GMT-14"
    household = api_app.state.households.open(household_id)
    with household.writing():
        set_time_zone(api_db, old_zone)
        old_run = latest_engine_run(api_db)
        assert old_run is not None
        old_id = old_run.id
        old_run.as_of = household_today_in_zone(old_zone)
        api_db.commit()
    private = "Zanzibar 987654 /Users/marmoset/Family.quicken"

    def fail(_facts):
        raise EngineError(private)

    monkeypatch.setattr(runner.engine, "run", fail)

    response = api_client.put(f"{hh}/settings/household", json={"time_zone": new_zone})

    assert response.status_code == 200
    assert response.json()["time_zone"] == new_zone
    assert private not in response.text
    api_db.expire_all()
    latest_run = api_db.scalars(select(EngineRun).order_by(EngineRun.id.desc())).first()
    assert latest_run is not None
    assert latest_run.id != old_id
    assert latest_run.status == "failed"
    assert latest_run.summary == '{"error": "EngineError"}'
    assert latest_engine_run(api_db).id == old_id


def test_time_zone_says_if_recalculated(
    api_app, api_client, api_db, demo_ids, hh, household_id, monkeypatch
):
    from duckets.engine.errors import EngineError
    from duckets.portfolio import runner

    old_zone, new_zone = "Etc/GMT+12", "Etc/GMT-14"
    with api_app.state.households.open(household_id).writing():
        set_time_zone(api_db, old_zone)
        api_db.scalars(select(EngineRun)).one().as_of = household_today_in_zone(old_zone)
        api_db.commit()
    real_run = runner.engine.run

    def fail(_facts):
        raise EngineError("Synthetic private failure")

    def runs():
        found = api_db.execute(select(EngineRun.id, EngineRun.status).order_by(EngineRun.id)).all()
        api_db.rollback()  # An open read would keep the next request from saving.
        return found

    def put(**fields):
        """What the answer says, and the status of any figures it worked out."""
        before = runs()
        response = api_client.put(f"{hh}/settings/household", json=fields)
        assert response.status_code == 200
        saved = api_client.get(f"{hh}/settings/household").json()
        assert "recalculated" not in saved
        answer = response.json()
        recalculated = answer.pop("recalculated")
        assert answer == saved
        assert saved["time_zone"] == fields.get("time_zone", saved["time_zone"])
        return recalculated, [status for _, status in runs()[len(before) :]]

    # Nothing to do, then a change that works.
    assert put(time_zone=old_zone) == (True, [])
    assert put(time_zone=new_zone) == (True, ["ok"])
    monkeypatch.setattr(runner.engine, "run", fail)
    # The new zone is saved even though its figures didn't work out.
    assert put(time_zone=old_zone) == (False, ["failed"])
    # The concentration warning needs no figures, so there's nothing it could say went wrong.
    assert put(concentration_threshold="0.2") == (True, [])
    # Saving the same zone again is the way to try again, whether or not it works this time.
    assert put(time_zone=old_zone) == (False, ["failed"])
    monkeypatch.setattr(runner.engine, "run", real_run)
    assert put(time_zone=old_zone, concentration_threshold="0.3") == (True, ["ok"])
    assert put(time_zone=old_zone) == (True, [])


def test_household_settings_schema_is_non_nullable(api_app):
    schemas = api_app.openapi()["components"]["schemas"]
    properties = schemas["_HouseholdSettings"]["properties"]

    for name in ("concentration_threshold", "time_zone"):
        assert "null" not in str(properties[name])


def test_quicken_read_busy_beats_missing_path(
    api_app,
    api_client,
    hh,
    household_id,
):
    household = api_app.state.households.open(household_id)

    with ThreadPoolExecutor(max_workers=1) as executor, household.writing():
        response = executor.submit(api_client.post, f"{hh}/imports/quicken").result(timeout=3)

    assert response.status_code == 200
    assert response.json() == {
        "ok": False,
        "message": "The household is busy. Try again.",
        "differences": 0,
        "import_run_id": None,
        "reason": "busy",
    }


def test_background_covers_every_household(
    api_app,
    api_client,
    household_id,
    tmp_path,
    monkeypatch,
):
    second = api_client.post("/api/households", json={"name": "Second household"}).json()["id"]
    ids = [household_id, second]
    for index, current_id in enumerate(ids):
        household = api_app.state.households.open(current_id)
        with household.writing(), household.factory() as session:
            set_quicken_path(session, tmp_path / f"synthetic-{index}.quicken")
            session.commit()

    reads = []
    refreshes = []
    finished = threading.Event()

    def read(household, _settings, **_kwargs):
        reads.append(household.id)
        if household.id == household_id:
            raise RuntimeError("synthetic household read failure")
        return None

    def refresh(household, _settings, **_kwargs):
        refreshes.append(household.id)
        if len(refreshes) == 2:
            finished.set()
        return PriceRefresh(0, [], False)

    monkeypatch.setattr(app_module, "read_quicken_now", read)
    monkeypatch.setattr(app_module, "refresh_prices_now", refresh)
    monkeypatch.setattr(app_module, "market_open", lambda _now: False)

    async def run():
        async with api_app.router.lifespan_context(api_app):
            assert await asyncio.to_thread(finished.wait, 5)

    asyncio.run(run())

    assert set(reads) == set(ids)
    assert set(refreshes) == set(ids)


def test_background_stop_prevents_new_household_refresh(api_app, household_id, monkeypatch):
    state = app_module._BackgroundState(threading.Event())
    real_open = api_app.state.households.open
    refreshes = []

    def stop_on_open(current_id):
        household = real_open(current_id)
        state.stop.set()
        return household

    monkeypatch.setattr(api_app.state.households, "open", stop_on_open)
    monkeypatch.setattr(
        app_module,
        "refresh_prices_now",
        lambda *args, **kwargs: refreshes.append(args[0].id),
    )

    asyncio.run(
        app_module._refresh_households(
            state,
            api_app.state.settings,
            api_app.state.households,
            [household_id],
        )
    )

    assert refreshes == []


def test_shutdown_drains_the_worker(settings, tmp_path, monkeypatch):
    enabled = settings.model_copy(update={"prices_enabled": True})
    app = create_app(enabled, web_dist=tmp_path / "dist")
    app.state.directory.create_user("admin@example.test", "Admin")
    household_id = app.state.households.create("Shutdown household")
    household = app.state.households.open(household_id)
    from duckets.dev.demo import seed_demo

    with household.writing(), household.factory() as session:
        seed_demo(session)
        session.commit()

    fetches = []

    class RecordingProvider:
        id = "synthetic"
        priority = 1

        def supports(self, _symbol):
            return True

        def latest(self, symbol):
            fetches.append(("latest", symbol))
            return Quote(symbol, DEMO_TODAY, Decimal("1"), self.id)

        def history(self, symbol, start, end):
            fetches.append(("history", symbol, start, end))
            return []

    monkeypatch.setattr(
        pipeline, "build_registry", lambda _key: ProviderRegistry([RecordingProvider()])
    )
    entered = threading.Event()
    finished = threading.Event()
    real_refresh = app_module.refresh_prices_now

    def observe_refresh(*args, **kwargs):
        entered.set()
        try:
            return real_refresh(*args, **kwargs)
        finally:
            finished.set()

    monkeypatch.setattr(app_module, "refresh_prices_now", observe_refresh)
    household.write_lock.acquire()
    release = None
    try:

        async def run():
            nonlocal release
            try:
                async with app.router.lifespan_context(app):
                    assert await asyncio.to_thread(entered.wait, 5)
                    release = threading.Timer(0.2, household.write_lock.release)
                    release.start()
                    started = time.monotonic()
            finally:
                if household.write_lock.locked() and not (release and release.is_alive()):
                    household.write_lock.release()
            assert finished.is_set()
            return time.monotonic() - started

        elapsed = asyncio.run(run())
        if release is not None:
            release.join()
    finally:
        if household.write_lock.locked():
            household.write_lock.release()
        app.state.households.close()

    assert elapsed >= 0.15
    assert finished.is_set()
    assert fetches == []


def test_shutdown_cancellation_still_drains_and_closes(settings, tmp_path, monkeypatch):
    enabled = settings.model_copy(update={"prices_enabled": True})
    app = create_app(enabled, web_dist=tmp_path / "dist")
    app.state.directory.create_user("admin@example.test", "Admin")
    app.state.households.create("Cancelled shutdown household")
    entered = threading.Event()
    release = threading.Event()
    stops = []

    def block_refresh(_household, _settings, *, stop, **_kwargs):
        stops.append(stop)
        entered.set()
        release.wait(5)
        return PriceRefresh(0, [], True)

    monkeypatch.setattr(app_module, "refresh_prices_now", block_refresh)

    async def lifespan():
        async with app.router.lifespan_context(app):
            assert await asyncio.to_thread(entered.wait, 5)

    async def run():
        runner = asyncio.create_task(lifespan())
        assert await asyncio.to_thread(entered.wait, 5)
        while not stops[0].is_set():
            await asyncio.sleep(0)
        await asyncio.sleep(0.05)
        runner.cancel()
        await asyncio.sleep(0)
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await runner

    try:
        asyncio.run(run())
        recovered = HouseholdRegistry(settings)
        recovered.close()
    finally:
        release.set()
        app.state.households.close()


def test_synced_folder_warning(settings, tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(app_module, "synced_folder", lambda _path, _home: "Dropbox")

    with caplog.at_level(logging.WARNING, logger="duckets"):
        app = create_app(settings, web_dist=tmp_path / "dist")
    app.state.households.close()

    assert [
        record.getMessage()
        for record in caplog.records
        if record.getMessage().startswith("The data folder is inside")
    ] == ["The data folder is inside Dropbox; Duckets may be damaged if it syncs while running."]


def test_snapshot_route_keeps_gate_until_body_is_read(
    api_app, api_client, hh, household_id, monkeypatch
):
    household = api_app.state.households.open(household_id)
    seen = []
    from duckets.api import imports as imports_api

    real_response = imports_api._snapshot_response

    def observe(session, body, commit):
        seen.append(household.write_lock.locked())
        return real_response(session, body, commit)

    monkeypatch.setattr(imports_api, "_snapshot_response", observe)
    response = api_client.post(f"{hh}/imports/snapshot", content=_snapshot())

    assert response.status_code == 200
    assert seen == [True]


def test_create_household_directory_reread_failure_answers_503_without_writing(
    api_app,
    api_client,
    household_id,
    monkeypatch,
):
    directory = api_app.state.directory
    original_get = directory.get
    original_create = api_app.state.households.create
    reads = 0
    create_calls = 0
    households_before = set(api_app.state.households.ids())

    def fail_post_wait_read(user_id):
        nonlocal reads
        reads += 1
        if reads == 2:
            raise SQLAlchemyError("synthetic post-wait directory failure")
        return original_get(user_id)

    def observe_create(*args, **kwargs):
        nonlocal create_calls
        create_calls += 1
        return original_create(*args, **kwargs)

    monkeypatch.setattr(directory, "get", fail_post_wait_read)
    monkeypatch.setattr(api_app.state.households, "create", observe_create)

    response = api_client.post(
        "/api/households",
        json={"name": "Directory reread failure"},
    )

    assert response.status_code == 503
    assert response.json() == {
        "error": {
            "code": "busy_try_again",
            "message": "Duckets is busy. Try again.",
        }
    }
    assert reads == 2
    assert create_calls == 0
    assert set(api_app.state.households.ids()) == households_before
