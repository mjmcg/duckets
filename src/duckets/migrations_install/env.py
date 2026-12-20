"""Alembic environment for the install database."""

from pathlib import Path

from alembic import context
from sqlalchemy import URL, create_engine

from duckets.auth.directory import open_private_install_database

config = context.config


def run() -> None:
    connection = config.attributes.get("connection")
    if connection is None:
        database = context.get_x_argument(as_dictionary=True).get("db")
        if not database:
            raise SystemExit("Pass -x db=PATH for a scratch install database.")
        path = Path(database).expanduser()
        open_private_install_database(path)
        engine = create_engine(URL.create("sqlite+pysqlite", database=str(path)))
        try:
            with engine.begin() as connection:
                _run(connection)
        finally:
            engine.dispose()
        return
    _run(connection)


def _run(connection) -> None:
    context.configure(connection=connection, render_as_batch=True)
    with context.begin_transaction():
        context.run_migrations()


run()
