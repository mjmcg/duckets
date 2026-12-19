import importlib.util
import logging
import stat
import sys
from collections.abc import Iterable
from pathlib import Path

import pytest

COMMENT = "# account numbers from Quicken (added by Duckets)"


@pytest.fixture
def denylist(tmp_path: Path) -> Path:
    path = tmp_path / "denylist.txt"
    path.write_text("# private\nAlice Example\n", encoding="utf-8")
    path.chmod(0o600)
    return path


def add_numbers(path: Path, numbers: Iterable[str | None]) -> int:
    from duckets.importers.denylist import add_account_numbers

    return add_account_numbers(path, numbers)


def test_adds_full_numbers_once(denylist: Path):
    assert add_numbers(denylist, ["123456789", "123456789", "987654321"]) == 2
    assert denylist.read_text(encoding="utf-8").endswith(f"{COMMENT}\n123456789\n987654321\n")
    assert add_numbers(denylist, ["123456789"]) == 0
    assert denylist.read_text(encoding="utf-8").splitlines().count(COMMENT) == 1
    assert add_numbers(denylist, ["123456"]) == 1
    assert denylist.read_text(encoding="utf-8").splitlines()[-4:] == [
        COMMENT,
        "123456789",
        "987654321",
        "123456",
    ]


def test_skips_short_and_masked(denylist: Path):
    original = denylist.read_bytes()
    assert (
        add_numbers(denylist, ["1234", "XXXX5678", "12-34", None, "", "****567890", "12345\u0666"])
        == 0
    )
    assert denylist.read_bytes() == original


def test_normalizes_spaces_and_dashes(denylist: Path):
    assert add_numbers(denylist, ["1234 5678 90"]) == 1
    assert denylist.read_text(encoding="utf-8").endswith("\n1234567890\n")
    assert add_numbers(denylist, ["1234-5678-90"]) == 0


def test_existing_entry_in_other_form_not_added(denylist: Path):
    with denylist.open("a", encoding="utf-8") as file:
        file.write("\n  1234-567-890  \n")
    original = denylist.read_bytes()
    assert add_numbers(denylist, ["1234567890"]) == 0
    assert denylist.read_bytes() == original


def test_keeps_mode_600(denylist: Path):
    assert add_numbers(denylist, ["123456789"]) == 1
    assert stat.S_IMODE(denylist.stat().st_mode) == 0o600


def test_missing_file_creates_nothing(tmp_path: Path):
    path = tmp_path / "missing.txt"
    assert add_numbers(path, ["123456789"]) == 0
    assert not path.exists()


def test_file_without_trailing_newline(denylist: Path):
    denylist.write_text("Alice Example", encoding="utf-8")
    assert add_numbers(denylist, ["123456789"]) == 1
    assert denylist.read_text(encoding="utf-8").splitlines() == [
        "Alice Example",
        COMMENT,
        "123456789",
    ]


def test_prints_nothing(
    denylist: Path, capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture
):
    numbers = ["123456789", "987654321"]
    with caplog.at_level(logging.DEBUG):
        assert add_numbers(denylist, numbers) == 2
    captured = capsys.readouterr()
    assert captured.out == captured.err == ""
    assert all(number not in record.getMessage() for record in caplog.records for number in numbers)


def test_added_entries_load_in_the_guard(denylist: Path, monkeypatch: pytest.MonkeyPatch):
    script = Path(__file__).resolve().parents[2] / "scripts" / "guard" / "datacheck.py"
    spec = importlib.util.spec_from_file_location("datacheck", script)
    assert spec is not None and spec.loader is not None
    datacheck = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "datacheck", datacheck)
    spec.loader.exec_module(datacheck)

    assert add_numbers(denylist, ["123456789"]) == 1
    assert "123456789" in datacheck.load_denylist(denylist)
