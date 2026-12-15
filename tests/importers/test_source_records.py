import json
from dataclasses import replace
from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy import select

from duckets.db import session_factory
from duckets.importers.commit import commit, source_values
from duckets.importers.pipeline import read_quicken_now
from duckets.importers.resolve import Choices, PlannedChange, resolve
from duckets.importers.statement import Coverage
from duckets.importers.undo import undo_import
from duckets.models.household import Account
from duckets.models.portfolio import Activity, ActivityTag, LotAssignment, SourceTransaction, Tag
from duckets.services.transactions import (
    answer_exception,
    clear_ignored,
    delete_transaction,
    update_transaction,
)
from tests.importers.test_pipeline import _BUNDLE as _PIPELINE_BUNDLE
from tests.importers.test_resolve_commit_undo import _statement
from tests.quicken.synth import build_quicken, split_purchase
from tests.quicken.test_importer import _READ_AT, _by_ref


def _apply(session, statement, choices=None):
    run = commit(
        session, resolve(session, statement, choices), file_label="Test", started_at=_READ_AT
    )
    assert run.status == "ok", run.summary
    return run


def _change(statement, ref, **changes):
    return replace(
        statement,
        transactions=tuple(
            replace(draft, **changes) if draft.ref == ref else draft
            for draft in statement.transactions
        ),
    )


@pytest.fixture
def imported(session, tmp_path):
    statement = _statement(tmp_path / "source")
    _apply(session, statement)
    return statement, _by_ref(session, Activity), _by_ref(session, SourceTransaction)


def test_first_import_creates_linked_records(session, imported):
    statement, activities, records = imported
    assert records.keys() == activities.keys() == {draft.ref for draft in statement.transactions}
    for draft in statement.transactions:
        record = records[draft.ref]
        assert (record.state, record.activity_id, record.account_ref) == (
            "linked",
            activities[draft.ref].id,
            draft.account_ref,
        )
        assert record.values == json.dumps(source_values(draft), sort_keys=True)
    assert json.loads(records["sell"].values)["lot_assignments"] == [["buy", "4"]]


def test_edited_date_and_amount_not_duplicated(session, imported):
    statement, activities, _ = imported
    row = activities["div"]
    update_transaction(session, row.id, {"date": date(2025, 1, 3), "amount": Decimal(80)})
    assert resolve(session, statement).changes == ()
    assert _apply(session, statement).added == 0
    assert _by_ref(session, Activity)["div"].id == row.id
    assert (row.date, row.amount) == (date(2025, 1, 3), Decimal(80))


def test_unedited_follows_source(session, imported):
    statement, activities, records = imported
    changed = _change(statement, "div", amount=Decimal("40.00"))
    assert _apply(session, changed).changed == 1
    assert activities["div"].amount == Decimal(40)
    assert json.loads(records["div"].values)["amount"] == "40.00"


def test_edited_field_kept_others_follow(session, imported):
    statement, activities, records = imported
    row = activities["div"]
    update_transaction(session, row.id, {"payee": "Local Market"})
    changed = _change(statement, "div", payee="Source Market", amount=Decimal(40))
    assert _apply(session, changed).changed == 1
    assert (row.payee, row.amount) == ("Local Market", Decimal(40))
    assert json.loads(records["div"].values)["payee"] == "Source Market"


def test_edited_lines_kept(session, tmp_path):
    statement = _statement(tmp_path, split_purchase())
    _apply(session, statement)
    row = _by_ref(session, Activity)["purchase"]
    values = {"lines": [{"category_id": None, "amount": Decimal("-25"), "is_transfer": True}]}
    edited = update_transaction(session, row.id, values)
    changed = _change(statement, "purchase", lines=())
    assert _apply(session, changed).changed == 1
    assert update_transaction(session, row.id, {}).lines == edited.lines
    assert json.loads(_by_ref(session, SourceTransaction)["purchase"].values)["lines"] == []


def test_edited_tags_kept(session, tmp_path):
    statement = _statement(tmp_path, split_purchase())
    _apply(session, statement)
    row = _by_ref(session, Activity)["purchase"]
    tag = Tag(name="Personal")
    session.add(tag)
    session.flush()
    update_transaction(session, row.id, {"tags": [tag.id]})
    changed = _change(statement, "purchase", tags=("New Label",))
    assert _apply(session, changed).changed == 1
    assert update_transaction(session, row.id, {}).tags == ("Personal",)
    assert session.scalar(select(Tag).filter_by(name="New Label")) is None


def test_source_change_in_edited_field_counts_once(session, imported):
    statement, activities, _ = imported
    row = activities["div"]
    update_transaction(session, row.id, {"amount": Decimal(30)})
    changed = _change(statement, "div", amount=Decimal(40))
    assert resolve(session, changed).counts == {"transaction": {"change": 1}}
    assert _apply(session, changed).changed == 1
    assert row.amount == Decimal(30)
    assert resolve(session, changed).changes == ()
    assert _apply(session, changed).changed == 0


