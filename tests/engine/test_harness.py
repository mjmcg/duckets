from decimal import Decimal

import pytest

from tests.engine.harness import (
    SCOPE,
    WF,
    assert_subset,
    fmt_decimal,
    load_golden,
    load_scenario,
    project_golden,
    scenario_path,
)

REASONS = {
    "foreign currency (Phase 1 is USD only)",
    "short positions (Phase 1 relieves only what is held)",
    "no kernel golden (shell-level scenario)",
    "LIFO/HIFO (not a Quicken method in Phase 1)",
    "conversions (R7.5, deferred to Plan 3's corporate actions)",
    "options",
    "crypto",
    "credit card accounts",
    "collides with the private denylist",
}
RUN = [sid for ids in SCOPE["run"].values() for sid in ids]


def test_scope_accounts_for_every_scenario():
    assert len(RUN) == 92
    assert len(set(RUN) | set(SCOPE["skipped"])) == 183
    assert set(SCOPE["skipped"].values()) <= REASONS


@pytest.mark.parametrize("sid", RUN)
def test_every_scenario_loads(sid):
    facts, raw = load_scenario(scenario_path(sid))
    assert raw["id"] == sid
    assert facts.policy.as_of is not None


def test_golden_projection_matches_itself():
    golden = project_golden(load_golden(WF / "goldens" / "NOM-TRADE-02.snap"))
    assert_subset(golden, golden)
    broken = project_golden(load_golden(WF / "goldens" / "NOM-TRADE-02.snap"))
    account = next(iter(broken["accounts"].values()))
    account["lots"][0]["remaining_quantity"] = "12345"
    with pytest.raises(AssertionError, match=r"lots\[0\]\.remaining_quantity"):
        assert_subset(broken, golden)


def test_rounding_is_bankers():
    assert fmt_decimal(Decimal("0.123456785")) == "0.12345678"
    assert fmt_decimal(Decimal("0.123456775")) == "0.12345678"
    assert fmt_decimal(Decimal("2.50000000")) == "2.5"
    assert fmt_decimal(Decimal("-0.000000001")) == "0"
    assert fmt_decimal(Decimal("1E+2")) == "100"


def test_assert_subset_list_length():
    with pytest.raises(AssertionError, match="length"):
        assert_subset({"a": [1, 2]}, {"a": [1, 2, 3]})


def test_assert_subset_cash_keys_are_exact():
    with pytest.raises(AssertionError, match="cash"):
        assert_subset({"k": [{"cash": {"USD": "1", "EUR": "0"}}]}, {"k": [{"cash": {"USD": "1"}}]})


def test_assert_subset_positions_keys_are_exact():
    with pytest.raises(AssertionError, match="positions"):
        assert_subset(
            {"k": [{"positions": {"vti": {"quantity": "1"}, "abc": {"quantity": "2"}}}]},
            {"k": [{"positions": {"vti": {"quantity": "1"}}}]},
        )


def test_assert_subset_other_mappings_stay_subsets():
    assert_subset({"lot": {"id": "x", "extra": 1}}, {"lot": {"id": "x"}})
