"""The one place Duckets opens its databases, in three ways.

`connect_encrypted` opens Duckets' own files, each with its key. `connect_passphrase` opens a
Household backup that has a passphrase. `engine_on` takes a connection that's already open: one of
those, or Python's own `sqlite3` in memory for a Household backup that isn't encrypted. All three
give the same SQLite settings, and nothing else opens a database of Duckets'.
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
from sqlalchemy.pool import NullPool, StaticPool
from sqlcipher3 import dbapi2 as sqlcipher

MIGRATIONS = Path(__file__).resolve().parent.parent / "migrations"


def connect_encrypted(database: str, key: bytes, **kwargs) -> sqlcipher.Connection:
    """Connect and set the key before any other statement can reach the database."""
    return _connect(database, f"\"x'{key.hex()}'\"", kwargs)


def connect_passphrase(database: str, passphrase: str, **kwargs) -> sqlcipher.Connection:
    """Connect with a passphrase exactly as typed, and the settings any SQLCipher 4 tool uses."""
    quoted = passphrase.replace("'", "''")
    return _connect(database, f"'{quoted}'", kwargs)


def _connect(database: str, key: str, kwargs: dict) -> sqlcipher.Connection:
    connection = sqlcipher.connect(database, **kwargs)
    ready = False
    try:
        # SQLCipher otherwise prints its own errors to standard error on Linux.
        connection.execute("PRAGMA cipher_log = off")
        connection.execute(f"PRAGMA key = {key}")
        connection.execute("PRAGMA cipher_compatibility = 4")
        connection.execute("PRAGMA temp_store = MEMORY")
        ready = True
    except Exception:  # Raised again below: this error can quote the key.
        pass
    if not ready:
        connection.close()
        raise sqlcipher.OperationalError("The database's encryption couldn't be set up.")
    return connection


def make_engine(path: Path, key: bytes) -> Engine:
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
            module=sqlcipher,
            creator=lambda: connect_encrypted(str(path), key, check_same_thread=False),
            hide_parameters=True,
        )
    )


def open_existing_engine(path: Path, key: bytes) -> Engine:
    """Open an existing database read/write without letting SQLite create it."""
    path = Path(path).resolve()
    uri = f"{path.as_uri()}?mode=rw"
    return _configured_engine(
        create_engine(
            URL.create("sqlite+pysqlite", database=str(path)),
            module=sqlcipher,
            creator=lambda: _connect_existing(uri, key),
            poolclass=NullPool,
            hide_parameters=True,
        )
    )


def open_readonly_engine(path: Path, key: bytes) -> Engine:
    """Open an existing rollback-journal database without creating files."""
    path = Path(path).resolve()
    _check_readonly_file(path)
    uri = f"{path.as_uri()}?mode=ro"
    return _configured_engine(
        create_engine(
            URL.create("sqlite+pysqlite", database=str(path)),
            module=sqlcipher,
            creator=lambda: _connect_existing(uri, key, timeout=5),
            poolclass=NullPool,
            hide_parameters=True,
        )
    )


def engine_on(connection: sqlcipher.Connection | sqlite3.Connection) -> Engine:
    """Use one connection that's already open, so `migrate` works on it.

    Disposing of the engine closes the connection, and a database in memory goes with it.
    """
    connection.execute("PRAGMA temp_store = MEMORY")
    return _configured_engine(
        create_engine(
            "sqlite+pysqlite://",
            module=sqlcipher if isinstance(connection, sqlcipher.Connection) else sqlite3,
            creator=lambda: connection,
            poolclass=StaticPool,
            hide_parameters=True,
        )
    )


def _connect_existing(
    uri: str, key: bytes, *, timeout: float | None = None
) -> sqlcipher.Connection:
    kwargs = {
        "uri": True,
        "check_same_thread": False,
    }
    if timeout is not None:
        kwargs["timeout"] = timeout
    try:
        return connect_encrypted(uri, key, **kwargs)
    except sqlcipher.OperationalError:
        pass

    from duckets.households.errors import HouseholdUnavailable  # noqa: PLC0415

    raise HouseholdUnavailable("Household is unavailable.") from None


def _check_readonly_file(path: Path) -> None:
    if not stat.S_ISREG(path.stat().st_mode):
        raise sqlcipher.OperationalError("Database is unavailable read-only.")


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


def migrate(engine: Engine, revision: str = "head") -> None:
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
                command.upgrade(cfg, revision)
                broken = conn.exec_driver_sql("PRAGMA foreign_key_check").fetchall()
                if broken:
                    raise RuntimeError(
                        f"migration left {len(broken)} row(s) pointing at missing rows"
                    )
        finally:
            driver.execute("PRAGMA foreign_keys=ON")
