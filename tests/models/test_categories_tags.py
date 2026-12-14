from datetime import date

import pytest
from sqlalchemy.exc import IntegrityError

from duckets.models import Account, Activity


def test_tag_names_unique_ignoring_case(session):
    from duckets.models import Tag

    session.add(Tag(name="Vacation"))
    session.flush()
    session.add(Tag(name="vacation"))
    with pytest.raises(IntegrityError, match="UNIQUE constraint failed: tag.name"):
        session.flush()


def test_activity_tag_origin_checked(session):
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
    session.add(ActivityTag(activity_id=activity.id, tag_id=tag.id, origin="other"))
    with pytest.raises(IntegrityError, match="CHECK constraint failed: ck_activity_tag_origin"):
        session.flush()
