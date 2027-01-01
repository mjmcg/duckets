import asyncio
import logging
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select, text

from duckets import app as app_module
from duckets.app import create_app
from duckets.auth.directory import UserDirectory
from duckets.backups.archive import ACCOUNTS, Why, list_backups
from duckets.households.registry import HouseholdRegistry
from duckets.households.settings import set_quicken_path
from duckets.importers import pipeline
from duckets.importers.pipeline import ReadResult
from duckets.models.portfolio import ImportRun
from duckets.prices.service import PriceRefresh
from duckets.settings import Settings
from tests.backups.test_update import ask, ask_backup, make_older


class Recorder:
    """Fakes for the lifespan's steps; `prices` is set once the price step has run `want` times."""

    def __init__(self, *, read_error: Exception | None = None, want: int = 1):
        self.calls: list[str] = []
        self.read_error = read_error
        self.want = want
        self.prices = threading.Event()
        self.on_event_loop: list[bool] = []

    def _note(self, step: str) -> None:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            self.on_event_loop.append(False)
        else:
            self.on_event_loop.append(True)
        self.calls.append(step)

    def read(self, household, settings, **kwargs):
        self._note("read")
        if self.read_error is not None:
            raise self.read_error
        return ReadResult(
            None, None, 0, "Read Quicken: 0 added, 0 changed, 0 removed; 0 differences.", True
        )

    def refresh(self, household, settings, **kwargs):
        self._note("prices")
        if self.calls.count("prices") >= self.want:
            self.prices.set()
        return PriceRefresh(0, [], False)


def _install(monkeypatch, recorder, *, open_market=False, interval=0.01):
    monkeypatch.setattr(app_module, "read_quicken_now", recorder.read)
    monkeypatch.setattr(app_module, "refresh_prices_now", recorder.refresh)
    monkeypatch.setattr(app_module, "market_open", lambda now: open_market)
    monkeypatch.setattr(app_module, "PRICE_INTERVAL_SECONDS", interval)
    monkeypatch.setattr(app_module, "TICK_SECONDS", interval)


def _admin(app):
    user = app.state.directory.find("admin@example.test")
    return (
        user.id
        if user is not None
        else app.state.directory.create_user(
            "admin@example.test",
            "Admin",
        )
    )


def _household(app, name="Example household"):
    _admin(app)
    household_id = app.state.households.create(name)
    return app.state.households.open(household_id)


def test_lifespan_reads_when_configured(settings, tmp_path, monkeypatch):
    recorder = Recorder()
    _install(monkeypatch, recorder)
    app = create_app(settings)
    household = _household(app)
    with household.writing(), household.factory() as session:
        set_quicken_path(session, tmp_path / "Absent.quicken")
        session.commit()

    with TestClient(
        app,
        base_url="https://localhost",
        client=("127.0.0.1", 50000),
    ):
        assert recorder.prices.wait(5)

    assert recorder.calls[:2] == ["read", "prices"]
    assert recorder.calls.count("read") == 1
    assert recorder.on_event_loop == [False] * len(recorder.calls)


def test_lifespan_refreshes_household_created_during_startup_reads(settings, tmp_path, monkeypatch):
    read_started = threading.Event()
    release_read = threading.Event()
    refreshed_both = threading.Event()
    refreshes = []

    def read(_household, _settings, **_kwargs):
        read_started.set()
        assert release_read.wait(5)
        return ReadResult(
            None, None, 0, "Read Quicken: 0 added, 0 changed, 0 removed; 0 differences.", True
        )

    def refresh(household, _settings, **_kwargs):
        refreshes.append(household.id)
        if len(refreshes) == 2:
            refreshed_both.set()
        return PriceRefresh(0, [], False)

    monkeypatch.setattr(app_module, "read_quicken_now", read)
    monkeypatch.setattr(app_module, "refresh_prices_now", refresh)
    app = create_app(settings)
    _admin(app)
    first_id = app.state.households.create("First startup household")
    first = app.state.households.open(first_id)
    with first.writing(), first.factory() as session:
        set_quicken_path(session, tmp_path / "Absent.quicken")
        session.commit()

    async def run():
        async with app.router.lifespan_context(app):
            assert await asyncio.to_thread(read_started.wait, 5)
            second_id = await asyncio.to_thread(
                app.state.households.create,
                "Second startup household",
            )
            release_read.set()
            assert await asyncio.to_thread(refreshed_both.wait, 5)
            return second_id

    try:
        second_id = asyncio.run(run())
    finally:
        release_read.set()

    assert set(refreshes) == {first_id, second_id}


