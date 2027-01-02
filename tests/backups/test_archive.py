import errno
import json
import os
import stat
import struct
import threading
import zipfile
from datetime import UTC, datetime, timedelta

import pytest

from duckets.backups import archive
from duckets.backups.archive import (
    ACCOUNTS,
    Backup,
    Manifest,
    UnreadableBackup,
    Why,
    backup_paths,
    delete_leftovers,
    extract,
    find_backup,
    list_backups,
    read_backup,
    write_archive,
)

FIRST, SECOND = "0123456789abcdef", "fedcba9876543210"
MADE_AT = datetime(2027, 1, 2, 3, 4, 5, tzinfo=UTC)
NAME = "duckets-full-20270102T030405Z-daily.zip"
CONTENTS = {ACCOUNTS: b"accounts " * 500, FIRST: b"first " * 500, SECOND: b"second " * 500}

posix = pytest.mark.skipif(os.name == "nt", reason="POSIX files and permissions")


def _manifest(made_at=MADE_AT, why=Why.DAILY, households=(FIRST, SECOND), problems=None):
    return Manifest(made_at, why, "0.1.0", households, problems or {})


@pytest.fixture
def folder(tmp_path):
    folder = tmp_path / "nas"
    folder.mkdir()
    return folder


@pytest.fixture
def make(tmp_path, folder):
    """Write a backup of made-up bytes: this layer never looks inside a database."""

    def make(manifest=None, into=folder, ids=(ACCOUNTS, FIRST, SECOND)):
        files = {}
        for id_ in ids:
            files[id_] = tmp_path / f"{id_}.copy"
            files[id_].write_bytes(CONTENTS[id_])
        return write_archive(into, manifest or _manifest(), files)

    return make


def _raw_manifest(**changes):
    shape = {
        "format": 1,
        "duckets": "0.1.0",
        "made_at": "20270102T030405Z",
        "why": "daily",
        "households": [FIRST, SECOND],
        "problems": {},
    }
    return json.dumps({**shape, **changes}).encode()


def _entries(manifest=None):
    return [
        ("manifest.json", manifest or _raw_manifest()),
        ("install.sqlite3", CONTENTS[ACCOUNTS]),
        (f"households/{FIRST}.sqlite3", CONTENTS[FIRST]),
        (f"households/{SECOND}.sqlite3", CONTENTS[SECOND]),
    ]


def _craft(path, entries, compression=zipfile.ZIP_STORED):
    with zipfile.ZipFile(path, "w", compression) as crafted:
        for name, data in entries:
            crafted.writestr(name, data)
    return path


def test_write_then_read(make, folder, tmp_path):
    made = make()

    assert made == Backup(folder / NAME, MADE_AT, Why.DAILY, _manifest())
    assert made.name == NAME
    assert read_backup(folder / NAME) == made
    assert os.listdir(folder) == [NAME]
    if os.name != "nt":
        assert stat.S_IMODE((folder / NAME).stat().st_mode) == 0o600
    with zipfile.ZipFile(folder / NAME) as written:
        assert {info.compress_type for info in written.infolist()} == {zipfile.ZIP_STORED}
    for id_, contents in CONTENTS.items():
        target = tmp_path / f"{id_}.back"
        extract(made, id_, target)
        assert target.read_bytes() == contents
        if os.name != "nt":
            assert stat.S_IMODE(target.stat().st_mode) == 0o600


def test_manifest_has_only_these_keys(make, folder):
    make(_manifest(problems={FIRST: "damaged", SECOND: "missing"}), ids=(ACCOUNTS,))

    with zipfile.ZipFile(folder / NAME) as written:
        assert json.loads(written.read("manifest.json")) == {
            "format": 1,
            "duckets": "0.1.0",
            "made_at": "20270102T030405Z",
            "why": "daily",
            "households": [FIRST, SECOND],
            "problems": {FIRST: "damaged", SECOND: "missing"},
        }
        assert sorted(written.namelist()) == ["install.sqlite3", "manifest.json"]


