import json
from dataclasses import replace
from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy import func, select

from duckets.engine.errors import EngineError
from duckets.importers.pipeline import READ_LOCK
from duckets.models.portfolio import Activity, ImportRun, SourceTransaction
from duckets.models.results import AccountValuation, EngineRun
from duckets.portfolio.runner import run_engine
from tests.quicken.synth import STxn
from tests.quicken.test_importer import _BUNDLE, _by_ref, _import

_EXCEPTIONS = "/api/import-exceptions"
_TODAY = date(2025, 1, 10)
_BUY = _BUNDLE.transactions[0]
_TRADES = replace(
    _BUNDLE,
    transactions=(STxn("funding", "acct", 1, _BUY.day, 200), _BUY),
    positions=_BUNDLE.positions[:1],
    lots=(),
    lot_assignments=(),
)


@pytest.fixture
def bought(api_db, tmp_path):
    run = _import(api_db, tmp_path / "first", _TRADES)
    assert run.status == "ok"
    row = _by_ref(api_db, Activity)["buy"]
    result = row.id, row.account_id, run.id
    api_db.commit()
    return result


def _url(activity_id):
    return f"/api/transactions/{activity_id}"


def _patch_buy(api_client, bought, **data):
    return api_client.patch(_url(bought[0]), json=data)


def test_patch_masks_returned_names(api_client, bought):
    response = _patch_buy(api_client, bought, payee="Test Market 12345678", memo="Note 98765432")
    assert response.status_code == 200
    row = response.json()["transaction"]
    assert row["payee"] == "Test Market …5678"
    assert row["memo"] == "Note …5432"
    assert row["edited_fields"] == ["memo", "payee"]


def test_revert_returns_source_values_and_reruns_engine(api_client, bought):
    edited = _patch_buy(api_client, bought, amount="120").json()
    response = api_client.post(f"{_url(bought[0])}/revert")
    assert response.status_code == 200
    body = response.json()
    assert Decimal(body["transaction"]["amount"]) == Decimal(100)
    assert body["transaction"]["edited_fields"] == []
    assert body["engine_run_id"] > edited["engine_run_id"]


def _valuation(api_db, engine_run_id, account_id):
    return api_db.scalars(
        select(AccountValuation)
        .filter_by(engine_run_id=engine_run_id, account_id=account_id)
        .order_by(AccountValuation.date.desc())
    ).first()


def test_edit_reruns_the_engine(api_client, api_db, api_app, bought, monkeypatch):
    monkeypatch.setattr("duckets.importers.pipeline._today", lambda _: _TODAY)
    _, account_id, run_id = bought
    before = run_engine(
        api_db, _TODAY, api_app.state.settings.timezone, api_db.get(ImportRun, run_id)
    )
    before_id = before.id
    cash_before = _valuation(api_db, before_id, account_id).cash
    api_db.commit()
    response = _patch_buy(api_client, bought, amount="120")
    assert response.status_code == 200
    after_id = response.json()["engine_run_id"]
    assert after_id > before_id
    assert _valuation(api_db, after_id, account_id).cash == cash_before - Decimal(20)


def test_delete_reruns_the_engine(api_client, api_db, api_app, bought, monkeypatch):
    monkeypatch.setattr("duckets.importers.pipeline._today", lambda _: _TODAY)
    activity_id, account_id, run_id = bought
    before = run_engine(
        api_db, _TODAY, api_app.state.settings.timezone, api_db.get(ImportRun, run_id)
    )
    before_id = before.id
    cash_before = _valuation(api_db, before_id, account_id).cash
    api_db.commit()
    response = api_client.delete(_url(activity_id))
    assert response.status_code == 200
    after_id = response.json()["engine_run_id"]
    assert after_id > before_id
    assert _valuation(api_db, after_id, account_id).cash == cash_before + Decimal(100)


@pytest.mark.parametrize(
    ("body", "code"),
    [
        ({"amount": 30}, "invalid"),
        ({"date": "never"}, "invalid"),
        ({"activity_type": "bogus"}, "invalid"),
        ({"security_id": 99999}, "invalid_reference"),
        ({"security_id": 2**63}, "invalid_reference"),
        ({"account_id": 99999}, "unknown_field"),
        ({"lines": [{"category_id": 1, "amount": 30, "is_transfer": False}]}, "invalid"),
    ],
)
def test_failed_edit_runs_no_engine(api_client, api_db, bought, body, code):
    response = _patch_buy(api_client, bought, payee="Never Saved", **body)
    assert response.status_code == 422
    error = response.json()["error"]
    assert error["code"] == code
    if code == "unknown_field":
        assert "account_id" in error["message"]
    assert "Never Saved" not in response.text
    assert api_db.scalar(select(func.count()).select_from(EngineRun)) == 0
    assert api_db.get(Activity, bought[0]).payee is None


