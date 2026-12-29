import json
from datetime import UTC, date, datetime
from decimal import ROUND_UP, Decimal, localcontext

import pytest
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from duckets.api.encode import respond
from duckets.dev.demo import DEMO_TODAY, DemoIds
from duckets.models import (
    Account,
    AccountOwner,
    AccountSource,
    AccountValuation,
    AwardTranche,
    Bucket,
    DeferredCompPayout,
    DeferredCompPlan,
    Employer,
    EquityAward,
    HoldingSnapshot,
    ImportRun,
    Price,
    RealEstate,
    Security,
)
from duckets.portfolio.runner import run_engine
from duckets.services.common import Note
from duckets.services.standing import (
    ACCOUNTS_ONLY_NOTE,
    Freshness,
    Standing,
    StandingItem,
    account_links,
    where_you_stand,
)
from duckets.services.valuation import latest_engine_run

NO_RUN = Note("NO_ENGINE_RUN", "Read Quicken or import a snapshot to see your accounts.")


def _group(result: Standing, key: str):
    return next(group for group in result.groups if group.key == key)


def _items(result: Standing):
    return [item for group in result.groups for item in group.items]


def _item(result: Standing, label: str) -> StandingItem:
    return next(item for item in _items(result) if item.label == label)


def _totals(result: Standing) -> dict[str, Decimal]:
    return {group.key: group.total for group in result.groups}


def _account(
    session: Session,
    name: str,
    amount: str,
    *,
    bucket: str = "taxable",
    owner: int | None = None,
    closed: bool = False,
) -> Account:
    bucket_id = session.scalars(select(Bucket.id).where(Bucket.key == bucket)).one()
    account = Account(
        name=name,
        account_type="CREDITCARD" if bucket == "liabilities" else "CHECKING",
        tracking_mode="holdings",
        mapping_confirmed=True,
        is_closed=closed,
        source="manual",
        owners=[] if owner is None else [AccountOwner(person_id=owner, share=Decimal("1"))],
        sources=[AccountSource(kind="whole", bucket_id=bucket_id, source="manual")],
    )
    session.add(account)
    session.flush()
    session.add(
        HoldingSnapshot(
            account_id=account.id, date=DEMO_TODAY, origin="snapshot", quantity=Decimal(amount)
        )
    )
    return account


def _refresh(session: Session) -> None:
    assert run_engine(session, DEMO_TODAY, "America/New_York").status == "ok"


def _shared_note(name: str) -> Note:
    return Note(
        "SHARED_LINK",
        f"{name} is linked to more than one item and is listed once as its own account.",
    )


def _history(session: Session, account_id: int, day: date, cash: str, value: str) -> None:
    run = latest_engine_run(session)
    assert run is not None
    session.add(
        AccountValuation(
            engine_run_id=run.id,
            account_id=account_id,
            date=day,
            cash=Decimal(cash),
            market_value=Decimal(value),
            cost_basis=Decimal("0"),
            status="complete",
        )
    )


def test_demo_net_worth_is_439000(session, demo):
    result = where_you_stand(session, DEMO_TODAY)

    assert result.net_worth == Decimal("439000")
    assert result.person_id is result.change is result.change_since is None
    assert result.change_note == ""
    assert result.household_items_hidden == 0
    assert result.notes == ()


def test_bucket_totals_demo(session, demo):
    result = where_you_stand(session, DEMO_TODAY)

    assert [g.key for g in result.groups] == [
        "taxable",
        "tax_deferred",
        "tax_free",
        "employer",
        "real_estate",
        "liabilities",
    ]
    assert _totals(result) == {
        "taxable": 48000,
        "tax_deferred": 35000,
        "tax_free": 35000,
        "employer": 123000,
        "real_estate": 200000,
        "liabilities": -2000,
    }


def test_group_fractions_demo(session, demo):
    result = where_you_stand(session, DEMO_TODAY)

    assert [g.fraction for g in result.groups] == [
        Decimal("0.1088"),
        Decimal("0.0794"),
        Decimal("0.0794"),
        Decimal("0.2789"),
        Decimal("0.4535"),
        None,
    ]


