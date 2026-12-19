from decimal import Decimal

import pytest
from sqlalchemy import select

import duckets.api.details as details_api
from duckets.dev.demo import DEMO_TODAY
from duckets.models import Security
from duckets.services.standing import ACCOUNTS_ONLY_NOTE


@pytest.fixture(autouse=True)
def detail_today(monkeypatch):
    monkeypatch.setattr(details_api, "today", lambda settings: DEMO_TODAY)


def test_account_detail_shape(api_client, demo_ids, hh):
    response = api_client.get(f"{hh}/accounts/{demo_ids.alex_401k}/detail")

    assert response.status_code == 200
    body = response.json()
    assert body["total"] == "50000"
    assert set(body["lots"]) == {"quicken", "snapshot", "engine"}
    assert body["sources"][0]["as_of"] == "2026-05-16"
    assert body["sources"][0]["source_note"] == "demo"


def test_bucket_detail_shape(api_client, demo_ids, hh):
    household = api_client.get(f"{hh}/buckets/taxable")
    person = api_client.get(f"{hh}/buckets/taxable", params={"person": demo_ids.alex})

    for response, expected in ((household, 8000), (person, 5500)):
        assert response.status_code == 200
        gain = response.json()["unrealized_gain"]
        assert isinstance(gain, str) and Decimal(gain) == expected


def test_security_detail_shape(api_client, api_db, demo_ids, hh):
    vti = api_db.scalars(select(Security.id).where(Security.symbol == "VTI")).one()

    response = api_client.get(f"{hh}/securities/{vti}")

    assert response.status_code == 200
    assert response.json()["price"]["value"] == "250"


def test_history_shape(api_client, demo_ids, hh):
    household = api_client.get(f"{hh}/history")
    person = api_client.get(f"{hh}/history", params={"person": demo_ids.alex})

    for response, total in ((household, 116000), (person, 77000)):
        assert response.status_code == 200
        body = response.json()
        assert body["note"] == ACCOUNTS_ONLY_NOTE
        (point,) = body["points"]
        assert point["day"] == "2026-06-15"
        assert isinstance(point["total"], str) and Decimal(point["total"]) == total


@pytest.mark.parametrize("bad_id", [999, 9223372036854775808])
def test_detail_unknown_ids_404(api_client, demo_ids, bad_id, hh):
    for path, message in (
        (f"{hh}/accounts/{bad_id}/detail", "Account not found."),
        (f"{hh}/buckets/nope", "Bucket not found."),
        (f"{hh}/securities/{bad_id}", "Security not found."),
        (f"{hh}/buckets/taxable?person={bad_id}", "Person not found."),
        (f"{hh}/history?person={bad_id}", "Person not found."),
    ):
        response = api_client.get(path)
        assert response.status_code == 404
        assert response.json() == {"error": {"code": "not_found", "message": message}}


def test_new_detail_routes_shape(api_client, demo_ids, hh):
    for path, row_id, id_key, value_key, amount, message in (
        ("awards", demo_ids.sar, "award_id", "strike", 50, "Award"),
        (
            "deferred-comp",
            demo_ids.deferred_comp,
            "plan_id",
            "value",
            100000,
            "Deferred comp plan",
        ),
        ("real-estate", demo_ids.home, "real_estate_id", "mortgage_balance", -300000, "Property"),
    ):
        response = api_client.get(f"{hh}/{path}/{row_id}/detail")
        assert response.status_code == 200
        body = response.json()
        assert body[id_key] == row_id
        value = body[value_key] if value_key != "value" else body[value_key]["value"]
        assert isinstance(value, str) and Decimal(value) == amount
        assert isinstance(body["item"]["value"], str)
        for bad_id in (999, 9223372036854775808):
            unknown = api_client.get(f"{hh}/{path}/{bad_id}/detail")
            assert unknown.status_code == 404
            assert unknown.json() == {
                "error": {"code": "not_found", "message": f"{message} not found."}
            }


def test_history_summary_shape(api_client, demo_ids, hh):
    response = api_client.get(f"{hh}/history")

    assert response.status_code == 200
    body = response.json()
    assert set(body) == {"note", "points", "net_worth", "covered", "change", "left_out"}
    for key, amount in (("net_worth", 439000), ("covered", 116000), ("change", 0)):
        assert isinstance(body[key], str) and Decimal(body[key]) == amount
    assert all(isinstance(row["value"], str) for row in body["left_out"])
    assert [(row["key"], Decimal(row["value"])) for row in body["left_out"]] == [
        ("employer", 123000),
        ("real_estate", 200000),
    ]
    assert body["note"] == ACCOUNTS_ONLY_NOTE
    (point,) = body["points"]
    assert point["day"] == "2026-06-15"
    assert isinstance(point["total"], str) and Decimal(point["total"]) == 116000
