from decimal import Decimal

import pytest

from duckets.api import panel
from duckets.dev.demo import DEMO_TODAY
from duckets.services.accounts import set_concentration_threshold

URL_PATH = "/panel/where-you-stand"


@pytest.fixture(autouse=True)
def panel_today(monkeypatch):
    monkeypatch.setattr(panel, "today", lambda settings: DEMO_TODAY)


def test_panel_shape(api_client, api_db, demo_ids, hh):
    set_concentration_threshold(api_db, Decimal("0.10"))
    api_db.commit()
    response = api_client.get(f"{hh}{URL_PATH}")

    assert response.status_code == 200
    body = response.json()
    assert body.keys() == {"coming_up", "income_to_come", "watch"}
    assert len(body["coming_up"]) == 8
    item = next(
        item for item in body["watch"] if item["key"] == f"concentration:employer:{demo_ids.acme}"
    )
    assert (item["amount"], item["fraction"]) == ("131000", "0.2984")
    assert [(item["amount"], item["monthly"]) for item in body["income_to_come"]] == [
        ("50000", None),
        ("50000", None),
        (None, "1000"),
        (None, "3000"),
    ]


def test_panel_person_filter(api_client, demo_ids, hh):
    response = api_client.get(f"{hh}{URL_PATH}", params={"person": demo_ids.sam})

    assert response.status_code == 200
    assert [item["label"] for item in response.json()["income_to_come"]] == ["Sam · Pension"]


@pytest.mark.parametrize("person", [999, 2**63])
def test_panel_bad_person_is_404(api_client, demo_ids, person, hh):
    response = api_client.get(f"{hh}{URL_PATH}", params={"person": person})

    assert response.status_code == 404
    assert response.json() == {"error": {"code": "not_found", "message": "Person not found."}}
