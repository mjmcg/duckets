from contextlib import closing

import pytest
from sqlalchemy.exc import IntegrityError

from duckets.auth.directory import UserDirectory
from duckets.backups.state import (
    BackupState,
    forget_folder,
    read_state,
    remember_folder,
    save_bad,
    save_keep,
)


def test_state_defaults_and_limits(settings):
    with closing(UserDirectory(settings)) as directory:
        with directory.read() as connection:
            assert read_state(connection) == BackupState(7, 3, None, {})

        for refused in (
            "keep_daily = 0",
            "keep_daily = 91",
            "keep_daily = 1.5",
            "keep_weekly = -1",
            "keep_weekly = 53",
            "keep_weekly = 'all'",
            "id = 2",
            "bad = NULL",
        ):
            with pytest.raises(IntegrityError), directory.transaction() as connection:
                connection.exec_driver_sql(f"UPDATE backup_state SET {refused}")
        with pytest.raises(IntegrityError), directory.transaction() as connection:
            connection.exec_driver_sql("INSERT INTO backup_state (id) VALUES (2)")

        for allowed in ("keep_daily = 1, keep_weekly = 0", "keep_daily = 90, keep_weekly = 52"):
            with directory.transaction() as connection:
                connection.exec_driver_sql(f"UPDATE backup_state SET {allowed}")


def test_save_keep_and_forget_folder_change_nothing_else(settings, tmp_path):
    with closing(UserDirectory(settings)) as directory, directory.transaction() as connection:
        remember_folder(connection, tmp_path / "Marmoset")
        save_bad(connection, {"other.zip": "other_key"})

        save_keep(connection, 5, 2)
        folder = str(tmp_path / "Marmoset")
        assert read_state(connection) == BackupState(5, 2, folder, {"other.zip": "other_key"})

        forget_folder(connection)
        assert read_state(connection) == BackupState(5, 2, None, {"other.zip": "other_key"})


def test_the_folder_and_the_bad_backups_are_remembered(settings, tmp_path):
    bad = {"duckets-full-20270102T030000Z-daily.zip": "damaged", "other.zip": "other_key"}
    with closing(UserDirectory(settings)) as directory, directory.transaction() as connection:
        remember_folder(connection, tmp_path / "Marmoset")
        save_bad(connection, bad)

        assert read_state(connection) == BackupState(7, 3, str(tmp_path / "Marmoset"), bad)
        save_bad(connection, {})
        assert read_state(connection).bad == {}
