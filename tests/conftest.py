import base64
import os
from contextlib import closing

import pytest

from duckets.settings import Settings


def scrub_duckets_environment(monkeypatch) -> None:
    """Settings reads DUCKETS_* in any letter case, so the scrub must match any case."""
    for name in [name for name in os.environ if name.upper().startswith("DUCKETS_")]:
        monkeypatch.delenv(name)


def write_key_file(path):
    """Write a new throwaway server key."""
    path.write_bytes(base64.b64encode(os.urandom(32)) + b"\n")
    return path


def connect_accounts(settings, **kwargs):
    """Open the accounts file directly, as a test would with `sqlite3.connect`."""
    from duckets.db.engine import connect_encrypted
    from duckets.keys import load_server_key

    key = load_server_key(settings).for_accounts()
    return connect_encrypted(str(settings.install_db_path), key, **kwargs)


def everything_in_accounts(settings) -> str:
    """Every row of every table in the accounts file, as text, to search for a secret."""
    with closing(connect_accounts(settings)) as connection:
        tables = connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        return str(
            [connection.execute(f'SELECT * FROM "{name}"').fetchall() for (name,) in list(tables)]
        )


@pytest.fixture(scope="session")
def _key_folder(tmp_path_factory):
    return tmp_path_factory.mktemp("server-key")


@pytest.fixture(autouse=True)
def _no_duckets_environment(monkeypatch, _key_folder):
    """A shell's DUCKETS_* variables must never reach a test (the real file, the denylist).

    Each test then gets a new server key, outside its data folder.
    """
    scrub_duckets_environment(monkeypatch)
    monkeypatch.setenv("DUCKETS_KEY_FILE", str(write_key_file(_key_folder / "server.key")))


@pytest.fixture
def settings(tmp_path) -> Settings:
    return Settings(
        data_dir=tmp_path / "data",
        denylist=tmp_path / "denylist.txt",
        prices_enabled=False,
    )


@pytest.fixture
def engine(settings):
    from duckets.db import make_engine, migrate

    eng = make_engine(settings.data_dir / "test.sqlite3", os.urandom(32))
    migrate(eng)
    yield eng
    eng.dispose()


@pytest.fixture
def session(engine):
    from duckets.db import session_factory

    with session_factory(engine)() as s:
        yield s
