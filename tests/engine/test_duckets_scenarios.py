"""Duckets' own engine scenarios: Wealthfolio's schema plus opening states, business dates and
lot assignments, each carrying its own `expected:` block."""

from collections import Counter
from datetime import date
from decimal import Decimal as D

import pytest

from duckets.engine import (
    EngineError,
    Policy,
    RawAccount,
    RawFacts,
    RawOpeningLot,
    RawOpeningState,
    run,
)
from tests.engine.harness import DUCKETS, assert_subset, load_scenario, project_result

SCENARIOS = sorted(DUCKETS.glob("*.yaml"))


@pytest.mark.parametrize("path", SCENARIOS, ids=[p.stem for p in SCENARIOS])
def test_duckets_scenario(path):
    assert path.read_text().startswith("# DUCKETS-SYNTHETIC-DATA (made-up facts)\n")
    facts, raw = load_scenario(path)
    expected = raw["expected"]
    result = run(facts)
    actual = project_result(result)
    for account, sections in expected.get("accounts", {}).items():
        assert account in actual["accounts"], f"{account}: no result"
        got = actual["accounts"][account]
        for section in ("keyframes", "lots", "disposals"):
            if section in sections:
                assert_subset(got[section], sections[section], f"{account}.{section}")
        by_date = {row["date"]: row for row in got["valuations"]}
        for day, row in (sections.get("valuations_on") or {}).items():
            assert day in by_date, f"{account}: no valuation on {day}"
            assert_subset(by_date[day], row, f"{account}.valuations_on.{day}")
    codes = Counter(d.code for d in result.diagnostics)
    for code, count in Counter(expected.get("diagnostics") or []).items():
        assert codes[code] >= count, f"{code}: {codes[code]} < {count}"


def test_scenarios_exist():
    assert {p.stem for p in SCENARIOS} >= {"DUCKETS-OPEN-01", "DUCKETS-OPEN-02"}


def test_opening_state_on_holdings_account_refused():
    raw = RawFacts(
        policy=Policy(as_of=date(2025, 3, 31)),
        accounts=(RawAccount("h1", tracking_mode="HOLDINGS"),),
        opening_states=(
            RawOpeningState(
                "h1",
                date(2025, 1, 31),
                {"USD": D(0)},
                (RawOpeningLot("L1", "vti", date(2020, 1, 1), D(1), D(1)),),
            ),
        ),  # fmt: skip
    )
    with pytest.raises(EngineError, match="holdings"):
        run(raw)
