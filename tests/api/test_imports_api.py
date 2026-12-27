import asyncio
import hashlib
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
from httpx2 import ASGITransport, AsyncClient
from sqlalchemy import func, select, text

from duckets.api import deps
from duckets.app import create_app
from duckets.dev.demo import DEMO_TODAY
from duckets.engine.errors import EngineError
from duckets.households.settings import set_quicken_path
from duckets.importers import pipeline
from duckets.importers.pipeline import ReadResult
from duckets.importers.quicken.importer import _Summary
from duckets.importers.snapshot import TEMPLATE_HEADER, SnapshotError, SnapshotFile, template_csv
from duckets.models.household import Account
from duckets.models.portfolio import HoldingSnapshot, ImportRun
from duckets.models.results import EngineRun
from duckets.portfolio import runner
from duckets.prices.provider import Quote
from duckets.prices.registry import ProviderRegistry
from duckets.prices.service import PriceRefresh
from tests.api.conftest import sign_in_admin
from tests.api.test_admin_api import _HeldLock
from tests.importers.test_pipeline import FAILURE_WORDS
from tests.quicken.synth import SAccount, SynthQuicken, build_quicken

REQUEST_HEADER = {"X-Duckets-Request": "1"}
SNAPSHOT = "/imports/snapshot"
QUICKEN = "/imports/quicken"
UPLOAD_LIMIT = 10_485_760


@pytest.fixture
def quicken_client(settings, tmp_path):
    app = create_app(settings, web_dist=tmp_path / "dist")
    client, admin_id = sign_in_admin(app)
    household_id = app.state.households.create("Quicken household")
    household = app.state.households.open(household_id)
    with household.writing(), household.factory() as session:
        set_quicken_path(session, tmp_path / "fake.quicken")
        session.commit()
    client.household = household
    client.hh = f"/api/households/{household_id}"
    yield client
    client.close()
    app.state.households.close()
    app.state.directory.close()


def _snapshot(account="Joint brokerage", units="120"):
    return f"{TEMPLATE_HEADER}\n{account},VTI,{units},20000,,2026-06-15,,,\n"


def _count(session, model):
    return session.scalar(select(func.count()).select_from(model))


def test_read_quicken_without_path_is_409(api_client, hh):
    response = api_client.post(f"{hh}{QUICKEN}")
    assert response.status_code == 409
    assert response.json() == {
        "error": {"code": "no_quicken_path", "message": "No Quicken file is set."}
    }


def test_read_quicken_calls_pipeline(quicken_client, tmp_path, monkeypatch):
    def fake_read(household, settings, *, record):
        assert callable(record)
        assert household.factory is quicken_client.household.factory
        assert settings is quicken_client.app.state.settings
        return ReadResult(7, 8, 2, "Read Quicken: 12345678 added; 2 differences.", True)

    monkeypatch.setattr("duckets.api.imports.read_quicken_now", fake_read)
    response = quicken_client.post(f"{quicken_client.hh}{QUICKEN}")
    assert response.status_code == 200
    assert response.json() == {
        "ok": True,
        "message": "Read Quicken: …5678 added; 2 differences.",
        "differences": 2,
        "import_run_id": 7,
        "reason": None,
    }


def test_concurrent_read_refused(quicken_client):
    with ThreadPoolExecutor() as executor, quicken_client.household.writing():
        response = executor.submit(quicken_client.post, f"{quicken_client.hh}{QUICKEN}").result(
            timeout=3
        )
    assert response.status_code == 200
    assert response.json() == {
        "ok": False,
        "message": "The household is busy. Try again.",
        "differences": 0,
        "import_run_id": None,
        "reason": "busy",
    }
    assert quicken_client.get(f"{quicken_client.hh}/imports").json() == {"imports": []}


def _use_quicken_file(quicken_client, path):
    with quicken_client.household.writing(), quicken_client.household.factory() as session:
        set_quicken_path(session, path)
        session.commit()