def test_a_backup_past_two_gigabytes_reads_back(make, folder, tmp_path, monkeypatch):
    """Past that size a ZIP keeps its true numbers in an extra record. Pretend the size is small."""
    monkeypatch.setattr(zipfile, "ZIP64_LIMIT", 1000)
    made = make()
    monkeypatch.undo()

    assert (folder / NAME).read_bytes()[-42:-38] == b"PK\x06\x07"
    assert read_backup(folder / NAME) == made
    extract(made, SECOND, tmp_path / "back")
    assert (tmp_path / "back").read_bytes() == CONTENTS[SECOND]


def _rename(name):
    def change(path):
        return path.rename(path.with_name(name))

    return change


def _bytes(change):
    def apply(path):
        data = bytearray(path.read_bytes())
        path.write_bytes(change(data) or data)
        return path

    return apply


def _put(position, value):
    def change(data):
        data[position : position + len(value)] = value

    return _bytes(change)


def _end_record(**changes):
    """Rewrite the ZIP's end record, whose numbers `zipfile` believes."""

    def change(data):
        fields = ["signature", "disk", "start", "here", "count", "length", "offset", "comment"]
        values = dict(zip(fields, struct.unpack("<4s4H2LH", data[-22:]), strict=True))
        data[-22:] = struct.pack("<4s4H2LH", *{**values, **changes}.values())

    return _bytes(change)


def _directory_entry(position, value):
    """Change the first entry in the ZIP's own directory."""

    def change(data):
        start = data.index(b"PK\x01\x02") + position
        data[start : start + len(value)] = value

    return _bytes(change)


def _crafted(*args, **kwargs):
    return lambda path: _craft(path, *args, **kwargs)


def _with_manifest(raw):
    return _crafted(_entries(raw))


def _encrypted_flag(data):
    data[data.index(b"PK\x01\x02") + 8] |= 1


def _double_an_entry(path):
    with pytest.warns(UserWarning, match="Duplicate name"):
        return _craft(path, [*_entries(), _entries()[-1]])


def _claim_a_far_record(data):
    """A locator that points at another ZIP64 record than the one checked."""
    record = struct.pack("<4sQ2H2L4Q", b"PK\x06\x06", 44, 45, 45, 0, 0, 4, 4, 1, 1)
    return data[:-22] + record + struct.pack("<4sLQL", b"PK\x06\x07", 0, 5, 1) + data[-22:]


