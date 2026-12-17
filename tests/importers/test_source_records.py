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
from duckets.importers.undo import UndoBlocked, UndoConflicts, edited_lost, undo_import
from duckets.models.household import Account
from duckets.models.portfolio import (
    Activity,
    ActivityLine,
    ActivityTag,
    LotAssignment,
    SourceTransaction,
    Tag,
)
from duckets.services.transactions import (
    answer_exception,
    clear_ignored,
    delete_transaction,
    revert_transaction,
    update_transaction,
)
from tests.importers.test_pipeline import _BUNDLE as _PIPELINE_BUNDLE
from tests.importers.test_resolve_commit_undo import _dump, _statement
from tests.quicken.synth import SAccount, STxn, SynthQuicken, build_quicken, split_purchase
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


def _window(statement, ref, **changes):
    draft = next(draft for draft in statement.transactions if draft.ref == ref)
    return replace(
        statement, coverage=Coverage("window"), transactions=(replace(draft, **changes),)
    )


def test_window_without_lines_keeps_record_lines(session, tmp_path):
    statement = _statement(tmp_path, split_purchase())
    _apply(session, statement)
    record = _by_ref(session, SourceTransaction)["purchase"]
    before = json.loads(record.values)
    _apply(session, _window(statement, "purchase", amount=Decimal(-120), lines=(), tags=()))
    stored = json.loads(record.values)
    assert stored["amount"] == "-120"
    assert stored["lines"] == before["lines"]
    assert stored["tags"] == ["Reimbursable", "Vacation"]
    row = revert_transaction(session, record.activity_id)
    assert [line.amount for line in row.lines] == [Decimal(-60), Decimal(-40)]
    assert set(row.tags) == {"Reimbursable", "Vacation"}


def test_window_line_overrides_by_sequence(session, tmp_path):
    statement = _statement(tmp_path, split_purchase())
    _apply(session, statement)
    (draft,) = statement.transactions
    change = replace(draft.lines[0], amount=Decimal("-80.00"))
    _apply(session, _window(statement, draft.ref, lines=(change,), tags=("vacation",)))
    record = _by_ref(session, SourceTransaction)[draft.ref]
    stored = json.loads(record.values)
    assert [(line["sequence"], line["amount"]) for line in stored["lines"]] == [
        (0, "-80.00"),
        (1, "-40"),
    ]
    assert stored["tags"] == ["Reimbursable", "vacation"]


def test_window_omitting_lines_is_not_a_change(session, tmp_path):
    statement = _statement(tmp_path, split_purchase())
    _apply(session, statement)
    (draft,) = statement.transactions
    window = _window(statement, draft.ref, amount=Decimal(-120), lines=(), tags=())
    _apply(session, window)
    assert resolve(session, window).changes == ()
    assert resolve(session, _window(statement, draft.ref, amount=Decimal(-120))).changes == ()


def test_window_none_transfer_keeps_stored_ref(session, imported):
    statement, _, records = imported
    _apply(session, _window(statement, "out", amount=Decimal(-700), transfer_ref=None))
    assert json.loads(records["out"].values)["transfer_ref"] == "in"


def _revert_after_run(session, imported, **changes):
    statement, activities, records = imported
    row = activities["div"]
    update_transaction(session, row.id, {"payee": "Local Market"})
    run = _apply(session, _change(statement, "div", payee="New Market", **changes))
    revert_transaction(session, row.id)
    return row, records["div"], run


def test_undo_after_revert_of_edit_made_before_run_conflicts(session, imported):
    _, _, run = _revert_after_run(session, imported)
    before = _dump(session)
    with pytest.raises(UndoConflicts):
        undo_import(session, run.id)
    assert _dump(session) == before


def test_undo_after_revert_with_logged_activity_conflicts(session, imported):
    _, _, run = _revert_after_run(session, imported, amount=Decimal(40))
    before = _dump(session)
    with pytest.raises(UndoConflicts):
        undo_import(session, run.id)
    assert _dump(session) == before


def test_undo_after_reedit_passes(session, imported):
    row, record, run = _revert_after_run(session, imported)
    update_transaction(session, row.id, {"payee": "Another Market"})
    undo_import(session, run.id)
    assert row.payee == "Another Market"
    assert row.edited_fields == '["payee"]'
    assert json.loads(record.values)["payee"] is None