def test_quicken_read_gives_a_reason(quicken_client, tmp_path, monkeypatch):
    def boom(_facts):
        raise EngineError("Synthetic private failure")

    hh = quicken_client.hh
    _use_quicken_file(quicken_client, tmp_path / "Zanzibar Quokka" / "Absent.quicken")
    failed = quicken_client.post(f"{hh}{QUICKEN}")
    assert failed.status_code == 200
    assert failed.json() == {
        "ok": False,
        "message": FAILURE_WORDS["file_missing"],
        "differences": 0,
        "import_run_id": failed.json()["import_run_id"],
        "reason": "file_missing",
    }
    listed = quicken_client.get(f"{hh}/imports")
    (row,) = listed.json()["imports"]
    assert row["id"] == failed.json()["import_run_id"]
    assert (row["status"], row["reason"], row["message"]) == (
        "failed",
        "file_missing",
        FAILURE_WORDS["file_missing"],
    )
    for private in ("Zanzibar", "Quokka", "Absent", str(tmp_path)):
        assert private not in failed.text + listed.text

    bundle = build_quicken(tmp_path, SynthQuicken(accounts=(SAccount("cash", "Example cash"),)))
    _use_quicken_file(quicken_client, bundle)
    worked = quicken_client.post(f"{hh}{QUICKEN}").json()
    assert (worked["ok"], worked["reason"]) == (True, None)

    monkeypatch.setattr(runner.engine, "run", boom)
    saved = quicken_client.post(f"{hh}{QUICKEN}").json()
    assert (saved["ok"], saved["reason"]) == (False, "not_recalculated")
    assert saved["message"].endswith("; the figures couldn't be worked out.")
    # It did change the records, so Past imports shows it as one that worked.
    newest = quicken_client.get(f"{hh}/imports").json()["imports"][0]
    assert (newest["id"], newest["status"]) == (saved["import_run_id"], "ok")
    assert (newest["reason"], newest["message"]) == (None, None)


def _sync_log(client):
    """Every column but the id and time, oldest first."""
    with client.household.factory() as session:
        rows = session.execute(text("SELECT * FROM security_event ORDER BY id")).mappings()
        return [{key: row[key] for key in row if key not in {"id", "at"}} for row in rows]


def _started_by(client):
    [user_id] = [person["id"] for person in client.get("/api/admin/users").json()["users"]]
    [session] = client.app.state.sessions.list(user_id)
    return {
        "actor_kind": "user",
        "actor_id": user_id,
        "actor_name": "Admin",
        "session_id": session.id,
        "device": "API test browser",
        "action": "quicken_sync_started",
        "subject_id": None,
        "subject_name": None,
        "detail": None,
    }


def test_every_quicken_sync_is_logged_with_who_started_it(quicken_client, tmp_path):
    before = _sync_log(quicken_client)
    private = tmp_path / "Zanzibar Quokka" / "Absent.quicken"
    _use_quicken_file(quicken_client, private)
    started = _started_by(quicken_client)

    failed = quicken_client.post(f"{quicken_client.hh}{QUICKEN}").json()
    assert (failed["ok"], failed["reason"]) == (False, "file_missing")
    assert _sync_log(quicken_client) == [*before, started]

    bundle = build_quicken(tmp_path, SynthQuicken(accounts=(SAccount("cash", "Example cash"),)))
    _use_quicken_file(quicken_client, bundle)
    assert quicken_client.post(f"{quicken_client.hh}{QUICKEN}").json()["ok"] is True
    assert _sync_log(quicken_client) == [*before, started, started]
    logged = str(_sync_log(quicken_client))
    for word in ("Zanzibar", "Quokka", "Absent", "Example cash", bundle.name, str(tmp_path)):
        assert word not in logged


def test_a_sync_that_never_starts_is_not_logged(quicken_client):
    before = _sync_log(quicken_client)
    with ThreadPoolExecutor() as executor, quicken_client.household.writing():
        busy = executor.submit(quicken_client.post, f"{quicken_client.hh}{QUICKEN}").result(
            timeout=3
        )
    assert busy.json()["reason"] == "busy"

    _use_quicken_file(quicken_client, None)
    assert quicken_client.post(f"{quicken_client.hh}{QUICKEN}").status_code == 409

    assert _sync_log(quicken_client) == before