@pytest.mark.parametrize(
    ("method", "path", "body", "message"),
    [
        ("PATCH", "/api/transactions/99999", {"amount": "30"}, "Transaction not found."),
        ("PATCH", f"/api/transactions/{2**63}", {"amount": "30"}, "Transaction not found."),
        ("POST", "/api/transactions/99999/revert", None, "Transaction not found."),
        ("DELETE", "/api/transactions/99999", None, "Transaction not found."),
        ("POST", f"{_EXCEPTIONS}/99999", {"answer": "import"}, "Import exception not found."),
        ("POST", "/api/accounts/99999/ignored/clear", None, "Account not found."),
    ],
)
def test_missing_routes_are_404(api_client, method, path, body, message):
    response = api_client.request(method, path, json=body)
    assert response.status_code == 404
    assert response.json() == {"error": {"code": "not_found", "message": message}}


@pytest.mark.parametrize(
    ("method", "suffix", "data"),
    [
        ("PATCH", "", {"memo": "Not saved"}),
        ("POST", "/revert", None),
        ("DELETE", "", None),
    ],
)
def test_transaction_routes_respect_read_lock(api_client, bought, method, suffix, data):
    with READ_LOCK:
        response = api_client.request(method, _url(bought[0]) + suffix, json=data)
    assert response.status_code == 409
    assert response.json() == {
        "error": {"code": "import_running", "message": "Duckets is busy; try again in a moment."}
    }


def test_manual_transaction_cannot_revert(api_client, api_db, bought):
    row = Activity(account_id=bought[1], date=_TODAY, activity_type="deposit", source="manual")
    api_db.add(row)
    api_db.flush()
    activity_id = row.id
    api_db.commit()
    response = api_client.post(f"{_url(activity_id)}/revert")
    assert (response.status_code, response.json()["error"]["code"]) == (409, "no_source_record")


def test_revert_with_missing_source_security(api_client, api_db, bought):
    record = _by_ref(api_db, SourceTransaction)["buy"]
    record.values = json.dumps(json.loads(record.values) | {"security_ref": "missing"})
    api_db.commit()
    response = api_client.post(f"{_url(bought[0])}/revert")
    assert (response.status_code, response.json()["error"]["code"]) == (
        409,
        "source_reference_missing",
    )
    assert api_db.scalar(select(func.count()).select_from(EngineRun)) == 0


def test_engine_failure_saves_edit_without_leaking_details(api_client, api_db, bought, monkeypatch):
    def fail(_facts):
        raise EngineError("Synthetic Market 98765432")

    monkeypatch.setattr("duckets.portfolio.runner.engine.run", fail)
    response = _patch_buy(api_client, bought, amount="120")
    assert response.status_code == 200 and response.json()["engine_run_id"] is None
    assert api_db.get(Activity, bought[0]).amount == Decimal(120)
    assert api_db.scalars(select(EngineRun.summary)).one() == '{"error": "EngineError"}'


def test_exception_routes_list_answer_and_clear(api_client, api_db, tmp_path, bought):
    assert api_client.delete(_url(bought[0])).status_code == 200
    bundle = replace(
        _TRADES,
        transactions=tuple(
            replace(txn, payee="Test Market 12345678") if txn.guid == "buy" else txn
            for txn in _TRADES.transactions
        ),
    )
    assert _import(api_db, tmp_path / "held", bundle).status == "ok"
    api_db.commit()
    response = api_client.get(_EXCEPTIONS)
    assert response.status_code == 200
    (item,) = response.json()
    assert item == {
        "id": item["id"],
        "source": "quicken",
        "account_id": bought[1],
        "date": "2025-01-02",
        "amount": item["amount"],
        "payee": "Test Market …5678",
    }
    assert Decimal(item["amount"]) == Decimal(100)
    url = f"{_EXCEPTIONS}/{item['id']}"
    assert api_client.post(url, json={"answer": "later"}).status_code == 422
    with READ_LOCK:
        busy = api_client.post(url, json={"answer": "ignore"})
    assert (busy.status_code, busy.json()["error"]["code"]) == (409, "import_running")
    response = api_client.post(url, json={"answer": "ignore"})
    assert response.status_code == 200
    body = response.json()
    assert body == {
        "ok": True,
        "message": "Answered 1 import exception.",
        "import_run_id": body["import_run_id"],
        "engine_run_id": body["engine_run_id"],
    }
    assert body["import_run_id"] and body["engine_run_id"]
    assert api_client.get(_EXCEPTIONS).json() == []
    closed = api_client.post(url, json={"answer": "import"})
    assert (closed.status_code, closed.json()["error"]["code"]) == (409, "exception_not_open")
    assert api_client.post(f"/api/accounts/{bought[1]}/ignored/clear").json() == {"cleared": 1}


