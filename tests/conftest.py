import pytest

from duckets.settings import Settings


@pytest.fixture
def settings(tmp_path) -> Settings:
    return Settings(data_dir=tmp_path)


@pytest.fixture
def engine(settings):
    from duckets.db import make_engine, migrate

    eng = make_engine(settings)
    migrate(eng)
    yield eng
    eng.dispose()


@pytest.fixture
def session(engine):
    from duckets.db import session_factory

    with session_factory(engine)() as s:
        yield s
