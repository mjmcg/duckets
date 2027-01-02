import json
import os
import stat
from dataclasses import dataclass, replace
from pathlib import Path

import pytest

from duckets.households import store as store_module
from duckets.households.errors import HouseholdNameTaken
from duckets.households.registry import HouseholdRegistry
from duckets.households.store import (
    HouseholdEntry,
    HouseholdList,
    HouseholdListError,
    household_name_key,
    valid_id,
    valid_name,
)

# Line and paragraph separators, and characters that draw nothing: each one, or a range's two ends.
HIDDEN = (
    *("\u2028", "\u2029", "\u034f", "\u115f", "\u1160", "\u17b4", "\u17b5", "\u2065", "\u2800"),
    *("\u3164", "\uffa0", "\ufff0", "\ufff8", "\U000e0000", "\U000e00ff"),
    *("\U000e01f0", "\U000e0fff"),
)
VARIATION_MARKS = (*("\u180b", "\u180d", "\u180f", "\ufe00", "\ufe0f", "\U000e0100", "\U000e01ef"),)
# A red heart, a keycap one, and a Japanese name written with a particular form of its character.
MARKED_NAMES = ("\u2764\ufe0f", "1\ufe0f\u20e3", "\u845b\U000e0100")
ONLY_MARKS = (*VARIATION_MARKS, "\ufe0f\ufe0f", "\ufe0f \ufe0f")


def code_point(char):
    return "-".join(f"U+{ord(each):04X}" for each in char)


FIRST = HouseholdEntry(
    id="0123456789abcdef", file="households/0123456789abcdef.sqlite3", name="First household"
)
SECOND = HouseholdEntry(
    id="fedcba9876543210", file="households/fedcba9876543210.sqlite3", name="Second household"
)


def test_store_round_trip(settings):
    store = HouseholdList(settings)

    store.add(FIRST)
    store.add(SECOND)

    assert store.entries() == [FIRST, SECOND]
    assert store.get(FIRST.id) == FIRST
    assert store.get("0000000000000000") is None


def test_rename_keeps_the_order_and_the_other_entries(settings):
    store = HouseholdList(settings)
    store.add(FIRST)
    store.add(SECOND)

    store.rename(FIRST.id, "Renamed household")

    assert store.entries() == [replace(FIRST, name="Renamed household"), SECOND]


def test_store_absent_file_is_empty(settings):
    store = HouseholdList(settings)

    assert store.entries() == []
    assert store.get(FIRST.id) is None


def test_name_key_survives_case_folding(settings):
    first = "Μαΐου"
    second = first.upper()

    assert household_name_key(first) == household_name_key(second)
    registry = HouseholdRegistry(settings)
    try:
        registry.create(first)
        with pytest.raises(HouseholdNameTaken):
            registry.create(second)
    finally:
        registry.close()


@pytest.mark.skipif(os.name == "nt", reason="POSIX file modes")
def test_first_list_write_makes_private_dirs(settings, tmp_path):
    private_settings = settings.model_copy(update={"data_dir": tmp_path / "new-data"})

    HouseholdList(private_settings).add(FIRST)

    assert stat.S_IMODE(private_settings.data_dir.stat().st_mode) == 0o700
    assert stat.S_IMODE(private_settings.households_dir.stat().st_mode) == 0o700


def test_store_writes_atomically(settings, monkeypatch):
    store = HouseholdList(settings)
    store.add(FIRST)
    before = settings.list_path.read_bytes()

    def refuse_replace(_source, _destination):
        raise OSError("synthetic replace failure")

    monkeypatch.setattr(store_module.os, "replace", refuse_replace)
    with pytest.raises(OSError, match="^synthetic replace failure$"):
        store.add(SECOND)

    assert settings.list_path.read_bytes() == before
    assert set(settings.data_dir.iterdir()) == {settings.list_path, settings.households_dir}