def test_undo_keeps_empty_edit_flags(session, imported):
    statement, activities, _ = imported
    row = activities["div"]
    update_transaction(session, row.id, {"memo": "Local note"})
    run = _apply(session, _change(statement, "div", amount=Decimal(40)))
    revert_transaction(session, row.id)
    undo_import(session, run.id)
    assert row.amount == Decimal(10)
    assert row.edited_fields == "[]"


def test_full_read_links_to_kept_edited_partner(session, imported):
    statement, activities, _ = imported
    for ref in ("in", "buy"):
        update_transaction(session, activities[ref].id, {"memo": "Keep"})
    full = replace(
        statement,
        transactions=tuple(d for d in statement.transactions if d.ref not in {"in", "buy"}),
    )
    run = _apply(session, full)
    assert (activities["out"].transfer_pair_id, activities["in"].transfer_pair_id) == (
        activities["in"].id,
        activities["out"].id,
    )
    assignment = session.scalar(select(LotAssignment))
    assert (assignment.activity_id, assignment.lot_activity_id) == (
        activities["sell"].id,
        activities["buy"].id,
    )
    assert json.loads(run.summary).get("lot_assignments_dropped", 0) == 0


def test_repointed_transfer_clears_old_partner(session, imported):
    statement, activities, _ = imported
    _apply(session, _window(statement, "out", transfer_ref="div"))
    assert activities["out"].transfer_pair_id == activities["div"].id
    assert activities["in"].transfer_pair_id is None


def test_window_none_transfer_keeps_link(session, imported):
    statement, activities, _ = imported
    _apply(session, _window(statement, "out", transfer_ref=None))
    assert activities["out"].transfer_pair_id == activities["in"].id
    assert activities["in"].transfer_pair_id == activities["out"].id


def _manual_replacement(session, account_id):
    manual = Activity(
        account_id=account_id,
        date=date(2025, 1, 2),
        activity_type="deposit",
        amount=Decimal(20),
        source="manual",
    )
    session.add(manual)
    session.flush()
    return manual


def test_undo_with_reused_activity_line_id_conflicts(session, tmp_path):
    statement = _statement(tmp_path, split_purchase())
    _apply(session, statement)
    (purchase,) = statement.transactions
    purchase_id = _by_ref(session, Activity)["purchase"].id
    update_transaction(
        session,
        purchase_id,
        {"lines": [{"category_id": None, "amount": Decimal(-60), "is_transfer": False}]},
    )
    extra = replace(purchase, ref="extra", lines=purchase.lines[:1])
    run = _apply(session, replace(statement, transactions=(purchase, extra)))
    activities = _by_ref(session, Activity)
    extra_row = activities["extra"]
    extra_id, account_id = extra_row.id, extra_row.account_id
    old_line_id = session.scalar(select(ActivityLine.id).filter_by(activity_id=extra_id))
    delete_transaction(session, extra_id)
    manual = _manual_replacement(session, account_id)
    assert manual.id == extra_id
    update_transaction(session, manual.id, {"memo": "Keep this"})
    assert len(revert_transaction(session, purchase_id).lines) == 2
    assert session.get(ActivityLine, old_line_id).activity_id == purchase_id
    assert edited_lost(session, run) == 0
    before = _dump(session)
    with pytest.raises(UndoConflicts):
        undo_import(session, run.id)
    assert _dump(session) == before


def test_undo_change_on_reused_id_conflicts(session, imported):
    statement, activities, _ = imported
    ref, row = max(activities.items(), key=lambda item: item[1].id)
    run = _apply(session, _change(statement, ref, amount=Decimal(40)))
    row_id, account_id = row.id, row.account_id
    delete_transaction(session, row_id)
    manual = _manual_replacement(session, account_id)
    assert manual.id == row_id
    before = _dump(session)
    with pytest.raises(UndoConflicts):
        undo_import(session, run.id)
    assert _dump(session) == before


