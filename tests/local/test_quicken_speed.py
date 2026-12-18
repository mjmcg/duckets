"""The local benchmark measures and removes a representative synthetic history."""

import importlib.util
import re
import tempfile
from collections import Counter
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).parents[2] / "scripts" / "local" / "quicken_speed.py"


@pytest.fixture
def quicken_speed():
    spec = importlib.util.spec_from_file_location("quicken_speed", _SCRIPT)
    assert spec is not None and spec.loader is not None
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)
    return script


def test_quicken_speed_prints_times_and_counts_only(quicken_speed, tmp_path, monkeypatch, capsys):
    scratch = tmp_path / "tmp"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))

    assert quicken_speed.main(["--years", "1"]) == 0

    out = capsys.readouterr()
    lines = out.out.splitlines()
    assert out.err == ""
    assert len(lines) == 5
    for step, line in zip(("read", "import", "engine", "second read"), lines[:4], strict=True):
        assert re.fullmatch(rf"{step}: \d+\.\d s", line)
    assert lines[4] == "accounts: 30, transactions: 5000, lots: 600"
    assert list(scratch.iterdir()) == []


def test_quicken_speed_generates_representative_history(quicken_speed):
    history = quicken_speed._history(1)
    banking = [txn for txn in history.transactions if txn.ztype == 1]
    categories = {category.guid: category.parent for category in history.categories}
    leaves = set(categories) - set(categories.values())

    assert Counter(len(txn.lines) for txn in banking if len(txn.lines) > 1) == {2: 600, 3: 600}
    assert sum(any(line.tags for line in txn.lines) for txn in banking) == 380
    assert sum(txn.transfer is not None for txn in banking) == 200
    assert len(categories) == 60
    assert all(categories[categories[categories[leaf]]] is None for leaf in leaves)
    assert Counter(txn.position for txn in history.transactions if txn.ztype == 3) == {
        position.guid: 12 for position in history.positions
    }
    assert Counter(txn.position for txn in history.transactions if txn.ztype == 19) == {
        position.guid: 12 for position in history.positions
    }
    assert len(history.positions) == 50
    assert len(history.lot_assignments) == len(history.lots) == 600
    assert Counter(quote.security for quote in history.quotes) == {
        security.guid: 12 for security in history.securities
    }


def test_quicken_speed_times_named_calls_separately(quicken_speed, tmp_path, monkeypatch):
    events = []

    def clock():
        events.append("clock")
        return len(events)

    def record(target, name):
        original = getattr(target, name)

        def observed(*args, **kwargs):
            events.append(name)
            return original(*args, **kwargs)

        monkeypatch.setattr(target, name, observed)

    monkeypatch.setattr(quicken_speed, "perf_counter", clock)
    record(quicken_speed, "migrate")
    record(quicken_speed, "import_quicken")
    record(quicken_speed, "run_engine")
    record(quicken_speed.pipeline, "_read_bundle")
    record(quicken_speed.pipeline, "read_quicken_now")

    quicken_speed._benchmark(tmp_path, 1)

    assert events == [
        "migrate",
        "clock",
        "_read_bundle",
        "clock",
        "clock",
        "import_quicken",
        "clock",
        "clock",
        "run_engine",
        "clock",
        "clock",
        "read_quicken_now",
        "_read_bundle",
        "clock",
    ]