def test_a_sync_that_cannot_be_logged_reads_nothing(quicken_client, monkeypatch, caplog):
    def unexpected(_bundle):
        raise AssertionError("the Quicken file was opened")

    monkeypatch.setattr(pipeline, "_read_bundle", unexpected)
    with quicken_client.household.factory() as session:
        session.execute(
            text(
                "CREATE TRIGGER refuse_rows BEFORE INSERT ON security_event "
                "BEGIN SELECT RAISE(ABORT, 'Zanzibar'); END"
            )
        )
        session.commit()

    response = quicken_client.post(f"{quicken_client.hh}{QUICKEN}")

    assert response.status_code == 200
    assert response.json() == {
        "ok": False,
        "message": FAILURE_WORDS["not_saved"],
        "differences": 0,
        "import_run_id": None,
        "reason": "not_saved",
    }
    assert "Quicken sync not logged: IntegrityError" in caplog.messages
    assert "Zanzibar" not in caplog.text
    assert quicken_client.get(f"{quicken_client.hh}/imports").json() == {"imports": []}
    assert not quicken_client.household.write_lock.locked()


def test_a_sync_is_checked_again_before_its_row_and_the_file(
    api_app, client_as, household_id, hh, tmp_path, monkeypatch
):
    editor = client_as("editor")
    household = api_app.state.households.open(household_id)
    with household.writing(), household.factory() as session:
        set_quicken_path(session, tmp_path / "absent.quicken")
        session.commit()
    opened = []
    read_bundle = pipeline._read_bundle

    def open_bundle(bundle):
        opened.append(bundle)
        return read_bundle(bundle)

    class DemotingLock:
        """The writer, reached just after the person stopped being an Editor."""

        def __init__(self):
            self._lock = threading.Lock()

        def acquire(self, *args, **kwargs):
            with household.factory() as session:
                session.execute(
                    text("UPDATE membership SET role = 'viewer' WHERE user_id = :user_id"),
                    {"user_id": editor.user_id},
                )
                session.commit()
            return self._lock.acquire(*args, **kwargs)

        def release(self):
            self._lock.release()

    monkeypatch.setattr(pipeline, "_read_bundle", open_bundle)
    monkeypatch.setattr(household, "write_lock", DemotingLock())

    refused = editor.post(f"{hh}{QUICKEN}")

    assert refused.status_code == 403
    assert refused.json()["error"]["code"] == "not_allowed"
    assert opened == []
    with household.factory() as session:
        assert session.scalar(text("SELECT COUNT(*) FROM security_event")) == 0
        assert _count(session, ImportRun) == 0
    with household.writing(timeout=0):
        pass


def test_read_lock_released_after_error(quicken_client, tmp_path, monkeypatch):
    def fail(path):
        assert path == tmp_path / "fake.quicken"
        assert quicken_client.household.write_lock.locked()
        raise RuntimeError("Synthetic read failure")

    monkeypatch.setattr(pipeline, "_read_bundle", fail)
    app = quicken_client.app
    with pytest.raises(RuntimeError, match="Synthetic read failure"):
        pipeline.read_quicken_now(quicken_client.household, app.state.settings)
    assert not quicken_client.household.write_lock.locked()


def test_refresh_prices_counts(api_client, hh, monkeypatch):
    def refresh(_household, _settings, *, wait):
        assert wait == deps.WRITE_WAIT_SECONDS
        return PriceRefresh(3, ["ABC", "XYZ"], False, asked=5)

    monkeypatch.setattr(
        "duckets.api.imports.refresh_prices_now",
        refresh,
    )
    response = api_client.post(f"{hh}/prices/refresh")
    assert response.status_code == 200
    assert response.json() == {"fetched": 3, "failed": 2, "asked": 5, "skipped_disabled": False}


