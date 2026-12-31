import os
from pathlib import Path

import pytest
from pydantic import ValidationError

from duckets.keys import load_server_key
from duckets.settings import SOURCE_ROOT, Settings


@pytest.mark.parametrize("value", ["", "  "])
def test_a_blank_backup_folder_is_not_set(tmp_path, monkeypatch, value):
    monkeypatch.setenv("DUCKETS_BACKUP_DIR", value)

    settings = Settings(data_dir=tmp_path / "data")

    assert settings.backup_dir is None
    assert settings.default_backup_folder == settings.data_dir / "backups"
    assert settings.backup_folder == settings.data_dir / "backups"
    assert settings.work_dir == settings.data_dir / "work"


def test_a_backup_folder_is_tidied_as_text(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("DUCKETS_BACKUP_DIR", "~/nas/../nas//Backup/")

    settings = Settings(data_dir=tmp_path / "data")

    assert settings.backup_dir == settings.backup_folder == tmp_path / "nas" / "Backup"
    assert settings.default_backup_folder == settings.data_dir / "backups"


@pytest.mark.parametrize(
    "value",
    [
        "backups",
        "~nosuchuser/backups",
        "{data}",
        "{data}/households",
        "{data}/other",
        "{data}/backups/deeper",
        "{data}/backups/../households",
        "/{data}/other",
        "{source}",
        "{source}/backups",
    ],
)
def test_backup_folder_refusals(tmp_path, monkeypatch, value):
    data = tmp_path.resolve() / "data"
    monkeypatch.setenv("DUCKETS_BACKUP_DIR", value.format(data=data, source=SOURCE_ROOT))

    with pytest.raises(ValidationError, match="backup_dir"):
        Settings(data_dir=data)


def test_the_default_folder_may_be_named(tmp_path, monkeypatch):
    data = tmp_path.resolve() / "data"
    monkeypatch.setenv("DUCKETS_BACKUP_DIR", str(data / "backups"))

    settings = Settings(data_dir=data)

    assert settings.backup_dir == settings.default_backup_folder == settings.backup_folder


def test_settings_never_touch_the_backup_folder(tmp_path, monkeypatch):
    """It can be a sleeping network share, and every command loads the settings."""
    folder = tmp_path / "nas" / "Backup"
    monkeypatch.setenv("DUCKETS_BACKUP_DIR", str(folder))

    def refusing(real):
        def call(path, *args, **kwargs):
            if isinstance(path, (str, os.PathLike)) and Path(path).is_relative_to(folder.parent):
                raise AssertionError("the backup folder was touched")
            return real(path, *args, **kwargs)

        return call

    for owner, name in ((os, "stat"), (os, "lstat"), (Path, "resolve")):
        monkeypatch.setattr(owner, name, refusing(getattr(owner, name)))

    settings = Settings(data_dir=tmp_path / "data")

    assert settings.backup_folder == folder
    load_server_key(settings)