@pytest.mark.parametrize("later_import", [False, True], ids=["manual", "later-import"])
def test_undo_does_not_relink_source_record_to_reused_activity_id(session, tmp_path, later_import):
    day = date(2025, 1, 2)
    statement = _statement(
        tmp_path,
        SynthQuicken(
            accounts=(SAccount("checking", "Synthetic Checking", type_name="CHECKING"),),
            transactions=(STxn("deposit", "checking", 1, day, 20),),
        ),
    )
    _apply(session, statement)
    row = _by_ref(session, Activity)["deposit"]
    row_id, account_id = row.id, row.account_id
    fields = {
        name: getattr(row, name)
        for name in (
            "date",
            "activity_type",
            "subtype",
            "amount",
            "fee",
            "payee",
            "quantity",
            "unit_price",
            "acquired",
            "security_id",
        )
    }
    update_transaction(session, row_id, {"payee": "Local Market"})
    run = _apply(session, _change(statement, "deposit", payee="Source Market"))
    delete_transaction(session, row_id)

    if later_import:
        (draft,) = statement.transactions
        later = _apply(session, replace(statement, transactions=(replace(draft, ref="other"),)))
        assert _by_ref(session, Activity)["other"].id == row_id
    else:
        manual = Activity(account_id=account_id, source="manual", **fields)
        session.add(manual)
        session.flush()
        assert manual.id == row_id
        update_transaction(session, manual.id, {"lines": [], "tags": []})

    before = _dump(session)
    if later_import:
        with pytest.raises(UndoBlocked) as failed:
            undo_import(session, run.id)
        assert failed.value.later_run_id == later.id
    else:
        with pytest.raises(UndoConflicts):
            undo_import(session, run.id)
    assert _dump(session) == before
    record = _by_ref(session, SourceTransaction)["deposit"]
    assert (record.state, record.activity_id) == ("deleted", None)


def test_undo_skips_changed_line_with_reused_id_when_lines_were_edited(session, tmp_path):
    statement = _statement(tmp_path, split_purchase())
    _apply(session, statement)
    (draft,) = statement.transactions
    changed_lines = (draft.lines[0], replace(draft.lines[1], amount=Decimal(-30)))
    run = _apply(session, _change(statement, draft.ref, lines=changed_lines))
    purchase = _by_ref(session, Activity)[draft.ref]
    original_id = session.scalar(
        select(ActivityLine.id).filter_by(activity_id=purchase.id, sequence=1)
    )
    edited = update_transaction(
        session,
        purchase.id,
        {"lines": [{"category_id": None, "amount": Decimal(-100), "is_transfer": False}]},
    )
    manual = _manual_replacement(session, purchase.account_id)
    replacement = update_transaction(
        session,
        manual.id,
        {"lines": [{"category_id": None, "amount": Decimal(20), "is_transfer": False}]},
    )
    assert session.get(ActivityLine, original_id).activity_id == manual.id
    undo_import(session, run.id)
    assert update_transaction(session, purchase.id, {}).lines == edited.lines
    assert update_transaction(session, manual.id, {}).lines == replacement.lines


def test_lot_change_refreshes_record_without_counting(session, imported):
    from duckets.models.portfolio import ImportChange

    statement, _, records = imported
    changed = _change(statement, "sell", lot_assignments=(("buy", Decimal(1)), ("buy", Decimal(2))))
    assert resolve(session, changed).changes == ()
    run = _apply(session, changed)
    assert run.changed == 0
    assert json.loads(records["sell"].values)["lot_assignments"] == [["buy", "1"], ["buy", "2"]]
    entry = session.scalars(
        select(ImportChange).filter_by(import_run_id=run.id, table="source_transaction")
    ).one()
    assert entry.action == "change"
    assert json.loads(json.loads(entry.before)["values"])["lot_assignments"] == [["buy", "4"]]

    equivalent = _change(statement, "sell", lot_assignments=(("buy", Decimal("3.00")),))
    for reread in (changed, equivalent):
        rerun = _apply(session, reread)
        assert rerun.added == rerun.changed == rerun.removed == 0
        assert (
            session.scalar(
                select(ImportChange).filter_by(import_run_id=rerun.id, table="source_transaction")
            )
            is None
        )


def test_imported_again_sale_gets_current_lots(session, imported):
    statement, activities, records = imported
    changed = _change(statement, "sell", lot_assignments=(("buy", Decimal(3)),))
    _apply(session, changed)
    delete_transaction(session, activities["sell"].id)
    _apply(session, changed, Choices(exceptions={records["sell"].id: "import"}))
    restored = _by_ref(session, Activity)["sell"]
    assignment = session.scalars(select(LotAssignment).filter_by(activity_id=restored.id)).one()
    assert (assignment.lot_activity_id, assignment.quantity) == (activities["buy"].id, Decimal(3))


