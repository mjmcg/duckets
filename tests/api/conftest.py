import pytest
from fastapi.testclient import TestClient

from duckets.app import create_app
from duckets.dev.demo import seed_demo


@pytest.fixture
def api_app(settings, tmp_path):
    app = create_app(settings, web_dist=tmp_path / "dist")
    yield app
    app.state.engine.dispose()


@pytest.fixture
def api_client(api_app):
    client = TestClient(
        api_app, base_url="http://127.0.0.1:8423", headers={"X-Duckets-Request": "1"}
    )
    yield client
    client.close()


@pytest.fixture
def api_db(api_app):
    with api_app.state.session_factory() as session:
        yield session


@pytest.fixture
def demo_ids(api_db):
    ids = seed_demo(api_db)
    api_db.commit()
    api_db.expire_all()
    return ids
