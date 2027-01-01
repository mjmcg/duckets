import base64
import os
import sys
import traceback
from functools import partial
from pathlib import Path

import pytest

from duckets.auth.directory import UserDirectory
from duckets.households.registry import HouseholdRegistry
from duckets.settings import Settings
from tests.conftest import connect_accounts, write_key_file

NOT_SET = (
    "Duckets needs a server key. The README says how to make one; then set DUCKETS_KEY_FILE "
    "to its file."
)
UNREADABLE = "The server key file can't be read (DUCKETS_KEY_FILE)."
INVALID = "The server key file doesn't hold a valid key."
INSIDE = (
    "The server key file is inside the data folder, the backup folder or Duckets' own source "
    "folder. Keep it somewhere else, so a copy of any of them never includes the key."
)
WRONG_KEY = (
    "The server key doesn't open the accounts file. Either it isn't the key this data was made "
    "with, or the file is damaged."
)
CANNOT_OPEN = "The accounts file can't be opened right now. Try again."


def snapshot(folder):
    """Every path under a folder and the folder itself: mode, time and contents."""
    return {
        path: (
            path.lstat().st_mode,
            path.lstat().st_mtime_ns,
            path.read_bytes() if path.is_file() else None,
        )
        for path in (folder, *sorted(folder.rglob("*")))
    }


def openers():
    from duckets.keys import load_server_key

    return (
        load_server_key,
        HouseholdRegistry,
        partial(HouseholdRegistry, read_only=True),
        UserDirectory,
    )


def assert_refused(settings, message):
    """Every way in gives exactly this message, with no other error behind it."""
    from duckets.keys import ServerKeyError

    errors = []
    for opener in openers():
        with pytest.raises(ServerKeyError) as refused:
            opener(settings)
        assert str(refused.value) == message
        assert refused.value.__cause__ is None
        assert refused.value.__context__ is None
        errors.append(refused.value)
    return errors


def test_known_keys(tmp_path, monkeypatch):
    from duckets.keys import load_server_key

    key_file = tmp_path / "server.key"
    contents = b"\n  " + base64.b64encode(bytes(range(32))) + b" \r\n"
    key_file.write_bytes(contents.ljust(1024))  # The longest file accepted.
    monkeypatch.setenv("DUCKETS_KEY_FILE", str(key_file))

    key = load_server_key(Settings(data_dir=tmp_path / "data"))

    assert key.for_household("0123456789abcdef").hex() == (
        "db2a26ecd6a58db3f3441852de898e94842f1f65a57c9f3f0976b26514ce09c5"
    )
    assert key.for_accounts().hex() == (
        "67d7eada6d2cdd1236fd7292c9f5133b069b53ba3897b0e09413283e7f344c76"
    )


def _holding(contents):
    def make(outside, _data):
        path = outside / "server.key"
        path.write_bytes(contents)
        return path

    return make


def _folder(outside, _data):
    path = outside / "folder.key"
    path.mkdir()
    return path


def _pipe(outside, _data):
    path = outside / "pipe.key"
    os.mkfifo(path)
    return path


def _no_permission(outside, _data):
    path = write_key_file(outside / "server.key")
    path.chmod(0)
    return path


def _in_data_folder(_outside, data):
    (data / "keys").mkdir(parents=True)
    return write_key_file(data / "keys" / "server.key")


def _link_into_data_folder(outside, data):
    link = outside / "link.key"
    link.symlink_to(_in_data_folder(outside, data))
    return link


def _data_folder_in_other_case(outside, data):
    _in_data_folder(outside, data)
    return data.with_name(data.name.upper()) / "keys" / "server.key"


posix = pytest.mark.skipif(os.name == "nt", reason="POSIX files and permissions")


