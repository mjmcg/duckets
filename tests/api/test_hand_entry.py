# DUCKETS-SYNTHETIC-DATA (made-up facts)
from datetime import date
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from duckets.models import (
    Account,
    AccountOwner,
    AccountSource,
    AwardTranche,
    DeferredCompPayout,
    DeferredCompPlan,
    Employer,
    EquityAward,
    IncomeStream,
    KeyDate,
    Person,
    RealEstate,
    RealEstateImprovement,
    Security,
)

PROVENANCE = {
    "source_note": "  Household estimate  ",
    "as_of": "2026-01-02",
    "last_checked": "2026-02-01",
}
EDITED_PROVENANCE = {
    "source_note": "Updated estimate",
    "as_of": "2026-03-01",
    "last_checked": "2026-04-01",
}
MANUAL = {"source": "manual", "source_ref": None}
PERSON = {
    "name": "  Robin  ",
    "birth_date": "1980-01-02",
    "planned_retirement": None,
    "is_dependent": False,
}
EMPLOYER = {"name": "Example Studio", "symbol": None}
KEY_DATE = {"person_id": None, "date": "2026-05-01", "label": "Check the plan"}


def _award(ids):
    return {
        "person_id": ids.alex,
        "employer_id": ids.acme,
        "award_type": "rsu",
        "grant_date": "2025-01-01",
        "units": "10",
        "strike": None,
        "expires": None,
        "notes": None,
        "tranches": [{"vest_date": "2027-01-01", "units": "10", "status": "unvested"}],
        **PROVENANCE,
    }


def _deferred_comp(ids):
    return {
        "person_id": ids.alex,
        "employer_id": ids.acme,
        "name": "Example plan",
        "balance": "1000",
        "account_id": None,
        "payout_trigger": None,
        "payouts": [{"year": 2031, "amount": "500"}, {"year": 2032, "amount": "500"}],
        **PROVENANCE,
    }


def _income(ids):
    return {
        "person_id": ids.alex,
        "kind": "pension",
        "monthly_amount": "1000",
        "start_date": "2036-01-01",
        "start_age": None,
        "cola": False,
        "survivor_fraction": "0.5",
        "dollars": "nominal",
        **PROVENANCE,
    }


def _real_estate(ids):
    return {
        "name": "Example home",
        "account_id": None,
        "value": "200000",
        "cost_basis": "100000",
        "mortgage_account_id": ids.mortgage,
        "improvements": [{"date": "2025-01-01", "description": "Roof", "amount": "5000"}],
        **PROVENANCE,
    }


def _sources():
    return PROVENANCE | {
        "sources": [
            {"kind": "pre_tax", "bucket_key": "tax_deferred", "balance": "40000"},
            {"kind": "roth", "bucket_key": "tax_free", "balance": "10000"},
        ]
    }


def _json(response, status):
    assert response.status_code == status, response.text
    return response.json()


def _record(db, model, record_id):
    db.expire_all()
    return db.get(model, record_id)


def _round_trip(client, db, path, key, model, initial, edit, *, extra=None, children=None, hh):
    def expected(payload, returned):
        result = payload | (MANUAL if "source_note" in payload else {}) | {"id": returned["id"]}
        result.update(extra or {})
        if children and children != "payouts":
            result[children] = [
                child | {"id": row["id"]}
                for child, row in zip(payload[children], returned[children], strict=True)
            ]
        return result

    url = f"{hh}/{path}"
    posted = _json(client.post(url, json=initial), 201)
    record_id = posted["id"]
    resource = f"{url}/{record_id}"
    assert posted == expected(initial, posted)
    assert _json(client.get(resource), 200) == posted
    listed = _json(client.get(url), 200)[key]
    assert [row["id"] for row in listed] == sorted(row["id"] for row in listed)
    assert posted in listed
    edited = _json(client.put(resource, json=edit), 200)
    assert edited == expected(edit, edited) | {"id": record_id}
    assert _json(client.get(resource), 200) == edited
    row = _record(db, model, record_id)
    assert row is not None
    for field, value in edited.items():
        if field == "symbol":
            continue
        if field == children:
            assert [
                {name: _stored(getattr(child, name)) for name in item}
                for child, item in zip(getattr(row, field), value, strict=True)
            ] == value
        else:
            assert _stored(getattr(row, field)) == value
    db.rollback()
    assert _json(client.delete(resource), 200) == {"deleted": record_id}
    assert _json(client.get(resource), 404)["error"]["code"] == "not_found"
    assert _record(db, model, record_id) is None
    return posted, edited


def _stored(value):
    return str(value) if isinstance(value, (date, Decimal)) else value


def test_people_round_trip(api_client, api_db, demo_ids, hh):
    _round_trip(
        api_client,
        api_db,
        "people",
        "people",
        Person,
        PERSON,
        {
            "name": "Robin Doe",
            "birth_date": "1981-01-01",
            "planned_retirement": "2045-01-01",
            "is_dependent": False,
        },
        extra={"household_id": 1},
        hh=hh,
    )