def test_a_price_refresh_is_checked_again_after_its_wait(
    api_app, client_as, demo_ids, household_id, hh, monkeypatch
):
    fetched = []

    class RecordingProvider:
        id = "synthetic"
        priority = 1

        def supports(self, _symbol):
            return True

        def latest(self, symbol):
            fetched.append(symbol)
            return Quote(symbol, DEMO_TODAY, Decimal(1), self.id)

        def history(self, symbol, _start, _end):
            fetched.append(symbol)
            return []

    monkeypatch.setattr(
        pipeline, "build_registry", lambda _key: ProviderRegistry([RecordingProvider()])
    )
    monkeypatch.setattr(api_app.state.settings, "prices_enabled", True)
    editor = client_as("editor")
    household = api_app.state.households.open(household_id)
    lock = _HeldLock()
    monkeypatch.setattr(household, "write_lock", lock)
    with ThreadPoolExecutor(max_workers=1) as pool:
        try:
            waiting = pool.submit(editor.post, f"{hh}/prices/refresh")
            assert lock.arrived.acquire(timeout=5)
            with household.factory() as session:
                session.execute(
                    text("UPDATE membership SET role = 'viewer' WHERE user_id = :user_id"),
                    {"user_id": editor.user_id},
                )
                session.commit()
        finally:
            lock.release()
        refused = waiting.result(timeout=5)

    assert fetched == []
    assert refused.status_code == 403
    assert refused.json()["error"]["code"] == "not_allowed"
    with household.writing(timeout=0):
        pass


def test_snapshot_preview_saves_nothing(api_client, api_db, demo_ids, hh):
    before = (_count(api_db, HoldingSnapshot), _count(api_db, ImportRun))
    api_db.rollback()
    response = api_client.post(f"{hh}{SNAPSHOT}", content=_snapshot().encode("utf-8-sig"))
    assert response.status_code == 200
    assert response.json() == {
        "accounts": [{"name": "Joint brokerage", "state": "existing"}],
        "added": 0,
        "changed": 1,
        "removed": 0,
    }
    assert (_count(api_db, HoldingSnapshot), _count(api_db, ImportRun)) == before


def test_snapshot_preview_masks_name(api_client, demo_ids, hh):
    response = api_client.post(f"{hh}{SNAPSHOT}", content=_snapshot(account="Fund 65432109"))
    assert response.status_code == 200
    assert response.json() == {
        "accounts": [{"name": "Fund …2109", "state": "new"}],
        "added": 1,
        "changed": 0,
        "removed": 0,
    }


def test_snapshot_commit(api_client, api_db, demo_ids, hh):
    filename = "sample-holdings.csv"
    engine_runs = _count(api_db, EngineRun)
    api_db.rollback()
    response = api_client.post(
        f"{hh}{SNAPSHOT}",
        params={"commit": "true"},
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        content=_snapshot(),
    )
    assert response.status_code == 200
    run_id = response.json()["import_run_id"]
    assert response.json() == {
        "import_run_id": run_id,
        "added": 0,
        "changed": 1,
        "removed": 0,
        "recalculated": True,
    }
    assert filename not in response.text
    assert filename not in api_client.get(f"{hh}/imports").text
    assert api_db.get(ImportRun, run_id).file_label == "Uploaded snapshot"
    position = api_db.scalars(
        select(HoldingSnapshot).where(
            HoldingSnapshot.account_id == demo_ids.joint_brokerage,
            HoldingSnapshot.origin == "snapshot",
            HoldingSnapshot.security_id.is_not(None),
        )
    ).one()
    assert position.quantity == Decimal(120)
    assert _count(api_db, EngineRun) == engine_runs + 1


def test_snapshot_commit_reports_an_engine_failure_and_keeps_the_snapshot(
    api_client, api_db, demo_ids, hh, monkeypatch
):
    from duckets.engine.errors import EngineError

    def boom(_facts):
        raise EngineError("Synthetic private failure")

    monkeypatch.setattr(runner.engine, "run", boom)
    response = api_client.post(f"{hh}{SNAPSHOT}", params={"commit": "true"}, content=_snapshot())

    assert response.status_code == 200
    assert response.json()["recalculated"] is False
    run = api_db.get(ImportRun, response.json()["import_run_id"])
    assert run.status == "ok"
    assert _count(api_db, HoldingSnapshot) > 0
    failed = api_db.scalars(select(EngineRun).order_by(EngineRun.id.desc())).first()
    assert failed.status == "failed"
    assert failed.summary == '{"error": "EngineError"}'


