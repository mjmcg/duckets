import pytest

from tests.engine.harness import (
    SCOPE,
    SECTIONS,
    WF,
    assert_subset,
    load_golden,
    load_scenario,
    project_golden,
    project_result,
    scenario_path,
)

PASSING: list[str] = [
    *SCOPE["run"]["core"],
    *SCOPE["run"]["splits"],
    *SCOPE["run"]["transfers"],
    *SCOPE["run"]["adjustments"],
    *SCOPE["run"]["holdings"],
]


@pytest.mark.parametrize("sid", PASSING)
def test_golden(sid):
    from duckets.engine import run

    facts, _ = load_scenario(scenario_path(sid))
    expected = project_golden(load_golden(WF / "goldens" / f"{sid}.snap"), SECTIONS)
    assert_subset(project_result(run(facts), SECTIONS), expected)


def test_passing_is_a_subset_of_scope():
    running = {sid for ids in SCOPE["run"].values() for sid in ids}
    assert set(PASSING) <= running


def test_every_running_scenario_passes():
    running = {sid for ids in SCOPE["run"].values() for sid in ids}
    assert set(PASSING) == running
