import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from httpx2 import ASGITransport, AsyncClient
from sqlalchemy import func, select

from duckets.app import create_app
from duckets.dev.demo import DEMO_TODAY
from duckets.importers import pipeline
from duckets.importers.pipeline import ReadResult
from duckets.importers.snapshot import TEMPLATE_HEADER, SnapshotError, SnapshotFile, template_csv
from duckets.models.household import Account
from duckets.models.portfolio import HoldingSnapshot, ImportRun
from duckets.models.results import EngineRun
from duckets.prices.service import PriceRefresh

LOCAL_URL = "http://127.0.0.1:8423"
REQUEST_HEADER = {"X-Duckets-Request": "1"}
SNAPSHOT = "/api/imports/snapshot"
QUICKEN = "/api/imports/quicken"
LIMIT = 1_048_576


@pytest.fixture
def quicken_client(settings, tmp_path):
    settings = settings.model_copy(update={"quicken_path": tmp_path / "fake.quicken"})
    app = create_app(settings, web_dist=tmp_path / "dist")
    client = TestClient(app, base_url=LOCAL_URL, headers=REQUEST_HEADER)
    yield client
    client.close()
    app.state.engine.dispose()


def _snapshot(account="Joint brokerage", units="120"):
    return f"{TEMPLATE_HEADER}\n{account},VTI,{units},20000,,2026-06-15,,,\n"


def _count(session, model):
    return session.scalar(select(func.count()).select_from(model))


def test_read_quicken_without_path_is_409(api_client):
    response = api_client.post(QUICKEN)
    assert response.status_code == 409
    assert response.json() == {
        "error": {"code": "no_quicken_path", "message": "No Quicken file is set."}
    }


def test_read_quicken_calls_pipeline(quicken_client, tmp_path, monkeypatch):
    def fake_read(settings, factory):
        assert settings.quicken_path == tmp_path / "fake.quicken"
        assert factory is quicken_client.app.state.session_factory
        return ReadResult(7, 8, 2, "Read Quicken: 12345678 added; 2 differences.", True)

    monkeypatch.setattr("duckets.api.imports.read_quicken_now", fake_read)
    response = quicken_client.post(QUICKEN)
    assert response.status_code == 200
    assert response.json() == {
        "ok": True,
        "message": "Read Quicken: …5678 added; 2 differences.",
        "differences": 2,
        "import_run_id": 7,
    }


def test_concurrent_read_refused(quicken_client):
    with ThreadPoolExecutor() as executor, pipeline.READ_LOCK:
        response = executor.submit(quicken_client.post, QUICKEN).result(timeout=3)
    assert response.status_code == 200
    assert response.json() == {
        "ok": False,
        "message": "A Quicken read is already running.",
        "differences": 0,
        "import_run_id": None,
    }


def test_read_lock_released_after_error(quicken_client, tmp_path, monkeypatch):
    def fail(path):
        assert path == tmp_path / "fake.quicken"
        assert pipeline.READ_LOCK.locked()
        raise RuntimeError("Synthetic read failure")

    monkeypatch.setattr(pipeline, "_read_bundle", fail)
    app = quicken_client.app
    with pytest.raises(RuntimeError, match="Synthetic read failure"):
        pipeline.read_quicken_now(app.state.settings, app.state.session_factory)
    assert not pipeline.READ_LOCK.locked()


def test_refresh_prices_counts(api_client, monkeypatch):
    monkeypatch.setattr(
        "duckets.api.imports.refresh_prices_now",
        lambda settings, factory: PriceRefresh(3, ["ABC", "XYZ"], False),
    )
    response = api_client.post("/api/prices/refresh")
    assert response.status_code == 200
    assert response.json() == {"fetched": 3, "failed": 2, "skipped_disabled": False}