def test_snapshot_errors_list_lines(api_client, api_db, demo_ids, hh):
    response = api_client.post(
        f"{hh}{SNAPSHOT}", params={"commit": "true"}, content=_snapshot(units="ten")
    )
    assert response.status_code == 422
    assert response.json() == {
        "error": {
            "code": "invalid_snapshot",
            "message": "This file has mistakes. Nothing was imported.",
            "lines": [{"line": 2, "message": "Units isn't a plain number."}],
            "total": 1,
        }
    }
    assert _count(api_db, ImportRun) == 0


def test_snapshot_date_mistakes_are_shown_whole(api_client, hh):
    # The words hold a date's pattern, not an example: masking would hide an example's digits.
    text = f"{TEMPLATE_HEADER}\nExample Plan,CASH,1,,,,,,\nExample Plan,CASH,1,,,20260630,,,\n"
    response = api_client.post(f"{hh}{SNAPSHOT}", content=text.encode())
    assert response.status_code == 422
    assert response.json()["error"]["lines"] == [
        {"line": 2, "message": "The date is missing. Write it as YYYY-MM-DD."},
        {
            "line": 3,
            "message": "The date isn't one Duckets can read. Write it as YYYY-MM-DD.",
        },
    ]


def test_snapshot_line_messages_mask_numbers(api_client, hh, monkeypatch):
    errors = [SnapshotError(2, "Problem with Fund 87654321")]
    monkeypatch.setattr(
        "duckets.api.imports.parse_snapshot_capped",
        lambda _text, _limit: (SnapshotFile(()), errors, len(errors)),
    )
    response = api_client.post(f"{hh}{SNAPSHOT}", content=_snapshot())
    assert response.status_code == 422
    assert response.json()["error"]["lines"] == [{"line": 2, "message": "Problem with Fund …4321"}]
    assert response.json()["error"]["total"] == 1


def test_snapshot_errors_are_capped(api_client, hh, monkeypatch):
    errors = [SnapshotError(line, f"Problem {line}") for line in range(1, 102)]
    limits = []

    def capped(_text, limit):
        limits.append(limit)
        return SnapshotFile(()), errors[:limit], len(errors)

    monkeypatch.setattr("duckets.api.imports.parse_snapshot_capped", capped)

    response = api_client.post(f"{hh}{SNAPSHOT}", content=_snapshot())

    assert response.status_code == 422
    payload = response.json()["error"]
    assert len(payload["lines"]) == 100
    assert payload["lines"][0] == {"line": 1, "message": "Problem 1"}
    assert payload["lines"][-1] == {"line": 100, "message": "Problem 100"}
    assert payload["total"] == 101
    assert limits == [100]


@pytest.mark.parametrize("commit", ["true", "false"])
def test_snapshot_refused_is_409_masked(api_client, api_db, demo_ids, commit, hh):
    account = api_db.get(Account, demo_ids.checking)
    account.imported_name = "Checking 123456789"
    account.tracking_mode = "transactions"
    api_db.commit()
    response = api_client.post(
        f"{hh}{SNAPSHOT}",
        params={"commit": commit},
        content=_snapshot(account=account.imported_name),
    )
    assert response.status_code == 409
    assert response.json() == {
        "error": {
            "code": "snapshot_refused",
            "message": "Checking …6789 comes from Quicken. "
            "A file can only bring in accounts Quicken doesn't have.",
        }
    }
    assert _count(api_db, ImportRun) == 0


def test_snapshot_too_large(api_app, api_client, hh):
    async def content():
        yield b"#" * UPLOAD_LIMIT
        yield b"\n"
        pytest.fail("The upload was read past the size limit")

    async def upload():
        cookie = api_client.cookies.get("duckets_session")
        async with AsyncClient(
            transport=ASGITransport(app=api_app),
            base_url="https://localhost",
            headers={**REQUEST_HEADER, "Cookie": f"duckets_session={cookie}"},
        ) as client:
            return await client.post(f"{hh}{SNAPSHOT}", content=content())

    response = asyncio.run(upload())
    assert response.status_code == 413
    assert response.json() == {
        "error": {
            "code": "body_too_large",
            "message": "The request body is larger than 10 MB.",
        }
    }

    assert response.headers["connection"] == "close"


