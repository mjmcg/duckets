from dataclasses import replace
from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy import select

from duckets.importers.resolve import PlannedChange, resolve
from duckets.importers.statement import Coverage, StatementCategory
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


def test_source_rename_moves_link_unless_you_renamed(session, purchase):
    from duckets.services.categories import rename_category

    _apply(session, purchase)
    groceries = _categories(session)["groceries"]
    root, child = purchase.categories
    renamed = replace(purchase, categories=(root, replace(child, name="Pantry")))
    assert PlannedChange("category", child.ref, "change") in resolve(session, renamed).changes
    _apply(session, renamed)
    pantry = _categories(session)[child.ref]
    assert pantry.name == "Pantry"
    assert (groceries.name, groceries.parent_id) == ("Groceries", pantry.parent_id)
    assert _purchase_lines(session)[0].category_id == pantry.id
    rename_category(session, pantry.id, "My Pantry")
    _apply(session, replace(purchase, categories=(root, replace(child, name="Kitchen"))))
    link = _links(session)[child.ref]
    assert (link.name, link.category_id) == ("Kitchen", pantry.id)
    assert (pantry.name, _purchase_lines(session)[0].category_id) == ("My Pantry", pantry.id)
    assert set(session.scalars(select(Category.name))) == {"Food", "Groceries", "My Pantry"}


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
    for reread in (purchase, replace(purchase, categories=())):
        assert resolve(session, reread).changes == ()
        assert _apply(session, reread).changed == 0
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
    balance_only = replace(purchase, accounts=(supplied,))
    plan = resolve(session, balance_only)
    assert plan.changes == () and plan.counts == {}
    first = _apply(session, balance_only)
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
    from tests.importers.test_resolve_commit_undo import _dump

    root, child = purchase.categories
    if first_sight:
        _apply(session, replace(purchase, categories=(root,)))
        statement = purchase
    else:
        _apply(session, purchase)
        statement = replace(purchase, categories=(root, replace(child, name="Kitchen")))
    before = _dump(session)
    plan = resolve(session, statement)
    assert not session.new and not session.dirty and not session.deleted
    assert _dump(session) == before
    assert PlannedChange("transaction", "purchase", "change") in plan.changes
    assert _apply(session, statement).changed == 1
    assert _purchase_lines(session)[0].category_id == _categories(session)["groceries"].id
    assert resolve(session, statement).changes == ()


def test_child_follows_parent_relink(session, purchase):
    root, child = purchase.categories
    dining = StatementCategory("dining", "Dining", None)
    fresh = StatementCategory("fresh", "Fresh", child.ref)
    initial = replace(purchase, categories=(root, child, dining, fresh))
    _apply(session, initial)
    before = _categories(session)
    changed_parent = replace(root, name="Dining")
    changed = replace(initial, categories=(fresh, child, changed_parent, dining))
    plan = resolve(session, changed)
    assert PlannedChange("category", child.ref, "change") in plan.changes
    _apply(session, changed)
    after = _categories(session)
    assert after[root.ref].id == before[dining.ref].id
    assert after[child.ref].parent_id == after[root.ref].id
    assert after[fresh.ref].parent_id == after[child.ref].id
    assert before[child.ref].parent_id == before[root.ref].id
    assert before[fresh.ref].parent_id == before[child.ref].id
    assert _purchase_lines(session)[0].category_id == after[child.ref].id
    assert before[child.ref].id not in {link.category_id for link in _links(session).values()}
    assert resolve(session, changed).changes == ()


def test_partial_category_move_cannot_cycle_through_an_omitted_link(session, purchase):
    _apply(session, purchase)
    root, child = purchase.categories
    partial = replace(
        purchase,
        categories=(replace(root, parent_ref=child.ref),),
        coverage=Coverage("window", date(2025, 1, 1), date(2025, 1, 5)),
    )
    with pytest.raises(ValueError, match=r"^Invalid source category hierarchy\.$"):
        resolve(session, partial)
    links = _links(session)
    assert (links[root.ref].parent_ref, links[child.ref].parent_ref) == (None, root.ref)


