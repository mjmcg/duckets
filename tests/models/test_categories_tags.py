from datetime import date

import pytest
from sqlalchemy import insert
from sqlalchemy.exc import IntegrityError

from duckets.models import Account, Activity


def test_tag_names_unique_ignoring_case(session):
    from duckets.models import Tag

    session.add(Tag(name="Vacation"))
    session.flush()
    session.add(Tag(name="vacation"))
    with pytest.raises(IntegrityError, match="UNIQUE constraint failed: tag.name"):
        session.flush()


def test_activity_tag_unique_per_activity(session):
    from duckets.models import ActivityTag, Tag

    account = Account(
        name="Synthetic Checking",
        account_type="CHECKING",
        tracking_mode="transactions",
        source="manual",
    )
    tag = Tag(name="Vacation")
    session.add_all((account, tag))
    session.flush()
    activity = Activity(
        account_id=account.id, date=date(2025, 1, 2), activity_type="deposit", source="manual"
    )
    session.add(activity)
    session.flush()
    session.add(ActivityTag(activity_id=activity.id, tag_id=tag.id))
    session.flush()
    with pytest.raises(
        IntegrityError,
        match="UNIQUE constraint failed: activity_tag.activity_id, activity_tag.tag_id",
    ):
        session.execute(insert(ActivityTag).values(activity_id=activity.id, tag_id=tag.id))