def test_answer_import_restores_sales_lots(session, imported):
    statement, activities, records = imported
    changed = _change(statement, "sell", lot_assignments=(("buy", Decimal(1)), ("buy", Decimal(2))))
    _apply(session, changed)
    delete_transaction(session, activities["buy"].id)
    _apply(session, changed)
    assert records["buy"].state == "held"
    assert session.scalar(select(LotAssignment)) is None

    run = answer_exception(session, records["buy"].id, "import", started_at=_READ_AT)
    assert run.status == "ok"
    purchase = _by_ref(session, Activity)["buy"]
    assignments = session.execute(
        select(LotAssignment.activity_id, LotAssignment.lot_activity_id, LotAssignment.quantity)
    )
    assert assignments.all() == [(activities["sell"].id, purchase.id, Decimal(3))]
    undo_import(session, run.id)
    assert records["buy"].state == "held"
    assert session.scalar(select(LotAssignment)) is None


def test_full_read_restores_lots_only_for_kept_sales(session, imported):
    statement, activities, records = imported
    sell = next(draft for draft in statement.transactions if draft.ref == "sell")
    second_sale = replace(sell, ref="other-sell")
    both_sales = replace(statement, transactions=(*statement.transactions, second_sale))
    _apply(session, both_sales)
    update_transaction(session, activities["sell"].id, {"memo": "Keep sale"})
    delete_transaction(session, activities["buy"].id)
    full = replace(
        both_sales,
        transactions=tuple(
            draft for draft in both_sales.transactions if draft.ref not in {"sell", "other-sell"}
        ),
    )
    _apply(session, full, Choices(exceptions={records["buy"].id: "import"}))
    restored = _by_ref(session, Activity)
    assert "other-sell" not in restored
    assignments = session.execute(
        select(LotAssignment.activity_id, LotAssignment.lot_activity_id, LotAssignment.quantity)
    )
    assert assignments.all() == [(restored["sell"].id, restored["buy"].id, Decimal(4))]


def test_undo_after_clear_ignored_conflicts(session, imported):
    statement, activities, records = imported
    record = records["div"]
    delete_transaction(session, activities["div"].id)
    _apply(session, statement, Choices(exceptions={record.id: "ignore"}))
    run = _apply(session, _change(statement, "div", amount=Decimal(40)))
    assert (record.state, json.loads(record.values)["amount"]) == ("ignored", "40")
    assert clear_ignored(session, _by_ref(session, Account)["acct"].id) == 1
    with pytest.raises(UndoConflicts):
        undo_import(session, run.id)
    assert (record.state, json.loads(record.values)["amount"]) == ("deleted", "40")


def test_undo_after_deleting_changed_transaction_conflicts(session, imported):
    statement, activities, records = imported
    run = _apply(session, _change(statement, "div", amount=Decimal(40)))
    delete_transaction(session, activities["div"].id)
    before = _dump(session)
    with pytest.raises(UndoConflicts):
        undo_import(session, run.id)
    assert _dump(session) == before
    record = records["div"]
    assert (record.state, record.activity_id, json.loads(record.values)["amount"]) == (
        "deleted",
        None,
        "40",
    )


@pytest.mark.parametrize(
    ("coverage", "draft_lots", "expected_units"),
    [
        ("window", (), Decimal(4)),
        ("window", (("buy", Decimal(3)),), Decimal(3)),
        ("full", (), None),
    ],
    ids=["omitted-window-lots", "explicit-window-lots", "omitted-full-lots"],
)
def test_window_restore_keeps_present_sales_lots(
    session, imported, coverage, draft_lots, expected_units
):
    statement, activities, records = imported
    delete_transaction(session, activities["buy"].id)
    sale_id = activities["sell"].id
    changed = _change(statement, "sell", lot_assignments=draft_lots)
    if coverage == "window":
        changed = replace(
            changed,
            coverage=Coverage("window"),
            transactions=tuple(
                draft for draft in changed.transactions if draft.ref in {"buy", "sell"}
            ),
        )
    run = _apply(session, changed, Choices(exceptions={records["buy"].id: "import"}))
    purchase_id = _by_ref(session, Activity)["buy"].id
    assignments = session.execute(
        select(LotAssignment.activity_id, LotAssignment.lot_activity_id, LotAssignment.quantity)
    )
    assert assignments.all() == (
        [] if expected_units is None else [(sale_id, purchase_id, expected_units)]
    )
    undo_import(session, run.id)
    assert session.scalar(select(LotAssignment)) is None