def test_startup_read_is_logged_as_duckets_itself(settings, tmp_path):
    app = create_app(settings)
    household = _household(app)
    with household.writing(), household.factory() as session:
        set_quicken_path(session, tmp_path / "Zanzibar" / "Absent.quicken")
        session.commit()
    try:
        asyncio.run(
            app_module._read_households(
                app_module._BackgroundState(threading.Event()),
                settings,
                app.state.households,
                [household.id],
            )
        )
        with household.factory() as session:
            rows = session.execute(
                text("SELECT * FROM security_event WHERE action LIKE 'quicken%'")
            ).mappings()
            [row] = [dict(row) for row in rows]
    finally:
        app.state.households.close()

    del row["id"], row["at"]
    assert {key: value for key, value in row.items() if value is not None} == {
        "actor_kind": "maintenance",
        "action": "quicken_sync_started",
        "detail": "automatic",
    }


def test_startup_read_waits_for_a_busy_household(settings, tmp_path, monkeypatch, caplog):
    reads = []

    def synthetic_read(bundle, *_args, **_kwargs):
        reads.append(bundle)
        return ReadResult(1, None, 0, "Read Quicken: synthetic.", True)

    monkeypatch.setattr(pipeline, "_read_quicken_locked", synthetic_read)
    app = create_app(settings)
    household = _household(app)
    bundle = tmp_path / "Synthetic.quicken"
    with household.writing(), household.factory() as session:
        set_quicken_path(session, bundle)
        session.commit()

    state = app_module._BackgroundState(threading.Event())

    try:
        monkeypatch.setattr(app_module, "BACKGROUND_WAIT_SECONDS", 5, raising=False)
        household.write_lock.acquire()
        release = threading.Timer(0.2, household.write_lock.release)
        release.start()
        started = time.monotonic()
        try:
            asyncio.run(
                app_module._read_households(
                    state,
                    settings,
                    app.state.households,
                    [household.id],
                )
            )
        finally:
            release.cancel()
            if household.write_lock.locked():
                household.write_lock.release()
            release.join()

        assert time.monotonic() - started >= 0.15
        assert reads == [bundle]

        reads.clear()
        caplog.clear()
        monkeypatch.setattr(app_module, "BACKGROUND_WAIT_SECONDS", 0.2, raising=False)
        household.write_lock.acquire()
        started = time.monotonic()
        try:
            with caplog.at_level(logging.INFO, logger="duckets"):
                asyncio.run(
                    app_module._read_households(
                        state,
                        settings,
                        app.state.households,
                        [household.id],
                    )
                )
        finally:
            household.write_lock.release()

        assert 0.15 <= time.monotonic() - started < 1
        assert reads == []
        assert [
            record.getMessage()
            for record in caplog.records
            if record.getMessage() == "The household is busy. Try again."
        ] == ["The household is busy. Try again."]
    finally:
        app.state.households.close()


def test_startup_read_waiting_at_shutdown_does_not_import(settings, tmp_path, monkeypatch, caplog):
    app = create_app(settings)
    household = _household(app)
    bundle = tmp_path / "Synthetic.quicken"
    with household.writing(), household.factory() as session:
        set_quicken_path(session, bundle)
        session.commit()

    bundle_reads = []

    def unexpected_bundle_read(path):
        bundle_reads.append(path)
        raise AssertionError("startup bundle was opened after stop")

    real_read = app_module.read_quicken_now
    waiting = threading.Event()
    results = []

    def observe_read(*args, **kwargs):
        waiting.set()
        result = real_read(*args, **kwargs)
        results.append(result)
        return result

    monkeypatch.setattr(pipeline, "_read_bundle", unexpected_bundle_read)
    monkeypatch.setattr(app_module, "read_quicken_now", observe_read)
    monkeypatch.setattr(app_module, "BACKGROUND_WAIT_SECONDS", 5)
    state = app_module._BackgroundState(threading.Event())
    household.write_lock.acquire()
    try:
        with (
            caplog.at_level(logging.INFO, logger="duckets"),
            ThreadPoolExecutor(max_workers=1) as executor,
        ):
            future = executor.submit(
                asyncio.run,
                app_module._read_households(
                    state,
                    settings,
                    app.state.households,
                    [household.id],
                ),
            )
            assert waiting.wait(2)
            state.stop.set()
            assert not future.done()
            household.write_lock.release()
            future.result(timeout=3)

        with household.factory() as session:
            import_runs = session.scalar(select(func.count()).select_from(ImportRun))
    finally:
        if household.write_lock.locked():
            household.write_lock.release()
        app.state.households.close()

    assert bundle_reads == []
    assert import_runs == 0
    assert results == [
        ReadResult(
            None,
            None,
            0,
            "Stopped before the read started.",
            False,
        )
    ]
    assert [
        record.getMessage()
        for record in caplog.records
        if record.getMessage() == "Stopped before the read started."
    ] == ["Stopped before the read started."]


