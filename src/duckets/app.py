"""The Duckets web application."""

from __future__ import annotations

from fastapi import FastAPI

from duckets import __version__
from duckets.db import make_engine, migrate
from duckets.settings import Settings


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings()
    app = FastAPI(title="Duckets", version=__version__)
    app.state.settings = settings
    app.state.engine = make_engine(settings)
    migrate(app.state.engine)

    @app.get("/api/health")
    def health() -> dict[str, str]:
        return {"status": "ok", "version": __version__}

    return app