@pytest.mark.parametrize(
    "spoil",
    [
        # Its name.
        pytest.param(_rename("holiday.zip"), id="another-name"),
        pytest.param(_rename(f"{NAME}.part"), id="unfinished-name"),
        pytest.param(_rename("duckets-full-20271302T030405Z-daily.zip"), id="month-13"),
        pytest.param(_rename("duckets-full-20270102T030406Z-daily.zip"), id="renamed-time"),
        pytest.param(_rename("duckets-full-20270102T030405Z-hand.zip"), id="renamed-reason"),
        # Its end record.
        pytest.param(_bytes(lambda data: data[: len(data) // 2]), id="cut-off"),
        pytest.param(_bytes(lambda data: data[:10]), id="ten-bytes"),
        pytest.param(_bytes(lambda data: b" "), id="one-byte"),
        pytest.param(_bytes(lambda data: data + b"more"), id="bytes-after-the-end"),
        pytest.param(_end_record(comment=5), id="comment"),
        pytest.param(_end_record(count=1001), id="says-1001-entries"),
        pytest.param(_end_record(length=2**32 - 1), id="huge-directory"),
        pytest.param(_end_record(offset=2**32 - 1), id="directory-past-the-end"),
        pytest.param(_end_record(offset=1), id="directory-moved"),
        pytest.param(_bytes(lambda data: b"junk" + data), id="bytes-before-the-start"),
        pytest.param(_bytes(_claim_a_far_record), id="false-zip64-record"),
        # Its entries.
        pytest.param(_crafted(_entries()[:-1]), id="household-not-there"),
        pytest.param(_crafted(_entries()[1:]), id="no-manifest"),
        pytest.param(_crafted([_entries()[0], *_entries()[2:]]), id="no-accounts-file"),
        pytest.param(_crafted([*_entries(), ("extra.txt", b"extra")]), id="extra-entry"),
        pytest.param(_double_an_entry, id="entry-twice"),
        pytest.param(_crafted([*_entries(), ("../../evil", b"evil")]), id="path-outside"),
        pytest.param(_crafted([*_entries(), ("households/", b"")]), id="folder-entry"),
        pytest.param(
            _crafted(
                [*_entries()[:-1], (f"households/{SECOND.upper()}.sqlite3", CONTENTS[SECOND])]
            ),
            id="id-in-capitals",
        ),
        pytest.param(_crafted(_entries(), zipfile.ZIP_DEFLATED), id="compressed"),
        pytest.param(_bytes(_encrypted_flag), id="zip-encryption"),
        pytest.param(_directory_entry(24, struct.pack("<L", 2**31)), id="false-size"),
        pytest.param(_directory_entry(20, struct.pack("<2L", 10**6, 10**6)), id="too-large"),
        pytest.param(_directory_entry(42, struct.pack("<L", 2**32 - 2)), id="entry-past-the-end"),
        pytest.param(_directory_entry(42, struct.pack("<L", 7)), id="entry-moved"),
        pytest.param(_put(0, b"XX"), id="no-local-header"),
        pytest.param(_put(60, b"\xff"), id="manifest-byte-changed"),
        # Its manifest.
        pytest.param(_with_manifest(b" " * 65536), id="manifest-of-64-kb"),
        pytest.param(_with_manifest(b"not json"), id="not-json"),
        pytest.param(_with_manifest(b"[" * 60000), id="deep-json"),
        pytest.param(_with_manifest(b"[]"), id="not-an-object"),
        pytest.param(_with_manifest(_raw_manifest(format=2)), id="format-2"),
        pytest.param(_with_manifest(_raw_manifest(format=True)), id="format-true"),
        pytest.param(_with_manifest(_raw_manifest(name="Marmoset")), id="extra-key"),
        pytest.param(
            _with_manifest(_raw_manifest().replace(b'{"format"', b'{"why": "hand", "format"')),
            id="key-twice",
        ),
        pytest.param(_with_manifest(_raw_manifest(duckets=1)), id="version-not-text"),
        pytest.param(_with_manifest(_raw_manifest(made_at="20270102T030406Z")), id="other-time"),
        pytest.param(_with_manifest(_raw_manifest(why="hand")), id="other-reason"),
        pytest.param(_with_manifest(_raw_manifest(households={})), id="households-not-a-list"),
        pytest.param(
            _with_manifest(_raw_manifest(households=[FIRST, SECOND, "../x"])), id="bad-id"
        ),
        pytest.param(
            _with_manifest(_raw_manifest(households=[FIRST, SECOND, SECOND])), id="id-twice"
        ),
        pytest.param(_with_manifest(_raw_manifest(households=[[], SECOND])), id="id-not-text"),
        pytest.param(_with_manifest(_raw_manifest(problems=[])), id="problems-not-an-object"),
        pytest.param(_with_manifest(_raw_manifest(problems={FIRST: "fine"})), id="other-problem"),
        pytest.param(_with_manifest(_raw_manifest(problems={FIRST: []})), id="problem-not-text"),
        pytest.param(
            _with_manifest(_raw_manifest(problems={"a" * 16: "damaged"})), id="unlisted-problem"
        ),
        pytest.param(
            _with_manifest(_raw_manifest(problems={ACCOUNTS: "missing"})), id="missing-but-there"
        ),
        pytest.param(
            _with_manifest(_raw_manifest(problems={FIRST: "damaged"})), id="damaged-but-there"
        ),
    ],
)
def test_read_refuses(make, folder, tmp_path, spoil):
    good = make()
    path = spoil(good.path)

    with pytest.raises(UnreadableBackup) as raised:
        read_backup(path)

    assert raised.value.args == ()
    assert raised.value.__cause__ is raised.value.__context__ is None
    if path.name == NAME:  # Checked again on the way out: it may have changed since it was listed.
        with pytest.raises(UnreadableBackup):
            extract(good, FIRST, tmp_path / "back")


def test_a_crafted_file_of_the_right_shape_is_read(folder):
    """Otherwise the refusals above could come from the crafting."""
    path = _craft(folder / NAME, _entries())

    assert read_backup(path) == Backup(path, MADE_AT, Why.DAILY, _manifest())


@pytest.mark.parametrize("limit", ["count", "size"])
def test_many_entries_are_refused_before_zipfile_opens_it(folder, monkeypatch, limit):
    width = 1 if limit == "count" else 100
    path = _craft(folder / NAME, [(f"{number:0{width}}", b"") for number in range(1001)])
    if limit == "size":
        _end_record(count=4)(path)  # A false count, so only the directory's size gives it away.
    opened = []
    monkeypatch.setattr(zipfile, "ZipFile", lambda *args, **_kwargs: opened.append(args))

    with pytest.raises(UnreadableBackup):
        read_backup(path)

    assert opened == []


@pytest.fixture
def both(settings, folder, make):
    """A set folder and the default one, with a backup of their own and one name in both."""
    settings.backup_dir = folder
    settings.data_dir.mkdir()
    settings.default_backup_folder.mkdir()
    for into in (folder, settings.default_backup_folder):
        make(into=into)
    make(_manifest(why=Why.HAND))
    make(_manifest(why=Why.UPDATE), into=settings.default_backup_folder)
    return settings


def test_find_backup(both, folder):
    default = both.default_backup_folder
    update, by_hand = (NAME.replace("daily", why) for why in ("update", "hand"))

    assert find_backup(both, by_hand) == folder / by_hand
    assert find_backup(both, update) == default / update
    assert find_backup(both, NAME) == folder / NAME
    assert backup_paths(both, NAME) == [folder / NAME, default / NAME]
    both.backup_dir = folder / "missing"
    assert find_backup(both, NAME) == default / NAME
    assert find_backup(both, by_hand) is None


@posix
def test_find_backup_never_takes_a_name_as_a_path(both, folder, tmp_path):
    (folder / "notes.txt").write_bytes(b"not a backup")
    (folder / f"{NAME}.part").write_bytes(b"half a backup")
    linked = NAME.replace("daily", "delete")
    (folder / linked).symlink_to(folder / NAME)
    (folder / "inside").mkdir()
    inside = NAME.replace("daily", "restore")
    (folder / NAME).rename(folder / "inside" / inside)

    for name in (
        *("../x", f"../{folder.name}/{NAME}", str(both.default_backup_folder / NAME)),
        *("notes.txt", f"{NAME}.part", linked, inside, f"inside/{inside}", "", ".", f"./{NAME}"),
        *(NAME.upper(), f"{NAME}\n", f"{NAME}\0"),
    ):
        assert find_backup(both, name) is None


def test_find_backup_in_a_folder_that_cannot_be_listed(both, tmp_path):
    both.backup_dir = tmp_path / "file"
    both.backup_dir.write_bytes(b"a file")

    with pytest.raises(OSError):
        find_backup(both, NAME)


@posix
@pytest.mark.parametrize("kind", ["link", "pipe"])
def test_a_file_swapped_after_it_was_looked_at_is_refused(make, folder, tmp_path, kind):
    """What counts is the file that's opened, whatever the path held a moment before."""
    path = make().path
    looked_at = path.lstat()
    elsewhere = path.rename(tmp_path / NAME)
    if kind == "link":
        path.symlink_to(elsewhere)
    else:
        os.mkfifo(path)
    outcome = []

    def read():
        try:
            outcome.append(read_backup(path))
        except Exception as error:
            outcome.append(type(error))

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(archive.Path, "lstat", lambda _self: looked_at)
        reader = threading.Thread(target=read, daemon=True)
        reader.start()
        reader.join(2)
        waiting = reader.is_alive()
        if waiting:  # Opening a pipe waits for a writer: be one, so that the thread ends.
            os.close(os.open(path, os.O_WRONLY | os.O_NONBLOCK))
            reader.join(2)

    assert not waiting
    assert outcome == [UnreadableBackup]


@posix
@pytest.mark.parametrize("kind", ["missing", "link", "link-without-the-flag", "folder", "pipe"])
def test_only_a_regular_file_is_read(make, tmp_path, folder, monkeypatch, kind):
    path = folder / NAME
    if kind.startswith("link"):
        make()
        path.rename(tmp_path / NAME)
        path.symlink_to(tmp_path / NAME)
        if kind == "link-without-the-flag":  # As on Windows.
            monkeypatch.delattr(os, "O_NOFOLLOW")
    elif kind == "folder":
        path.mkdir()
    elif kind == "pipe":
        os.mkfifo(path)

    with pytest.raises(UnreadableBackup):
        read_backup(path)


def test_a_disk_error_on_opening_is_not_a_bad_backup(make, monkeypatch):
    made = make()

    def drop_out(path, *_args):
        raise OSError(errno.ENXIO, "synthetic", str(path))

    with monkeypatch.context() as patch:
        patch.setattr(os, "open", drop_out)
        with pytest.raises(OSError, match="synthetic"):
            read_backup(made.path)


def test_a_changed_byte_in_a_database_is_found_on_the_way_out(make, folder, tmp_path):
    made = make()
    data = bytearray(made.path.read_bytes())
    data[data.index(CONTENTS[FIRST]) + 100] ^= 1
    made.path.write_bytes(data)

    assert read_backup(made.path) == made  # Listing reads the manifest only.
    with pytest.raises(UnreadableBackup):
        extract(made, FIRST, tmp_path / "back")
    assert not (tmp_path / "back").exists()  # Part of a database must never look like a whole one.
    extract(made, SECOND, tmp_path / "second")


def test_a_disk_that_fills_up_on_the_way_out_keeps_nothing(make, tmp_path, monkeypatch):
    made = make()

    def fill_up(_source, target, _length):
        target.write(b"half")
        raise OSError(errno.ENOSPC, "synthetic")

    monkeypatch.setattr(archive.shutil, "copyfileobj", fill_up)
    with pytest.raises(OSError, match="synthetic"):
        extract(made, FIRST, tmp_path / "back")

    assert not (tmp_path / "back").exists()


def test_extract_never_writes_over_a_file(make, tmp_path):
    made = make()
    (tmp_path / "back").write_bytes(b"kept")

    with pytest.raises(FileExistsError):
        extract(made, FIRST, tmp_path / "back")

    assert (tmp_path / "back").read_bytes() == b"kept"


def test_extract_refuses_what_the_backup_does_not_have(make, tmp_path):
    made = make(_manifest(problems={SECOND: "missing"}), ids=(ACCOUNTS, FIRST))

    for number, id_ in enumerate((SECOND, "a" * 16, "../../evil", "manifest.json")):
        with pytest.raises(UnreadableBackup):
            extract(made, id_, tmp_path / f"back-{number}")


def test_a_share_that_drops_out_is_not_a_bad_backup(make, settings, folder, tmp_path, monkeypatch):
    settings.backup_dir = folder
    made = make()

    def drop_out(*_args, **_kwargs):
        raise OSError(errno.EIO, "synthetic")

    monkeypatch.setattr(zipfile.ZipFile, "open", drop_out)

    for read in (
        lambda: read_backup(made.path),
        lambda: extract(made, FIRST, tmp_path / "back"),
        lambda: list_backups(settings),
    ):
        with pytest.raises(OSError, match="synthetic"):
            read()


@pytest.mark.parametrize("failure", ["rename", "sync", "read-back", "wrong-files"])
def test_a_failed_write_leaves_no_backup(make, folder, monkeypatch, failure):
    def fail(*_args):
        raise OSError(errno.EIO, "synthetic")

    expected, ids = OSError, (ACCOUNTS, FIRST, SECOND)
    if failure == "rename":
        monkeypatch.setattr(os, "replace", fail)
    elif failure == "sync":
        monkeypatch.setattr(os, "fsync", fail)
    elif failure == "read-back":
        monkeypatch.setattr(zipfile.ZipFile, "testzip", lambda _self: "install.sqlite3")
        expected = UnreadableBackup
    else:
        expected, ids = UnreadableBackup, (ACCOUNTS, FIRST)

    with pytest.raises(expected):
        make(ids=ids)

    assert os.listdir(folder) == []


def test_the_whole_file_is_read_back_before_it_gets_its_name(make, folder, monkeypatch):
    """What's written can differ from what was meant, as on a failing disk."""
    real = os.fsync

    def damage_then_sync(descriptor):
        [part] = folder.glob("*.part")
        data = bytearray(part.read_bytes())
        data[data.index(CONTENTS[SECOND]) + 100] ^= 1
        with part.open("r+b") as file:
            file.write(data)
        real(descriptor)

    monkeypatch.setattr(os, "fsync", damage_then_sync)

    with pytest.raises(UnreadableBackup):
        make()

    assert os.listdir(folder) == []


def test_a_folder_that_cannot_be_synced_still_has_the_backup(make, folder, monkeypatch, caplog):
    """Some network shares refuse to sync a folder."""
    real = os.fsync

    def refuse_folders(descriptor):
        if stat.S_ISDIR(os.fstat(descriptor).st_mode):
            raise OSError(errno.EINVAL, "synthetic", str(folder))
        real(descriptor)

    monkeypatch.setattr(os, "fsync", refuse_folders)

    assert make().path.is_file()
    assert str(folder) not in caplog.text


def test_leftovers_of_our_own_form_are_deleted(make, folder, tmp_path):
    made = make()
    left_over = folder / "duckets-full-20270102T030406Z-hand.zip.part"
    others = ["holiday.zip.part", "duckets-full-20270102T030406Z-hand.zip.part2", "a.part"]
    for name in (left_over.name, *others):
        (folder / name).write_bytes(b"half")

    delete_leftovers(folder)
    delete_leftovers(tmp_path / "missing")

    assert sorted(os.listdir(folder)) == sorted([made.name, *others])


@posix
def test_list_ignores_other_files_and_links(make, folder, settings, tmp_path):
    settings.backup_dir = folder
    made = make()
    unreadable = folder / "duckets-full-20270103T030405Z-hand.zip"
    unreadable.write_bytes(b"half a backup")
    (folder / "holiday.zip").write_bytes(b"other")
    (folder / f"{NAME}.part").write_bytes(b"half")
    (folder / "duckets-full-20270104T030405Z-hand.zip").mkdir()
    elsewhere = make(_manifest(MADE_AT + timedelta(days=9)), into=tmp_path)
    (folder / elsewhere.name).symlink_to(elsewhere.path)

    assert list_backups(settings) == [
        Backup(unreadable, MADE_AT + timedelta(days=1), Why.HAND, None),
        made,
    ]


def test_list_reads_both_folders(make, folder, settings, tmp_path):
    settings.backup_dir = folder
    assert list_backups(settings) == []
    settings.default_backup_folder.mkdir(parents=True)

    old = make()
    newest = make(_manifest(MADE_AT + timedelta(days=2)))
    middle = make(_manifest(MADE_AT + timedelta(days=1)), into=settings.default_backup_folder)
    assert list_backups(settings) == [newest, middle, old]

    settings.backup_dir = tmp_path / "missing"
    assert list_backups(settings) == [middle]


@pytest.mark.parametrize("same", ["not-set", "set-to-default", "default-is-a-link", "set-to-link"])
def test_one_folder_is_listed_once(make, folder, settings, tmp_path, same):
    """Listed twice, a good backup would look like a spare one to the clean-up."""
    default = settings.default_backup_folder
    settings.data_dir.mkdir()
    if same == "default-is-a-link":
        default.symlink_to(folder, target_is_directory=True)
        settings.backup_dir = folder
    else:
        default.mkdir()
        if same == "set-to-default":
            settings.backup_dir = default
        elif same == "set-to-link":
            settings.backup_dir = tmp_path / "link"
            settings.backup_dir.symlink_to(default, target_is_directory=True)

    make(into=default)

    assert [backup.name for backup in list_backups(settings)] == [NAME]


def test_a_folder_made_while_listing_is_listed_once(make, settings, monkeypatch):
    """The first backup makes the default folder, perhaps just after the list looked for it."""
    settings.default_backup_folder.mkdir(parents=True)
    make(into=settings.default_backup_folder)

    def not_there_yet(_self, _other):
        raise FileNotFoundError

    monkeypatch.setattr(archive.Path, "samefile", not_there_yet)

    assert [backup.name for backup in list_backups(settings)] == [NAME]


def test_good_for():
    def backup(manifest):
        return Backup(archive.Path(NAME), MADE_AT, Why.DAILY, manifest)

    whole = backup(_manifest())
    assert [whole.good_for(id_) for id_ in (ACCOUNTS, FIRST, SECOND, "a" * 16)] == [
        True,
        True,
        True,
        False,
    ]
    partly = backup(_manifest(problems={ACCOUNTS: "damaged", FIRST: "missing"}))
    assert [partly.good_for(id_) for id_ in (ACCOUNTS, FIRST, SECOND)] == [False, False, True]
    unreadable = backup(None)
    assert not any(unreadable.good_for(id_) for id_ in (ACCOUNTS, FIRST))