def test_group_notes_demo(session, demo):
    result = where_you_stand(session, DEMO_TODAY)

    assert [g.note for g in result.groups] == [
        "Unrealized gain $8,000",
        "Penalty-free after 59½ · RMDs from 75",
        "No RMDs on Roth accounts",
        "$31,000 unvested shown, not counted",
        "Net of mortgages",
        "Subtracted from net worth",
    ]


def test_409a_not_in_group_note(session, demo):
    from duckets.models import Person

    def note():
        return _group(where_you_stand(session, DEMO_TODAY), "tax_deferred").note

    plan = session.get_one(Account, demo.alex_401k)
    plan.kind, plan.plan_type = "retirement", "409a"
    assert note() == ""

    # Another account in the group brings the note back, by its own owner's age only.
    _account(session, "Demo IRA", "1000", bucket="tax_deferred", owner=demo.sam)
    session.get_one(Person, demo.alex).birth_date = date(1955, 3, 15)
    _refresh(session)
    assert note() == "Penalty-free after 59½ · RMDs from 75"

    # Alex's plan counts again when it's anything else.
    plan.plan_type = "401k"
    assert note() == "Penalty-free after 59½ · RMDs by birth year"


def test_tax_free_note_needs_a_roth_part(session, demo):
    def note(person_id=None):
        return _group(where_you_stand(session, DEMO_TODAY, person_id), "tax_free").note

    assert note() == "No RMDs on Roth accounts"
    # A 529 alone doesn't bring it.
    session.get_one(Account, demo.sam_roth).is_included = False
    plan = session.get_one(Account, demo.alex_401k)
    roth = next(source for source in plan.sources if source.kind == "roth")
    roth.bucket = session.scalars(select(Bucket).where(Bucket.key == "taxable")).one()
    _account(session, "Demo 529", "1000", bucket="tax_free", owner=demo.alex)
    _refresh(session)
    group = _group(where_you_stand(session, DEMO_TODAY), "tax_free")
    assert [item.label for item in group.items] == ["Demo 529"]
    assert note() == ""
    # Nor does an empty group, or someone else's Roth account.
    assert note(demo.sam) == ""
    session.get_one(Account, demo.sam_roth).is_included = True
    assert note(demo.alex) == ""
    assert note(demo.sam) == note() == "No RMDs on Roth accounts"


def test_taxable_note_skips_split_account(session, demo):
    account = session.get_one(Account, demo.joint_brokerage)
    tax_deferred_id = session.scalars(select(Bucket.id).where(Bucket.key == "tax_deferred")).one()
    account.sources[0].balance = Decimal("20000")
    account.sources.append(
        AccountSource(
            kind="after_tax", bucket_id=tax_deferred_id, balance=Decimal("10000"), source="manual"
        )
    )
    session.flush()

    result = where_you_stand(session, DEMO_TODAY)

    assert _item(result, "Joint brokerage · Whole").linked_account_id == demo.joint_brokerage
    assert _group(result, "taxable").note == "Unrealized gain $3,000"
    assert result.net_worth == 439000


def test_employer_shown_not_counted_demo(session, demo):
    group = _group(where_you_stand(session, DEMO_TODAY), "employer")

    assert group.shown_not_counted == 31000
    assert [(item.label, item.value, item.counted) for item in group.items] == [
        ("Acme Corp RSU · granted Mar 2024", 8000, True),
        ("Acme Corp RSU · granted Mar 2024 · unvested", 16000, False),
        ("Acme Corp SAR · granted Jan 2023", 15000, True),
        ("Acme Corp SAR · granted Jan 2023 · unvested", 15000, False),
        ("Acme deferred comp", 100000, True),
    ]


def test_an_unvested_award_shows_its_value_but_isnt_counted_in_net_worth(session, demo):
    result = where_you_stand(session, DEMO_TODAY)
    unvested = next(
        item
        for item in _items(result)
        if item.kind == "award" and item.ref_id == demo.rsu and item.label.endswith(" · unvested")
    )

    assert (unvested.value, unvested.counted) == (Decimal("16000"), False)
    assert _group(result, "employer").shown_not_counted == Decimal("31000")
    assert result.net_worth == Decimal("439000")


def test_award_with_nothing_left_not_listed(session, demo):
    for tranche in session.get_one(EquityAward, demo.rsu).tranches:
        tranche.status = "released"

    result = where_you_stand(session, DEMO_TODAY)

    assert result.net_worth == 431000
    assert not any(item.kind == "award" and item.ref_id == demo.rsu for item in _items(result))