def test_undo_after_answer_ignore_and_clear_conflicts(session, imported):
    statement, activities, records = imported
    record = records["div"]
    delete_transaction(session, activities["div"].id)
    _apply(session, statement)
    assert record.state == "held"
    run = answer_exception(session, record.id, "ignore", started_at=_READ_AT)
    assert run.status == "ok" and record.state == "ignored"
    assert clear_ignored(session, _by_ref(session, Account)["acct"].id) == 1
    before = _dump(session)
    with pytest.raises(UndoConflicts):
        undo_import(session, run.id)
    assert _dump(session) == before


def test_undo_after_deleting_added_transaction_conflicts(session, imported):
    statement, _, _ = imported
    div = next(draft for draft in statement.transactions if draft.ref == "div")
    added = replace(statement, transactions=(*statement.transactions, replace(div, ref="extra")))
    run = _apply(session, added)
    delete_transaction(session, _by_ref(session, Activity)["extra"].id)
    assert _by_ref(session, SourceTransaction)["extra"].state == "deleted"
    before = _dump(session)
    with pytest.raises(UndoConflicts):
        undo_import(session, run.id)
    assert _dump(session) == before


def test_undo_after_clearing_already_deleted_record_succeeds(session, imported):
    statement, activities, records = imported
    record = records["div"]
    delete_transaction(session, activities["div"].id)
    ignored = _apply(session, statement, Choices(exceptions={record.id: "ignore"}))
    assert record.state == "ignored"
    assert clear_ignored(session, _by_ref(session, Account)["acct"].id) == 1
    undo_import(session, ignored.id)
    assert record.state == "deleted"


@pytest.mark.parametrize(
    ("coverage", "draft_partner", "expected_partner"),
    [("window", None, "in"), ("window", "div", "div"), ("full", None, None)],
    ids=["omitted-window-partner", "explicit-window-partner", "omitted-full-partner"],
)
def test_window_none_transfer_relinks_restored_partner(
    session, imported, coverage, draft_partner, expected_partner
):
    statement, activities, records = imported
    outgoing = activities["out"]
    delete_transaction(session, activities["in"].id)
    assert outgoing.transfer_pair_id is None
    changed = _change(statement, "out", transfer_ref=draft_partner)
    if coverage == "window":
        changed = replace(
            changed,
            coverage=Coverage("window"),
            transactions=tuple(
                draft for draft in changed.transactions if draft.ref in {"in", "out"}
            ),
        )
    run = _apply(session, changed, Choices(exceptions={records["in"].id: "import"}))
    restored = _by_ref(session, Activity)
    assert restored["in"].transfer_pair_id == outgoing.id
    assert outgoing.transfer_pair_id == (
        restored[expected_partner].id if expected_partner is not None else None
    )
    undo_import(session, run.id)
    assert outgoing.transfer_pair_id is None
    assert "in" not in _by_ref(session, Activity)


def test_undo_after_reimport_then_delete_keeps_deleted(session, imported):
    statement, activities, records = imported
    record = records["div"]
    delete_transaction(session, activities["div"].id)
    run = _apply(session, statement, Choices(exceptions={record.id: "import"}))
    assert record.state == "linked"
    delete_transaction(session, _by_ref(session, Activity)["div"].id)
    undo_import(session, run.id)
    assert (record.state, record.activity_id) == ("deleted", None)
    assert "div" not in _by_ref(session, Activity)


def test_back_link_needs_partner_to_point_back(session, imported):
    statement, activities, records = imported
    outgoing, incoming = (
        next(draft for draft in statement.transactions if draft.ref == ref) for ref in ("out", "in")
    )
    delete_transaction(session, activities["in"].id)
    window = replace(
        statement,
        coverage=Coverage("window"),
        transactions=(
            replace(outgoing, transfer_ref=None),
            replace(outgoing, ref="out2", transfer_ref="in"),
            replace(incoming, transfer_ref="out2"),
        ),
    )
    _apply(session, window, Choices(exceptions={records["in"].id: "import"}))
    restored = _by_ref(session, Activity)
    assert restored["out"].transfer_pair_id is None
    assert restored["out2"].transfer_pair_id == restored["in"].id
    assert restored["in"].transfer_pair_id == restored["out2"].id


