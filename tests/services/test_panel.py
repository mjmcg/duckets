from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy import select

from duckets.dev.demo import DEMO_TODAY
from duckets.models import Employer, EquityAward, IncomeStream, KeyDate, Person
from duckets.services.accounts import set_concentration_threshold
from duckets.services.panel import IncomeItem, where_you_stand_panel

D = Decimal


def _days(panel):
    return [item.day.isoformat() for item in panel.coming_up]


def test_coming_up_limited_to_8_sorted(session, demo):
    assert _days(where_you_stand_panel(session, DEMO_TODAY)) == [
        "2027-01-15",
        "2027-03-01",
        "2027-08-01",
        "2029-09-15",
        "2030-06-30",
        "2031-01-01",
        "2032-01-01",
        "2032-02-01",
    ]
    assert _days(where_you_stand_panel(session, DEMO_TODAY, demo.sam)) == [
        "2027-08-01",
        "2032-02-01",
        "2035-01-01",
        "2037-08-01",
        "2047-08-01",
    ]
    session.add(KeyDate(date=DEMO_TODAY, label="Household milestone", kind="entered"))
    assert where_you_stand_panel(session, DEMO_TODAY, demo.sam).coming_up[0].label == (
        "Household milestone"
    )


def test_income_to_come_demo(session, demo):
    plan_link = f"/deferred-comp/{demo.deferred_comp}"
    pension = IncomeItem(
        "Sam · Pension", demo.sam, date(2035, 1, 1), None, D("1000"), None, "/income", ""
    )
    assert where_you_stand_panel(session, DEMO_TODAY).income_to_come == (
        IncomeItem(
            "Acme deferred comp payout", demo.alex, None, 2031, None, D("50000"), plan_link, ""
        ),
        IncomeItem(
            "Acme deferred comp payout", demo.alex, None, 2032, None, D("50000"), plan_link, ""
        ),
        pension,
        IncomeItem(
            "Alex · Social Security",
            demo.alex,
            date(2037, 3, 15),
            None,
            D("3000"),
            None,
            "/income",
            "",
        ),
    )
    assert where_you_stand_panel(session, DEMO_TODAY, demo.sam).income_to_come == (pension,)


def test_income_already_started_left_out(session, demo):
    pension = session.scalars(select(IncomeStream).where(IncomeStream.kind == "pension")).one()
    pension.start_date = date(2026, 1, 1)
    assert where_you_stand_panel(session, DEMO_TODAY, demo.sam).income_to_come == ()
    pension.start_date = DEMO_TODAY
    assert where_you_stand_panel(session, DEMO_TODAY, demo.sam).income_to_come[0].starts == (
        DEMO_TODAY
    )


def test_vest_after_retirement_listed(session, demo):
    alex = session.get_one(Person, demo.alex)
    alex.planned_retirement = date(2026, 12, 31)
    note = "Vests after planned retirement; employer rules decide (later)"

    items = where_you_stand_panel(session, DEMO_TODAY).income_to_come
    assert len(items) == 6
    assert items[:2] == (
        IncomeItem(
            "Acme Corp SAR · granted Jan 2023 vest: 500 units",
            demo.alex,
            date(2027, 1, 15),
            None,
            None,
            D("15000"),
            f"/awards/{demo.sar}",
            note,
        ),
        IncomeItem(
            "Acme Corp RSU · granted Mar 2024 vest: 200 units",
            demo.alex,
            date(2027, 3, 1),
            None,
            None,
            D("16000"),
            f"/awards/{demo.rsu}",
            note,
        ),
    )


def test_watch_is_household_wide(session, demo):
    set_concentration_threshold(session, D("0.10"))
    household = where_you_stand_panel(session, DEMO_TODAY)
    assert household.watch[0].amount == D("131000")
    assert where_you_stand_panel(session, DEMO_TODAY, demo.sam).watch == household.watch


def test_panel_names_masked(session, demo):
    session.get_one(Employer, demo.acme).name = "Acme 123456"
    session.get_one(Person, demo.sam).name = "Sam 123456"

    panel = where_you_stand_panel(session, DEMO_TODAY)
    assert panel.coming_up[0].label == "Acme …3456 SAR vest: 500 units"
    assert any(item.label == "Sam …3456 · Pension" for item in panel.income_to_come)


@pytest.mark.parametrize("units", ["10000", "12.34567"])
def test_coming_up_masks_employer_but_preserves_vest_units(session, demo, units):
    session.get_one(Employer, demo.acme).name = "Acme 123456"
    award = session.get_one(EquityAward, demo.sar)
    award.units = D("500") + D(units)
    next(tranche for tranche in award.tranches if tranche.status == "unvested").units = D(units)

    panel = where_you_stand_panel(session, DEMO_TODAY)
    assert panel.coming_up[0].label == f"Acme …3456 SAR vest: {units} units"


@pytest.mark.parametrize("person_id", [999, 2**63, True])
def test_unknown_person_raises(session, demo, person_id):
    with pytest.raises(LookupError, match=r"^Person not found\.$"):
        where_you_stand_panel(session, DEMO_TODAY, person_id)