def test_snapshot_nine_mb_allowed(api_client, hh):
    header = f"{TEMPLATE_HEADER}\n#".encode()
    response = api_client.post(
        f"{hh}{SNAPSHOT}",
        content=header + b"x" * (9 * 1_048_576 - len(header)),
    )
    assert response.status_code == 200
    assert response.json() == {"accounts": [], "added": 0, "changed": 0, "removed": 0}


def test_snapshot_unauthenticated_uses_default_limit(anon_client, hh):
    response = anon_client.post(
        f"{hh}{SNAPSHOT}",
        content=b"x" * (1_048_576 + 1),
    )

    assert response.status_code == 413
    assert response.json()["error"] == {
        "code": "body_too_large",
        "message": "The request body is larger than 1 MB.",
    }
    assert response.headers["connection"] == "close"


def test_snapshot_early_limit_session_lookup_is_read_only(api_app, api_client, hh):
    token = api_client.cookies.get("duckets_session")
    token_hash = hashlib.sha256(token.encode()).hexdigest()
    old_last_used = (datetime.now(UTC) - timedelta(minutes=2)).isoformat(timespec="microseconds")
    with api_app.state.directory.transaction() as connection:
        connection.exec_driver_sql(
            "UPDATE session SET last_used_at = ? WHERE token_hash = ?",
            (old_last_used, token_hash),
        )

    response = api_client.post(
        f"{hh}{SNAPSHOT}",
        content=b"x" * (UPLOAD_LIMIT + 1),
    )
    with api_app.state.directory.read() as connection:
        last_used = connection.exec_driver_sql(
            "SELECT last_used_at FROM session WHERE token_hash = ?",
            (token_hash,),
        ).scalar_one()

    assert response.status_code == 413
    assert response.json()["error"]["code"] == "body_too_large"
    assert last_used == old_last_used


def test_snapshot_not_utf8(api_client, hh):
    response = api_client.post(f"{hh}{SNAPSHOT}", content=b"\xff")
    assert response.status_code == 422
    assert response.json() == {
        "error": {
            "code": "invalid",
            "message": "Duckets can't read this file. Save it as CSV (UTF-8).",
        }
    }


def test_imports_list(api_client, api_db, hh):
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

    response = api_client.get(f"{hh}/imports")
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
        "warnings": [],
        "lots_skipped": 0,
        "lot_assignments_dropped": 0,
        "reason": None,
        "message": None,
    }
    assert "Not public" not in response.text


@pytest.mark.parametrize(
    ("summary", "reason"),
    [
        *((json.dumps({"error": code}), code) for code in FAILURE_WORDS),
        (json.dumps({"error": FAILURE_WORDS["currency"]}), "currency"),
        ('{"error": "ZanzibarError"}', "not_saved"),
        ('{"error": "/Zanzibar/Example.quicken"}', "not_saved"),
        ('{"error": "busy"}', "not_saved"),
        ('{"error": ["locked"]}', "not_saved"),
        ('{"error": {"locked": "Zanzibar"}}', "not_saved"),
        ('{"error": null}', "not_saved"),
        ("{}", "not_saved"),
        ('["locked"]', "not_saved"),
        ('"locked"', "not_saved"),
        ("not json, Zanzibar", "not_saved"),
        ("[" * 100_000, "not_saved"),
        ('{"error": ' + "9" * 5000 + "}", "not_saved"),
        # Python reads these three words, but they aren't JSON.
        ('{"error": "locked", "extra": NaN}', "not_saved"),
        ('{"error": "locked", "extra": Infinity}', "not_saved"),
        ('{"error": "locked", "extra": -Infinity}', "not_saved"),
        (None, "not_saved"),
    ],
)
def test_past_imports_give_a_reason(api_client, api_db, hh, summary, reason):
    created = datetime(2026, 6, 15, tzinfo=UTC)
    api_db.add_all(
        ImportRun(source="quicken", started_at=created, status=status, summary=summary)
        for status in ("ok", "running", "failed")
    )
    api_db.commit()

    response = api_client.get(f"{hh}/imports")

    assert response.status_code == 200
    assert {
        row["status"]: (row["reason"], row["message"]) for row in response.json()["imports"]
    } == {
        "ok": (None, None),
        "running": (None, None),
        "failed": (reason, FAILURE_WORDS[reason]),
    }
    assert "Zanzibar" not in response.text