def test_liability_subtracted_once(session, demo):
    group = _group(where_you_stand(session, DEMO_TODAY), "liabilities")
    assert [(item.label, item.value) for item in group.items] == [("Credit card", -2000)]

    _account(session, "Demo loan", "-3000", bucket="liabilities", owner=demo.alex)
    _refresh(session)
    result = where_you_stand(session, DEMO_TODAY)

    assert _group(result, "liabilities").total == -5000
    assert result.net_worth == 436000


def test_linked_mortgage_netted_not_listed(session, demo):
    result = where_you_stand(session, DEMO_TODAY)
    (home,) = _group(result, "real_estate").items

    assert (home.label, home.value, home.linked_account_id) == ("Home", 200000, demo.mortgage)
    assert not any(
        item.kind == "account_source" and item.account_id == demo.mortgage
        for item in _items(result)
    )
    assert account_links(session).folded == {demo.mortgage: "real_estate"}


def _link_plan(session: Session, demo: DemoIds) -> Account:
    account = _account(session, "Plan account", "60000", owner=demo.alex)
    _refresh(session)
    plan = session.get_one(DeferredCompPlan, demo.deferred_comp)
    plan.balance = None
    plan.account_id = account.id
    return account


def test_deferred_comp_account_not_listed_twice(session, demo):
    account = _link_plan(session, demo)

    result = where_you_stand(session, DEMO_TODAY)
    plan = _item(result, "Acme deferred comp")

    assert result.net_worth == 399000
    assert _group(result, "taxable").total == 48000
    assert (plan.value, plan.account_id) == (60000, account.id)
    assert not any(
        item.kind == "account_source" and item.account_id == account.id for item in _items(result)
    )
    assert account_links(session).folded[account.id] == "deferred_comp"


def test_shared_mortgage_counted_once(session, demo):
    session.add(
        RealEstate(
            name="Annex",
            value=Decimal("100000"),
            mortgage_account_id=demo.mortgage,
            source="manual",
        )
    )

    result = where_you_stand(session, DEMO_TODAY)

    assert result.net_worth == 539000
    houses = _group(result, "real_estate").items
    assert [(item.label, item.value) for item in houses] == [("Annex", 100000), ("Home", 500000)]
    assert [item.notes for item in houses] == [(_shared_note("Mortgage"),)] * 2
    liabilities = _group(result, "liabilities")
    assert liabilities.total == -302000
    assert [(item.kind, item.label, item.value) for item in liabilities.items] == [
        ("account_source", "Credit card", -2000),
        ("account_source", "Mortgage", -300000),
    ]
    assert account_links(session).shared == frozenset({demo.mortgage})
    assert where_you_stand(session, DEMO_TODAY, person_id=demo.alex).household_items_hidden == 3


def test_shared_plan_account_counted_once(session, demo):
    account = _link_plan(session, demo)
    session.add(RealEstate(name="Lot", account_id=account.id, value=None, source="manual"))

    result = where_you_stand(session, DEMO_TODAY)
    plan, lot = _item(result, "Acme deferred comp"), _item(result, "Lot")

    assert result.net_worth == 399000
    assert _group(result, "taxable").total == 108000
    assert _item(result, "Plan account").value == 60000
    assert plan.value == lot.value == 0
    assert plan.notes == lot.notes == (_shared_note("Plan account"),)


def test_duplicate_links_within_property_and_shared_notes(session, demo):
    home = session.get_one(RealEstate, demo.home)
    home.account_id = home.mortgage_account_id
    assert account_links(session).shared == frozenset({demo.mortgage})
    session.get_one(Account, demo.mortgage).name = "Mortgage 123456789"
    session.add(
        RealEstate(
            name="Lot", account_id=demo.checking, mortgage_account_id=demo.mortgage, source="manual"
        )
    )
    session.get_one(DeferredCompPlan, demo.deferred_comp).account_id = demo.checking
    session.get_one(DeferredCompPlan, demo.deferred_comp).balance = None
    assert account_links(session).shared == frozenset({demo.mortgage, demo.checking})

    result = where_you_stand(session, DEMO_TODAY)

    assert _item(result, "Home").value == 0
    assert _item(result, "Home").notes == (_shared_note("Mortgage …6789"),)
    assert _item(result, "Lot").notes == (
        _shared_note("Checking"),
        _shared_note("Mortgage …6789"),
    )
    assert _item(result, "Mortgage …6789").value == -300000