@pytest.mark.skipif(os.name == "nt", reason="POSIX directory fsync")
def test_list_write_syncs_its_folder(settings, monkeypatch):
    real_fsync = store_module.os.fsync
    real_replace = store_module.os.replace
    events = []

    def record_fsync(descriptor):
        descriptor_info = os.fstat(descriptor)
        kind = "directory" if stat.S_ISDIR(descriptor_info.st_mode) else "file"
        if kind == "directory":
            folder_info = settings.data_dir.stat()
            assert (descriptor_info.st_dev, descriptor_info.st_ino) == (
                folder_info.st_dev,
                folder_info.st_ino,
            )
        events.append((kind, "sync"))
        real_fsync(descriptor)

    def record_replace(source, destination):
        events.append(("list", "replace"))
        real_replace(source, destination)

    monkeypatch.setattr(store_module.os, "fsync", record_fsync)
    monkeypatch.setattr(store_module.os, "replace", record_replace)

    HouseholdList(settings).add(FIRST)

    assert events == [("file", "sync"), ("list", "replace"), ("directory", "sync")]


@pytest.mark.skipif(os.name == "nt", reason="POSIX directory fsync")
def test_list_folder_sync_failure_preserves_replacement(settings, monkeypatch, caplog):
    real_fsync = store_module.os.fsync

    def fail_directory_sync(descriptor):
        if stat.S_ISDIR(os.fstat(descriptor).st_mode):
            raise OSError("private directory path")
        real_fsync(descriptor)

    monkeypatch.setattr(store_module.os, "fsync", fail_directory_sync)

    with caplog.at_level("WARNING", logger="duckets"):
        HouseholdList(settings).add(FIRST)

    assert HouseholdList(settings).entries() == [FIRST]
    assert "OSError" in caplog.text
    assert "private directory path" not in caplog.text


def test_list_holds_names(settings):
    HouseholdList(settings).add(FIRST)

    payload = json.loads(settings.list_path.read_text(encoding="utf-8"))

    assert set(payload) == {"version", "households"}
    assert payload == {
        "version": 1,
        "households": [{"id": FIRST.id, "file": FIRST.file, "name": FIRST.name}],
    }


def test_store_serializes_only_supported_entry_fields(settings):
    @dataclass(frozen=True)
    class ExtendedEntry(HouseholdEntry):
        private_name: str

    store = HouseholdList(settings)
    store.add(
        ExtendedEntry(
            id=FIRST.id,
            file=FIRST.file,
            name=FIRST.name,
            private_name="Example household",
        )
    )

    assert json.loads(settings.list_path.read_text(encoding="utf-8")) == {
        "version": 1,
        "households": [{"id": FIRST.id, "file": FIRST.file, "name": FIRST.name}],
    }
    assert store.entries() == [FIRST]


@pytest.mark.parametrize(
    "raw",
    [
        b"{not json",
        b'{"version":2,"households":[]}',
        b'{"version":true,"households":[]}',
        b'{"version":1.0,"households":[]}',
        b'{"version":"1","households":[]}',
        b"[]",
        b'{"version":1}',
        b'{"version":1,"households":[],"extra":1}',
        b'{"version":2,"version":1,"households":[]}',
        b'{"version":1,"households":[],"households":[]}',
        b'{"version":1,"households":{}}',
        b'{"version":1,"households":[[]]}',
        b'{"version":1,"households":[{"id":"0123456789abcdef","name":"Missing file"}]}',
        b'{"version":1,"households":[{"id":"0123456789abcdef","file":"households/'
        b'0123456789abcdef.sqlite3","name":"Extra field","extra":1}]}',
        b'{"version":1,"households":[{"id":1,"file":"households/0123456789abcdef.sqlite3",'
        b'"name":"Bad id type"}]}',
        b'{"version":1,"households":[{"id":"0123456789abcdef","file":1,"name":"Bad file type"}]}',
        b'{"version":1,"households":[{"id":"../x","file":"households/../x.sqlite3",'
        b'"name":"Bad id"}]}',
        b'{"version":1,"households":[{"id":"0123456789abcdef","file":"elsewhere.sqlite3",'
        b'"name":"Bad file"}]}',
        (
            b'{"version":1,"households":[{"id":"0123456789abcdef",'
            b'"file":"households/0123456789abcdef.sqlite3","name":"First"},{"id":'
            b'"0123456789abcdef","file":"households/0123456789abcdef.sqlite3","name":"Second"}]}'
        ),
        b"\xff\xfe",
        pytest.param(
            b'{"version":' + (b"1" * 5000) + b',"households":[]}',
            id="oversized-number",
        ),
        pytest.param(
            b'{"version":1,"households":' + (b"[" * 2000) + b"]" * 2000 + b"}",
            id="deep-json",
        ),
    ],
)
def test_unreadable_list_refused(settings, raw):
    settings.data_dir.mkdir(parents=True)
    settings.list_path.write_bytes(raw)

    with pytest.raises(HouseholdListError) as exc_info:
        HouseholdList(settings).entries()

    assert str(exc_info.value) == "The household list can't be read."
    assert exc_info.value.__cause__ is None
    assert exc_info.value.__context__ is None
    assert exc_info.value.__suppress_context__