def test_full_read_back_links_kept_edited_partner(session, imported):
    statement, activities, records = imported
    outgoing = activities["out"]
    update_transaction(session, outgoing.id, {"memo": "Keep transfer"})
    delete_transaction(session, activities["in"].id)
    full = replace(
        statement,
        transactions=tuple(draft for draft in statement.transactions if draft.ref != "out"),
    )
    _apply(session, full, Choices(exceptions={records["in"].id: "import"}))
    incoming = _by_ref(session, Activity)["in"]
    assert incoming.transfer_pair_id == outgoing.id
    assert outgoing.transfer_pair_id == incoming.id


def test_undo_after_back_link_and_revert_conflicts(session, imported):
    statement, activities, records = imported
    outgoing = activities["out"]
    update_transaction(session, outgoing.id, {"payee": "Local Market"})
    delete_transaction(session, activities["in"].id)
    run = _apply(
        session, _window(statement, "in"), Choices(exceptions={records["in"].id: "import"})
    )
    assert outgoing.transfer_pair_id == _by_ref(session, Activity)["in"].id
    reverted = revert_transaction(session, outgoing.id)
    assert reverted.edited_fields == () and reverted.payee != "Local Market"
    before = _dump(session)
    with pytest.raises(UndoConflicts):
        undo_import(session, run.id)
    assert _dump(session) == before


@pytest.fixture
def imported_with_two_sale_lots(session, imported):
    statement, _, _ = imported
    buy = next(draft for draft in statement.transactions if draft.ref == "buy")
    extended = replace(statement, transactions=(*statement.transactions, replace(buy, ref="buy2")))
    extended = _change(
        extended, "sell", lot_assignments=(("buy", Decimal(2)), ("buy2", Decimal(2)))
    )
    _apply(session, extended)
    return extended


def _ordered_sale_lots(session, sale_id):
    return session.execute(
        select(LotAssignment.id, LotAssignment.lot_activity_id, LotAssignment.quantity)
        .where(LotAssignment.activity_id == sale_id)
        .order_by(LotAssignment.id)
    ).all()


def test_lot_reorder_refreshes_record_and_rows(session, imported_with_two_sale_lots):
    from duckets.models.portfolio import ImportChange

    statement = imported_with_two_sale_lots
    activities = _by_ref(session, Activity)
    sale_id, buy_id, buy2_id = (activities[ref].id for ref in ("sell", "buy", "buy2"))
    original_rows = _ordered_sale_lots(session, sale_id)
    assert [(purchase, units) for _, purchase, units in original_rows] == [
        (buy_id, Decimal(2)),
        (buy2_id, Decimal(2)),
    ]
    changed = _change(
        statement, "sell", lot_assignments=(("buy2", Decimal(2)), ("buy", Decimal(2)))
    )
    assert resolve(session, changed).changes == ()
    run = _apply(session, changed)
    assert run.changed == 0
    record = _by_ref(session, SourceTransaction)["sell"]
    assert json.loads(record.values)["lot_assignments"] == [["buy2", "2"], ["buy", "2"]]
    new_rows = _ordered_sale_lots(session, sale_id)
    assert [(purchase, units) for _, purchase, units in new_rows] == [
        (buy2_id, Decimal(2)),
        (buy_id, Decimal(2)),
    ]
    assert min(row.id for row in new_rows) > max(row.id for row in original_rows)
    reread = _apply(session, changed)
    assert session.scalar(select(ImportChange).filter_by(import_run_id=reread.id)) is None
    undo_import(session, run.id)
    assert _ordered_sale_lots(session, sale_id) == original_rows
    assert json.loads(record.values)["lot_assignments"] == [["buy", "2"], ["buy2", "2"]]


