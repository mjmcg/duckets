"""Alembic environment. Duckets runs migrations itself (duckets.db.migrate) with a connection."""

from alembic import context
from sqlalchemy import create_engine

import duckets.models  # noqa: F401  (registers every table on Base.metadata)
from duckets.db.base import Base
from duckets.settings import Settings

config = context.config
target_metadata = Base.metadata


def run() -> None:
    connection = config.attributes.get("connection")
    if connection is None:
        settings = Settings()
        settings.data_dir.mkdir(parents=True, exist_ok=True)
        engine = create_engine(f"sqlite:///{settings.db_path}")
        with engine.begin() as connection:
            _run(connection)
    else:
        _run(connection)


def _run(connection) -> None:
    context.configure(connection=connection, target_metadata=target_metadata, render_as_batch=True)
    with context.begin_transaction():
        context.run_migrations()


run()