@pytest.mark.parametrize(
    ("name_a", "name_b"),
    [
        (None, None),
        ("", "Valid household"),
        ("   ", "Valid household"),
        (" surrounded ", "Valid household"),
        ("x" * 101, "Valid household"),
        ("bad\nname", "Valid household"),
        ("\u200b", "Valid household"),
        ("Smith", " smith "),
        ("Smith", "SMITH"),
        ("caf\u00e9", "cafe\u0301"),
        ("\ud800", "Valid household"),
        (123, "Valid household"),
    ],
)
def test_list_refuses_bad_names(settings, name_a, name_b):
    settings.data_dir.mkdir(parents=True)
    entries = [
        {
            "id": FIRST.id,
            "file": FIRST.file,
            **({"name": name_a} if name_a is not None else {}),
        },
        {
            "id": SECOND.id,
            "file": SECOND.file,
            **({"name": name_b} if name_b is not None else {}),
        },
    ]
    settings.list_path.write_text(
        json.dumps({"version": 1, "households": entries}), encoding="utf-8"
    )

    with pytest.raises(HouseholdListError, match="^The household list can't be read\\.$"):
        HouseholdList(settings).entries()


@pytest.mark.parametrize("char", HIDDEN, ids=code_point)
def test_a_name_holds_nothing_hidden(char):
    assert not valid_name(f"Sam{char}ple")
    assert not valid_name(char)


@pytest.mark.parametrize(
    "name",
    [
        *MARKED_NAMES,
        *(f"Sam{mark}ple" for mark in VARIATION_MARKS),
        # The characters on either side of the ones refused.
        *(f"Sam{char}ple" for char in "\u034e\u0350\u115e\u1161\u17b3\u17b6\u27ff\u2801\u3163"),
        *(f"Sam{char}ple" for char in "\u3165\uff9f\uffa1\uffef\ufffc\U000e1000"),
    ],
    ids=code_point,
)
def test_a_name_may_hold_a_mark_or_a_neighbour_of_a_hidden_character(name):
    assert valid_name(name)


@pytest.mark.parametrize("name", ONLY_MARKS, ids=code_point)
def test_a_name_of_only_variation_marks_is_refused(name):
    assert not valid_name(name)


@pytest.mark.parametrize("name", [*HIDDEN, *ONLY_MARKS], ids=code_point)
def test_a_list_with_an_old_name_still_works(settings, name):
    # A separator can't end a saved name, so give those two something either side.
    name = f"Sam{name}ple" if name in "\u2028\u2029" else name
    old = HouseholdEntry(id=FIRST.id, file=FIRST.file, name=name)
    settings.data_dir.mkdir(parents=True)
    payload = {"version": 1, "households": [{"id": old.id, "file": old.file, "name": old.name}]}
    settings.list_path.write_text(json.dumps(payload), encoding="utf-8")
    store = HouseholdList(settings)

    assert store.entries() == [old]
    store.add(SECOND)
    assert store.entries() == [old, SECOND]
    store.remove(SECOND.id)
    assert store.entries() == [old]


def test_add_refuses_listed_id(settings):
    store = HouseholdList(settings)
    store.add(FIRST)

    with pytest.raises(ValueError, match="already listed"):
        store.add(FIRST)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("0123456789abcdef", True),
        ("../x", False),
        ("0123456789ABCDEF", False),
        ("0123456789abcde", False),
        ("0123456789abcdef0", False),
        ("0123456789abcde\n", False),
        ("0123456789abcdef\n", False),
        (123, False),
        (Path("0123456789abcdef"), False),
        (None, False),
    ],
)
def test_valid_id(value, expected):
    assert valid_id(value) is expected
