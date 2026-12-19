from decimal import Decimal

import pytest

from duckets.dev.demo import DEMO_TODAY


@pytest.fixture(autouse=True)
def standing_today(monkeypatch):
    monkeypatch.setattr("duckets.api.standing.today", lambda settings: DEMO_TODAY)


def test_get_standing_shape(api_client, demo_ids, hh):
    response = api_client.get(f"{hh}/standing")

    assert response.status_code == 200
    body = response.json()
    assert isinstance(body["net_worth"], str)
    assert Decimal(body["net_worth"]) == 439000
    assert [group["key"] for group in body["groups"]] == [
        "taxable",
        "tax_deferred",
        "tax_free",
        "employer",
        "real_estate",
        "liabilities",
    ]
    fields = {
        "kind",
        "ref_id",
        "account_id",
        "label",
        "value",
        "counted",
        "share",
        "joint",
        "access_rule",
        "link",
        "linked_account_id",
        "notes",
        "detail",
        "split_hand_entered",
    }
    for group in body["groups"]:
        if group["key"] == "taxable":
            assert isinstance(group["unrealized_gain"], str)
        else:
            assert group["unrealized_gain"] is None
        for item in group["items"]:
            assert item.keys() == fields
    assert body["freshness"].keys() == {"quicken_read_at", "snapshot_on", "prices_fetched_at"}
    assert body["change"] is None


def test_person_and_since_query(api_client, demo_ids, hh):
    response = api_client.get(f"{hh}/standing", params={"person": demo_ids.alex})
    assert response.status_code == 200
    assert Decimal(response.json()["net_worth"]) == 200000

    response = api_client.get(f"{hh}/standing", params={"since": "2026-01-01"})
    assert response.status_code == 200
    assert response.json()["change"] is None
    assert response.json()["change_since"] == "2026-01-01"


@pytest.mark.parametrize("person", [999, 9223372036854775808])
def test_bad_person_is_404(api_client, demo_ids, person, hh):
    response = api_client.get(f"{hh}/standing", params={"person": person})

    assert response.status_code == 404
    assert response.json() == {"error": {"code": "not_found", "message": "Person not found."}}


@pytest.mark.parametrize("since", ["20260102", "1767312000", "2026-06-16", "2026-W01-1"])
def test_bad_since_is_422(api_client, demo_ids, since, hh):
    response = api_client.get(f"{hh}/standing", params={"since": since})

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "invalid"
