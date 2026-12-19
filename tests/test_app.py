import asyncio
import logging
import os
import threading
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from duckets import app as app_module
from duckets.app import create_app
from duckets.households.registry import HouseholdRegistry
from duckets.households.settings import set_quicken_path
from duckets.importers.pipeline import ReadResult
from duckets.prices.service import PriceRefresh
from duckets.settings import Settings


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


def _household(app, name="Example household"):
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

    with TestClient(app):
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
    first_id = app.state.households.create("First startup household")
    first = app.state.households.open(first_id)
    with first.writing(), first.factory() as session:
        set_quicken_path(session, tmp_path / "Absent.quicken")
        session.commit()

    async def run():
        async with app.router.lifespan_context(app):
            assert await asyncio.to_thread(read_started.wait, 5)
            second_id = await asyncio.to_thread(
                app.state.households.create, "Second startup household"
            )
            release_read.set()
            assert await asyncio.to_thread(refreshed_both.wait, 5)
            return second_id

    try:
        second_id = asyncio.run(run())
    finally:
        release_read.set()

    assert set(refreshes) == {first_id, second_id}


def test_lifespan_skips_read_when_not_configured(settings, monkeypatch):
    recorder = Recorder()
    _install(monkeypatch, recorder)

    app = create_app(settings)
    _household(app)
    with TestClient(app):
        assert recorder.prices.wait(5)

    assert "read" not in recorder.calls
    assert recorder.calls.count("prices") == 1


def test_lifespan_refreshes_prices_only_while_open(settings, monkeypatch):
    closed = Recorder()
    _install(monkeypatch, closed, open_market=False)
    first_app = create_app(settings)
    _household(first_app, "Closed market household")
    with TestClient(first_app):
        assert closed.prices.wait(5)
        threading.Event().wait(0.2)
    assert closed.calls.count("prices") == 1

    opened = Recorder(want=3)
    _install(monkeypatch, opened, open_market=True)
    second_app = create_app(settings)
    _household(second_app, "Open market household")
    with TestClient(second_app):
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
        with TestClient(app):
            assert recorder.prices.wait(5)

    assert "Unexpected error: RuntimeError" in caplog.text
    assert "Zanzibar" not in caplog.text
    assert recorder.calls[:2] == ["read", "prices"]


def test_settings_ignore_the_shell():
    assert Settings().denylist == Path.home() / ".config/duckets/denylist.txt"
    assert not [name for name in os.environ if name.upper().startswith("DUCKETS_")]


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
    client = TestClient(app, base_url="http://127.0.0.1:8423")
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


def test_data_dir_inside_repo_refused():
    with pytest.raises(ValueError):
        Settings(data_dir=Path(__file__).parent / "data")


def test_db_path_is_in_data_dir(settings):
    assert settings.db_path == settings.data_dir / "duckets.sqlite3"