def test_401k_appears_in_two_buckets_linked(session, demo):
    result = where_you_stand(session, DEMO_TODAY)
    (pretax,) = _group(result, "tax_deferred").items
    roth, sam = _group(result, "tax_free").items

    assert (pretax.label, pretax.value, pretax.linked_account_id) == (
        "Alex 401(k) · Pre-tax",
        35000,
        demo.alex_401k,
    )
    assert (roth.label, roth.value, roth.linked_account_id) == (
        "Alex 401(k) · Roth",
        15000,
        demo.alex_401k,
    )
    assert (sam.label, sam.linked_account_id) == ("Sam Roth IRA", None)


def test_person_views_sum_to_household(session, demo):
    alex = where_you_stand(session, DEMO_TODAY, person_id=demo.alex)
    sam = where_you_stand(session, DEMO_TODAY, person_id=demo.sam)

    assert (alex.net_worth, sam.net_worth) == (200000, 39000)
    assert alex.household_items_hidden == sam.household_items_hidden == 1
    assert alex.net_worth + sam.net_worth + 200000 == 439000


def test_person_view_groups_demo(session, demo):
    alex = where_you_stand(session, DEMO_TODAY, person_id=demo.alex)
    sam = where_you_stand(session, DEMO_TODAY, person_id=demo.sam)

    assert _totals(alex) == dict(
        taxable=28000,
        tax_deferred=35000,
        tax_free=15000,
        employer=123000,
        real_estate=0,
        liabilities=-1000,
    )
    assert _totals(sam) == dict(
        taxable=20000, tax_deferred=0, tax_free=20000, employer=0, real_estate=0, liabilities=-1000
    )
    assert _group(alex, "taxable").note == "Unrealized gain $5,500"
    assert _group(sam, "taxable").note == "Unrealized gain $2,500"
    assert _group(sam, "tax_deferred").note == "Penalty-free after 59½ · RMDs by birth year"


def test_joint_marked_in_person_view(session, demo):
    item = _item(where_you_stand(session, DEMO_TODAY, demo.alex), "Joint brokerage")
    assert (item.value, item.joint, item.share) == (15000, True, Decimal("0.5"))

    household_item = _item(where_you_stand(session, DEMO_TODAY), "Joint brokerage")
    assert (household_item.value, household_item.joint, household_item.share) == (30000, True, 1)


def test_person_view_share_exact(session, demo):
    account = session.get_one(Account, demo.joint_brokerage)
    for owner in account.owners:
        owner.share = Decimal("0.3333") if owner.person_id == demo.alex else Decimal("0.6667")
    session.flush()

    with localcontext(prec=4):
        alex = where_you_stand(session, DEMO_TODAY, demo.alex)
        sam = where_you_stand(session, DEMO_TODAY, demo.sam)

    assert _item(alex, "Joint brokerage").value == Decimal("9999")
    assert _item(sam, "Joint brokerage").value == Decimal("20001")
    assert alex.net_worth + sam.net_worth + 200000 == 439000


def test_person_share_preserves_subcent_values(session, demo):
    account = _account(session, "Demo cash", "1.01", owner=demo.alex)
    account.owners[0].share = Decimal("0.3333")
    account.owners.append(AccountOwner(person_id=demo.sam, share=Decimal("0.6667")))
    _refresh(session)

    with localcontext(prec=4):
        alex = where_you_stand(session, DEMO_TODAY, demo.alex)
        sam = where_you_stand(session, DEMO_TODAY, demo.sam)

    assert _item(alex, "Demo cash").value == Decimal("0.336633")
    assert _item(sam, "Demo cash").value == Decimal("0.673367")
    assert alex.net_worth + sam.net_worth + 200000 == Decimal("439001.01")


def test_fresh_install_standing_is_empty_not_error(session):
    result = where_you_stand(session, DEMO_TODAY)

    assert len(result.groups) == 6
    assert all(g.total == 0 and g.items == () and g.fraction is None for g in result.groups)
    assert result.net_worth == 0
    assert result.notes == (NO_RUN,)
    assert result.freshness == Freshness(None, None, None)
    assert result.hand_entered_count == 0