@pytest.mark.parametrize("method", ["POST", "PUT"])
def test_person_birth_date_leaves_room_for_milestones(api_client, method, hh):
    collection = f"{hh}/people"
    url = collection
    if method == "PUT":
        person = _json(api_client.post(collection, json=PERSON), 201)
        url = f"{collection}/{person['id']}"
    before = _json(api_client.get(collection), 200)

    invalid = PERSON | {"birth_date": "9925-01-01", "name": "Refused name"}
    assert _json(api_client.request(method, url, json=invalid), 422)["error"]["code"] == "invalid"
    assert _json(api_client.get(collection), 200) == before

    boundary = PERSON | {"birth_date": "9924-12-31"}
    status = 201 if method == "POST" else 200
    assert _json(api_client.request(method, url, json=boundary), status)["birth_date"] == (
        "9924-12-31"
    )


def test_birth_date_edit_preserves_existing_age_based_income_dates(api_client, demo_ids, hh):
    original = PERSON | {"birth_date": "9923-12-31"}
    person = _json(api_client.post(f"{hh}/people", json=original), 201)
    collection = f"{hh}/income-streams"
    body = _income(demo_ids) | {"person_id": person["id"], "start_date": None}
    for age in ("65", "76"):
        _json(api_client.post(collection, json=body | {"start_age": age}), 201)
    streams = _json(api_client.get(collection), 200)
    url = f"{hh}/people/{person['id']}"

    update = original | {"birth_date": "9924-12-31", "name": "Refused name"}
    _json(api_client.put(url, json=update), 422)
    assert _json(api_client.get(url), 200) == person
    assert _json(api_client.get(collection), 200) == streams


def test_employers_round_trip(api_client, api_db, demo_ids, hh):
    security_id = api_db.get(Employer, demo_ids.acme).security_id
    api_db.rollback()
    response = _json(api_client.post(f"{hh}/employers", json=EMPLOYER), 201)
    employer_id = response["id"]
    assert response == EMPLOYER | {"id": employer_id, "security_id": None}
    url = f"{hh}/employers/{employer_id}"
    assert _json(api_client.get(url), 200) == response
    assert _json(api_client.get(f"{hh}/employers"), 200)["employers"][-1] == response
    edit = {"name": "Other Studio", "symbol": "ACME"}
    assert _json(api_client.put(url, json=edit), 200) == edit | {
        "id": employer_id,
        "security_id": security_id,
    }
    saved = _record(api_db, Employer, employer_id)
    assert (saved.name, saved.security_id) == ("Other Studio", security_id)
    api_db.rollback()
    assert _json(api_client.delete(url), 200) == {"deleted": employer_id}
    _json(api_client.get(url), 404)
    assert _record(api_db, Employer, employer_id) is None
    assert api_db.get(Security, security_id).symbol == "ACME"


def _second_employer(client, hh):
    return _json(client.post(f"{hh}/employers", json=EMPLOYER), 201)["id"]


def test_awards_round_trip(api_client, api_db, demo_ids, hh):
    edit = {
        **_award(demo_ids),
        **EDITED_PROVENANCE,
        "person_id": demo_ids.sam,
        "employer_id": _second_employer(api_client, hh),
        "award_type": "sar",
        "grant_date": "2026-01-01",
        "units": "20",
        "strike": "5.00",
        "expires": "2031-01-01",
        "notes": "Grant notes",
        "tranches": [{"vest_date": "2028-01-01", "units": "20", "status": "vested"}],
    }
    old, new = _round_trip(
        api_client,
        api_db,
        "awards",
        "awards",
        EquityAward,
        _award(demo_ids),
        edit,
        children="tranches",
        hh=hh,
    )
    for row in (old, new):
        assert api_db.get(AwardTranche, row["tranches"][0]["id"]) is None


def test_deferred_comp_round_trip(api_client, api_db, demo_ids, hh):
    edit = {
        **EDITED_PROVENANCE,
        "person_id": demo_ids.sam,
        "employer_id": _second_employer(api_client, hh),
        "name": "New plan",
        "balance": None,
        "account_id": demo_ids.checking,
        "payout_trigger": "separation",
        "payouts": [{"year": 2031, "amount": "600"}],
    }
    _, new = _round_trip(
        api_client,
        api_db,
        "deferred-comp",
        "deferred_comp",
        DeferredCompPlan,
        _deferred_comp(demo_ids),
        edit,
        children="payouts",
        hh=hh,
    )
    assert (
        api_db.scalars(
            select(DeferredCompPayout.id).where(DeferredCompPayout.plan_id == new["id"])
        ).all()
        == []
    )


def test_income_streams_round_trip(api_client, api_db, demo_ids, hh):
    edit = {
        **EDITED_PROVENANCE,
        "person_id": demo_ids.sam,
        "kind": "social_security",
        "monthly_amount": "1200.00",
        "start_date": None,
        "start_age": "67",
        "cola": True,
        "survivor_fraction": "1",
        "dollars": "today",
    }
    _round_trip(
        api_client,
        api_db,
        "income-streams",
        "income_streams",
        IncomeStream,
        _income(demo_ids),
        edit,
        hh=hh,
    )


def test_real_estate_round_trip(api_client, api_db, demo_ids, hh):
    edit = {
        **EDITED_PROVENANCE,
        "name": "Other home",
        "account_id": demo_ids.checking,
        "value": "250000",
        "cost_basis": "150000",
        "mortgage_account_id": None,
        "improvements": [{"date": "2026-01-01", "description": "Windows", "amount": "10000"}],
    }
    old, new = _round_trip(
        api_client,
        api_db,
        "real-estate",
        "real_estate",
        RealEstate,
        _real_estate(demo_ids),
        edit,
        children="improvements",
        hh=hh,
    )
    for row in (old, new):
        assert api_db.get(RealEstateImprovement, row["improvements"][0]["id"]) is None