def test_deleted_found_again_is_exception(session, imported):
    statement, activities, records = imported
    record = records["div"]
    delete_transaction(session, activities["div"].id)
    assert (record.state, record.activity_id) == ("deleted", None)
    plan = resolve(session, statement)
    assert plan.exceptions == (record.id,)
    assert plan.changes == (PlannedChange("exception", "div", "add"),)
    assert plan.counts == {"exception": {"add": 1}}
    assert _apply(session, statement).added == 0
    assert (record.state, record.activity_id) == ("held", None)
    assert resolve(session, statement).exceptions == (record.id,)


def test_import_again_restores(session, imported):
    statement, activities, records = imported
    row, record = activities["div"], records["div"]
    update_transaction(session, row.id, {"amount": Decimal(80)})
    delete_transaction(session, row.id)
    changed = _change(statement, "div", amount=Decimal(30))
    run = _apply(session, changed, Choices(exceptions={record.id: "import"}))
    row = _by_ref(session, Activity)["div"]
    assert (row.amount, row.edited_fields) == (Decimal(30), "[]")
    assert (record.state, record.activity_id) == ("linked", row.id)
    assert run.added == 1
    assert json.loads(run.summary)["records"] == {
        "kept_edited": 0,
        "held": 0,
        "ignored": 0,
        "imported_again": 1,
    }


def test_ignore_remembered(session, imported):
    statement, activities, records = imported
    record = records["div"]
    delete_transaction(session, activities["div"].id)
    _apply(session, statement, Choices(exceptions={record.id: "ignore"}))
    changed = _change(statement, "div", amount=Decimal(30))
    assert resolve(session, changed).exceptions == ()
    run = _apply(session, changed)
    assert run.added == run.changed == 0
    assert (record.state, record.activity_id) == ("ignored", None)
    assert json.loads(record.values)["amount"] == "30"


def test_clear_ignored(session, imported):
    statement, activities, records = imported
    for ref in ("div", "in"):
        delete_transaction(session, activities[ref].id)
    _apply(session, statement, Choices(exceptions={records[r].id: "ignore" for r in ("div", "in")}))
    account_id = _by_ref(session, Account)["acct"].id
    assert clear_ignored(session, account_id) == 1
    assert clear_ignored(session, account_id) == 0
    assert (records["div"].state, records["in"].state) == ("deleted", "ignored")
    assert resolve(session, statement).exceptions == (records["div"].id,)


def test_scheduled_read_holds_exceptions(engine, settings, tmp_path):
    factory = session_factory(engine)
    bundle = build_quicken(tmp_path / "synthetic", _PIPELINE_BUNDLE)
    settings = settings.model_copy(update={"quicken_path": bundle})
    today = date(2025, 1, 10)
    assert read_quicken_now(settings, factory, today=today).ok
    with factory.begin() as session:
        delete_transaction(session, _by_ref(session, Activity)["div"].id)
    result = read_quicken_now(settings, factory, today=today)
    assert result.ok and result.engine_run_id is not None
    assert result.message.endswith("; 1 import exceptions held.")
    with factory() as session:
        record = _by_ref(session, SourceTransaction)["div"]
        assert (record.state, record.activity_id) == ("held", None)


def test_held_partner_treated_as_missing(session, imported):
    statement, activities, _ = imported
    for ref in ("in", "buy"):
        delete_transaction(session, activities[ref].id)
    run = _apply(session, statement)
    assert activities["out"].transfer_pair_id is None
    assert not session.scalars(select(LotAssignment)).all()
    assert json.loads(run.summary)["lot_assignments_dropped"] == 1


def test_window_unlinks_transfer_to_ignored_partner(session, imported):
    statement, activities, records = imported
    delete_transaction(session, activities["div"].id)
    _apply(session, statement, Choices(exceptions={records["div"].id: "ignore"}))
    out = next(draft for draft in statement.transactions if draft.ref == "out")
    assert activities["out"].transfer_pair_id == activities["in"].id
    window = replace(
        statement, coverage=Coverage("window"), transactions=(replace(out, transfer_ref="div"),)
    )
    _apply(session, window)
    assert activities["out"].transfer_pair_id is None


def test_full_source_keeps_edited_removed(session, imported):
    statement, activities, records = imported
    row, record = activities["div"], records["div"]
    update_transaction(session, row.id, {"memo": "Local note"})
    changed = replace(
        statement, transactions=tuple(d for d in statement.transactions if d.ref != "div")
    )
    before = record.values
    assert resolve(session, changed).changes == ()
    run = _apply(session, changed)
    assert run.removed == 0
    assert json.loads(run.summary)["records"]["kept_edited"] == 1
    assert _by_ref(session, Activity)["div"].memo == "Local note"
    assert (record.state, record.activity_id, record.values) == ("linked", row.id, before)