def test_no_engine_run_keeps_hand_entered(session, demo):
    run = latest_engine_run(session)
    assert run is not None
    run.status = "failed"

    result = where_you_stand(session, DEMO_TODAY)

    assert not any(item.kind == "account_source" for item in _items(result))
    assert result.net_worth == 623000
    assert _item(result, "Home").notes == (Note("NO_ENGINE_RUN", "no engine run yet"),)
    assert result.notes[0] == NO_RUN


def test_property_without_value_noted(session, demo):
    session.add(RealEstate(name="Lot", source="manual"))

    lot = _item(where_you_stand(session, DEMO_TODAY), "Lot")

    assert lot.value == 0
    assert lot.notes == (Note("NO_VALUE", "no value entered"),)


def test_access_rules(session, demo):
    result = where_you_stand(session, DEMO_TODAY)

    assert _item(result, "Sam Roth IRA").access_rule == (
        "Contributions any time; earnings from 59½ (Feb 2032) "
        "once the account is 5 years old · no RMDs"
    )
    assert _item(result, "Joint brokerage").access_rule == "Available any time."
    assert _item(result, "Credit card").access_rule == ""


def test_joint_account_access_rule_has_no_birth_date(session, demo):
    account = session.get_one(Account, demo.sam_roth)
    account.owners[0].share = Decimal("0.5")
    account.owners.append(AccountOwner(person_id=demo.alex, share=Decimal("0.5")))
    session.flush()

    result = where_you_stand(session, DEMO_TODAY)

    assert _item(result, "Sam Roth IRA").access_rule == (
        "Contributions any time; earnings from 59½ once the account is 5 years old · no RMDs"
    )


def test_access_rule_override_wins(session, demo):
    account = session.get_one(Account, demo.alex_401k)
    labels = ("Alex 401(k) · Pre-tax", "Alex 401(k) · Roth")
    before = where_you_stand(session, DEMO_TODAY)
    computed = tuple(_item(before, label).access_rule for label in labels)
    account.access_rule = "Plan allows withdrawals at 50"

    overridden = where_you_stand(session, DEMO_TODAY)
    assert (
        tuple(_item(overridden, label).access_rule for label in labels)
        == ("Plan allows withdrawals at 50",) * 2
    )

    account.access_rule = "  "
    restored = where_you_stand(session, DEMO_TODAY)
    assert tuple(_item(restored, label).access_rule for label in labels) == computed


def test_unconfirmed_account_counted_with_note(session, demo):
    session.get_one(Account, demo.checking).mapping_confirmed = False

    result = where_you_stand(session, DEMO_TODAY)

    assert result.net_worth == 439000
    assert _item(result, "Checking").notes == (
        Note("UNCONFIRMED", "Account mapping isn't confirmed yet."),
    )


def test_missing_quote_note_preserved(session, demo):
    holding = session.scalars(
        select(HoldingSnapshot).where(
            HoldingSnapshot.account_id == demo.joint_brokerage,
            HoldingSnapshot.security_id.is_not(None),
            HoldingSnapshot.origin == "snapshot",
        )
    ).one()
    session.execute(delete(Price).where(Price.security_id == holding.security_id))

    result = where_you_stand(session, DEMO_TODAY)

    assert _item(result, "Joint brokerage").value == 25000
    assert _item(result, "Joint brokerage").notes == (Note("MISSING_QUOTE", "valued at its cost"),)
    assert _group(result, "taxable").note == "Unrealized gain $3,000"


def test_account_without_sources_noted(session, demo):
    checking = session.get_one(Account, demo.checking)
    checking.sources.clear()
    result = where_you_stand(session, DEMO_TODAY)

    assert result.net_worth == 429000
    assert result.notes == (
        Note("NO_BUCKET", "1 account has no bucket yet; map it in Accounts & Imports."),
    )

    sam_roth = session.get_one(Account, demo.sam_roth)
    sam_roth.sources.clear()
    assert where_you_stand(session, DEMO_TODAY).notes == (
        Note("NO_BUCKET", "2 accounts have no bucket yet; map them in Accounts & Imports."),
    )


