from datetime import UTC, date, datetime, timedelta, timezone
from pathlib import Path

import pytest

from duckets.backups.archive import ACCOUNTS, Backup, Manifest, Why, backup_name
from duckets.backups.keep import to_delete
from duckets.backups.state import BackupState

HOUSE, OTHER = "a" * 16, "b" * 16
DAY = timedelta(days=1)
MONDAY = datetime(2027, 1, 4, 3, tzinfo=UTC)


def _backup(made_at, why=Why.DAILY, *, problems=None, readable=True, folder="set"):
    manifest = Manifest(made_at, why, "0.1.0", (HOUSE, OTHER), problems or {})
    path = Path("/", folder, backup_name(made_at, why))
    return Backup(path, made_at, why, manifest if readable else None)


def _state(daily=7, weekly=3, bad=()):
    return BackupState(daily, weekly, None, {backup.name: "damaged" for backup in bad})


def _left(backups, now, state=None, listed=(HOUSE, OTHER), local=datetime.date):
    gone = to_delete(backups, state or _state(), listed, now, local)
    return [backup for backup in backups if backup not in gone]


def _every_day(days, first=MONDAY, **kwargs):
    """Make one a day, and clear old ones after each."""
    backups = []
    for day in range(days):
        made_at = first + day * DAY
        backups = _left([*backups, _backup(made_at, **kwargs)], made_at)
        yield made_at, backups


def _dates(backups):
    return sorted(backup.made_at.date() for backup in backups)


def test_seven_daily_and_three_weekly():
    for day, (now, backups) in enumerate(_every_day(60)):
        if day < 7:
            assert len(backups) == day + 1
        if day >= 40:
            assert len(backups) == 10
            assert 21 <= (now - min(backup.made_at for backup in backups)).days <= 27
            assert _dates(backups)[-7:] == [(now - n * DAY).date() for n in range(6, -1, -1)]


def test_a_long_break_deletes_nothing_it_should_keep():
    *_, (_last, backups) = _every_day(60)
    assert _dates(backups)[0] == date(2027, 2, 7)
    now = datetime(2027, 5, 3, 3, tzinfo=UTC)

    left = _left([*backups, _backup(now)], now)

    weekly = [date(2027, 2, 7), date(2027, 2, 14), date(2027, 2, 21)]
    daily = [date(2027, 2, 27), date(2027, 2, 28), *(date(2027, 3, day) for day in range(1, 5))]
    assert _dates(left) == [*weekly, *daily, date(2027, 5, 3)]


def test_two_in_one_day_keep_the_newest():
    early, late = _backup(MONDAY), _backup(MONDAY + timedelta(hours=9))

    for backups in ([early, late], [late, early]):
        assert _left(backups, late.made_at) == [late]


@pytest.mark.parametrize("why", [Why.UPDATE, Why.RESTORE, Why.DELETE])
def test_other_kinds_go_after_30_days(why):
    newest = _backup(MONDAY)
    exactly = _backup(MONDAY - 30 * DAY, why)
    older = _backup(MONDAY - 30 * DAY - timedelta(seconds=1), why)

    assert _left([newest, exactly, older], MONDAY) == [newest, exactly]


def test_hand_made_ones_stay():
    by_hand = [_backup(MONDAY - days * DAY, Why.HAND) for days in range(1, 400, 7)]
    backups = [_backup(MONDAY), *by_hand]

    assert _left(backups, MONDAY, _state(1, 0)) == backups


def test_bad_ones_are_not_counted_or_deleted():
    """A person decides about those. Counted, they'd push good ones out."""
    *_, (now, good) = _every_day(60)
    later = [_backup(now + timedelta(hours=hour)) for hour in range(1, 4)]
    marked = [*later, *(_backup(now - days * DAY, Why.UPDATE) for days in (1, 40))]
    unreadable = [
        _backup(now - days * DAY + timedelta(hours=1), why, readable=False)
        for days in range(1, 50)
        for why in (Why.DAILY, Why.UPDATE)
    ]
    backups = [*good, *marked, *unreadable]

    assert _left(backups, now + timedelta(hours=4), _state(bad=marked)) == backups


def test_the_last_good_copy_stays():
    good = _backup(MONDAY - DAY)
    first = _backup(MONDAY - 2 * DAY)
    backups = [first, good]
    for day in range(90):
        now = MONDAY + day * DAY
        damaged = _backup(now, problems={HOUSE: "damaged"})
        backups = _left([*backups, damaged], now)

    assert good in backups
    assert first not in backups
    assert len(backups) == 11
    assert good not in _left(backups, now, listed=[OTHER])


@pytest.mark.parametrize("why", [Why.DAILY, Why.UPDATE])
def test_the_last_good_accounts_file_stays(why):
    good = _backup(MONDAY - 90 * DAY, why)
    bad = [_backup(MONDAY - n * DAY, problems={ACCOUNTS: "damaged"}) for n in range(50)]

    assert good in _left([good, *bad], MONDAY, listed=[])


def test_a_bad_backup_is_not_the_last_good_copy():
    good, marked = _backup(MONDAY - 90 * DAY, Why.UPDATE), _backup(MONDAY - 50 * DAY, Why.UPDATE)
    newer = _backup(MONDAY, problems={HOUSE: "damaged"})

    assert _left([good, marked, newer], MONDAY, _state(bad=[marked])) == [good, marked, newer]
    assert _left([good, marked, newer], MONDAY) == [marked, newer]


def test_lower_numbers():
    *_, (now, backups) = _every_day(60)

    assert _left(backups, now, _state(1, 0)) == backups[-1:]
    protected = _backup(now - 50 * DAY)
    newest = [_backup(backup.made_at, problems={HOUSE: "missing"}) for backup in backups]
    assert _left([protected, *newest], now, _state(1, 0)) == [protected, newest[-1]]


def test_local_dates():
    """02:00 and 23:00 UTC on one date are two days for a server at UTC-5."""
    early, late = _backup(MONDAY.replace(hour=2)), _backup(MONDAY.replace(hour=23))

    def local(at):
        return at.astimezone(timezone(timedelta(hours=-5))).date()

    assert _left([early, late], late.made_at, local=local) == [early, late]
    assert _left([early, late], late.made_at) == [late]


def test_future_dates_push_nothing_out():
    *_, (now, real) = _every_day(60)
    planted = [
        _backup(now + days * DAY, why) for days in range(2, 42) for why in (Why.DAILY, Why.UPDATE)
    ]

    assert _left([*real, *planted], now) == [*real, *planted]
    assert len(real) == 10


def test_a_future_date_is_not_the_last_good_copy():
    good = _backup(MONDAY - 90 * DAY)
    planted = _backup(MONDAY + 2 * DAY)
    damaged = [_backup(MONDAY - n * DAY, problems={HOUSE: "damaged"}) for n in range(40)]

    assert good in _left([good, planted, *damaged], MONDAY)


def test_one_name_in_two_folders_is_one_backup():
    """Two paths can lead to one file, and deleting either would delete it."""
    both = [_backup(MONDAY, folder=folder) for folder in ("set", "default")]

    assert _left(both, MONDAY, _state(1, 0)) == both