def test_imports_list_shows_quicken_warnings(api_client, api_db, hh):
    created = datetime(2026, 6, 15, tzinfo=UTC)
    summary = _Summary(
        warnings=[
            "transactions without a date skipped (12345)",
            "Lot had no date skipped (1)",
        ],
        lot_assignments_dropped=2,
    )
    summary.lots.skipped = 3
    api_db.add(
        ImportRun(
            source="quicken",
            started_at=created,
            finished_at=created,
            file_label="Quicken file",
            status="ok",
            summary=json.dumps(asdict(summary)),
        )
    )
    api_db.commit()

    response = api_client.get(f"{hh}/imports")

    assert response.status_code == 200
    row = response.json()["imports"][0]
    assert row["warnings"] == [
        "transactions without a date skipped (12345)",
        "Lot had no date skipped (1)",
    ]
    assert row["lots_skipped"] == 3
    assert row["lot_assignments_dropped"] == 2
    assert "…2345" not in response.text
    assert '"lots"' not in response.text


def test_imports_list_drops_bad_warnings_one_at_a_time(api_client, api_db, hh):
    created = datetime(2026, 6, 15, tzinfo=UTC)
    summary = json.dumps(
        {
            "warnings": ["first warning (1)", "\ud800", 7, "last warning (1)"],
            "lots": {"skipped": 0},
            "lot_assignments_dropped": 0,
        }
    )
    api_db.add(
        ImportRun(
            source="quicken",
            started_at=created,
            finished_at=created,
            status="ok",
            summary=summary,
        )
    )
    api_db.commit()

    response = api_client.get(f"{hh}/imports")

    assert response.status_code == 200
    assert response.json()["imports"][0]["warnings"] == [
        "first warning (1)",
        "last warning (1)",
    ]


@pytest.mark.parametrize(
    ("source", "status", "summary"),
    [
        ("quicken", "ok", None),
        ("quicken", "ok", "not json"),
        ("quicken", "ok", "[]"),
        ("quicken", "ok", "{}"),
        ("quicken", "ok", '{"warnings": ["Not public"], "unused": NaN}'),
        ("quicken", "ok", '{"unused": ' + ("9" * 5000) + "}"),
        (
            "quicken",
            "ok",
            '{"warnings": [1], "lots": {"skipped": "3"}, "lot_assignments_dropped": true}',
        ),
        ("quicken", "failed", '{"error": "ValueError"}'),
        (
            "quicken",
            "failed",
            '{"warnings": ["Not public"], "lots": {"skipped": 3}, "lot_assignments_dropped": 2}',
        ),
        ("snapshot", "ok", json.dumps(asdict(_Summary(lot_assignments_dropped=2)))),
    ],
)
def test_imports_list_defaults_unavailable_quicken_details(
    api_client, api_db, source, status, summary, hh
):
    created = datetime(2026, 6, 15, tzinfo=UTC)
    api_db.add(
        ImportRun(
            source=source,
            started_at=created,
            finished_at=created,
            status=status,
            summary=summary,
        )
    )
    api_db.commit()

    row = api_client.get(f"{hh}/imports").json()["imports"][0]

    assert row["warnings"] == []
    assert row["lots_skipped"] == 0
    assert row["lot_assignments_dropped"] == 0


def test_snapshot_template(api_client, hh):
    response = api_client.get(f"{hh}/snapshot-template")
    assert response.status_code == 200
    assert response.text == template_csv()
    assert response.headers["content-type"].startswith("text/csv")


def test_price_status_route(api_client, demo_ids, monkeypatch, hh):
    days = iter((DEMO_TODAY, date(2026, 6, 22)))
    monkeypatch.setattr("duckets.api.imports.today", lambda settings: next(days), raising=False)
    expected = {
        "enabled": False,
        "last_refreshed": None,
        "securities": 4,
        "current": 4,
        "not_current": [],
    }
    current = api_client.get(f"{hh}/prices/status")
    assert current.status_code == 200
    assert current.json() == expected

    stale = api_client.get(f"{hh}/prices/status")
    assert stale.status_code == 200
    assert stale.json() == expected | {
        "current": 0,
        "not_current": ["ABC", "ACME", "FUND", "VTI"],
    }