def test_key_dates_round_trip(api_client, api_db, demo_ids, hh):
    _round_trip(
        api_client,
        api_db,
        "key-dates",
        "key_dates",
        KeyDate,
        KEY_DATE,
        {"person_id": demo_ids.alex, "date": "2027-05-01", "label": "Review the plan"},
        extra={"kind": "entered"},
        hh=hh,
    )


@pytest.mark.parametrize("note", [None, "", "  "])
def test_source_note_required(api_client, demo_ids, note, hh):
    body = _income(demo_ids)
    if note is None:
        del body["source_note"]
    else:
        body["source_note"] = note
    assert (
        _json(api_client.post(f"{hh}/income-streams", json=body), 422)["error"]["code"] == "invalid"
    )


def test_as_of_required(api_client, demo_ids, hh):
    body = _income(demo_ids)
    del body["as_of"]
    _json(api_client.post(f"{hh}/income-streams", json=body), 422)


def test_last_checked_defaults_to_today(api_client, demo_ids, monkeypatch, hh):
    monkeypatch.setattr("duckets.api.hand_entry.today", lambda settings: date(2026, 6, 15))
    body = _income(demo_ids)
    del body["last_checked"]
    created = _json(api_client.post(f"{hh}/income-streams", json=body), 201)
    assert created["last_checked"] == "2026-06-15"


def test_hand_entry_is_manual(api_client, api_db, demo_ids, hh):
    body = _award(demo_ids)
    created = _json(api_client.post(f"{hh}/awards", json=body), 201)
    award = _record(api_db, EquityAward, created["id"])
    assert (award.source, award.source_ref) == ("manual", None)
    award.source = "example_import"
    award.source_ref = "example-award"
    api_db.commit()
    edited = _json(api_client.put(f"{hh}/awards/{created['id']}", json=body), 200)
    assert (edited["source"], edited["source_ref"]) == ("example_import", "example-award")


@pytest.mark.parametrize(("award_type", "strike"), [("sar", None), ("rsu", "5")])
def test_strike_rules_enforced(api_client, demo_ids, award_type, strike, hh):
    _json(
        api_client.post(
            f"{hh}/awards",
            json=_award(demo_ids)
            | {
                "award_type": award_type,
                "strike": strike,
            },
        ),
        422,
    )


def test_tranches_over_units_refused(api_client, api_db, demo_ids, hh):
    original = list(api_db.scalars(select(EquityAward.id)))
    children = list(api_db.scalars(select(AwardTranche.id)))
    api_db.rollback()
    _json(api_client.post(f"{hh}/awards", json=_award(demo_ids) | {"units": "5"}), 422)
    assert list(api_db.scalars(select(EquityAward.id))) == original
    assert list(api_db.scalars(select(AwardTranche.id))) == children


def test_refused_update_changes_nothing(api_client, api_db, demo_ids, hh):
    url = f"{hh}/awards/{demo_ids.rsu}"
    before = _json(api_client.get(url), 200)
    assert len(before["tranches"]) == 3
    _json(api_client.put(url, json=_award(demo_ids) | {"units": "5"}), 422)
    assert _json(api_client.get(url), 200) == before
    award = _record(api_db, EquityAward, demo_ids.rsu)
    assert award.units == Decimal("400")
    assert [t.id for t in award.tranches] == [t["id"] for t in before["tranches"]]


@pytest.mark.parametrize("both", [False, True])
def test_deferred_comp_balance_xor_account(api_client, demo_ids, both, hh):
    body = _deferred_comp(demo_ids)
    body.update(balance="10" if both else None, account_id=demo_ids.checking if both else None)
    _json(api_client.post(f"{hh}/deferred-comp", json=body), 422)


@pytest.mark.parametrize("year", [0, 10000])
@pytest.mark.parametrize("method", ["POST", "PUT"])
def test_deferred_comp_payout_year_must_be_calendar_year(api_client, demo_ids, year, method, hh):
    collection = f"{hh}/deferred-comp"
    url = collection if method == "POST" else f"{collection}/{demo_ids.deferred_comp}"
    before = _json(api_client.get(collection), 200)
    body = _deferred_comp(demo_ids) | {"payouts": [{"year": year, "amount": "500"}]}
    _json(api_client.request(method, url, json=body), 422)
    assert _json(api_client.get(collection), 200) == before


@pytest.mark.parametrize("both", [False, True])
def test_income_start_date_xor_age(api_client, demo_ids, both, hh):
    body = _income(demo_ids)
    body.update(start_date="2036-01-01" if both else None, start_age="67" if both else None)
    _json(api_client.post(f"{hh}/income-streams", json=body), 422)


@pytest.mark.parametrize("method", ["POST", "PUT"])
def test_income_start_age_respects_selected_birth_dates_last_calendar_month(
    api_client, demo_ids, method, hh
):
    person = _json(api_client.post(f"{hh}/people", json=PERSON | {"birth_date": "9924-12-31"}), 201)
    collection = f"{hh}/income-streams"
    url = collection
    body = _income(demo_ids) | {"start_date": None, "start_age": "75.09"}
    if method == "PUT":
        stream = _json(api_client.post(collection, json=body), 201)
        url = f"{collection}/{stream['id']}"
    before = _json(api_client.get(collection), 200)

    # For this birth month, one additional whole month crosses the calendar limit.
    invalid = body | {"person_id": person["id"]}
    assert _json(api_client.request(method, url, json=invalid), 422)["error"]["code"] == "invalid"
    assert _json(api_client.get(collection), 200) == before

    boundary = invalid | {"start_age": "75.08"}
    status = 201 if method == "POST" else 200
    result = _json(api_client.request(method, url, json=boundary), status)
    assert (result["person_id"], result["start_age"]) == (person["id"], "75.08")


