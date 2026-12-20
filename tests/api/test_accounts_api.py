from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from duckets.dev.demo import DEMO_TODAY
from duckets.models.household import Account, Bucket, Household, Institution
from duckets.models.portfolio import HoldingSnapshot
from duckets.models.results import EngineRun
from duckets.services import accounts

BUCKETS = ["taxable", "tax_deferred", "tax_free", "employer", "real_estate"]
HOUSEHOLD_PATH = "/settings/household"


def _owner_pairs(account):
    return sorted((owner.person_id, owner.share) for owner in account.owners)


def test_accounts_list_masks_numbers(api_client, api_db, demo_ids, hh):
    account = api_db.get(Account, demo_ids.checking)
    account.name = "Checking 123456789"
    bank = Institution(name="Bank 987654321", source="manual")
    api_db.add(bank)
    api_db.flush()
    account.institution_id = bank.id
    api_db.commit()

    response = api_client.get(f"{hh}/accounts")
    assert response.status_code == 200
    row = next(row for row in response.json()["accounts"] if row["id"] == account.id)
    assert row["name"] == "Checking …6789"
    assert row["institution"] == "Bank …4321"
    assert "123456789" not in response.text
    assert "987654321" not in response.text


def test_accounts_list_shape(api_client, api_db, demo_ids, hh):
    response = api_client.get(f"{hh}/accounts")
    assert response.status_code == 200
    rows = response.json()["accounts"]
    ids = [row["id"] for row in rows]
    assert ids == sorted(ids)
    row = next(row for row in rows if row["id"] == demo_ids.joint_brokerage)
    account = api_db.get(Account, demo_ids.joint_brokerage)
    assert Decimal(row.pop("value")) == Decimal("30000")
    assert row == {
        "id": account.id,
        "name": "Joint brokerage",
        "account_type": "BROKERAGENORMAL",
        "institution": None,
        "tracking_mode": "holdings",
        "opening_mode": "full_history",
        "is_included": True,
        "is_closed": False,
        "mapping_confirmed": True,
        "employer_id": None,
        "owners": [
            {"person_id": demo_ids.alex, "share": "0.5"},
            {"person_id": demo_ids.sam, "share": "0.5"},
        ],
        "sources": [
            {
                "id": account.sources[0].id,
                "kind": "whole",
                "bucket_key": "taxable",
                "balance": None,
            }
        ],
        "access_rule": None,
        "imported_name": "Joint brokerage",
        "name_set_by_user": False,
        "source_label": "Snapshot",
    }