def test_snapshot_preview_saves_nothing(api_client, api_db, demo_ids):
    before = (_count(api_db, HoldingSnapshot), _count(api_db, ImportRun))
    api_db.rollback()
    response = api_client.post(SNAPSHOT, content=_snapshot().encode("utf-8-sig"))
    assert response.status_code == 200
    assert response.json() == {
        "accounts": [{"name": "Joint brokerage", "state": "existing"}],
        "added": 0,
        "changed": 1,
    }
    assert (_count(api_db, HoldingSnapshot), _count(api_db, ImportRun)) == before


def test_snapshot_preview_masks_name(api_client, demo_ids):
    response = api_client.post(SNAPSHOT, content=_snapshot(account="Fund 65432109"))
    assert response.status_code == 200
    assert response.json() == {
        "accounts": [{"name": "Fund …2109", "state": "new"}],
        "added": 1,
        "changed": 0,
    }


def test_snapshot_commit(api_client, api_db, demo_ids):
    filename = "sample-holdings.csv"
    engine_runs = _count(api_db, EngineRun)
    api_db.rollback()
    response = api_client.post(
        SNAPSHOT,
        params={"commit": "true"},
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        content=_snapshot(),
    )
    assert response.status_code == 200
    run_id = response.json()["import_run_id"]
    assert response.json() == {"import_run_id": run_id, "added": 0, "changed": 1}
    assert filename not in response.text
    assert filename not in api_client.get("/api/imports").text
    assert api_db.get(ImportRun, run_id).file_label == "Uploaded snapshot"
    position = api_db.scalars(
        select(HoldingSnapshot).where(
            HoldingSnapshot.account_id == demo_ids.joint_brokerage,
            HoldingSnapshot.origin == "snapshot",
            HoldingSnapshot.security_id.is_not(None),
        )
    ).one()
    assert position.quantity == Decimal(120)
    assert _count(api_db, EngineRun) == engine_runs


def test_snapshot_errors_list_lines(api_client, api_db, demo_ids):
    response = api_client.post(SNAPSHOT, params={"commit": "true"}, content=_snapshot(units="ten"))
    assert response.status_code == 422
    assert response.json() == {
        "error": {
            "code": "invalid_snapshot",
            "message": "The snapshot has problems.",
            "lines": [{"line": 2, "message": "units is not a plain decimal"}],
        }
    }
    assert _count(api_db, ImportRun) == 0


def test_snapshot_line_messages_mask_numbers(api_client, monkeypatch):
    monkeypatch.setattr(
        "duckets.api.imports.parse_snapshot",
        lambda _text: (SnapshotFile(()), [SnapshotError(2, "Problem with Fund 87654321")]),
    )
    response = api_client.post(SNAPSHOT, content=_snapshot())
    assert response.status_code == 422
    assert response.json()["error"]["lines"] == [{"line": 2, "message": "Problem with Fund …4321"}]


@pytest.mark.parametrize("commit", ["true", "false"])
def test_snapshot_refused_is_409_masked(api_client, api_db, demo_ids, commit):
    account = api_db.get(Account, demo_ids.checking)
    account.imported_name = "Checking 123456789"
    account.tracking_mode = "transactions"
    api_db.commit()
    response = api_client.post(
        SNAPSHOT, params={"commit": commit}, content=_snapshot(account=account.imported_name)
    )
    assert response.status_code == 409
    assert response.json() == {
        "error": {
            "code": "snapshot_refused",
            "message": "Checking …6789 is fed by Quicken; snapshots are for accounts Quicken "
            "doesn't hold",
        }
    }
    assert _count(api_db, ImportRun) == 0


def test_snapshot_too_large(api_app, api_client):
    async def content():
        yield b"#" * LIMIT
        yield b"\n"
        pytest.fail("The upload was read past the size limit")

    async def upload():
        async with AsyncClient(
            transport=ASGITransport(app=api_app), base_url=LOCAL_URL, headers=REQUEST_HEADER
        ) as client:
            return await client.post(SNAPSHOT, content=content())

    response = asyncio.run(upload())
    assert response.status_code == 413
    assert response.json() == {
        "error": {"code": "too_large", "message": "The file is larger than 1 MB."}
    }

    header = f"{TEMPLATE_HEADER}\n#".encode()
    response = api_client.post(SNAPSHOT, content=header + b"x" * (LIMIT - len(header)))
    assert response.status_code == 200
    assert response.json() == {"accounts": [], "added": 0, "changed": 0}