def test_excluded_and_closed_accounts(session, demo):
    checking = session.get_one(Account, demo.checking)
    checking.is_included = False
    result = where_you_stand(session, DEMO_TODAY)
    assert result.net_worth == 429000
    assert all(item.account_id != checking.id for item in _items(result))

    checking.is_included = True
    checking.is_closed = True
    zero = _account(session, "Closed account", "0", closed=True, owner=demo.alex)
    _refresh(session)
    result = where_you_stand(session, DEMO_TODAY)

    # Checking's $10,000 no longer counts, though it's still in the account.
    assert result.net_worth == 429000
    assert all(item.account_id not in (checking.id, zero.id) for item in _items(result))


def test_closed_accounts_add_nothing_to_a_house_or_a_plan(session, demo):
    account = _link_plan(session, demo)
    assert where_you_stand(session, DEMO_TODAY).net_worth == 399000
    account.is_closed = True
    session.get_one(Account, demo.mortgage).is_closed = True

    result = where_you_stand(session, DEMO_TODAY)

    assert _item(result, "Acme deferred comp").value == 0  # It was $60,000.
    assert _item(result, "Home").value == 500000  # Its $300,000 mortgage is gone.
    assert result.net_worth == 639000


def test_change_since_uses_engine_valuations(session, demo):
    since = date(2026, 1, 2)
    _history(session, demo.joint_brokerage, since, "5000", "20000")
    _history(session, demo.alex_401k, since, "0", "45000")
    _history(session, demo.mortgage, since, "-290000", "0")

    result = where_you_stand(session, DEMO_TODAY, since=since)

    assert (result.change, result.change_since, result.change_note) == (
        10000,
        since,
        ACCOUNTS_ONLY_NOTE,
    )
    assert result.notes == (
        Note(
            "CHANGE_PARTIAL",
            "4 accounts have no value on 2026-01-02 and are left out of the change.",
        ),
    )
    alex = where_you_stand(session, DEMO_TODAY, demo.alex, since)
    assert alex.change == 7500
    assert alex.notes == (
        Note(
            "CHANGE_PARTIAL",
            "3 accounts have no value on 2026-01-02 and are left out of the change.",
        ),
    )
    previous = date(2026, 1, 1)
    result = where_you_stand(session, DEMO_TODAY, since=previous)
    assert (result.change, result.change_note, result.change_since, result.notes) == (
        None,
        "",
        previous,
        (),
    )


def test_change_since_one_account_missing(session, demo):
    since = date(2026, 1, 2)
    _history(session, demo.joint_brokerage, since, "0", "20000")
    _history(session, demo.checking, since, "0", "10000")
    _history(session, demo.alex_401k, since, "0", "50000")
    _history(session, demo.sam_roth, since, "0", "20000")
    _history(session, demo.alex_brokerage, since, "0", "8000")

    result = where_you_stand(session, DEMO_TODAY, since=since)

    assert result.change == 10000
    assert result.notes == (
        Note(
            "CHANGE_PARTIAL", "1 account has no value on 2026-01-02 and is left out of the change."
        ),
    )


def test_change_since_uses_shared_and_folded_plan_accounts(session, demo):
    account = _link_plan(session, demo)
    account.is_closed = True
    session.add(
        RealEstate(
            name="Annex",
            value=Decimal("100000"),
            mortgage_account_id=demo.mortgage,
            source="manual",
        )
    )
    since = date(2026, 1, 2)
    _history(session, demo.mortgage, date(2026, 1, 1), "-290000", "0")
    _history(session, account.id, since, "50000", "0")
    _history(session, account.id, date(2026, 6, 16), "100000", "0")

    result = where_you_stand(session, DEMO_TODAY, since=since)

    assert result.change == 0  # $10,000 increase in the plan, $10,000 more mortgage debt.
    assert result.change_note == ACCOUNTS_ONLY_NOTE
    assert where_you_stand(session, DEMO_TODAY, demo.alex, since).change == 10000


def test_change_since_after_today_refused(session, demo):
    with pytest.raises(ValueError, match=r"^The change date must be on or before today\.$"):
        where_you_stand(session, DEMO_TODAY, since=date(2026, 6, 16))