def test_full_source_removes_unedited_keeps_unlinked_records(session, imported):
    statement, activities, records = imported
    for ref in ("buy-two", "in", "div"):
        delete_transaction(session, activities[ref].id)
    first = replace(
        statement, transactions=tuple(d for d in statement.transactions if d.ref != "div")
    )
    _apply(session, first, Choices(exceptions={records["in"].id: "ignore"}))
    removed = {"buy-two", "in", "div", "drip"}
    changed = replace(
        statement, transactions=tuple(d for d in statement.transactions if d.ref not in removed)
    )
    plan = resolve(session, changed)
    assert plan.changes == (PlannedChange("transaction", "drip", "remove"),)
    assert _apply(session, changed).removed == 1
    assert not removed & _by_ref(session, Activity).keys()
    remaining = _by_ref(session, SourceTransaction)
    assert "drip" not in remaining
    assert [remaining[ref].state for ref in ("buy-two", "in", "div")] == [
        "held",
        "ignored",
        "deleted",
    ]


def test_answer_exception_is_an_undoable_import(session, imported):
    statement, activities, records = imported
    record = records["in"]
    delete_transaction(session, activities["in"].id)
    _apply(session, statement)
    run = answer_exception(session, record.id, "import", started_at=_READ_AT)
    assert (run.status, run.undoable, run.file_label, run.added) == (
        "ok",
        True,
        "Import exception",
        1,
    )
    restored = _by_ref(session, Activity)["in"]
    assert restored.transfer_pair_id == activities["out"].id
    assert activities["out"].transfer_pair_id == restored.id
    undo_import(session, run.id)
    assert (record.state, record.activity_id) == ("held", None)
    assert "in" not in _by_ref(session, Activity)
    assert activities["out"].transfer_pair_id is None


def test_undo_keeps_later_edits(session, imported):
    statement, activities, _ = imported
    row = activities["div"]
    changed = _change(statement, "div", amount=Decimal(40))
    run = _apply(session, changed)
    update_transaction(session, row.id, {"payee": "Local Market"})
    undo_import(session, run.id)
    assert (row.payee, row.amount, row.edited_fields) == ("Local Market", Decimal(10), '["payee"]')


def test_undo_removes_added_activity_with_your_lines(session, imported):
    statement, _, _ = imported
    draft = replace(next(d for d in statement.transactions if d.ref == "div"), ref="extra")
    run = _apply(session, replace(statement, transactions=(*statement.transactions, draft)))
    row = _by_ref(session, Activity)["extra"]
    tag = Tag(name="Local Label")
    session.add(tag)
    session.flush()
    update_transaction(
        session,
        row.id,
        {
            "lines": [{"category_id": None, "amount": Decimal(10), "is_transfer": False}],
            "tags": [tag.id],
        },
    )
    undo_import(session, run.id)
    assert "extra" not in _by_ref(session, Activity)
    assert "extra" not in _by_ref(session, SourceTransaction)
    assert session.scalar(select(ActivityTag).filter_by(tag_id=tag.id)) is None


def test_undo_keeps_later_line_and_tag_edits(session, tmp_path):
    statement = _statement(tmp_path, split_purchase())
    _apply(session, statement)
    (draft,) = statement.transactions
    changed = _change(statement, draft.ref, lines=draft.lines[:1], tags=draft.tags[:1])
    run = _apply(session, changed)
    tag = Tag(name="Local Label")
    session.add(tag)
    session.flush()
    row_id = _by_ref(session, Activity)[draft.ref].id
    edited = update_transaction(
        session,
        row_id,
        {
            "lines": [{"category_id": None, "amount": Decimal("-75"), "is_transfer": True}],
            "tags": [tag.id],
        },
    )
    undo_import(session, run.id)
    assert update_transaction(session, row_id, {}) == edited


def test_identical_reread_plans_nothing(session, tmp_path):
    statement = _statement(tmp_path, split_purchase())
    _apply(session, statement)
    (draft,) = statement.transactions
    record = _by_ref(session, SourceTransaction)["purchase"]
    before = record.values
    same = _change(
        statement,
        draft.ref,
        amount=Decimal(draft.amount).quantize(Decimal("0.0000")),
        lines=tuple(reversed(draft.lines)),
        tags=tuple(tag.upper() for tag in reversed(draft.tags)),
    )
    assert resolve(session, same).changes == ()
    run = _apply(session, same)
    assert run.changed == 0 and record.values == before