def test_snapshot_not_utf8(api_client):
    response = api_client.post(SNAPSHOT, content=b"\xff")
    assert response.status_code == 422
    assert response.json() == {
        "error": {"code": "invalid", "message": "The file isn't UTF-8 text."}
    }


def test_imports_list(api_client, api_db):
    created = datetime(2026, 6, 15, tzinfo=UTC)
    api_db.add_all(
        ImportRun(
            id=id_,
            source="snapshot",
            started_at=created,
            finished_at=created,
            file_label="Fund 76543210.csv",
            status="ok",
            summary="Not public",
        )
        for id_ in range(1, 53)
    )
    api_db.commit()

    response = api_client.get("/api/imports")
    assert response.status_code == 200
    rows = response.json()["imports"]
    assert [row["id"] for row in rows] == list(range(52, 2, -1))
    assert rows[0] == {
        "id": 52,
        "source": "snapshot",
        "started_at": created.isoformat(),
        "finished_at": created.isoformat(),
        "file_label": "Fund …3210.csv",
        "added": 0,
        "changed": 0,
        "removed": 0,
        "status": "ok",
    }
    assert "Not public" not in response.text


def test_snapshot_template(api_client):
    response = api_client.get("/api/snapshot-template")
    assert response.status_code == 200
    assert response.text == template_csv()
    assert response.headers["content-type"].startswith("text/csv")


def test_price_status_route(api_client, demo_ids, monkeypatch):
    days = iter((DEMO_TODAY, date(2026, 6, 22)))
    monkeypatch.setattr("duckets.api.imports.today", lambda settings: next(days), raising=False)
    expected = {
        "enabled": False,
        "last_refreshed": None,
        "securities": 4,
        "current": 4,
        "not_current": [],
    }
    current = api_client.get("/api/prices/status")
    assert current.status_code == 200
    assert current.json() == expected

    stale = api_client.get("/api/prices/status")
    assert stale.status_code == 200
    assert stale.json() == expected | {
        "current": 0,
        "not_current": ["ABC", "ACME", "FUND", "VTI"],
    }


def test_get_import(api_client, api_db, tmp_path):
    from tests.quicken.test_importer import _import

    run = _import(api_db, tmp_path)
    api_db.commit()
    body = api_client.get(f"/api/imports/{run.id}").json()
    listed = api_client.get("/api/imports").json()["imports"][0]
    assert body.keys() == listed.keys() | {"summary", "undoable", "edited_lost"}
    assert body.pop("summary")["activities"]["added"] == 7
    assert body.pop("undoable") is True
    assert body.pop("edited_lost") == 0
    assert body == listed


def test_get_import_missing_is_404(api_client):
    response = api_client.get("/api/imports/9999")
    assert response.status_code == 404
    assert response.json() == {"error": {"code": "not_found", "message": "Import not found."}}


def test_undo_route(api_client, api_db, tmp_path):
    from tests.quicken.test_importer import _import

    run = _import(api_db, tmp_path)
    api_db.commit()
    response = api_client.post(f"/api/imports/{run.id}/undo")
    assert response.status_code == 200
    body = response.json()
    assert body.keys() == {"ok", "message", "engine_run_id", "import_run_id"}
    assert body["ok"] and body["engine_run_id"] is not None and body["import_run_id"] == run.id
    detail = api_client.get(f"/api/imports/{run.id}").json()
    assert detail["status"] == "undone" and detail["undoable"] is False


