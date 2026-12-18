import os

import pytest

from duckets.settings import Settings


def scrub_duckets_environment(monkeypatch) -> None:
    """Settings reads DUCKETS_* in any letter case, so the scrub must match any case."""
    for name in [name for name in os.environ if name.upper().startswith("DUCKETS_")]:
        monkeypatch.delenv(name)


@pytest.fixture(autouse=True)
def _no_duckets_environment(monkeypatch):
    """A shell's DUCKETS_* variables must never reach a test (the real file, the denylist)."""
    scrub_duckets_environment(monkeypatch)


@pytest.fixture
def settings(tmp_path) -> Settings:
    return Settings(
        data_dir=tmp_path / "data",
        quicken_path=None,
        denylist=tmp_path / "denylist.txt",
        prices_enabled=False,
    )


@pytest.fixture
def engine(settings):
    from duckets.db import make_engine, migrate

    eng = make_engine(settings.db_path)
    migrate(eng)
    yield eng
    eng.dispose()


@pytest.fixture
def session(engine):
    from duckets.db import session_factory

    with session_factory(engine)() as s:
        yield s
