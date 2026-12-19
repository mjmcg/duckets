"""Alembic environment. Duckets runs migrations itself (duckets.db.migrate) with a connection."""

import sys
from pathlib import Path

from alembic import context
from sqlalchemy import URL, create_engine

import duckets.models  # noqa: F401  (registers every table on Base.metadata)
from duckets.db.base import Base

config = context.config
target_metadata = Base.metadata


def run() -> None:
    connection = config.attributes.get("connection")
    if connection is None:
        database = context.get_x_argument(as_dictionary=True).get("db")
        if not database:
            print(
                "Pass -x db=PATH (a scratch database, never a household's).",
                file=sys.stderr,
            )
            raise SystemExit(2)
        path = Path(database).expanduser()
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        engine = create_engine(URL.create("sqlite+pysqlite", database=str(path)))
        try:
            with engine.begin() as connection:
                _run(connection)
        finally:
            engine.dispose()
    else:
        _run(connection)


def _run(connection) -> None:
    context.configure(connection=connection, target_metadata=target_metadata, render_as_batch=True)
    with context.begin_transaction():
        context.run_migrations()


run()