def test_undo_route_blocked_is_409(api_client, api_db, tmp_path):
    from dataclasses import replace

    from tests.quicken.test_importer import _BUNDLE, _import

    first = _import(api_db, tmp_path / "first")
    second = _import(
        api_db,
        tmp_path / "second",
        replace(_BUNDLE, quotes=(replace(_BUNDLE.quotes[0], close=20), *_BUNDLE.quotes[1:])),
    )
    api_db.commit()
    assert api_client.get(f"/api/imports/{first.id}").json()["undoable"] is False
    response = api_client.post(f"/api/imports/{first.id}/undo")
    assert response.status_code == 409
    assert response.json() == {
        "error": {
            "code": "undo_blocked",
            "later_run_id": second.id,
            "message": f"Import {second.id} changed the same records; undo it first.",
        }
    }


def test_undo_route_not_undoable_is_409(api_client, api_db):
    run = ImportRun(source="snapshot", started_at=datetime(2026, 6, 15, tzinfo=UTC), status="ok")
    api_db.add(run)
    api_db.commit()
    response = api_client.post(f"/api/imports/{run.id}/undo")
    assert response.status_code == 409
    assert response.json() == {
        "error": {"code": "not_undoable", "message": "This import can't be undone."}
    }


def test_undo_route_conflicts_is_409(api_client, api_db, tmp_path):
    from decimal import Decimal

    from sqlalchemy import select

    from duckets.models.household import Account, AccountOwner, Household, Person
    from tests.quicken.test_importer import _by_ref, _import

    run = _import(api_db, tmp_path)
    household = api_db.scalars(select(Household)).one()
    person = Person(household_id=household.id, name="Test Owner", birth_date=date(1970, 1, 1))
    api_db.add(
        AccountOwner(account=_by_ref(api_db, Account)["acct"], person=person, share=Decimal(1))
    )
    api_db.commit()
    route = f"/api/imports/{run.id}"
    assert api_client.get(route).json()["undoable"] is False
    response = api_client.post(f"{route}/undo")
    assert response.status_code == 409
    assert response.json() == {
        "error": {
            "code": "undo_conflicts",
            "message": "Records changed since this import, so it can't be undone.",
        }
    }


def test_undo_failure_changes_nothing(api_client, api_db, tmp_path, caplog):
    from tests.importers.test_resolve_commit_undo import _dump
    from tests.quicken.test_importer import _import

    run = _import(api_db, tmp_path)
    api_db.commit()
    conn = api_db.connection()
    conn.exec_driver_sql(
        "CREATE TRIGGER test_fail_undo BEFORE DELETE ON account "
        "BEGIN SELECT RAISE(ABORT, 'Synthetic private marker'); END"
    )
    before = _dump(api_db)
    api_db.commit()
    response = api_client.post(f"/api/imports/{run.id}/undo")
    assert response.status_code == 500
    assert response.json() == {
        "error": {"code": "undo_failed", "message": "The undo failed; nothing was changed."}
    }
    assert "Synthetic private marker" not in caplog.text
    assert "IntegrityError" in caplog.text
    api_db.rollback()
    assert _dump(api_db) == before


def test_get_import_counts_edited_lost(api_client, api_db, tmp_path):
    from duckets.models.portfolio import Activity
    from tests.quicken.test_importer import _by_ref, _import

    run = _import(api_db, tmp_path)
    row_id = _by_ref(api_db, Activity)["div"].id
    run_id = run.id
    api_db.commit()
    assert (
        api_client.patch(f"/api/transactions/{row_id}", json={"memo": "Local note"}).status_code
        == 200
    )
    url = f"/api/imports/{run_id}"
    assert api_client.get(url).json()["edited_lost"] == 1
    assert api_client.post(f"{url}/undo").status_code == 200
    assert api_client.get(url).json()["edited_lost"] == 0


def test_get_import_out_of_range_is_404(api_client):
    response = api_client.get("/api/imports/9223372036854775808")
    assert response.status_code == 404
    assert response.json() == {"error": {"code": "not_found", "message": "Import not found."}}


def test_undo_out_of_range_is_404(api_client):
    response = api_client.post("/api/imports/9223372036854775808/undo")
    assert response.status_code == 404
    assert response.json() == {"error": {"code": "not_found", "message": "Import not found."}}