def test_background_refresh_skips_a_busy_household(settings, monkeypatch, caplog):
    enabled = settings.model_copy(update={"prices_enabled": True})
    monkeypatch.setattr(app_module, "BACKGROUND_WAIT_SECONDS", 0.2, raising=False)
    monkeypatch.setattr(
        pipeline,
        "refresh_prices",
        lambda *_args, **_kwargs: PriceRefresh(1, [], False),
    )
    real_refresh = app_module.refresh_prices_now
    refreshed = []
    waits = []

    def observe_refresh(household, current_settings, **kwargs):
        wait = kwargs.get("wait")
        waits.append(wait)
        if wait is None:
            raise AssertionError("background refresh wait is unbounded")
        result = real_refresh(household, current_settings, **kwargs)
        refreshed.append(household.id)
        return result

    monkeypatch.setattr(app_module, "refresh_prices_now", observe_refresh)
    app = create_app(enabled)
    _admin(app)
    busy_id = app.state.households.create("Busy refresh household")
    next_id = app.state.households.create("Next refresh household")
    busy = app.state.households.open(busy_id)
    state = app_module._BackgroundState(threading.Event())
    busy.write_lock.acquire()
    try:
        with caplog.at_level(logging.INFO, logger="duckets"):
            asyncio.run(
                app_module._refresh_households(
                    state,
                    enabled,
                    app.state.households,
                    [busy_id, next_id],
                )
            )
    finally:
        busy.write_lock.release()
        app.state.households.close()

    assert waits == [0.2, 0.2]
    assert refreshed == [next_id]
    assert [
        record.getMessage()
        for record in caplog.records
        if record.getMessage() == "Prices: a household was busy; it's tried on the next pass."
    ] == ["Prices: a household was busy; it's tried on the next pass."]
    assert not any(
        record.getMessage() == "Unexpected error: HouseholdBusy" for record in caplog.records
    )


def test_lifespan_skips_read_when_not_configured(settings, monkeypatch):
    recorder = Recorder()
    _install(monkeypatch, recorder)

    app = create_app(settings)
    _household(app)
    with TestClient(
        app,
        base_url="https://localhost",
        client=("127.0.0.1", 50000),
    ):
        assert recorder.prices.wait(5)

    assert "read" not in recorder.calls
    assert recorder.calls.count("prices") == 1


def test_lifespan_refreshes_prices_only_while_open(settings, monkeypatch):
    closed = Recorder()
    _install(monkeypatch, closed, open_market=False)
    first_app = create_app(settings)
    _household(first_app, "Closed market household")
    with TestClient(
        first_app,
        base_url="https://localhost",
        client=("127.0.0.1", 50000),
    ):
        assert closed.prices.wait(5)
        threading.Event().wait(0.2)
    assert closed.calls.count("prices") == 1

    opened = Recorder(want=3)
    _install(monkeypatch, opened, open_market=True)
    second_app = create_app(settings)
    _household(second_app, "Open market household")
    with TestClient(
        second_app,
        base_url="https://localhost",
        client=("127.0.0.1", 50000),
    ):
        assert opened.prices.wait(5)
    assert opened.calls.count("prices") >= 3


def test_lifespan_logs_error_class_only(settings, tmp_path, monkeypatch, caplog):
    recorder = Recorder(read_error=RuntimeError("Zanzibar"))
    _install(monkeypatch, recorder)
    app = create_app(settings)
    household = _household(app)
    with household.writing(), household.factory() as session:
        set_quicken_path(session, tmp_path / "Absent.quicken")
        session.commit()

    with caplog.at_level(logging.INFO, logger="duckets"):
        with TestClient(
            app,
            base_url="https://localhost",
            client=("127.0.0.1", 50000),
        ):
            assert recorder.prices.wait(5)

    assert "Unexpected error: RuntimeError" in caplog.text
    assert "Zanzibar" not in caplog.text
    assert recorder.calls[:2] == ["read", "prices"]


