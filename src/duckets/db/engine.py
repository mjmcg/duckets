"""The one place Duckets opens its database.

Encryption at rest (SQLCipher) would be switched on here; nothing else creates connections.
"""

from __future__ import annotations

import os
import sqlite3
import stat
from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import URL, Engine, create_engine, event
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import NullPool

MIGRATIONS = Path(__file__).resolve().parent.parent / "migrations"
_SQLITE_HEADER = b"SQLite format 3\x00"


def make_engine(path: Path) -> Engine:
    """Create or open a database with Duckets' SQLite transaction behavior."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        pass
    else:
        os.close(descriptor)
        if os.name != "nt":
            path.chmod(0o600)
    return _configured_engine(
        create_engine(
            URL.create("sqlite+pysqlite", database=str(path)),
            hide_parameters=True,
        )
    )


def open_existing_engine(path: Path) -> Engine:
    """Open an existing database read/write without letting SQLite create it."""
    path = Path(path).resolve()
    uri = f"{path.as_uri()}?mode=rw"
    return _configured_engine(
        create_engine(
            URL.create("sqlite+pysqlite", database=str(path)),
            creator=lambda: _connect_existing(uri),
            poolclass=NullPool,
            hide_parameters=True,
        )
    )


def open_readonly_engine(path: Path) -> Engine:
    """Open an existing rollback-journal database without creating files."""
    path = Path(path).resolve()
    _check_readonly_file(path)
    uri = f"{path.as_uri()}?mode=ro"
    return _configured_engine(
        create_engine(
            URL.create("sqlite+pysqlite", database=str(path)),
            creator=lambda: _connect_existing(uri, timeout=5),
            poolclass=NullPool,
            hide_parameters=True,
        )
    )


def _connect_existing(uri: str, *, timeout: float | None = None) -> sqlite3.Connection:
    kwargs = {
        "uri": True,
        "check_same_thread": False,
    }
    if timeout is not None:
        kwargs["timeout"] = timeout
    try:
        return sqlite3.connect(uri, **kwargs)
    except sqlite3.OperationalError:
        pass

    from duckets.households.errors import HouseholdUnavailable  # noqa: PLC0415

    raise HouseholdUnavailable("Household is unavailable.") from None


def _check_readonly_file(path: Path) -> None:
    if not stat.S_ISREG(path.stat().st_mode):
        raise sqlite3.OperationalError("Database is unavailable read-only.")
    with path.open("rb") as database:
        header = database.read(20)
    if len(header) == 20 and header[:16] == _SQLITE_HEADER and (header[18] == 2 or header[19] == 2):
        raise sqlite3.OperationalError("WAL databases are unavailable read-only.")


def _configured_engine(engine: Engine) -> Engine:
    @event.listens_for(engine, "connect")
    def _pragmas(dbapi_conn, _record):
        dbapi_conn.isolation_level = None
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA foreign_keys=ON")
        cur.close()

    @event.listens_for(engine, "begin")
    def _begin(conn):
        conn.exec_driver_sql("BEGIN")

    return engine


def session_factory(engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(engine, expire_on_commit=False)


def alembic_config() -> Config:
    cfg = Config()
    cfg.set_main_option("script_location", str(MIGRATIONS))
    return cfg


def migrate(engine: Engine) -> None:
    """Upgrade the schema, disabling foreign keys on the driver outside the transaction.

    SQLite batch migrations rebuild tables that other rows still point at. Check foreign keys
    before committing the upgrade, and restore enforcement after the transaction ends.
    """
    cfg = alembic_config()
    with engine.connect() as conn:
        driver = conn.connection.driver_connection
        driver.execute("PRAGMA foreign_keys=OFF")
        try:
            with conn.begin():
                cfg.attributes["connection"] = conn
                command.upgrade(cfg, "head")
                broken = conn.exec_driver_sql("PRAGMA foreign_key_check").fetchall()
                if broken:
                    raise RuntimeError(
                        f"migration left {len(broken)} row(s) pointing at missing rows"
                    )
        finally:
            driver.execute("PRAGMA foreign_keys=ON")