def test_freshness(session, demo):
    assert where_you_stand(session, DEMO_TODAY).freshness == Freshness(None, DEMO_TODAY, None)
    finished = datetime(2026, 6, 14, 12, tzinfo=UTC)
    later = datetime(2026, 6, 15, 13, tzinfo=UTC)
    session.add_all(
        [
            ImportRun(source="quicken", status="ok", started_at=finished, finished_at=finished),
            ImportRun(source="quicken", status="failed", started_at=later, finished_at=later),
            ImportRun(source="snapshot", status="ok", started_at=later, finished_at=later),
            HoldingSnapshot(
                account_id=demo.checking,
                date=date(2026, 6, 16),
                origin="engine",
                quantity=Decimal("10000"),
            ),
        ]
    )
    session.scalars(select(Price).order_by(Price.id)).first().fetched_at = later

    assert where_you_stand(session, DEMO_TODAY).freshness == Freshness(finished, DEMO_TODAY, later)


def test_hand_entered_count_demo(session, demo):
    assert where_you_stand(session, DEMO_TODAY).hand_entered_count == 8
    assert where_you_stand(session, DEMO_TODAY, demo.sam).hand_entered_count == 8


def test_account_number_in_name_masked(session, demo):
    session.get_one(Account, demo.checking).name = "Checking 123456789"
    session.get_one(Employer, demo.acme).name = "Acme 12345678"

    labels = [item.label for item in _items(where_you_stand(session, DEMO_TODAY))]

    assert "Checking …6789" in labels
    assert "Acme …5678 RSU · granted Mar 2024" in labels


@pytest.mark.parametrize("person", [999, 2**63, -(2**63) - 1, True])
def test_unknown_person_raises(session, demo, person):
    with pytest.raises(LookupError, match=r"^Person not found\.$"):
        where_you_stand(session, DEMO_TODAY, person_id=person)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("8000", "$8,000.00"),
        ("-1234.5", "-$1,234.50"),
        ("0.125", "$0.12"),
        ("-0.001", "$0.00"),
        ("-0", "$0.00"),
        ("1E+30", "$1,000,000,000,000,000,000,000,000,000,000.00"),
    ],
)
def test_money_text(value, expected):
    from duckets.services.common import money_text

    with localcontext(prec=3, rounding=ROUND_UP):
        assert money_text(Decimal(value)) == expected


def test_item_details_demo(session, demo):
    result = where_you_stand(session, DEMO_TODAY)

    assert _item(result, "Acme Corp SAR · granted Jan 2023").detail == (
        "Strike $50.00 · expire Jan 15, 2033"
    )
    assert _item(result, "Acme Corp SAR · granted Jan 2023 · unvested").detail == (
        "Vest Jan 15, 2027"
    )
    assert _item(result, "Acme Corp RSU · granted Mar 2024").detail == ""
    assert _item(result, "Acme Corp RSU · granted Mar 2024 · unvested").detail == "Vest Mar 1, 2027"
    assert _item(result, "Acme deferred comp").detail == "Paid out 2031 and 2032"
    brokerage = _item(result, "Joint brokerage")
    assert brokerage.detail == brokerage.access_rule
    assert _item(result, "Home").detail == ""


def test_split_hand_entered(session, demo):
    account = session.get_one(Account, demo.alex_401k)
    pretax = next(source for source in account.sources if source.kind == "pre_tax")
    roth = next(source for source in account.sources if source.kind == "roth")
    session.get_one(Account, demo.joint_brokerage).sources[0].balance = Decimal("10000")

    result = where_you_stand(session, DEMO_TODAY)
    assert _item(result, "Alex 401(k) · Pre-tax").split_hand_entered is True
    assert _item(result, "Alex 401(k) · Roth").split_hand_entered is True
    assert _item(result, "Joint brokerage").split_hand_entered is False

    pretax.source = "quicken"
    roth.balance = Decimal("0")
    result = where_you_stand(session, DEMO_TODAY)
    assert _item(result, "Alex 401(k) · Pre-tax").split_hand_entered is False
    assert _item(result, "Alex 401(k) · Roth").split_hand_entered is True

    roth.balance = None
    result = where_you_stand(session, DEMO_TODAY)
    assert _item(result, "Alex 401(k) · Roth").split_hand_entered is False