def test_restored_purchase_keeps_lot_order(session, imported_with_two_sale_lots):
    statement = imported_with_two_sale_lots
    activities, records = _by_ref(session, Activity), _by_ref(session, SourceTransaction)
    sale_id, remaining_purchase_id = activities["sell"].id, activities["buy2"].id
    delete_transaction(session, activities["buy"].id)
    _apply(session, statement)
    remaining = _ordered_sale_lots(session, sale_id)
    assert [(purchase, units) for _, purchase, units in remaining] == [
        (remaining_purchase_id, Decimal(2))
    ]
    assert records["buy"].state == "held"
    run = answer_exception(session, records["buy"].id, "import", started_at=_READ_AT)
    assert run.status == "ok"
    restored_id = _by_ref(session, Activity)["buy"].id
    assert [(purchase, units) for _, purchase, units in _ordered_sale_lots(session, sale_id)] == [
        (restored_id, Decimal(2)),
        (remaining_purchase_id, Decimal(2)),
    ]
    undo_import(session, run.id)
    assert _ordered_sale_lots(session, sale_id) == remaining


def test_window_merge_keeps_lot_order():
    from duckets.importers.commit import merge_window_values

    common = {"lines": [], "tags": [], "transfer_ref": None}
    stored = common | {"lot_assignments": [["a", "1"], ["b", "1"]]}
    incoming = common | {"lot_assignments": [["a", "3"]]}
    assert merge_window_values(stored, incoming)["lot_assignments"] == [["a", "3"], ["b", "1"]]
    incoming = common | {"lot_assignments": [["c", "2"], ["b", "3"], ["b", "1"], ["d", "1"]]}
    assert merge_window_values(stored, incoming)["lot_assignments"] == [
        ["a", "1"],
        ["b", "3"],
        ["b", "1"],
        ["c", "2"],
        ["d", "1"],
    ]


def test_reorder_keeps_row_missing_from_record_list(session, imported_with_two_sale_lots):
    activities = _by_ref(session, Activity)
    records = _by_ref(session, SourceTransaction)
    sale_id, buy2_id = activities["sell"].id, activities["buy2"].id
    delete_transaction(session, activities["buy"].id)
    _apply(session, imported_with_two_sale_lots)
    assert records["buy"].state == "held"
    original_rows = _ordered_sale_lots(session, sale_id)
    assert [(purchase, units) for _, purchase, units in original_rows] == [(buy2_id, Decimal(2))]

    record = records["sell"]
    values = json.loads(record.values)
    values["lot_assignments"] = [["buy", "2"]]
    record.values = json.dumps(values)
    session.commit()

    run = answer_exception(session, records["buy"].id, "import", started_at=_READ_AT)
    assert run.status == "ok"
    restored_id = _by_ref(session, Activity)["buy"].id
    assert [(purchase, units) for _, purchase, units in _ordered_sale_lots(session, sale_id)] == [
        (restored_id, Decimal(2)),
        (buy2_id, Decimal(2)),
    ]
    undo_import(session, run.id)
    assert _ordered_sale_lots(session, sale_id) == original_rows


def test_revert_follows_links(session, tmp_path):
    from duckets.models import Category
    from duckets.services.categories import delete_category, delete_tag, rename_tag

    statement = _statement(tmp_path, split_purchase())
    _apply(session, statement)
    activity = _by_ref(session, Activity)["purchase"]
    food = session.scalars(select(Category).filter_by(name="Food")).one()
    groceries = session.scalars(select(Category).filter_by(name="Groceries")).one()
    vacation = session.scalars(select(Tag).filter_by(name="Vacation")).one()
    reimbursable = session.scalars(select(Tag).filter_by(name="Reimbursable")).one()
    update_transaction(session, activity.id, {"lines": [], "tags": []})
    delete_category(session, groceries.id, move_to=food.id)
    delete_tag(session, vacation.id)
    rename_tag(session, reimbursable.id, "Repayment")
    row = revert_transaction(session, activity.id)
    assert row.edited_fields == ()
    assert [line.category_id for line in row.lines] == [food.id, food.id]
    assert row.tags == ("Repayment",)


def test_undo_conflicts_when_an_unedited_transaction_would_need_an_unseen_tag(session, tmp_path):
    from duckets.importers.undo import can_undo
    from duckets.models.portfolio import SourceTag

    statement = _statement(tmp_path, split_purchase())
    _apply(session, statement)
    activity = _by_ref(session, Activity)["purchase"]
    update_transaction(session, activity.id, {"tags": []})
    _apply(session, _change(statement, "purchase", tags=("New Label",)))
    assert session.scalar(select(SourceTag).filter_by(name="New Label")) is None
    cleared = _apply(session, _change(statement, "purchase", tags=()))
    assert revert_transaction(session, activity.id).edited_fields == ()
    assert not can_undo(session, cleared)
    with pytest.raises(UndoConflicts):
        undo_import(session, cleared.id)