def test_clear_ignored_busy_is_409(api_client, api_db, tmp_path, bought):
    assert api_client.delete(_url(bought[0])).status_code == 200
    assert _import(api_db, tmp_path / "held", _TRADES).status == "ok"
    record_id = _by_ref(api_db, SourceTransaction)["buy"].id
    api_db.commit()
    response = api_client.post(f"{_EXCEPTIONS}/{record_id}", json={"answer": "ignore"})
    assert response.status_code == 200 and response.json()["ok"]

    with READ_LOCK:
        response = api_client.post(f"/api/accounts/{bought[1]}/ignored/clear")
    assert response.status_code == 409
    assert response.json() == {
        "error": {"code": "import_running", "message": "Duckets is busy; try again in a moment."}
    }
    assert api_db.get(SourceTransaction, record_id).state == "ignored"


def test_answer_saved_when_engine_fails(api_client, api_db, tmp_path, bought, monkeypatch):
    assert api_client.delete(_url(bought[0])).status_code == 200
    assert _import(api_db, tmp_path / "held", _TRADES).status == "ok"
    record = _by_ref(api_db, SourceTransaction)["buy"]
    assert record.state == "held"
    record_id = record.id
    api_db.expire(record)
    api_db.commit()

    def fail(_facts):
        raise EngineError("Synthetic Market 98765432")

    monkeypatch.setattr("duckets.portfolio.runner.engine.run", fail)
    response = api_client.post(f"{_EXCEPTIONS}/{record_id}", json={"answer": "import"})
    assert response.status_code == 200
    body = response.json()
    assert api_db.get(SourceTransaction, record_id).state == "linked"
    assert not body["ok"]
    run = api_db.get(ImportRun, body["import_run_id"])
    assert run.status == "ok"
    engine_run = api_db.get(EngineRun, body["engine_run_id"])
    assert engine_run.status != "ok"
    assert engine_run.summary == '{"error": "EngineError"}'
    assert body["message"] == "Answered 1 import exception; the engine run failed."


def test_patch_out_of_range_is_422(api_client, api_db, bought):
    response = _patch_buy(api_client, bought, amount="100000000000000000001", payee="Not saved")
    assert response.status_code == 422
    assert response.json() == {
        "error": {"code": "invalid", "message": "amount is outside the supported range."}
    }
    assert api_db.scalar(select(func.count()).select_from(EngineRun)) == 0
    row = api_db.get(Activity, bought[0])
    assert (row.amount, row.payee, row.edited_fields) == (Decimal(100), None, "[]")


def test_clear_ignored_runs_no_engine(api_client, api_db, tmp_path, bought):
    assert api_client.delete(_url(bought[0])).status_code == 200
    assert _import(api_db, tmp_path / "held", _TRADES).status == "ok"
    record_id = _by_ref(api_db, SourceTransaction)["buy"].id
    api_db.commit()
    answer = api_client.post(f"{_EXCEPTIONS}/{record_id}", json={"answer": "ignore"})
    assert answer.status_code == 200 and answer.json()["ok"]
    count_runs = select(func.count()).select_from(EngineRun)
    before = api_db.scalar(count_runs)
    api_db.commit()

    url = f"/api/accounts/{bought[1]}/ignored/clear"
    response = api_client.post(url)
    assert response.status_code == 200 and response.json() == {"cleared": 1}
    assert api_db.scalar(count_runs) == before
    api_db.commit()
    assert api_client.post(url).json() == {"cleared": 0}
    assert api_db.scalar(count_runs) == before
    assert api_db.get(SourceTransaction, record_id).state == "deleted"


def test_patch_unexpected_engine_error_hides_text(api_client, api_db, bought, monkeypatch):
    def fail(_facts):
        raise ValueError("Synthetic Market 98765432")

    monkeypatch.setattr("duckets.portfolio.runner.engine.run", fail)
    response = _patch_buy(api_client, bought, amount="120")

    assert response.status_code == 200, response.text
    assert response.json()["engine_run_id"] is None
    assert "Synthetic" not in response.text
    assert api_db.get(Activity, bought[0]).amount == Decimal(120)
    assert api_db.scalars(select(EngineRun.summary)).one() == '{"error": "EngineError"}'