@pytest.mark.parametrize("data_exists", [False, True])
@pytest.mark.parametrize(
    ("make", "message"),
    [
        pytest.param(lambda _outside, _data: None, NOT_SET, id="not-set"),
        pytest.param(lambda outside, _data: outside / "no.key", UNREADABLE, id="missing"),
        pytest.param(lambda _outside, _data: "~nosuchuser/key", UNREADABLE, id="no-such-user"),
        pytest.param(_folder, UNREADABLE, id="folder"),
        pytest.param(_pipe, UNREADABLE, id="named-pipe", marks=posix),
        pytest.param(
            _no_permission,
            UNREADABLE,
            id="no-permission",
            marks=pytest.mark.skipif(
                os.name == "nt" or os.geteuid() == 0, reason="root can read every file"
            ),
        ),
        pytest.param(_holding(b""), INVALID, id="empty"),
        pytest.param(_holding(b"not a key"), INVALID, id="not-base64"),
        pytest.param(_holding(base64.b64encode(b"k" * 31)), INVALID, id="31-bytes"),
        pytest.param(_holding(base64.b64encode(b"k" * 33)), INVALID, id="33-bytes"),
        pytest.param(
            _holding(base64.b64encode(b"k" * 32)[:20] + b"!" + base64.b64encode(b"k" * 32)[20:]),
            INVALID,
            id="stray-character",
        ),
        pytest.param(
            _holding(base64.urlsafe_b64encode(b"\xff" * 32)), INVALID, id="not-standard-base64"
        ),
        pytest.param(
            _holding(base64.b64encode(b"k" * 32).ljust(1025) + b"junk"),
            INVALID,
            id="junk-past-the-limit",
        ),
        pytest.param(
            _holding(base64.b64encode(b"k" * 32).ljust(1025)), INVALID, id="spaces-past-the-limit"
        ),
        pytest.param(_in_data_folder, INSIDE, id="in-data-folder"),
        pytest.param(_link_into_data_folder, INSIDE, id="link-into-data-folder", marks=posix),
        pytest.param(
            _data_folder_in_other_case,
            INSIDE,
            id="data-folder-in-other-case",
            marks=pytest.mark.skipif(sys.platform != "darwin", reason="a Mac ignores letter case"),
        ),
        pytest.param(lambda _outside, _data: Path(__file__), INSIDE, id="in-source-folder"),
    ],
)
def test_bad_key_files_refused(tmp_path, monkeypatch, make, message, data_exists):
    outside, data = tmp_path / "outside", tmp_path / "data"
    outside.mkdir()
    if data_exists:
        (data / "households").mkdir(parents=True)
        (data / "households.json").write_text("{}", encoding="utf-8")
        (data / "households").chmod(0o755)
        data.chmod(0o755)
    key_file = make(outside, data)
    if key_file is None:
        monkeypatch.delenv("DUCKETS_KEY_FILE")
    else:
        monkeypatch.setenv("DUCKETS_KEY_FILE", str(key_file))
    before = snapshot(data) if data.exists() else None

    assert_refused(Settings(data_dir=data), message)

    assert (snapshot(data) if data.exists() else None) == before


@pytest.mark.parametrize(
    "place",
    [
        "inside",
        pytest.param("link-to-inside", marks=posix),
        pytest.param("link-from-inside", marks=posix),
    ],
)
def test_a_key_in_the_backup_folder_is_refused(tmp_path, monkeypatch, place):
    backups, outside = tmp_path / "nas" / "Backup", tmp_path / "outside"
    (backups / "keys").mkdir(parents=True)
    outside.mkdir()
    inner, outer = backups / "keys" / "server.key", outside / "server.key"
    if place == "inside":
        key_file = write_key_file(inner)
    elif place == "link-to-inside":
        write_key_file(inner)
        outer.symlink_to(inner)
        key_file = outer
    else:
        write_key_file(outer)
        inner.symlink_to(outer)
        key_file = inner
    monkeypatch.setenv("DUCKETS_KEY_FILE", str(key_file))
    monkeypatch.setenv("DUCKETS_BACKUP_DIR", str(backups))

    assert_refused(Settings(data_dir=tmp_path / "data"), INSIDE)


