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


def test_account_detail_shape(api_client, demo_ids):
    response = api_client.get(f"/api/accounts/{demo_ids.alex_401k}/detail")

    assert response.status_code == 200
    body = response.json()
    assert body["total"] == "50000"
    assert set(body["lots"]) == {"quicken", "snapshot", "engine"}
    assert body["sources"][0]["as_of"] == "2026-05-16"
    assert body["sources"][0]["source_note"] == "demo"


def test_bucket_detail_shape(api_client, demo_ids):
    household = api_client.get("/api/buckets/taxable")
    person = api_client.get("/api/buckets/taxable", params={"person": demo_ids.alex})

    for response, expected in ((household, 8000), (person, 5500)):
        assert response.status_code == 200
        gain = response.json()["unrealized_gain"]
        assert isinstance(gain, str) and Decimal(gain) == expected


def test_security_detail_shape(api_client, api_db, demo_ids):
    vti = api_db.scalars(select(Security.id).where(Security.symbol == "VTI")).one()

    response = api_client.get(f"/api/securities/{vti}")

    assert response.status_code == 200
    assert response.json()["price"]["value"] == "250"


def test_history_shape(api_client, demo_ids):
    household = api_client.get("/api/history")
    person = api_client.get("/api/history", params={"person": demo_ids.alex})

    for response, total in ((household, 116000), (person, 77000)):
        assert response.status_code == 200
        body = response.json()
        assert body["note"] == ACCOUNTS_ONLY_NOTE
        (point,) = body["points"]
        assert point["day"] == "2026-06-15"
        assert isinstance(point["total"], str) and Decimal(point["total"]) == total


@pytest.mark.parametrize("bad_id", [999, 9223372036854775808])
def test_detail_unknown_ids_404(api_client, demo_ids, bad_id):
    for path, message in (
        (f"/api/accounts/{bad_id}/detail", "Account not found."),
        ("/api/buckets/nope", "Bucket not found."),
        (f"/api/securities/{bad_id}", "Security not found."),
        (f"/api/buckets/taxable?person={bad_id}", "Person not found."),
        (f"/api/history?person={bad_id}", "Person not found."),
    ):
        response = api_client.get(path)
        assert response.status_code == 404
        assert response.json() == {"error": {"code": "not_found", "message": message}}
