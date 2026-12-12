"""The Duckets web application."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime

from fastapi import FastAPI

from duckets import __version__
from duckets.db import make_engine, migrate, session_factory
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
        logger.error("Background step failed: %s", type(error).__name__)
        return None


async def _background(settings: Settings, factory) -> None:
    if settings.quicken_path is not None:
        result = await _step(read_quicken_now, settings, factory)
        if result is not None:
            logger.info(result.message)
    while True:
        refresh = await _step(refresh_prices_now, settings, factory)
        if refresh is not None:
            logger.info("Prices: %d fetched, %d failed.", refresh.fetched, len(refresh.failed))
        while True:
            await asyncio.sleep(PRICE_INTERVAL_SECONDS)
            if market_open(datetime.now(UTC)):
                break


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings()
    engine = make_engine(settings)
    migrate(engine)
    factory = session_factory(engine)

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        task = asyncio.create_task(_background(settings, factory))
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

    @app.get("/api/health")
    def health() -> dict[str, str]:
        return {"status": "ok", "version": __version__}

    return app
