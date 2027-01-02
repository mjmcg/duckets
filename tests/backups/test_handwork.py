from datetime import UTC, datetime

import pytest
from sqlalchemy.exc import OperationalError

from duckets.backups.full import BackupFailed
from duckets.backups.handwork import HandWork
from duckets.households.errors import HouseholdBusy, MaintenanceBusy

HOUSE = "a" * 16


@pytest.mark.parametrize(
    ("error", "result"),
    [
        (None, "ok"),
        (BackupFailed("folder_missing"), "folder_missing"),
        (HouseholdBusy("synthetic"), "busy"),
        (MaintenanceBusy("synthetic"), "busy"),
        (RuntimeError("synthetic"), "failed"),
        (KeyboardInterrupt(), "failed"),
        # It has a `code` too, but that's a page of SQLAlchemy's manual.
        (OperationalError("SELECT 1", (), Exception("synthetic")), "failed"),
    ],
    ids=["ok", "code", "household", "maintenance", "other", "ctrl-c", "database"],
)
def test_hand_work_steps_and_results(error, result):
    work = HandWork()
    assert (work.current(), work.last()) == (None, None)
    before = datetime.now(UTC)

    def run():
        with work.doing("restore", HOUSE) as step:
            doing = work.current()
            assert (doing.what, doing.step, doing.household_id) == ("restore", "backing_up", HOUSE)
            assert before <= doing.started_at <= datetime.now(UTC)
            step("restoring")
            assert work.current().step == "restoring"
            assert work.current().started_at == doing.started_at
            assert work.last() is None
            if error is not None:
                raise error

    if error is None:
        run()
    else:
        with pytest.raises(type(error)) as raised:
            run()
        assert raised.value is error

    assert work.current() is None
    last = work.last()
    assert (last.what, last.household_id, last.result) == ("restore", HOUSE, result)
    assert before <= last.ended_at <= datetime.now(UTC)


def test_a_second_one_is_refused_at_once():
    work = HandWork()
    with work.doing("restore", HOUSE):
        pass
    last = work.last()

    with work.doing("backup"):
        doing = work.current()
        assert doing.household_id is None
        with pytest.raises(MaintenanceBusy), work.doing("restore", HOUSE):
            raise AssertionError("two at once")
        assert (work.current(), work.last()) == (doing, last)

    assert (work.last().what, work.last().result) == ("backup", "ok")