def test_deferred_comp_detail_years(session, demo):
    plan = session.get_one(DeferredCompPlan, demo.deferred_comp)
    plan.payouts[:] = [payout for payout in plan.payouts if payout.year == 2031]
    result = where_you_stand(session, DEMO_TODAY)
    assert _item(result, "Acme deferred comp").detail == "Paid out 2031"

    plan.payouts.extend(
        [
            DeferredCompPayout(year=2034, amount=Decimal("10000")),
            DeferredCompPayout(year=2032, amount=Decimal("10000")),
        ]
    )
    result = where_you_stand(session, DEMO_TODAY)
    assert _item(result, "Acme deferred comp").detail == "Paid out 2031, 2032 and 2034"

    plan.payouts.clear()
    result = where_you_stand(session, DEMO_TODAY)
    assert _item(result, "Acme deferred comp").detail == ""


@pytest.mark.parametrize(
    ("vest_date", "expected"),
    [
        (date(2027, 1, 15), "Vest Jan 15, 2027"),
        (date(2028, 1, 15), "Vest from Jan 15, 2027"),
    ],
)
def test_award_detail_several_vest_dates(session, demo, vest_date, expected):
    award = session.get_one(EquityAward, demo.sar)
    award.units += Decimal("100")
    award.tranches.append(
        AwardTranche(vest_date=vest_date, units=Decimal("100"), status="unvested")
    )

    result = where_you_stand(session, DEMO_TODAY)
    assert _item(result, "Acme Corp SAR · granted Jan 2023 · unvested").detail == expected


def test_taxable_gain_and_loss(session, demo):
    result = where_you_stand(session, DEMO_TODAY)
    taxable = _group(result, "taxable")
    assert taxable.unrealized_gain == Decimal("8000")
    assert taxable.note == "Unrealized gain $8,000"
    assert all(group.unrealized_gain is None for group in result.groups if group.key != "taxable")

    vti = session.scalars(
        select(Price)
        .join(Security, Security.id == Price.security_id)
        .where(Security.symbol == "VTI", Price.date == DEMO_TODAY)
    ).one()
    vti.close = Decimal("159.995")
    result = where_you_stand(session, DEMO_TODAY)
    taxable = _group(result, "taxable")
    assert taxable.unrealized_gain == Decimal("-1000.50")
    assert taxable.note == "Unrealized loss $1,001"

    payload = json.loads(respond(result).body)
    taxable_payload = next(group for group in payload["groups"] if group["key"] == "taxable")
    assert Decimal(taxable_payload["unrealized_gain"]) == Decimal("-1000.50")
    assert isinstance(taxable_payload["unrealized_gain"], str)

    session.execute(delete(Price))
    result = where_you_stand(session, DEMO_TODAY)
    assert _group(result, "taxable").unrealized_gain is None
    assert _group(result, "taxable").note == ""


def test_shared_note_excluded_account(session, demo):
    session.get_one(Account, demo.mortgage).is_included = False
    session.add(
        RealEstate(
            name="Annex",
            value=Decimal("100000"),
            mortgage_account_id=demo.mortgage,
            source="manual",
        )
    )

    result = where_you_stand(session, DEMO_TODAY)
    houses = _group(result, "real_estate").items
    expected = Note(
        "SHARED_LINK", "Mortgage is linked to more than one item and is left out of the totals."
    )
    assert [item.notes for item in houses] == [(expected,)] * 2


def _set_demo_vti_price(session, close):
    vti = session.scalars(
        select(Price)
        .join(Security, Security.id == Price.security_id)
        .where(Security.symbol == "VTI", Price.date == DEMO_TODAY)
    ).one()
    vti.close = close


def test_taxable_zero_gain(session, demo):
    _set_demo_vti_price(session, Decimal("170"))

    taxable = _group(where_you_stand(session, DEMO_TODAY), "taxable")

    assert taxable.unrealized_gain == Decimal("0")
    assert taxable.note == "Unrealized gain $0"


def test_taxable_loss_under_fifty_cents(session, demo):
    _set_demo_vti_price(session, Decimal("169.996"))

    taxable = _group(where_you_stand(session, DEMO_TODAY), "taxable")

    assert taxable.unrealized_gain == Decimal("-0.40")
    assert taxable.note == "Unrealized loss $0"