@pytest.mark.parametrize(
    ("age", "error"),
    [
        (
            "1E+30",
            {
                "code": "invalid_number",
                "field": "start_age",
                "message": "The request isn't valid.",
            },
        ),
        (
            "10000000000",
            {
                "code": "invalid",
                "message": "Start age and birth date must form a valid calendar date.",
            },
        ),
    ],
)
def test_huge_start_age_refused(api_client, demo_ids, monkeypatch, age, error, hh):
    from duckets.services import hand_entry

    def unexpected_age_date(*_args):
        pytest.fail("Impossible start age reached calendar arithmetic")

    monkeypatch.setattr(hand_entry, "age_date", unexpected_age_date)
    body = _income(demo_ids) | {"start_date": None, "start_age": age}
    assert _json(api_client.post(f"{hh}/income-streams", json=body), 422)["error"] == error


def test_delete_person_in_use_conflict(api_client, api_db, demo_ids, hh):
    body = _json(api_client.delete(f"{hh}/people/{demo_ids.alex}"), 409)
    assert body == {
        "error": {
            "code": "in_use",
            "message": "This person is used by other records.",
            "uses": {"accounts": 5, "grants": 2, "deferred_comp": 1, "income_streams": 1},
        }
    }
    assert _record(api_db, Person, demo_ids.alex).name == "Alex"
    api_db.rollback()
    person = _json(api_client.post(f"{hh}/people", json=PERSON), 201)
    assert _json(api_client.delete(f"{hh}/people/{person['id']}"), 200) == {"deleted": person["id"]}


def test_delete_person_used_only_by_key_date(api_client, api_db, hh):
    person_id = _json(api_client.post(f"{hh}/people", json=PERSON), 201)["id"]
    _json(api_client.post(f"{hh}/key-dates", json=KEY_DATE | {"person_id": person_id}), 201)

    body = _json(api_client.delete(f"{hh}/people/{person_id}"), 409)
    assert body["error"]["code"] == "in_use"
    assert _record(api_db, Person, person_id) is not None


def test_delete_employer_in_use_conflict(api_client, api_db, demo_ids, hh):
    body = _json(api_client.delete(f"{hh}/employers/{demo_ids.acme}"), 409)
    assert body == {
        "error": {
            "code": "in_use",
            "message": "This employer is used by other records.",
            "uses": {"grants": 2, "deferred_comp": 1},
        }
    }
    assert _record(api_db, Employer, demo_ids.acme).name == "Acme Corp"
    api_db.rollback()
    employer_id = _second_employer(api_client, hh)
    assert _json(api_client.delete(f"{hh}/employers/{employer_id}"), 200) == {
        "deleted": employer_id
    }


def test_delete_employer_used_only_by_account(api_client, api_db, demo_ids, hh):
    employer_id = _second_employer(api_client, hh)
    rows = _json(api_client.get(f"{hh}/accounts"), 200)["accounts"]
    version = next(row["version"] for row in rows if row["id"] == demo_ids.checking)
    fields = {"version": version, "employer_id": employer_id}
    account = _json(api_client.patch(f"{hh}/accounts/{demo_ids.checking}", json=fields), 200)
    assert account["employer_id"] == employer_id

    body = _json(api_client.delete(f"{hh}/employers/{employer_id}"), 409)
    assert body["error"]["code"] == "in_use"
    assert _record(api_db, Employer, employer_id) is not None


def test_employer_symbol_reuses_security(api_client, api_db, demo_ids, hh):
    existing = api_db.get(Employer, demo_ids.acme).security_id
    api_db.add(
        Security(
            symbol="ACME",
            name="Another Acme",
            source="manual",
            security_type="stock",
            currency="USD",
        )
    )
    api_db.commit()
    employer = _json(api_client.post(f"{hh}/employers", json=EMPLOYER | {"symbol": " acme "}), 201)
    assert (employer["symbol"], employer["security_id"]) == ("ACME", existing)


def test_employer_new_symbol_creates_security(api_client, api_db, monkeypatch, hh):
    monkeypatch.setattr("duckets.api.hand_entry.today", lambda settings: date(2026, 6, 15))
    employer = _json(api_client.post(f"{hh}/employers", json=EMPLOYER | {"symbol": "xyz"}), 201)
    security = _record(api_db, Security, employer["security_id"])
    assert (security.symbol, security.name, security.security_type, security.currency) == (
        "XYZ",
        EMPLOYER["name"],
        "stock",
        "USD",
    )
    assert (security.source, security.source_ref, security.source_note, security.as_of) == (
        "manual",
        None,
        "entered with an employer",
        date(2026, 6, 15),
    )


