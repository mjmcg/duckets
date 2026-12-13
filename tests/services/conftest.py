import pytest
from sqlalchemy.orm import Session

from duckets.dev.demo import DemoIds, seed_demo


@pytest.fixture
def demo(session: Session) -> DemoIds:
    return seed_demo(session)