def test_setup_code_never_in_a_response_or_log(settings, tmp_path, caplog, capsys):
    app = create_app(settings, web_dist=tmp_path / "dist")
    with TestClient(
        app,
        base_url="https://localhost",
        client=("127.0.0.1", 50000),
    ) as client:
        code = app.state.setup_code.code
        formatted = app.state.setup_code.formatted
        responses = [
            client.get("/api/auth/state"),
            client.post(
                "/api/auth/setup",
                json={
                    "code": f"wrong-{code}",
                    "email": "test@example.test",
                    "display_name": "Test User",
                    "password": "A-very-uncommon-secret-57391!",
                },
                headers={"X-Duckets-Request": "1"},
            ),
        ]

        exposed = [
            response.text.casefold() + str(response.headers).casefold() for response in responses
        ]
        exposed.append(caplog.text.casefold())
        for secret in (code.casefold(), formatted.casefold()):
            assert all(secret not in value for value in exposed)

    printed = capsys.readouterr().err
    assert printed.count(formatted) == 1


def test_settings_ignore_the_shell():
    assert Settings().denylist == Path.home() / ".config/duckets/denylist.txt"
    duckets_names = [name for name in os.environ if name.upper().startswith("DUCKETS_")]
    assert duckets_names == ["DUCKETS_KEY_FILE"]


def test_scrub_removes_duckets_variables_of_any_case(monkeypatch):
    from tests.conftest import scrub_duckets_environment

    with monkeypatch.context() as hostile:
        hostile.setenv("DUCKETS_QUICKEN_PATH", "/nonexistent/upper")
        hostile.setenv("duckets_quicken_path", "/nonexistent/lower")
        hostile.setenv("Duckets_Denylist", "/nonexistent/mixed")
        scrub_duckets_environment(hostile)
        assert not [name for name in os.environ if name.upper().startswith("DUCKETS_")]
        assert Settings().denylist == Path.home() / ".config/duckets/denylist.txt"


def test_health(settings):
    app = create_app(settings)
    client = TestClient(
        app,
        base_url="http://127.0.0.1:8423",
        client=("127.0.0.1", 50000),
    )
    try:
        response = client.get("/api/health")
        assert response.status_code == 200
        assert response.json() == {"status": "ok", "version": "0.1.0"}

        redirected = client.get(
            "/api/health/?probe=1",
            follow_redirects=False,
        )
        assert redirected.status_code == 307
        assert redirected.headers["location"] == "http://127.0.0.1:8423/api/health?probe=1"
        assert client.get("/api/health/").json() == response.json()
    finally:
        client.close()
        app.state.households.close()


def test_create_app_failure_releases_data_folder(settings, tmp_path, monkeypatch):
    def fail(_app, _web_dist):
        raise RuntimeError("synthetic frontend failure")

    monkeypatch.setattr(app_module, "_install_frontend", fail)
    with pytest.raises(RuntimeError, match="^synthetic frontend failure$"):
        create_app(settings, web_dist=tmp_path / "dist")

    recovered = HouseholdRegistry(settings)
    recovered.close()


def test_app_backs_up_the_accounts_file_before_an_update(settings, tmp_path):
    with closing(UserDirectory(settings)) as directory:
        directory.create_user("admin@example.test", "Admin")
    path = make_older(settings, ACCOUNTS)
    query = "SELECT v.version_num, u.email FROM alembic_version AS v, user AS u"
    assert ask(settings, ACCOUNTS, query) == [("i0006", "admin@example.test")]

    app = create_app(settings, web_dist=tmp_path / "dist")
    app.state.directory.close()
    app.state.households.close()

    [made] = list_backups(settings)
    assert made.why is Why.UPDATE
    assert ask_backup(settings, made, ACCOUNTS, query) == [("i0006", "admin@example.test")]
    assert ask(settings, ACCOUNTS, query, path) == [("i0008", "admin@example.test")]


def test_data_dir_inside_repo_refused():
    with pytest.raises(ValueError):
        Settings(data_dir=Path(__file__).parent / "data")