@posix
def test_a_key_path_that_goes_up_from_a_link_still_opens(settings, tmp_path):
    """`..` after a link means the folder above where it points, not above the link."""
    from duckets.keys import load_server_key

    (tmp_path / "real" / "sub").mkdir(parents=True)
    (tmp_path / "links").mkdir()
    (tmp_path / "links" / "sub").symlink_to(tmp_path / "real" / "sub", target_is_directory=True)
    settings.key_file = write_key_file(tmp_path / "real" / "server.key")
    expected = load_server_key(settings)
    write_key_file(tmp_path / "links" / "server.key")  # Another key, where the tidied text points.

    settings.key_file = tmp_path / "links" / "sub" / ".." / "server.key"

    assert load_server_key(settings) == expected


@pytest.mark.parametrize("problem", ["folder", "link", "busy"])
def test_accounts_file_that_cannot_be_opened_is_refused(settings, monkeypatch, problem):
    from duckets import keys
    from duckets.db.engine import connect_encrypted

    UserDirectory(settings).close()
    blocker = None
    if problem == "busy":
        blocker = connect_accounts(settings, isolation_level=None)
        blocker.execute("BEGIN EXCLUSIVE")
        monkeypatch.setattr(keys, "connect_encrypted", partial(connect_encrypted, timeout=0))
    else:
        aside = settings.install_db_path.rename(settings.data_dir / "aside")
        if problem == "folder":
            settings.install_db_path.mkdir()
        else:
            settings.install_db_path.symlink_to(aside)
    before = snapshot(settings.data_dir)
    try:
        assert_refused(settings, CANNOT_OPEN)
    finally:
        if blocker is not None:
            blocker.close()

    assert snapshot(settings.data_dir) == before


def _everything_said_by(error):
    """An error's text, arguments and traceback, and those of every error behind it."""
    said, seen, waiting = [], set(), [error]
    while waiting:
        error = waiting.pop()
        if error is None or id(error) in seen:
            continue
        seen.add(id(error))
        said += [str(error), repr(error), repr(error.args), *traceback.format_exception(error)]
        waiting += [error.__cause__, error.__context__]
    return "\n".join(said)


def _forms(secret):
    return (
        secret.hex(),
        secret.hex().upper(),
        repr(secret),
        base64.b64encode(secret).decode(),
    )


def test_key_never_shown(settings, tmp_path, monkeypatch):
    from duckets.keys import load_server_key

    directory = UserDirectory(settings)
    registry = HouseholdRegistry(settings)
    try:
        key = load_server_key(settings)
        secret = base64.b64decode(settings.key_file.read_bytes())
        household_id = registry.create("Example household")
        engine = registry.open(household_id).engine
        shown = "\n".join(
            [
                repr(key),
                str(key),
                f"{key}",
                repr(vars(registry)),
                repr(vars(directory)),
                repr(engine),
                repr(engine.url),
            ]
        )
        for value in (secret, key.for_accounts(), key.for_household(household_id)):
            assert not [form for form in _forms(value) if form in shown]
    finally:
        registry.close()
        directory.close()

    wrong = write_key_file(tmp_path / "wrong.key")
    truncated = tmp_path / "truncated.key"
    truncated.write_bytes(wrong.read_bytes().strip()[:-4])
    for key_file, message in ((wrong, WRONG_KEY), (truncated, INVALID)):
        monkeypatch.setenv("DUCKETS_KEY_FILE", str(key_file))
        contents = key_file.read_text(encoding="ascii").strip()
        secret = base64.b64decode(wrong.read_bytes())
        for error in assert_refused(Settings(data_dir=settings.data_dir), message):
            said = _everything_said_by(error)
            assert contents not in said
            assert str(key_file) not in said
            assert not [form for form in _forms(secret) if form in said]


def test_quicken_check_never_needs_the_install_key(tmp_path, monkeypatch, capsys):
    from tests.local.test_check_quicken import _synthetic_bundle, check_quicken

    monkeypatch.delenv("DUCKETS_KEY_FILE")
    monkeypatch.setenv("DUCKETS_DENYLIST", str(tmp_path / "denylist.txt"))
    (tmp_path / "denylist.txt").write_text("", encoding="utf-8")

    assert check_quicken.main([str(_synthetic_bundle(tmp_path))]) == 0
    assert capsys.readouterr().err == ""