@pytest.mark.parametrize("ticker", [None, "NEW"])
def test_employer_edit_without_symbol_keeps_its_stock(api_client, api_db, demo_ids, hh, ticker):
    security_id = api_db.get(Employer, demo_ids.acme).security_id
    api_db.get(Security, security_id).symbol = ticker  # changed since the employer was linked
    api_db.commit()
    stocks = api_db.scalars(select(Security.id).order_by(Security.id)).all()
    api_db.rollback()
    url = f"{hh}/employers/{demo_ids.acme}"

    expected = {
        "id": demo_ids.acme,
        "name": "Other Studio",
        "security_id": security_id,
        "symbol": ticker,
    }
    assert _json(api_client.put(url, json={"name": "Other Studio"}), 200) == expected
    assert _json(api_client.get(url), 200) == expected
    assert api_db.scalars(select(Security.id).order_by(Security.id)).all() == stocks


@pytest.mark.parametrize("symbol", [None, " "])
def test_employer_edit_with_an_empty_symbol_removes_its_stock(api_client, demo_ids, hh, symbol):
    url = f"{hh}/employers/{demo_ids.acme}"
    edit = {"name": "Acme Corp", "symbol": symbol}
    unlinked = {"id": demo_ids.acme, "name": "Acme Corp", "security_id": None, "symbol": None}
    assert _json(api_client.put(url, json=edit), 200) == unlinked
    assert _json(api_client.get(url), 200) == unlinked


def test_employer_edit_without_symbol_is_still_checked(api_client, demo_ids, hh):
    url = f"{hh}/employers/{demo_ids.acme}"
    before = _json(api_client.get(url), 200)
    error = _json(api_client.put(url, json={"name": " "}), 422)["error"]
    assert error["message"] == "Name cannot be blank."
    _json(api_client.put(f"{hh}/employers/999999", json={"name": "Other Studio"}), 404)
    assert _json(api_client.get(url), 200) == before


def test_new_employer_needs_a_symbol(api_client, hh):
    before = _json(api_client.get(f"{hh}/employers"), 200)
    _json(api_client.post(f"{hh}/employers", json={"name": "Example Studio"}), 422)
    assert _json(api_client.get(f"{hh}/employers"), 200) == before


def test_sources_replaced(api_client, api_db, demo_ids, hh):
    account_id = demo_ids.alex_401k
    old_ids = {row.id for row in api_db.get(Account, account_id).sources}
    api_db.rollback()
    body = _sources()
    rows = _json(api_client.put(f"{hh}/accounts/{account_id}/sources", json=body), 200)["sources"]
    assert rows == [
        row | {"id": result["id"]} for row, result in zip(body["sources"], rows, strict=True)
    ]
    assert rows[0]["id"] < rows[1]["id"]
    api_db.expire_all()
    assert all(api_db.get(AccountSource, source_id) is None for source_id in old_ids)
    saved = api_db.get(Account, account_id).sources
    assert {row.id for row in saved} == {row["id"] for row in rows}
    assert {row.kind: row.balance for row in saved} == {
        "pre_tax": Decimal("40000"),
        "roth": Decimal("10000"),
    }
    for row in saved:
        assert (row.source, row.source_ref, row.as_of, row.source_note, row.last_checked) == (
            "manual",
            None,
            date(2026, 1, 2),
            PROVENANCE["source_note"],
            date(2026, 2, 1),
        )


def _refuse_sources(api_client, api_db, account_id, body, hh):
    account = api_db.get(Account, account_id)
    before = [(row.id, row.kind, row.balance, row.as_of) for row in account.sources]
    api_db.rollback()
    error = _json(api_client.put(f"{hh}/accounts/{account_id}/sources", json=body), 422)["error"]
    account = _record(api_db, Account, account_id)
    assert [(row.id, row.kind, row.balance, row.as_of) for row in account.sources] == before
    return error


def test_duplicate_source_kind_refused(api_client, api_db, demo_ids, hh):
    body = _sources()
    body["sources"][1]["kind"] = "pre_tax"
    assert _refuse_sources(api_client, api_db, demo_ids.alex_401k, body, hh) == {
        "code": "invalid",
        "message": "Each source kind can be listed only once.",
    }


def test_negative_source_balance_refused(api_client, api_db, demo_ids, hh):
    body = _sources()
    body["sources"][1]["balance"] = "-1"
    _refuse_sources(api_client, api_db, demo_ids.alex_401k, body, hh)


def test_sources_must_fit_kind(api_client, api_db, demo_ids, hh):
    account_id = demo_ids.alex_401k
    url = f"{hh}/accounts/{account_id}/sources"

    def set_type(kind, plan_type):
        account = api_db.get_one(Account, account_id)
        account.kind, account.plan_type = kind, plan_type
        api_db.commit()

    def body(*parts):
        return PROVENANCE | {
            "sources": [
                {"kind": kind, "bucket_key": bucket, "balance": "100"} for bucket, kind in parts
            ]
        }

    pre_tax, roth = ("tax_deferred", "pre_tax"), ("tax_free", "roth")
    for kind, plan_type, parts in (
        ("retirement", "401k", [pre_tax, ("tax_free", "whole")]),
        ("retirement", "401k", [("taxable", "pre_tax")]),
        ("retirement", "traditional_ira", [pre_tax, roth]),
        ("retirement", "409a", [("tax_deferred", "after_tax")]),
        ("bank", None, [pre_tax]),
        ("hsa", None, [roth]),
    ):
        set_type(kind, plan_type)
        assert _refuse_sources(api_client, api_db, account_id, body(*parts), hh) == {
            "code": "invalid",
            "message": "This kind of account can't have that tax type.",
        }
    mix = [pre_tax, roth, ("tax_deferred", "after_tax")]
    set_type("retirement", "401k")
    assert len(_json(api_client.put(url, json=body(*mix)), 200)["sources"]) == 3
    # With no kind, any part.
    set_type(None, None)
    _json(api_client.put(url, json=body(("taxable", "pre_tax"), ("employer", "whole"))), 200)


