from dataclasses import replace
from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy import select

from duckets.importers.resolve import PlannedChange, resolve
from duckets.importers.statement import StatementCategory
from duckets.importers.undo import undo_import
from duckets.models.household import Account
from duckets.models.portfolio import Activity, ActivityLine, Category, Tag
from duckets.services.transactions import update_transaction
from tests.importers.test_resolve_commit_undo import _statement
from tests.importers.test_source_records import _apply, _change
from tests.quicken.synth import split_purchase
from tests.quicken.test_importer import _by_ref


@pytest.fixture
def purchase(tmp_path):
    return _statement(tmp_path, split_purchase())


def _links(session):
    from duckets.models import SourceCategory

    return _by_ref(session, SourceCategory)


def _categories(session):
    return {
        link.source_ref: session.get(Category, link.category_id)
        for link in _links(session).values()
        if link.category_id is not None
    }


def _purchase_lines(session):
    return session.scalars(select(ActivityLine).order_by(ActivityLine.sequence)).all()


def test_first_import_creates_linked_categories(session, purchase):
    _apply(session, replace(purchase, categories=purchase.categories[::-1]))
    food, groceries = (_categories(session)[ref] for ref in ("food", "groceries"))
    assert (food.name, groceries.parent_id, groceries.name) == ("Food", food.id, "Groceries")
    assert [row.category_id for row in _purchase_lines(session)] == [groceries.id, food.id]
    assert _links(session)["groceries"].parent_ref == "food"


def test_existing_name_reused_ignoring_case(session, purchase):
    first = replace(
        purchase, categories=(StatementCategory("other-food", "food", None),), transactions=()
    )
    _apply(session, first)
    original = session.scalar(select(Category).filter_by(name="food"))
    assert original is not None
    plan = resolve(session, purchase)
    assert PlannedChange("category", "food", "add") in plan.changes
    _apply(session, purchase)
    assert _categories(session)["food"].id == original.id
    assert _categories(session)["groceries"].parent_id == original.id
    assert set(session.scalars(select(Category.name))) == {"food", "Groceries"}


def test_rename_keeps_link(session, purchase):
    from duckets.services.categories import rename_category

    _apply(session, purchase)
    groceries = _categories(session)["groceries"]
    rename_category(session, groceries.id, "Pantry")
    _apply(session, purchase)
    assert session.scalar(select(Category).filter_by(name="Groceries")) is None
    assert (_links(session)["groceries"].category_id, groceries.name) == (groceries.id, "Pantry")


def test_source_rename_follows_unless_you_renamed(session, purchase):
    from duckets.services.categories import rename_category

    _apply(session, purchase)
    groceries = _categories(session)["groceries"]
    root, child = purchase.categories
    renamed = replace(purchase, categories=(root, replace(child, name="Pantry")))
    _apply(session, renamed)
    assert (groceries.name, _links(session)["groceries"].category_id) == ("Pantry", groceries.id)
    rename_category(session, groceries.id, "My Pantry")
    _apply(session, replace(purchase, categories=(root, replace(child, name="Kitchen"))))
    assert groceries.name == "My Pantry"
    kitchen = _categories(session)["groceries"]
    assert (kitchen.name, _purchase_lines(session)[0].category_id) == ("Kitchen", kitchen.id)


def test_deleted_category_does_not_come_back(session, purchase):
    from duckets.services.categories import delete_category

    _apply(session, purchase)
    categories = _categories(session)
    delete_category(session, categories["groceries"].id, move_to=categories["food"].id)
    _apply(session, purchase)
    assert [row.category_id for row in _purchase_lines(session)] == [categories["food"].id] * 2
    root, child = purchase.categories
    home = StatementCategory("home", "Home", None)
    moved = replace(child, name="Pantry", parent_ref="home")
    run = _apply(session, replace(purchase, categories=(root, moved, home)))
    assert set(session.scalars(select(Category.name))) == {"Food", "Home"}
    assert [row.category_id for row in _purchase_lines(session)] == [categories["food"].id] * 2
    link = _links(session)["groceries"]
    assert (link.name, link.parent_ref, link.category_set_by_user) == ("Pantry", "home", True)
    assert link.category_id == categories["food"].id
    undo_import(session, run.id)
    assert (link.name, link.parent_ref, link.category_set_by_user) == ("Groceries", "food", True)


def test_delete_to_none(session, purchase):
    from duckets.services.categories import delete_category

    _apply(session, purchase)
    delete_category(session, _categories(session)["groceries"].id, move_to=None)
    root, child = purchase.categories
    _apply(session, replace(purchase, categories=(root, replace(child, name="New Groceries"))))
    assert list(session.scalars(select(Category.name))) == ["Food"]
    assert _purchase_lines(session)[0].category_id is None
    assert _links(session)["groceries"].category_id is None
    assert _links(session)["groceries"].category_set_by_user


