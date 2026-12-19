"""The Duckets web application."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import JSONResponse, PlainTextResponse
from starlette.exceptions import HTTPException
from starlette.staticfiles import StaticFiles
from starlette.types import Receive, Scope, Send

from duckets import __version__, web
from duckets.api import build_router, errors
from duckets.api.encode import respond
from duckets.api.security import LocalOnlyMiddleware, allowed_hosts
from duckets.db import make_engine, migrate, session_factory
from duckets.households.registry import stopgap_household
from duckets.households.settings import read_settings
from duckets.importers.pipeline import read_quicken_now, refresh_prices_now
from duckets.prices.calendar import market_open
from duckets.settings import Settings

PRICE_INTERVAL_SECONDS = 900

logger = logging.getLogger("duckets")


async def _step(func, *args, **kwargs):
    """Run one blocking step off the event loop; a failure logs its class name only."""
    try:
        return await asyncio.to_thread(func, *args, **kwargs)
    except Exception as error:
        logger.error("Unexpected error: %s", type(error).__name__)
        return None


def _quicken_configured(household) -> bool:
    with household.factory() as session:
        return read_settings(session).quicken_path is not None


async def _background(settings: Settings, household) -> None:
    if await _step(_quicken_configured, household):
        result = await _step(read_quicken_now, household, settings)
        if result is not None:
            logger.info(result.message)
    while True:
        refresh = await _step(refresh_prices_now, household, settings)
        if refresh is not None:
            logger.info("Prices: %d fetched, %d failed.", refresh.fetched, len(refresh.failed))
        while True:
            await asyncio.sleep(PRICE_INTERVAL_SECONDS)
            if market_open(datetime.now(UTC)):
                break


def _install_frontend(app: FastAPI, web_dist: Path) -> None:
    if not (web_dist / "index.html").is_file():

        @app.get("/", response_class=PlainTextResponse, include_in_schema=False)
        def frontend_not_built() -> str:
            return "Frontend not built. Run: npm --prefix frontend run build"

        return

    static = StaticFiles(directory=web_dist)
    not_found = app.router.default

    async def frontend_fallback(scope: Scope, receive: Receive, send: Send) -> None:
        path = scope["path"]
        if (
            scope["type"] != "http"
            or scope["method"] not in {"GET", "HEAD"}
            or path == "/api"
            or path.startswith("/api/")
        ):
            await not_found(scope, receive, send)
            return

        try:
            response = await static.get_response(static.get_path(scope), scope)
        except HTTPException as error:
            if error.status_code != 404 or scope["method"] != "GET":
                raise
            response = await static.get_response("index.html", scope)
        await response(scope, receive, send)

    # The default handler runs only after routing, including for routes added later.
    app.router.default = frontend_fallback


def create_app(settings: Settings | None = None, web_dist: Path | None = None) -> FastAPI:
    settings = settings or Settings()
    engine = make_engine(settings.db_path)
    migrate(engine)
    factory = session_factory(engine)
    household = stopgap_household(engine, factory)

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        task = asyncio.create_task(_background(settings, household))
        try:
            yield
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    app = FastAPI(title="Duckets", version=__version__, lifespan=lifespan)
    app.state.settings = settings
    app.state.engine = engine
    app.state.session_factory = factory
    app.state.household = household
    app.add_middleware(LocalOnlyMiddleware, hosts=allowed_hosts(settings))
    errors.install(app)
    app.include_router(build_router())

    @app.get("/api/health")
    def health() -> JSONResponse:
        return respond({"status": "ok", "version": __version__})

    _install_frontend(app, web_dist if web_dist is not None else Path(web.__file__).parent / "dist")
    return app