def test_money_as_string_kept_exact(api_client, api_db, demo_ids, hh):
    body = _income(demo_ids) | {"monthly_amount": "1234.10"}
    response = _json(api_client.post(f"{hh}/income-streams", json=body), 201)
    assert response["monthly_amount"] == "1234.10"
    saved = _record(api_db, IncomeStream, response["id"])
    assert saved.monthly_amount.as_tuple() == Decimal("1234.10").as_tuple()


@pytest.mark.parametrize("amount", [" abc ", " ", "", "\u00a01"])
def test_padded_or_empty_money_names_the_field(api_client, demo_ids, amount, hh):
    response = api_client.post(
        f"{hh}/income-streams",
        json=_income(demo_ids) | {"monthly_amount": amount},
    )
    assert response.status_code == 422
    assert response.json()["error"] == {
        "code": "invalid_number",
        "field": "monthly_amount",
        "message": "The request isn't valid.",
    }


@pytest.mark.parametrize("amount", [1234.1, "NaN", "Infinity"])
def test_money_as_number_refused(api_client, demo_ids, amount, hh):
    _json(
        api_client.post(
            f"{hh}/income-streams",
            json=_income(demo_ids)
            | {
                "monthly_amount": amount,
            },
        ),
        422,
    )


@pytest.mark.parametrize("invalid", ["20260102", 1767312000, "2026-02-30"])
def test_date_must_be_iso_text(api_client, demo_ids, invalid, hh):
    _json(api_client.post(f"{hh}/people", json=PERSON | {"birth_date": invalid}), 422)


def test_unknown_field_refused(api_client, demo_ids, hh):
    _json(api_client.post(f"{hh}/people", json=PERSON | {"household_id": 1}), 422)
    body = _award(demo_ids)
    body["tranches"][0]["id"] = 1
    _json(api_client.post(f"{hh}/awards", json=body), 422)


def test_unknown_id_404(api_client, hh):
    for response in (
        api_client.get(f"{hh}/people/900"),
        api_client.put(f"{hh}/people/900", json=PERSON),
        api_client.delete(f"{hh}/people/900"),
    ):
        assert _json(response, 404) == {
            "error": {"code": "not_found", "message": "Person not found."}
        }
    assert _json(api_client.put(f"{hh}/accounts/900/sources", json=_sources()), 404) == {
        "error": {"code": "not_found", "message": "Account not found."},
    }


def test_ids_refuse_bool(api_db, demo_ids):
    from duckets.services.hand_entry import get_employer, get_person

    assert demo_ids.alex == demo_ids.acme == 1
    with pytest.raises(LookupError, match=r"^Person not found\.$"):
        get_person(api_db, True)
    with pytest.raises(LookupError, match=r"^Employer not found\.$"):
        get_employer(api_db, True)


def test_derived_key_dates_hidden(api_client, api_db, hh):
    row = KeyDate(date=date(2027, 5, 1), kind="derived", label="Example age milestone")
    api_db.add(row)
    api_db.commit()
    key_id = row.id
    api_db.rollback()
    url = f"{hh}/key-dates/{key_id}"
    assert _json(api_client.get(f"{hh}/key-dates"), 200) == {"key_dates": []}
    for response in (
        api_client.get(url),
        api_client.put(url, json=KEY_DATE),
        api_client.delete(url),
    ):
        _json(response, 404)
    assert _record(api_db, KeyDate, key_id).label == "Example age milestone"


def test_mutations_need_header(api_app, api_db, hh):
    before = list(api_db.scalars(select(Person.id)))
    with TestClient(
        api_app,
        base_url="http://127.0.0.1:8423",
        client=("127.0.0.1", 50000),
    ) as client:
        _json(client.post(f"{hh}/people", json=PERSON), 403)
    assert list(api_db.scalars(select(Person.id))) == before


def test_service_writes_stay_uncommitted(api_db):
    from duckets.services.hand_entry import create_person

    person = create_person(api_db, PERSON["name"], date(1980, 1, 2), None, False)
    assert api_db.get(Person, person.id).name == PERSON["name"]
    api_db.rollback()
    assert api_db.get(Person, person.id) is None


def test_refused_deferred_comp_update_preserves_payouts(api_db, demo_ids):
    from duckets.services.hand_entry import (
        DeferredCompInput,
        PayoutInput,
        ProvenanceInput,
        update_deferred_comp,
    )

    plan = api_db.get(DeferredCompPlan, demo_ids.deferred_comp)
    original = [(p.id, p.year, p.amount) for p in plan.payouts]
    with pytest.raises(ValueError, match="either a balance or an account"):
        update_deferred_comp(
            api_db,
            plan.id,
            DeferredCompInput(
                demo_ids.alex, demo_ids.acme, "Refused plan", Decimal("10"), demo_ids.checking, None
            ),
            [PayoutInput(2031, Decimal("10"))],
            ProvenanceInput("Example", date(2026, 1, 2), None),
            date(2026, 6, 15),
        )
    api_db.commit()
    saved = _record(api_db, DeferredCompPlan, demo_ids.deferred_comp)
    assert (saved.name, saved.balance, saved.account_id) == (
        "Acme deferred comp",
        Decimal("100000"),
        None,
    )
    assert [(p.id, p.year, p.amount) for p in saved.payouts] == original