@pytest.mark.parametrize("full", [True, False])
@pytest.mark.parametrize("lines_edited", [False, True])
def test_import_updates_absent_linked_lines_when_a_category_link_moves(
    session, tmp_path, full, lines_edited
):
    from duckets.models.portfolio import Category
    from duckets.services.categories import rename_category

    original = _statement(tmp_path, split_purchase())
    _apply(session, original)
    activity = _by_ref(session, Activity)["purchase"]
    old = session.scalars(select(Category).filter_by(name="Groceries")).one()
    rename_category(session, old.id, "My Pantry")
    if lines_edited:
        update_transaction(
            session,
            activity.id,
            {"lines": [{"category_id": old.id, "amount": Decimal("-100"), "is_transfer": False}]},
        )
    elif full:
        update_transaction(session, activity.id, {"payee": "My Shop"})
    parent, child = original.categories
    coverage = original.coverage if full else Coverage("window", date(2025, 2, 1), date(2025, 2, 2))
    changed = replace(
        original,
        categories=(parent, replace(child, name="Kitchen")),
        coverage=coverage,
        transactions=(),
    )
    planned = (
        PlannedChange("transaction", "purchase", "change") in resolve(session, changed).changes
    )
    assert planned is (not lines_edited)
    run = _apply(session, changed)
    assert run.changed == (0 if lines_edited else 1)
    line = session.scalars(
        select(ActivityLine).filter_by(activity_id=activity.id, sequence=0)
    ).one()
    assert session.get(Category, line.category_id).name == (
        "My Pantry" if lines_edited else "Kitchen"
    )
    assert resolve(session, changed).changes == ()
    assert undo_import(session, run.id).status == "undone"
    assert line.category_id == old.id


@pytest.mark.parametrize("metadata", ["category", "tag"])
def test_undo_of_taxonomy_link_is_blocked_by_a_later_dependent_transaction(
    session, tmp_path, metadata
):
    from duckets.importers.statement import StatementCategory
    from duckets.importers.undo import can_undo

    initial = _change(_statement(tmp_path, split_purchase()), "purchase", tags=())
    _apply(session, initial)
    (draft,) = initial.transactions
    window = replace(initial, coverage=Coverage("window", date(2025, 1, 1), date(2025, 1, 5)))
    if metadata == "category":
        alias = StatementCategory("alias-food", "Food", None)
        read = replace(window, categories=(alias,), transactions=())
        later = replace(
            draft,
            ref="later",
            lines=(replace(draft.lines[0], category_ref=alias.ref),),
        )
    else:
        session.add(Tag(name="Vacation"))
        session.flush()
        read = replace(window, transactions=(replace(draft, tags=("Vacation",)),))
        later = replace(draft, ref="later", tags=("vacation",))
    made_link = _apply(session, read)
    dependent = _apply(session, replace(window, transactions=(later,)))
    before = _dump(session)
    assert not can_undo(session, made_link)
    with pytest.raises(UndoBlocked) as exc:
        undo_import(session, made_link.id)
    assert exc.value.later_run_id == dependent.id
    assert _dump(session) == before


@pytest.mark.parametrize("window_read", [True, False])
def test_import_and_undo_follow_sqlite_nocase_for_source_tags(session, tmp_path, window_read):
    from duckets.importers.undo import can_undo

    initial = _change(_statement(tmp_path, split_purchase()), "purchase", tags=("caf\u00e9", "Tax"))
    _apply(session, initial)
    changed = _change(initial, "purchase", tags=("CAF\u00c9", "tax"))
    if window_read:
        changed = replace(changed, coverage=Coverage("window", date(2025, 1, 1), date(2025, 1, 5)))
    _apply(session, changed)
    record = _by_ref(session, SourceTransaction)["purchase"]
    expected_names = {"CAF\u00c9", "caf\u00e9", "tax"} if window_read else {"CAF\u00c9", "tax"}
    assert set(json.loads(record.values)["tags"]) == expected_names
    edited = _apply(session, _change(changed, "purchase", payee="New Shop"))
    assert can_undo(session, edited)
    assert undo_import(session, edited.id).status == "undone"