def test_tag_delete_removes_everywhere_and_stays_gone(session, purchase):
    from duckets.models import SourceTag
    from duckets.services.categories import delete_tag

    (draft,) = purchase.transactions
    statement = replace(purchase, transactions=(draft, replace(draft, ref="second")))
    _apply(session, statement)
    vacation = session.scalar(select(Tag).filter_by(name="Vacation"))
    second = _by_ref(session, Activity)["second"]
    update_transaction(session, second.id, {"tags": [vacation.id]})
    delete_tag(session, vacation.id)
    _apply(session, statement)
    first = _by_ref(session, Activity)["purchase"]
    assert update_transaction(session, first.id, {}).tags == ("Reimbursable",)
    assert update_transaction(session, second.id, {}).tags == ()
    link = session.scalar(select(SourceTag).filter_by(source="quicken", name="Vacation"))
    assert link.tag_id is None
    assert session.scalar(select(Tag).filter_by(name="Vacation")) is None


def test_edited_category_kept_on_import(session, purchase):
    from duckets.services.categories import delete_category

    _apply(session, purchase)
    food, groceries = (_categories(session)[ref] for ref in ("food", "groceries"))
    activity = _by_ref(session, Activity)["purchase"]
    update_transaction(
        session,
        activity.id,
        {"lines": [{"category_id": groceries.id, "amount": Decimal("-100"), "is_transfer": False}]},
    )
    (draft,) = purchase.transactions
    changed = _change(purchase, "purchase", lines=(replace(draft.lines[0], category_ref="food"),))
    _apply(session, changed)
    assert [row.category_id for row in _purchase_lines(session)] == [groceries.id]
    delete_category(session, groceries.id, move_to=food.id)
    assert [row.category_id for row in _purchase_lines(session)] == [food.id]


def test_identical_reread_plans_nothing(session, purchase):
    _apply(session, purchase)
    reread = replace(purchase, categories=())
    assert resolve(session, reread).changes == ()
    assert _apply(session, reread).changed == 0
    assert resolve(session, reread).changes == ()
    assert _purchase_lines(session)[0].category_id == _categories(session)["groceries"].id


def test_last_four_stored(session, purchase):
    (account,) = purchase.accounts
    _apply(session, replace(purchase, accounts=(replace(account, last_four="1234"),)))
    row = _by_ref(session, Account)[account.ref]
    assert row.last_four == "1234"
    refreshed = replace(purchase, accounts=(replace(account, last_four="5678"),))
    assert PlannedChange("account", account.ref, "change") in resolve(session, refreshed).changes
    _apply(session, refreshed)
    assert row.last_four == "5678"
    assert resolve(session, purchase).changes == ()
    _apply(session, purchase)
    assert row.last_four == "5678"


def test_source_balance_stored(session, purchase):
    from duckets.models import SourceBalance

    (account,) = purchase.accounts
    day = date(2025, 1, 2)
    supplied = replace(account, balance=Decimal(80), balance_date=day)
    partial = replace(purchase, accounts=(replace(supplied, balance_date=None),))
    _apply(session, partial)
    assert session.scalars(select(SourceBalance)).all() == []
    first = _apply(session, replace(purchase, accounts=(supplied,)))
    row = session.scalars(select(SourceBalance)).one()
    assert (row.account_id, row.source, row.balance, row.date) == (
        _by_ref(session, Account)[account.ref].id,
        "quicken",
        Decimal(80),
        day,
    )
    corrected = replace(supplied, balance=Decimal(90))
    second = _apply(session, replace(purchase, accounts=(corrected,)))
    assert session.scalars(select(SourceBalance)).one().balance == Decimal(90)
    undo_import(session, second.id)
    assert session.scalars(select(SourceBalance)).one().balance == Decimal(80)
    undo_import(session, first.id)
    assert session.scalars(select(SourceBalance)).all() == []


@pytest.mark.parametrize("first_sight", [False, True])
def test_resolve_previews_a_transaction_recategorized_by_source_link(
    session, purchase, first_sight
):
    from duckets.services.categories import rename_category
    from tests.importers.test_resolve_commit_undo import _dump

    root, child = purchase.categories
    if first_sight:
        _apply(session, replace(purchase, categories=(root,)))
        statement = purchase
    else:
        _apply(session, purchase)
        rename_category(session, _categories(session)["groceries"].id, "My Pantry")
        statement = replace(purchase, categories=(root, replace(child, name="Kitchen")))
    before = _dump(session)
    plan = resolve(session, statement)
    assert not session.new and not session.dirty and not session.deleted
    assert _dump(session) == before
    assert PlannedChange("transaction", "purchase", "change") in plan.changes
    assert _apply(session, statement).changed == 1
    assert _purchase_lines(session)[0].category_id == _categories(session)["groceries"].id
    assert resolve(session, statement).changes == ()