def test_refused_award_update_same_session(api_db, demo_ids):
    from duckets.services.hand_entry import AwardInput, ProvenanceInput, TrancheInput, update_award

    award = api_db.get(EquityAward, demo_ids.rsu)
    original = [(t.id, t.vest_date, t.units, t.status) for t in award.tranches]
    with pytest.raises(ValueError, match="tranches total .* more than the award"):
        update_award(
            api_db,
            award.id,
            AwardInput(
                demo_ids.alex,
                demo_ids.acme,
                "rsu",
                date(2024, 3, 1),
                Decimal("5"),
                None,
                None,
                None,
            ),
            [TrancheInput(date(2027, 1, 1), Decimal("10"), "unvested")],
            ProvenanceInput("Example", date(2026, 1, 2), None),
            date(2026, 6, 15),
        )
    api_db.commit()
    saved = _record(api_db, EquityAward, demo_ids.rsu)
    assert saved.units == Decimal("400")
    assert [(t.id, t.vest_date, t.units, t.status) for t in saved.tranches] == original


@pytest.mark.parametrize("method", ["POST", "PUT"])
def test_person_name_limit(api_client, method, hh):
    url = f"{hh}/people"
    if method == "PUT":
        person = _json(api_client.post(url, json=PERSON), 201)
        url += f"/{person['id']}"
    for name, message in (
        ("a" * 26, "Names are 1 to 25 characters."),
        ("   ", "Name cannot be blank."),
    ):
        response = api_client.request(method, url, json=PERSON | {"name": name})
        assert _json(response, 422)["error"]["message"] == message
    boundary = f" {'a' * 25} "
    response = api_client.request(method, url, json=PERSON | {"name": boundary})
    status = 201 if method == "POST" else 200
    assert _json(response, status)["name"] == boundary


CHILD = PERSON | {"name": "Kit", "birth_date": "2015-01-02", "is_dependent": True}


def _add(client, hh, path, body):
    return _json(client.post(f"{hh}/{path}", json=body), 201)


def _refused(client, method, url, body, message):
    assert _json(client.request(method, url, json=body), 422) == {
        "error": {"code": "invalid", "message": message}
    }


def _own(db, account_id, kind, *person_ids):
    """Give an account a kind and owners behind the API's back."""
    account = db.get(Account, account_id)
    account.kind = kind
    for owner in list(account.owners):
        db.delete(owner)
    db.flush()
    db.expire(account, ["owners"])
    share = Decimal(1) / len(person_ids)
    account.owners = [AccountOwner(person_id=person, share=share) for person in person_ids]
    db.commit()


def test_dependent_rules(api_client, api_db, demo_ids, hh):
    people = f"{hh}/people"
    without = {key: value for key, value in PERSON.items() if key != "is_dependent"}
    _json(api_client.post(people, json=without), 422)
    _json(api_client.post(people, json=PERSON | {"is_dependent": None}), 422)
    before = _json(api_client.get(people), 200)["people"]
    assert [row["is_dependent"] for row in before] == [False, False]

    retiring = "A dependent can't have a retirement date."
    dated = CHILD | {"planned_retirement": "2080-01-01"}
    _refused(api_client, "POST", people, dated, retiring)
    assert _json(api_client.get(people), 200)["people"] == before
    child = _add(api_client, hh, "people", CHILD)
    assert child["is_dependent"] is True
    url = f"{people}/{child['id']}"
    assert _json(api_client.get(url), 200) == child
    _refused(api_client, "PUT", url, dated, retiring)

    # An adult with a date becomes a dependent when the same request clears it.
    adult = CHILD | {"is_dependent": False, "planned_retirement": "2080-01-01"}
    assert _json(api_client.put(url, json=adult), 200)["planned_retirement"] == "2080-01-01"
    assert _json(api_client.put(url, json=CHILD), 200) == child

    # None of these can be created for, or moved to, a dependent; any of them keeps an adult one.
    adult = _add(api_client, hh, "people", PERSON | {"name": "Jo"})
    adult_url = f"{people}/{adult['id']}"
    dependent = PERSON | {"name": "Jo", "is_dependent": True}
    for path, body in (
        ("income-streams", _income(demo_ids)),
        ("awards", _award(demo_ids)),
        ("deferred-comp", _deferred_comp(demo_ids)),
    ):
        theirs = body | {"person_id": child["id"]}
        message = "A dependent can't have income streams, grants or deferred comp."
        count = _json(api_client.get(f"{hh}/{path}"), 200)
        _refused(api_client, "POST", f"{hh}/{path}", theirs, message)
        assert _json(api_client.get(f"{hh}/{path}"), 200) == count
        row = _add(api_client, hh, path, body | {"person_id": adult["id"]})
        row_url = f"{hh}/{path}/{row['id']}"
        _refused(api_client, "PUT", row_url, theirs, message)
        assert _json(api_client.get(row_url), 200) == row
        _refused(
            api_client,
            "PUT",
            adult_url,
            dependent,
            "This person has income streams, grants or deferred comp, "
            "so they can't be a dependent.",
        )
        assert _json(api_client.get(adult_url), 200) == adult
        _json(api_client.delete(row_url), 200)

    # Owning a 529, even with another adult, keeps an adult one too.
    _own(api_db, demo_ids.checking, "education_529", demo_ids.sam, adult["id"])
    _refused(api_client, "PUT", adult_url, dependent, "A 529 belongs to an adult.")
    assert _json(api_client.get(adult_url), 200) == adult

    # Sharing any other account doesn't.
    _own(api_db, demo_ids.checking, "bank", demo_ids.sam, adult["id"])
    assert _json(api_client.put(adult_url, json=dependent), 200)["is_dependent"] is True


