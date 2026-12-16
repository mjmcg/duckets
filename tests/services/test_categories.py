from dataclasses import replace

import pytest
from sqlalchemy import select

from duckets.importers.undo import undo_import
from duckets.models.portfolio import Activity, Category, Tag
from duckets.services.transactions import revert_transaction, update_transaction
from tests.importers.test_resolve_commit_undo import _statement
from tests.importers.test_source_records import _apply, _change
from tests.quicken.synth import split_purchase
from tests.quicken.test_importer import _by_ref


def test_category_tree_rename_and_errors(session, tmp_path):
    from duckets.services import categories as service

    _apply(session, _statement(tmp_path, split_purchase()))
    (food,) = service.list_categories(session)
    (groceries,) = food.children
    with pytest.raises(service.InvalidParent):
        service.rename_category(session, food.id, "Food", parent_id=groceries.id)
    with pytest.raises(service.InvalidParent):
        service.rename_category(session, food.id, "Food", parent_id=990)
    with pytest.raises(service.HasChildren):
        service.delete_category(session, food.id, move_to=None)
    with pytest.raises(service.NameTaken):
        service.rename_category(session, groceries.id, "FOOD", parent_id=None)
    for target in (groceries.id, 990):
        with pytest.raises(service.InvalidMoveTarget):
            service.delete_category(session, groceries.id, move_to=target)
    with pytest.raises(service.NotFound):
        service.rename_category(session, 990, "Missing")
    with pytest.raises(service.NotFound):
        service.delete_category(session, 990, move_to=None)
    service.rename_category(session, groceries.id, "Apples")
    assert service.list_categories(session)[0].children[0].name == "Apples"
    service.rename_category(session, groceries.id, "Apples", parent_id=None)
    assert [row.name for row in service.list_categories(session)] == ["Apples", "Food"]


def test_tag_rename_list_delete_and_errors(session, tmp_path):
    from duckets.models import SourceTag
    from duckets.services import categories as service

    _apply(session, _statement(tmp_path, split_purchase()))
    reimbursable, vacation = service.list_tags(session)
    assert (reimbursable.name, vacation.name) == ("Reimbursable", "Vacation")
    with pytest.raises(service.NameTaken):
        service.rename_tag(session, vacation.id, "REIMBURSABLE")
    with pytest.raises(service.NotFound):
        service.rename_tag(session, 990, "Missing")
    with pytest.raises(service.NotFound):
        service.delete_tag(session, 990)
    service.rename_tag(session, vacation.id, "Holiday")
    link = session.scalar(select(SourceTag).filter_by(name="Vacation"))
    assert (link.tag_id, service.list_tags(session)[0].name) == (vacation.id, "Holiday")
    service.delete_tag(session, vacation.id)
    assert link.tag_id is None
    assert [row.name for row in service.list_tags(session)] == ["Reimbursable"]


def test_revert_links_unseen_tag(session, tmp_path):
    from duckets.models import SourceTag

    statement = _statement(tmp_path, split_purchase())
    _apply(session, statement)
    activity = _by_ref(session, Activity)["purchase"]
    personal = Tag(name="Personal")
    session.add(personal)
    session.flush()
    update_transaction(session, activity.id, {"tags": [personal.id]})
    _apply(session, _change(statement, "purchase", tags=("New Label",)))
    assert session.scalar(select(SourceTag).filter_by(name="New Label")) is None
    assert revert_transaction(session, activity.id).tags == ("New Label",)
    link = session.scalars(select(SourceTag).filter_by(name="New Label")).one()
    assert (link.source, session.get(Tag, link.tag_id).name) == ("quicken", "New Label")


def test_undo_keeps_user_category_rename(session, tmp_path):
    from duckets.services.categories import rename_category

    statement = _statement(tmp_path, split_purchase())
    _apply(session, statement)
    root, child = statement.categories
    last = _apply(session, replace(statement, categories=(root, replace(child, name="Pantry"))))
    category = session.scalars(select(Category).filter_by(name="Pantry")).one()
    rename_category(session, category.id, "My Pantry", parent_id=None)
    assert undo_import(session, last.id).status == "undone"
    assert (category.name, category.parent_id, category.name_set_by_user) == (
        "My Pantry",
        None,
        True,
    )


@pytest.mark.parametrize(("model", "limit"), [(Category, 200), (Tag, 100)])
@pytest.mark.parametrize("name", ["", "  \t ", "Household" * 25])
def test_invalid_rename_leaves_name_unchanged(session, model, limit, name):
    from duckets.services import categories as service

    row = model(name="Pantry")
    session.add(row)
    session.flush()
    rename = service.rename_category if model is Category else service.rename_tag
    with pytest.raises(ValueError, match=rf"^Name must be 1 to {limit} characters\.$"):
        rename(session, row.id, name)
    assert row.name == "Pantry"


@pytest.mark.parametrize("model", [Category, Tag])
def test_rename_checks_and_stores_trimmed_name(session, model):
    from duckets.services import categories as service

    row = model(name="Pantry")
    session.add_all([row, model(name="Existing")])
    session.flush()
    rename = service.rename_category if model is Category else service.rename_tag
    with pytest.raises(service.NameTaken):
        rename(session, row.id, "  EXISTING  ")
    rename(session, row.id, "  Food  ")
    assert row.name == "Food"
