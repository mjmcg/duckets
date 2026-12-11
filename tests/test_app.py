from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from duckets.app import create_app
from duckets.settings import Settings


def test_health(settings):
    r = TestClient(create_app(settings)).get("/api/health")
    assert r.json() == {"status": "ok", "version": "0.1.0"}


def test_data_dir_inside_repo_refused():
    with pytest.raises(ValueError):
        Settings(data_dir=Path(__file__).parent / "data")


def test_db_path_is_in_data_dir(settings):
    assert settings.db_path == settings.data_dir / "duckets.sqlite3"