def test_duplicate_names(api_client, demo_ids, hh):
    people = f"{hh}/people"
    message = "Someone in this household already has that name."
    robin = _add(api_client, hh, "people", PERSON)
    before = _json(api_client.get(people), 200)
    url = f"{people}/{robin['id']}"
    for name in ("Alex", " aLEX ", "SAM"):
        _refused(api_client, "POST", people, PERSON | {"name": name}, message)
        _refused(api_client, "PUT", url, PERSON | {"name": name}, message)
    _refused(api_client, "POST", people, PERSON | {"name": "robin"}, message)
    assert _json(api_client.get(people), 200) == before
    # A person's own name never counts against them.
    assert _json(api_client.put(url, json=PERSON | {"name": "ROBIN"}), 200)["name"] == "ROBIN"


def test_old_duplicate_can_still_be_saved(api_client, api_db, demo_ids, hh):
    api_db.get(Person, demo_ids.sam).name = "alex"
    api_db.commit()
    url = f"{hh}/people/{demo_ids.sam}"
    body = PERSON | {"name": "alex", "birth_date": "1973-01-01"}
    assert _json(api_client.put(url, json=body), 200)["birth_date"] == "1973-01-01"
    _refused(
        api_client,
        "PUT",
        url,
        body | {"name": "ALEX"},
        "Someone in this household already has that name.",
    )
    assert _json(api_client.put(url, json=body | {"name": "Sam"}), 200)["name"] == "Sam"


def test_beneficiary_cannot_be_deleted(api_client, api_db, demo_ids, hh):
    child = _add(api_client, hh, "people", CHILD)
    account = api_db.get(Account, demo_ids.sam_roth)
    account.kind, account.plan_type = "education_529", None
    account.beneficiary_id = child["id"]
    api_db.commit()
    url = f"{hh}/people/{child['id']}"
    assert _json(api_client.delete(url), 409) == {
        "error": {
            "code": "in_use",
            "message": "This person is used by other records.",
            "uses": {"beneficiary_accounts": 1},
        }
    }
    assert _record(api_db, Person, child["id"]) is not None
    api_db.get(Account, demo_ids.sam_roth).beneficiary_id = None
    api_db.commit()
    assert _json(api_client.delete(url), 200) == {"deleted": child["id"]}


USES = {
    "person": (
        "accounts",
        "beneficiary_accounts",
        "grants",
        "deferred_comp",
        "income_streams",
        "key_dates",
    ),
    "employer": ("accounts", "grants", "deferred_comp"),
}


def _add_use(client, db, ids, hh, thing, thing_id, kind, account_id):
    """Make one more record of this kind point at this person or employer."""
    if kind == "accounts" and thing == "person":
        _own(db, account_id, "bank", thing_id)
    elif kind in ("accounts", "beneficiary_accounts"):
        column = "employer_id" if kind == "accounts" else "beneficiary_id"
        setattr(db.get(Account, account_id), column, thing_id)
        db.commit()
    else:
        path, body = {
            "grants": ("awards", _award(ids)),
            "deferred_comp": ("deferred-comp", _deferred_comp(ids)),
            "income_streams": ("income-streams", _income(ids)),
            "key_dates": ("key-dates", KEY_DATE),
        }[kind]
        _add(client, hh, path, body | {f"{thing}_id": thing_id})


@pytest.mark.parametrize(
    ("thing", "kinds"),
    [
        *((thing, (kind,)) for thing, kinds in USES.items() for kind in kinds),
        *USES.items(),
    ],
)
def test_in_use_says_what(api_client, api_db, demo_ids, hh, thing, kinds):
    path, model, body = {
        "person": ("people", Person, PERSON),
        "employer": ("employers", Employer, EMPLOYER),
    }[thing]
    thing_id = _add(api_client, hh, path, body)["id"]
    url = f"{hh}/{path}/{thing_id}"
    # Owning an account and being another one's beneficiary are different accounts here.
    first = {"beneficiary_accounts": demo_ids.sam_roth}
    second = {"beneficiary_accounts": demo_ids.alex_401k}

    uses = {}
    for accounts, default in ((first, demo_ids.checking), (second, demo_ids.alex_brokerage)):
        for kind in kinds:
            account_id = accounts.get(kind, default)
            _add_use(api_client, api_db, demo_ids, hh, thing, thing_id, kind, account_id)
            uses[kind] = uses.get(kind, 0) + 1
            assert _json(api_client.delete(url), 409) == {
                "error": {
                    "code": "in_use",
                    "message": f"This {thing} is used by other records.",
                    "uses": uses,
                }
            }
    assert _record(api_db, model, thing_id) is not None
    api_db.rollback()

    # The records of other people and employers don't count.
    unused = _add(api_client, hh, path, body | {"name": "Someone new"})["id"]
    assert _json(api_client.delete(f"{hh}/{path}/{unused}"), 200) == {"deleted": unused}