def test_patch_owners_must_total_one(api_client, api_db, demo_ids, hh):
    response = api_client.patch(
        f"{hh}/accounts/{demo_ids.joint_brokerage}",
        json={
            "is_included": False,
            "owners": [
                {"person_id": demo_ids.alex, "share": "0.5"},
                {"person_id": demo_ids.sam, "share": "0.4"},
            ],
        },
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "invalid"
    account = api_db.get(Account, demo_ids.joint_brokerage)
    assert account.is_included is True
    assert _owner_pairs(account) == [
        (demo_ids.alex, Decimal("0.5")),
        (demo_ids.sam, Decimal("0.5")),
    ]


def test_refused_patch_leaves_session_clean(api_db, demo_ids):
    changes = {"is_included": False, "owners": [(demo_ids.alex, Decimal("0.5"))]}

    with pytest.raises(ValueError, match=r"total 0\.5, not 1"):
        accounts.update_account(api_db, demo_ids.joint_brokerage, changes, DEMO_TODAY)

    api_db.commit()
    api_db.expire_all()
    account = api_db.get_one(Account, demo_ids.joint_brokerage)
    assert account.is_included is True
    assert _owner_pairs(account) == [
        (demo_ids.alex, Decimal("0.5")),
        (demo_ids.sam, Decimal("0.5")),
    ]


def test_patch_owners_replaced(api_client, api_db, demo_ids, hh):
    response = api_client.patch(
        f"{hh}/accounts/{demo_ids.joint_brokerage}",
        json={"owners": [{"person_id": demo_ids.alex, "share": "1"}]},
    )
    assert response.status_code == 200
    assert response.json()["owners"] == [{"person_id": demo_ids.alex, "share": "1"}]
    api_db.expire_all()
    assert _owner_pairs(api_db.get(Account, demo_ids.joint_brokerage)) == [
        (demo_ids.alex, Decimal(1))
    ]


def test_patch_share_as_number_refused(api_client, api_db, demo_ids, hh):
    response = api_client.patch(
        f"{hh}/accounts/{demo_ids.joint_brokerage}",
        json={
            "owners": [
                {"person_id": demo_ids.alex, "share": 0.5},
                {"person_id": demo_ids.sam, "share": "0.5"},
            ]
        },
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "invalid"
    assert _owner_pairs(api_db.get(Account, demo_ids.joint_brokerage)) == [
        (demo_ids.alex, Decimal("0.5")),
        (demo_ids.sam, Decimal("0.5")),
    ]


@pytest.mark.parametrize("shares", [("1.5", "-0.5"), ("1", "0")])
def test_patch_refuses_non_ownership_shares(api_client, api_db, demo_ids, shares, hh):
    response = api_client.patch(
        f"{hh}/accounts/{demo_ids.joint_brokerage}",
        json={
            "owners": [
                {"person_id": demo_ids.alex, "share": shares[0]},
                {"person_id": demo_ids.sam, "share": shares[1]},
            ]
        },
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "invalid"
    assert _owner_pairs(api_db.get(Account, demo_ids.joint_brokerage)) == [
        (demo_ids.alex, Decimal("0.5")),
        (demo_ids.sam, Decimal("0.5")),
    ]


def test_patch_bucket_single_source_only(api_client, api_db, demo_ids, hh):
    checking_url = f"{hh}/accounts/{demo_ids.checking}"
    response = api_client.patch(checking_url, json={"bucket_key": "tax_free"})
    assert response.status_code == 200
    assert response.json()["sources"][0]["bucket_key"] == "tax_free"

    response = api_client.patch(
        f"{hh}/accounts/{demo_ids.alex_401k}", json={"bucket_key": "tax_free"}
    )
    assert response.status_code == 422
    assert response.json() == {
        "error": {
            "code": "invalid",
            "message": "Only an account with one source can change bucket. "
            "Edit its sources instead.",
        }
    }
    response = api_client.patch(checking_url, json={"bucket_key": "unknown"})
    assert response.status_code == 422
    api_db.expire_all()
    assert api_db.get(Account, demo_ids.checking).sources[0].bucket.key == "tax_free"
    assert {s.bucket.key for s in api_db.get(Account, demo_ids.alex_401k).sources} == {
        "tax_deferred",
        "tax_free",
    }


def test_holdings_account_refuses_quicken_lots(api_client, api_db, demo_ids, hh):
    response = api_client.patch(
        f"{hh}/accounts/{demo_ids.checking}", json={"opening_mode": "quicken_lots"}
    )
    assert response.status_code == 422
    assert response.json() == {
        "error": {
            "code": "invalid",
            "message": "An account tracked by holdings can't open from Quicken's lots.",
        }
    }
    assert api_db.get(Account, demo_ids.checking).opening_mode == "full_history"


def test_transactions_account_persists_quicken_lots(api_client, api_db, demo_ids, hh):
    account = api_db.get(Account, demo_ids.checking)
    assert account.opening_mode == "full_history"
    account.tracking_mode = "transactions"
    api_db.commit()

    response = api_client.patch(
        f"{hh}/accounts/{demo_ids.checking}", json={"opening_mode": "quicken_lots"}
    )
    assert response.status_code == 200
    api_db.expire_all()
    assert account.opening_mode == "quicken_lots"
    assert response.json()["opening_mode"] == "quicken_lots"


def test_patch_unknown_account_404(api_client, hh):
    response = api_client.patch(f"{hh}/accounts/404", json={"is_included": False})
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found"


@pytest.mark.parametrize(
    "fields",
    [
        {"nickname": "Another account"},
        {"is_included": None},
        {"is_included": "false"},
        {"owners": None},
        {"opening_mode": None},
        {"opening_mode": "unknown"},
        {"bucket_key": None},
        {"employer_id": 404},
        {"owners": [{"person_id": 404, "share": "1"}]},
        {"owners": [{"person_id": "1", "share": "1"}]},
        {"owners": [{"person_id": 1, "share": "1", "name": "Alex"}]},
        {"owners": [{"person_id": 1, "share": "0.5"}, {"person_id": 1, "share": "0.5"}]},
    ],
)
def test_patch_unknown_field_refused(api_client, api_db, demo_ids, fields, hh):
    response = api_client.patch(
        f"{hh}/accounts/{demo_ids.checking}", json={"notes": "Not saved", **fields}
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "invalid"
    assert api_db.get(Account, demo_ids.checking).notes is None


def test_patch_mapping_fields(api_client, api_db, demo_ids, hh):
    url = f"{hh}/accounts/{demo_ids.checking}"
    rule = "Available at retirement"
    response = api_client.patch(
        url,
        json={
            "is_included": False,
            "employer_id": demo_ids.acme,
            "notes": "Imported from demo",
            "access_rule": rule,
        },
    )
    assert response.status_code == 200
    assert response.json()["is_included"] is False
    assert response.json()["employer_id"] == demo_ids.acme
    assert "notes" not in response.json()
    api_db.expire_all()
    account = api_db.get(Account, demo_ids.checking)
    assert account.access_rule == rule
    assert response.json()["access_rule"] == rule
    assert account.notes == "Imported from demo"
    api_db.rollback()

    response = api_client.patch(url, json={"employer_id": None, "notes": None, "access_rule": "  "})
    assert response.status_code == 200
    assert response.json()["employer_id"] is None
    assert response.json()["is_included"] is False
    api_db.expire_all()
    assert account.access_rule is None
    assert response.json()["access_rule"] is None
    assert account.notes is None


def test_confirm_sets_flag(api_client, api_db, demo_ids, hh):
    accounts = [api_db.get(Account, id_) for id_ in (demo_ids.checking, demo_ids.joint_brokerage)]
    for account in accounts:
        account.mapping_confirmed = False
    ids = [account.id for account in accounts]
    api_db.commit()

    refused = api_client.post(f"{hh}/accounts/confirm", json={"account_ids": [*ids, 404]})
    assert refused.status_code == 422
    assert refused.json()["error"]["code"] == "invalid"
    api_db.expire_all()
    assert all(not account.mapping_confirmed for account in accounts)
    api_db.rollback()

    response = api_client.post(f"{hh}/accounts/confirm", json={"account_ids": ids})
    assert response.status_code == 200
    assert response.json() == {"confirmed": 2}
    api_db.expire_all()
    assert all(account.mapping_confirmed for account in accounts)


def test_bucket_order(api_client, api_db, hh):
    ordered = list(reversed(BUCKETS))
    response = api_client.put(f"{hh}/buckets/order", json={"keys": ordered})
    assert response.status_code == 200
    assert response.json() == {"keys": [*ordered, "liabilities"]}
    api_db.expire_all()
    assert list(api_db.scalars(select(Bucket.key).order_by(Bucket.sort_order))) == [
        *ordered,
        "liabilities",
    ]
    api_db.rollback()
    assert api_client.put(f"{hh}/buckets/order", json={"keys": BUCKETS[:-1]}).status_code == 422


def test_threshold_bounds(api_client, api_db, hh):
    expected = {
        "concentration_threshold": "0.10",
        "time_zone": "America/New_York",
        "quicken_path_set": False,
        "finnhub_api_key_set": False,
    }
    assert api_client.get(f"{hh}{HOUSEHOLD_PATH}").json() == expected
    for value in ("0.2", "1"):
        response = api_client.put(f"{hh}{HOUSEHOLD_PATH}", json={"concentration_threshold": value})
        assert response.status_code == 200
        assert response.json() == expected | {"concentration_threshold": value}
    for value in ("0", "1.01", "-0.1", "abc", 0.2):
        response = api_client.put(f"{hh}{HOUSEHOLD_PATH}", json={"concentration_threshold": value})
        assert response.status_code == 422
        assert response.json()["error"]["code"] == "invalid"
    for value in ("NaN", "Infinity", "1e3"):
        response = api_client.put(f"{hh}{HOUSEHOLD_PATH}", json={"concentration_threshold": value})
        assert response.status_code == 422
        assert response.json()["error"]["code"] == "invalid_number"
        assert response.json()["error"]["field"] == "concentration_threshold"
    assert api_db.get(Household, 1).concentration_threshold == Decimal(1)


def test_mutations_need_header(api_app, api_db, demo_ids, hh):
    client = TestClient(
        api_app,
        base_url="http://127.0.0.1:8423",
        client=("127.0.0.1", 50000),
    )
    try:
        response = client.patch(f"{hh}/accounts/{demo_ids.checking}", json={"is_included": False})
    finally:
        client.close()
    assert response.status_code == 403
    assert api_db.get(Account, demo_ids.checking).is_included is True


def test_remove_snapshot_route_reruns_the_engine(api_client, api_db, demo_ids, hh, monkeypatch):
    monkeypatch.setattr("duckets.importers.pipeline.household_today", lambda _session: DEMO_TODAY)
    url = f"{hh}/accounts/{demo_ids.checking}/snapshots/{DEMO_TODAY.isoformat()}"

    response = api_client.delete(url)

    assert response.status_code == 200
    assert response.json() == {"removed": 0, "recalculated": True}
    api_db.expire_all()
    assert (
        api_db.scalars(
            select(HoldingSnapshot).where(
                HoldingSnapshot.account_id == demo_ids.checking,
                HoldingSnapshot.date == DEMO_TODAY,
                HoldingSnapshot.origin == "snapshot",
            )
        ).first()
        is None
    )


def test_removing_a_day_with_no_snapshot_is_404(api_client, demo_ids, hh):
    response = api_client.delete(f"{hh}/accounts/{demo_ids.checking}/snapshots/2000-01-01")

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "nothing_to_remove"


@pytest.mark.parametrize("account_id", [2**63, -(2**63) - 1])
def test_removing_a_snapshot_with_an_out_of_range_account_id_is_404(api_client, account_id, hh):
    response = api_client.delete(f"{hh}/accounts/{account_id}/snapshots/2026-01-01")

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "nothing_to_remove"


def test_account_service_leaves_commit_to_caller(api_db, demo_ids):
    from duckets.services.accounts import set_concentration_threshold, update_account

    result = update_account(api_db, demo_ids.checking, {"is_included": False}, DEMO_TODAY)
    assert result.is_included is False
    assert set_concentration_threshold(api_db, Decimal("0.2")) == Decimal("0.2")
    api_db.rollback()
    assert api_db.get(Account, demo_ids.checking).is_included is True
    assert api_db.get(Household, 1).concentration_threshold == Decimal("0.10")


def test_rename_and_revert_account(api_client, api_db, demo_ids, hh):
    account = api_db.get(Account, demo_ids.joint_brokerage)
    imported = "Example Joint Brokerage Account"
    account.name = imported
    account.imported_name = imported
    api_db.commit()
    url = f"{hh}/accounts/{account.id}"

    response = api_client.patch(url, json={"name": "  Joint  "})
    assert response.status_code == 200
    row = response.json()
    assert (row["name"], row["imported_name"], row["name_set_by_user"]) == ("Joint", imported, True)
    assert api_client.patch(url, json={"notes": "Synthetic note"}).json()["name"] == "Joint"
    assert api_client.patch(url, json={"name": None}).status_code == 200
    api_db.refresh(account)
    assert (account.name, account.imported_name, account.name_set_by_user) == (
        imported,
        imported,
        False,
    )


@pytest.mark.parametrize("resource", ["accounts", "securities"])
def test_rename_limits(api_client, api_db, demo_ids, resource, hh):
    from duckets.models import Security

    security = Security(name="Example Stock", security_type="stock", source="manual")
    api_db.add(security)
    api_db.commit()
    record_id = demo_ids.checking if resource == "accounts" else security.id
    url = f"{hh}/{resource}/{record_id}"
    for name in ("", "   ", "a" * 26):
        response = api_client.patch(url, json={"name": name})
        assert response.status_code == 422
        assert response.json()["error"]["message"] == "Names are 1 to 25 characters."
    assert api_client.patch(url, json={"name": 24}).status_code == 422
    response = api_client.patch(url, json={"name": f" {'a' * 25} "})
    assert response.status_code == 200
    assert response.json()["name"] == "a" * 25


def test_rename_and_revert_security(api_client, api_db, hh):
    from duckets.models import Security

    security = Security(
        symbol="abc",
        name="Example Long Collective Fund 123456789",
        security_type="collective_fund",
        source="manual",
    )
    api_db.add(security)
    api_db.commit()
    url = f"{hh}/securities/{security.id}"
    response = api_client.patch(url, json={"name": "  Fund 987654321  "})
    assert response.status_code == 200
    expected = {
        "id": security.id,
        "symbol": "abc",
        "name": "Fund …4321",
        "imported_name": "Example Long Collective Fund …6789",
        "name_set_by_user": True,
        "security_type": "collective_fund",
    }
    assert response.json() == expected
    assert api_client.get(f"{hh}/securities").json() == {"securities": [expected]}
    api_db.refresh(security)
    assert security.name == "Fund 987654321"
    api_db.rollback()
    reverted = api_client.patch(url, json={"name": None})
    assert reverted.status_code == 200
    assert reverted.json() == expected | {
        "name": expected["imported_name"],
        "name_set_by_user": False,
    }
    missing = api_client.patch(f"{hh}/securities/404", json={"name": "Unknown"})
    assert missing.status_code == 404
    assert missing.json()["error"]["message"] == "Security not found."
    assert api_client.patch(url, json={"symbol": "X"}).status_code == 422


def test_account_names_masked_after_rename(api_client, api_db, demo_ids, hh):
    account = api_db.get(Account, demo_ids.checking)
    account.imported_name = "Example Checking 123456789"
    api_db.commit()
    response = api_client.patch(f"{hh}/accounts/{account.id}", json={"name": "Cash 987654321"})
    assert response.status_code == 200
    for payload in (response, api_client.get(f"{hh}/accounts")):
        assert "Cash …4321" in payload.text
        assert "Example Checking …6789" in payload.text
        assert "987654321" not in payload.text
        assert "123456789" not in payload.text


def test_securities_sort_by_casefolded_name_then_id(api_client, api_db, hh):
    from duckets.models import Security

    rows = [
        Security(name=name, security_type="stock", source="manual")
        for name in ("Zulu", "alpha", "ALPHA")
    ]
    api_db.add_all(rows)
    api_db.commit()
    result = api_client.get(f"{hh}/securities")
    assert result.status_code == 200
    assert [row["id"] for row in result.json()["securities"]] == [rows[i].id for i in (1, 2, 0)]


def test_accounts_list_values(api_client, api_db, demo_ids, monkeypatch, hh):
    monkeypatch.setattr("duckets.api.accounts.today", lambda settings: DEMO_TODAY, raising=False)
    api_db.get_one(Account, demo_ids.checking).is_closed = True
    api_db.get_one(Account, demo_ids.alex_brokerage).is_included = False
    api_db.commit()

    response = api_client.get(f"{hh}/accounts")
    assert response.status_code == 200
    rows = response.json()["accounts"]
    assert all(isinstance(row["value"], str) for row in rows)
    assert {row["id"]: Decimal(row["value"]) for row in rows} == {
        demo_ids.joint_brokerage: Decimal("30000"),
        demo_ids.checking: Decimal("10000"),
        demo_ids.alex_401k: Decimal("50000"),
        demo_ids.sam_roth: Decimal("20000"),
        demo_ids.alex_brokerage: Decimal("8000"),
        demo_ids.credit_card: Decimal("-2000"),
        demo_ids.mortgage: Decimal("-300000"),
    }
    assert {row["source_label"] for row in rows} == {"Snapshot"}


def test_accounts_list_value_is_not_rounded(api_client, api_db, demo_ids, hh):
    cash = api_db.scalars(
        select(HoldingSnapshot).where(
            HoldingSnapshot.account_id == demo_ids.checking,
            HoldingSnapshot.origin == "snapshot",
        )
    ).one()
    cash.quantity = Decimal("10000.123456")
    api_db.commit()

    response = api_client.get(f"{hh}/accounts")
    assert response.status_code == 200
    row = next(row for row in response.json()["accounts"] if row["id"] == demo_ids.checking)
    assert row["value"] == "10000.123456"


def test_accounts_list_without_engine_run(api_client, api_db, demo_ids, hh):
    for run in api_db.scalars(select(EngineRun)):
        run.status = "failed"
    api_db.commit()

    response = api_client.get(f"{hh}/accounts")
    assert response.status_code == 200
    rows = response.json()["accounts"]
    assert len(rows) == 7
    assert all(row["value"] is None for row in rows)
    assert {row["source_label"] for row in rows} == {"Snapshot"}


def test_account_source_labels(api_db):
    cases = (
        ("quicken", "holdings", ("quicken", "snapshot"), "Quicken"),
        ("quicken", "holdings", ("snapshot",), "Snapshot"),
        ("quicken", "transactions", (), "Quicken"),
        ("manual", "holdings", (), "Hand-entered"),
        ("manual", "transactions", ("snapshot",), "Quicken"),
        ("quicken", "holdings", (), "Quicken"),
    )
    expected = {}
    for index, (source, mode, origins, label) in enumerate(cases):
        account = Account(
            name=f"Synthetic account {index}",
            account_type="brokerage",
            source=source,
            tracking_mode=mode,
        )
        api_db.add(account)
        api_db.flush()
        expected[account.id] = label
        api_db.add_all(
            HoldingSnapshot(
                account_id=account.id, date=DEMO_TODAY, origin=origin, quantity=Decimal("10")
            )
            for origin in origins
        )
    api_db.commit()

    assert {row.id: row.source_label for row in accounts.list_accounts(api_db, DEMO_TODAY)} == (
        expected
    )


def test_patch_returns_value_and_source(api_client, demo_ids, monkeypatch, hh):
    monkeypatch.setattr("duckets.api.accounts.today", lambda settings: DEMO_TODAY, raising=False)
    response = api_client.patch(f"{hh}/accounts/{demo_ids.joint_brokerage}", json={"notes": "x"})
    assert response.status_code == 200
    body = response.json()
    assert isinstance(body["value"], str)
    assert Decimal(body["value"]) == Decimal("30000")
    assert body["source_label"] == "Snapshot"