def test_user_renamed_child_kept_when_parent_relinks(session, purchase):
    from duckets.services.categories import rename_category
    from tests.importers.test_resolve_commit_undo import _changes

    root, child = purchase.categories
    dining = StatementCategory("dining", "Dining", None)
    initial = replace(purchase, categories=(root, child, dining))
    (draft,) = initial.transactions
    initial = _change(initial, draft.ref, lines=(draft.lines[0],))
    _apply(session, initial)
    linked_child = _categories(session)[child.ref]
    rename_category(session, linked_child.id, "Supermarket", parent_id=None)
    changed = replace(initial, categories=(child, replace(root, name="Dining")))
    assert resolve(session, changed).changes == (PlannedChange("category", root.ref, "change"),)
    run = _apply(session, changed)
    assert {row.table for row in _changes(session, run)} == {"source_category"}
    assert run.changed == 0
    assert _links(session)[child.ref].category_id == linked_child.id
    assert (linked_child.name, linked_child.parent_id) == ("Supermarket", None)
    assert _purchase_lines(session)[0].category_id == linked_child.id

    own_rename = replace(changed, categories=(replace(child, name="Pantry"),))
    _apply(session, own_rename)
    assert _links(session)[child.ref].name == "Pantry"
    assert _links(session)[child.ref].category_id == linked_child.id
    assert linked_child.name == "Supermarket"


@pytest.mark.parametrize("hand_move", [False, True])
def test_child_already_at_target_has_no_planned_or_logged_change(session, purchase, hand_move):
    from duckets.services.categories import rename_category
    from tests.importers.test_resolve_commit_undo import _changes

    root, child = purchase.categories
    dining = StatementCategory("dining", "Dining", None)
    initial = replace(purchase, categories=(root, child, dining))
    _apply(session, initial)
    categories = _categories(session)
    linked_child = categories[child.ref]
    target = categories[dining.ref].id
    if hand_move:
        rename_category(session, linked_child.id, parent_id=target)
    else:
        linked_child.parent_id = target
        session.flush()
    changed = replace(initial, categories=(child, replace(root, name="Dining")))
    category_changes = tuple(c for c in resolve(session, changed).changes if c.kind == "category")
    assert category_changes == (PlannedChange("category", root.ref, "change"),)
    run = _apply(session, changed)
    links = [row for row in _changes(session, run) if row.table == "source_category"]
    assert len(links) == 1
    assert _links(session)[child.ref].category_id == linked_child.id
    assert linked_child.parent_id == target


@pytest.mark.parametrize("order", ["forward", "reverse", "shared"])
def test_chained_rename_names_follow_source(session, purchase, order):
    root, child = purchase.categories
    if order == "shared":
        (draft,) = purchase.transactions
        alias = StatementCategory(child.ref, "Food", None)
        initial = replace(
            purchase,
            categories=(root, alias),
            transactions=(
                replace(draft, lines=(draft.lines[0],)),
                replace(
                    draft, ref="second", lines=(replace(draft.lines[0], category_ref=root.ref),)
                ),
            ),
        )
        _apply(session, initial)
        _apply(
            session,
            replace(
                initial, categories=(replace(root, name="Meals"), replace(alias, name="Meals"))
            ),
        )
        lines = _purchase_lines(session)
        assert len(lines) == 2
        assert [session.get(Category, line.category_id).name for line in lines] == [
            "Meals",
            "Meals",
        ]
        assert set(session.scalars(select(Category.name))) == {"Food", "Meals"}
        return
    reverse = order == "reverse"
    alpha = StatementCategory(root.ref, "Alpha", None)
    beta = StatementCategory(child.ref, "Beta", None)
    _apply(session, replace(purchase, categories=(alpha, beta)))
    changes = (replace(alpha, name="Beta"), replace(beta, name="Gamma"))
    _apply(session, replace(purchase, categories=changes[::-1] if reverse else changes))
    assert [session.get(Category, line.category_id).name for line in _purchase_lines(session)] == [
        "Gamma",
        "Beta",
    ]
    assert set(session.scalars(select(Category.name))) == {"Alpha", "Beta", "Gamma"}
