import json
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import inspect, select

from duckets.importers import commit as commit_stage
from duckets.importers.quicken.statement import quicken_statement
from duckets.importers.resolve import resolve
from duckets.importers.statement import Coverage, Statement, StatementCategory, StatementLine
from duckets.importers.undo import NotUndoable, UndoBlocked, UndoConflicts, can_undo, undo_import
from duckets.models.household import Account
from duckets.models.portfolio import (
    Activity,
    ActivityLine,
    Category,
    HoldingSnapshot,
    ImportChange,
    ImportRun,
    LotAssignment,
    Price,
    Security,
    Tag,
)
from tests.quicken.synth import SCategory, SLine, STxn, split_purchase
from tests.quicken.test_importer import _BUNDLE, _READ_AT, _by_ref, _import, _read

_WRITTEN = {
    "institution", "account", "account_source", "security", "position_method", "price",
    "category", "tag", "activity", "activity_line", "activity_tag", "lot_assignment", "lot",
    "holding_snapshot",
}  # fmt: skip


def _dump(session, tables=None):
    conn = session.connection()
    schema = inspect(conn)
    quote = conn.dialect.identifier_preparer.quote
    result = {}
    for table in sorted(schema.get_table_names() if tables is None else tables):
        order = ", ".join(map(quote, schema.get_pk_constraint(table)["constrained_columns"]))
        result[table] = tuple(
            map(
                tuple,
                conn.exec_driver_sql(
                    f"SELECT * FROM {quote(table)}" + (f" ORDER BY {order}" if order else "")
                ),
            )
        )
    return result


def _statement(path, bundle=_BUNDLE):
    return quicken_statement(_read(path, bundle), _READ_AT.date())


def _edited(bundle):
    return replace(
        bundle,
        transactions=tuple(
            replace(txn, amount=20) if txn.guid == "div" else txn
            for txn in bundle.transactions
            if txn.guid != "drip"
        )
        + (STxn("new", "acct", 1, date(2025, 1, 2), 100),),
    )


def _changes(session, run):
    return session.scalars(
        select(ImportChange).filter_by(import_run_id=run.id).order_by(ImportChange.id)
    ).all()


def test_resolve_writes_nothing(session, tmp_path):
    first = _statement(tmp_path / "first")
    changed = _statement(tmp_path / "changed", _edited(_BUNDLE))
    for statement in (first, changed):
        before = _dump(session)
        resolve(session, statement)
        assert not session.new and not session.dirty and not session.deleted
        assert _dump(session) == before
        if statement is first:
            assert _import(session, tmp_path / "import").status == "ok"


def test_resolve_counts(session, tmp_path):
    assert _import(session, tmp_path / "initial").status == "ok"
    same = resolve(session, _statement(tmp_path / "same"))
    assert same.changes == () and same.counts == {}
    plan = resolve(session, _statement(tmp_path / "changed", _edited(_BUNDLE)))
    assert plan.counts["transaction"] == {"add": 1, "change": 1, "remove": 1}
    assert {(c.ref, c.action) for c in plan.changes if c.kind == "transaction"} == {
        ("div", "change"),
        ("drip", "remove"),
        ("new", "add"),
    }


def test_window_statement_never_removes(session, tmp_path):
    assert _import(session, tmp_path / "initial").status == "ok"
    statement = Statement("quicken", Coverage("window", date(2025, 1, 1), date(2025, 1, 3)))
    plan = resolve(session, statement)
    assert not any(c.action == "remove" for c in plan.changes)
    assert (
        commit_stage.commit(session, plan, file_label="Test window", started_at=_READ_AT).status
        == "ok"
    )
    assert len(_by_ref(session, Activity)) == len(_BUNDLE.transactions)


def test_commit_then_undo_restores_exactly(session, tmp_path):
    split = split_purchase()
    first_bundle = replace(
        _BUNDLE,
        accounts=(*_BUNDLE.accounts, *split.accounts),
        categories=split.categories,
        securities=(
            replace(_BUNDLE.securities[0], ids=(("CUSIP", "TEST00001"),)),
            *_BUNDLE.securities[1:],
        ),
        transactions=(
            *(
                replace(t, note="Placeholder") if t.guid == "buy" else t
                for t in _BUNDLE.transactions
            ),
            *split.transactions,
            STxn(
                "acquired",
                "acct",
                2,
                date(2025, 1, 2),
                units=2,
                position="pos",
                cost_basis=20,
                acquired=date(2025, 1, 1),
            ),
        ),
        lots=(*_BUNDLE.lots, replace(_BUNDLE.lots[1], guid="short-fund", latest_units=-5)),
    )
    empty = _dump(session, _WRITTEN)
    first = _import(session, tmp_path / "first", first_bundle)
    assert first.status == "ok" and first.undoable
    rows = _by_ref(session, Activity)
    assert rows["buy"].is_placeholder and rows["acquired"].acquired == date(2025, 1, 1)
    before = _dump(session, _WRITTEN)
    assert all(before.values())
    second_bundle = replace(
        _edited(first_bundle),
        accounts=(
            replace(first_bundle.accounts[0], name="Test Renamed"),
            *first_bundle.accounts[1:],
        ),
        lots=(replace(first_bundle.lots[0], latest_cost=80), *first_bundle.lots[1:]),
        quotes=(replace(first_bundle.quotes[0], close=20), *first_bundle.quotes[1:]),
    )
    second = _import(session, tmp_path / "second", second_bundle)
    assert second.status == "ok"
    assert _dump(session, _WRITTEN) != before
    assert undo_import(session, second.id).status == "undone"
    assert _dump(session, _WRITTEN) == before
    assert _changes(session, second)
    assert undo_import(session, first.id).status == "undone"
    assert _dump(session, _WRITTEN) == empty


def test_undo_logs_bulk_deletes(session, tmp_path):
    bundle = replace(
        _BUNDLE,
        transactions=tuple(
            replace(t, lines=(SLine(Decimal("40.00"), tags=("Synthetic",)),))
            if t.guid == "sell"
            else t
            for t in _BUNDLE.transactions
        ),
    )
    assert _import(session, tmp_path / "first", bundle).status == "ok"
    activities = _by_ref(session, Activity)
    partner = Activity(
        account_id=activities["sell"].account_id,
        transfer_pair_id=activities["sell"].id,
        activity_type="deposit",
        date=date(2025, 1, 2),
        source="manual",
    )
    session.add(partner)
    session.flush()
    before = _dump(session, _WRITTEN)
    changed = replace(
        bundle,
        lot_assignments=(),
        transactions=tuple(t for t in bundle.transactions if t.guid != "sell"),
    )
    run = _import(session, tmp_path / "second", changed)
    assert run.status == "ok"
    logs = _changes(session, run)
    assert {"activity_line", "activity_tag", "lot_assignment"} <= {
        entry.table for entry in logs if entry.action == "remove"
    }
    assert any(
        entry.table == "activity"
        and entry.action == "change"
        and json.loads(entry.row_key) == {"id": partner.id}
        for entry in logs
    )
    undo_import(session, run.id)
    assert _dump(session, _WRITTEN) == before


def test_one_entry_per_row(session, tmp_path):
    assert _import(session, tmp_path / "first").status == "ok"
    row = _by_ref(session, Activity)["out"]
    row_id, partner_id = row.id, row.transfer_pair_id
    bundle = replace(
        _BUNDLE,
        transactions=tuple(
            replace(t, transfer=None, amount=-30) if t.guid == "out" else t
            for t in _BUNDLE.transactions
            if t.guid != "in"
        ),
    )
    run = _import(session, tmp_path / "second", bundle)
    assert run.status == "ok"
    (entry,) = [
        e
        for e in _changes(session, run)
        if e.table == "activity" and e.row_key == json.dumps({"id": row_id}, sort_keys=True)
    ]
    assert entry.action == "change"
    assert Decimal(json.loads(entry.before)["amount"]) == Decimal(20)
    assert json.loads(entry.before)["transfer_pair_id"] == partner_id


def test_undo_blocked_by_later_import(session, tmp_path):
    first = _import(session, tmp_path / "first")
    second = _import(session, tmp_path / "second", _edited(_BUNDLE))
    with pytest.raises(UndoBlocked) as exc:
        undo_import(session, first.id)
    assert exc.value.later_run_id == second.id
    undo_import(session, second.id)
    assert undo_import(session, first.id).status == "undone"


@pytest.mark.parametrize(
    ("status", "undoable"), [("failed", True), ("undone", True), ("ok", False)]
)
def test_not_undoable(session, status, undoable):
    run = ImportRun(
        source="snapshot" if not undoable else "quicken",
        started_at=_READ_AT,
        status=status,
        undoable=undoable,
    )
    session.add(run)
    session.flush()
    with pytest.raises(NotUndoable):
        undo_import(session, run.id)


def test_failed_commit_logs_nothing(session, tmp_path, monkeypatch):
    plan = resolve(session, _statement(tmp_path))
    before = _dump(session, _WRITTEN)

    def fail(session, *_args):
        assert _by_ref(session, Activity) == {}
        assert _dump(session, {"account"})["account"]
        raise ValueError("Synthetic private marker")

    monkeypatch.setattr(commit_stage, "_activities", fail)
    run = commit_stage.commit(session, plan, file_label="Test", started_at=_READ_AT)
    assert run.status == "failed" and not run.undoable
    assert json.loads(run.summary) == {"error": "ValueError"}
    assert session.scalars(select(ImportRun)).all() == [run]
    assert session.scalars(select(ImportChange)).all() == []
    assert _dump(session, _WRITTEN) == before


def test_undo_blocked_by_later_rows_that_depend_on_it(session, tmp_path):
    from tests.quicken.synth import SynthQuicken

    empty = _dump(session, _WRITTEN)
    original = SynthQuicken(accounts=(_BUNDLE.accounts[0],))
    first = _import(session, tmp_path / "first", original)
    before_second = _dump(session, _WRITTEN)
    second = _import(
        session,
        tmp_path / "second",
        replace(original, transactions=(STxn("later", "acct", 1, date(2025, 1, 2), 100),)),
        read_at=_READ_AT + timedelta(days=1),
    )
    assert first.status == second.status == "ok"
    assert not (
        {(entry.table, entry.row_key) for entry in _changes(session, first)}
        & {(entry.table, entry.row_key) for entry in _changes(session, second)}
    )
    before_undo = _dump(session)
    with pytest.raises(UndoBlocked) as exc:
        undo_import(session, first.id)
    assert exc.value.later_run_id == second.id
    assert _dump(session) == before_undo
    undo_import(session, second.id)
    assert _dump(session, _WRITTEN) == before_second
    undo_import(session, first.id)
    assert _dump(session, _WRITTEN) == empty


def test_undo_conflicts_from_a_hand_edit(session, tmp_path):
    from duckets.models.household import AccountOwner, Household, Person

    run = _import(session, tmp_path)
    account = _by_ref(session, Account)["acct"]
    household = session.scalars(select(Household)).one()
    person = Person(household_id=household.id, name="Test Owner", birth_date=date(1970, 1, 1))
    session.add(AccountOwner(account=account, person=person, share=Decimal("1")))
    session.flush()
    before = _dump(session)
    with pytest.raises(UndoConflicts):
        undo_import(session, run.id)
    assert _dump(session) == before


def test_undo_cannot_restore_a_reference_to_a_missing_row(session, tmp_path):
    from duckets.models.portfolio import SourceCategory
    from duckets.services.categories import delete_category

    original = replace(
        _BUNDLE,
        categories=(SCategory("school", "Test School"),),
        transactions=tuple(
            replace(t, lines=(SLine(Decimal(10), category="school"),)) if t.guid == "div" else t
            for t in _BUNDLE.transactions
        ),
    )
    _import(session, tmp_path / "first", original)
    changed = replace(original, transactions=_BUNDLE.transactions, categories=())
    second = _import(session, tmp_path / "second", changed)
    assert second.status == "ok"
    delete_category(session, _by_ref(session, SourceCategory)["school"].category_id, move_to=None)
    session.flush()
    before = _dump(session)
    with pytest.raises(UndoConflicts):
        undo_import(session, second.id)
    assert _dump(session) == before


def test_undo_blocked_by_a_recreated_source_key(session, tmp_path):
    _import(session, tmp_path / "first")
    old_id = _by_ref(session, Activity)["drip"].id
    changed = _edited(_BUNDLE)
    second = _import(session, tmp_path / "second", changed)
    drip = next(t for t in _BUNDLE.transactions if t.guid == "drip")
    third = _import(
        session,
        tmp_path / "third",
        replace(changed, transactions=(*changed.transactions, drip)),
    )
    assert second.status == third.status == "ok"
    assert _by_ref(session, Activity)["drip"].id != old_id
    assert not (
        {(entry.table, entry.row_key) for entry in _changes(session, second)}
        & {(entry.table, entry.row_key) for entry in _changes(session, third)}
    )
    before = _dump(session)
    assert not can_undo(session, second)
    with pytest.raises(UndoBlocked) as exc:
        undo_import(session, second.id)
    assert exc.value.later_run_id == third.id
    assert _dump(session) == before
    undo_import(session, third.id)
    assert undo_import(session, second.id).status == "undone"


@pytest.mark.parametrize("conflict", ["occupied_primary_key", "missing_change_target"])
def test_undo_conflicts_on_out_of_band_row_changes(session, tmp_path, conflict):
    _import(session, tmp_path / "first")
    old_id = _by_ref(session, Activity)["drip"].id
    second = _import(session, tmp_path / "second", _edited(_BUNDLE))
    assert second.status == "ok"
    if conflict == "occupied_primary_key":
        session.add(
            Activity(
                id=old_id,
                account_id=_by_ref(session, Account)["acct"].id,
                date=date(2025, 1, 2),
                activity_type="deposit",
                source="manual",
            )
        )
    else:
        row_id = _by_ref(session, Activity)["div"].id
        session.execute(ActivityLine.__table__.delete().where(ActivityLine.activity_id == row_id))
        session.connection().exec_driver_sql(
            "DELETE FROM source_transaction WHERE activity_id=?", (row_id,)
        )
        session.execute(Activity.__table__.delete().where(Activity.id == row_id))
    session.flush()
    before = _dump(session)
    assert not can_undo(session, second)
    with pytest.raises(UndoConflicts):
        undo_import(session, second.id)
    assert _dump(session) == before


def test_undo_clears_fetched_quotes_for_removed_securities(session, tmp_path):
    existing = Security(
        name="Test existing", security_type="stock", currency="USD", source="manual"
    )
    session.add(existing)
    session.flush()
    run = _import(session, tmp_path)
    assert run.status == "ok"
    imported = _by_ref(session, Security)[_BUNDLE.securities[0].guid]
    day = date(2025, 1, 2)
    session.add_all(
        [
            Price(security_id=imported.id, date=day, provider="yahoo", close=Decimal(10)),
            Price(security_id=existing.id, date=day, provider="finnhub", close=Decimal(20)),
        ]
    )
    session.flush()
    assert can_undo(session, run)
    assert undo_import(session, run.id).status == "undone"
    (remaining,) = session.scalars(select(Price)).all()
    assert (remaining.security_id, remaining.provider, remaining.close) == (
        existing.id,
        "finnhub",
        Decimal(20),
    )


def test_quicken_run_start_is_independent_of_price_fetch_time(session, tmp_path):
    from duckets.db.types import utcnow

    read_at = _READ_AT - timedelta(days=1)
    before = utcnow()
    run = _import(session, tmp_path, read_at=read_at)
    assert run.status == "ok"
    assert before <= run.started_at <= run.finished_at <= utcnow()
    assert {price.fetched_at for price in session.scalars(select(Price))} == {read_at}


def test_window_commit_uses_stored_source_records(session, tmp_path):
    from duckets.models.portfolio import SourceCategory

    original = _statement(
        tmp_path,
    )
    original = replace(
        original,
        categories=(
            StatementCategory("parent", "Test Parent", None),
            StatementCategory("child", "Test Child", "parent"),
        ),
    )
    assert (
        commit_stage.commit(
            session, resolve(session, original), file_label="Test", started_at=_READ_AT
        ).status
        == "ok"
    )
    drafts = {txn.ref: txn for txn in original.transactions}
    out = replace(drafts["out"], lines=(StatementLine(0, "child", Decimal(20), False),))
    sell = replace(drafts["sell"], ref="window-sale")
    child = next(category for category in original.categories if category.ref == "child")
    window = Statement(
        "quicken",
        Coverage("window", date(2025, 1, 1), date(2025, 1, 3)),
        transactions=(out, sell),
        categories=(replace(child, name="Test updated child"),),
        position_methods=original.position_methods[:1],
    )
    plan = resolve(session, window)
    assert plan.counts["transaction"] == {"change": 1, "add": 1}
    run = commit_stage.commit(session, plan, file_label="Test window", started_at=_READ_AT)
    assert run.status == "ok", run.summary
    activities = _by_ref(session, Activity)
    assert activities["out"].transfer_pair_id == activities["in"].id
    assert activities["window-sale"].account_id == activities["sell"].account_id
    assert activities["window-sale"].security_id == activities["sell"].security_id
    assignments = session.scalars(
        select(LotAssignment).where(LotAssignment.activity_id == activities["window-sale"].id)
    ).all()
    assert [(row.lot_activity_id, row.quantity) for row in assignments] == [
        (activities["buy"].id, Decimal(4))
    ]
    categories = {
        ref: session.get(Category, link.category_id)
        for ref, link in _by_ref(session, SourceCategory).items()
    }
    assert categories["child"].parent_id == categories["parent"].id
    assert resolve(session, window).changes == ()


@pytest.mark.parametrize("kind", ["cash_index", "case_insensitive_tag"])
def test_undo_respects_sqlite_unique_key_semantics(session, tmp_path, kind):
    _import(session, tmp_path)
    if kind == "cash_index":
        account_id = _by_ref(session, Account)["acct"].id
        day = _READ_AT.date() + timedelta(days=1)
        occupied = HoldingSnapshot(
            id=100, account_id=account_id, date=day, origin="quicken", quantity=Decimal(30)
        )
        before = {
            "id": 99,
            "account_id": account_id,
            "date": day.isoformat(),
            "origin": "quicken",
            "security_id": None,
            "quantity": "20",
            "cost_basis": None,
            "market_value": None,
        }
    else:
        occupied = Tag(id=100, name="test label")
        before = {"id": 99, "name": "Test Label"}
    run = ImportRun(source="quicken", started_at=_READ_AT, status="ok", undoable=True)
    session.add_all([occupied, run])
    session.flush()
    session.add(
        ImportChange(
            import_run_id=run.id,
            table=occupied.__tablename__,
            row_key='{"id": 99}',
            action="remove",
            before=json.dumps(before),
        )
    )
    session.flush()
    current = _dump(session)
    assert not can_undo(session, run)
    with pytest.raises(UndoConflicts):
        undo_import(session, run.id)
    assert _dump(session) == current


def test_commit_then_undo_restores_exactly_with_source_records(session, tmp_path):
    from duckets.importers.resolve import Choices
    from duckets.models.portfolio import SourceTransaction
    from duckets.services.transactions import delete_transaction

    assert _import(session, tmp_path / "first").status == "ok"
    activities = _by_ref(session, Activity)
    records = _by_ref(session, SourceTransaction)
    for ref in ("div", "drip", "in"):
        delete_transaction(session, activities[ref].id)
    before = _dump(session, _WRITTEN | {"source_transaction"})
    statement = _statement(tmp_path / "second")
    choices = Choices(exceptions={records["div"].id: "import", records["drip"].id: "ignore"})
    run = commit_stage.commit(
        session, resolve(session, statement, choices), file_label="Test", started_at=_READ_AT
    )
    assert run.status == "ok", run.summary
    assert [records[r].state for r in ("div", "drip", "in")] == ["linked", "ignored", "held"]
    undo_import(session, run.id)
    assert _dump(session, _WRITTEN | {"source_transaction"}) == before


@pytest.mark.parametrize("provider", ["manual", "snapshot"])
def test_undo_refuses_when_a_manual_price_names_an_added_security(session, tmp_path, provider):
    run = _import(session, tmp_path)
    assert run.status == "ok"
    security_id = _by_ref(session, Security)[_BUNDLE.securities[0].guid].id
    session.add(
        Price(security_id=security_id, date=date(2025, 1, 2), provider=provider, close=Decimal(10))
    )
    session.flush()
    before = _dump(session, {"price", "security"})

    with pytest.raises(UndoConflicts):
        undo_import(session, run.id)

    assert _dump(session, {"price", "security"}) == before


def test_fetched_providers_match_the_price_service():
    from duckets.importers.undo import _FETCHED_PROVIDERS
    from duckets.prices.service import PROVIDER_PRECEDENCE

    assert _FETCHED_PROVIDERS == tuple(
        provider
        for provider in PROVIDER_PRECEDENCE
        if provider not in {"quicken", "snapshot", "manual"}
    )


def test_commit_then_undo_restores_exactly_with_links(session, tmp_path):
    tables = _WRITTEN | {"source_transaction", "source_category", "source_tag", "source_balance"}
    statement = _statement(tmp_path, split_purchase())
    (account,) = statement.accounts
    before = _dump(session, tables)
    statement = replace(
        statement,
        accounts=(
            replace(
                account,
                balance=Decimal(100),
                balance_date=date(2025, 1, 2),
            ),
        ),
    )
    run = commit_stage.commit(
        session, resolve(session, statement), file_label="Test", started_at=_READ_AT
    )
    assert run.status == "ok"
    assert {"category", "tag", "source_category", "source_tag", "source_balance"} <= {
        row.table for row in _changes(session, run)
    }
    assert undo_import(session, run.id).status == "undone"
    assert _dump(session, tables) == before


@pytest.mark.parametrize("action", ["add", "change"])
def test_undo_conflicts_after_category_delete(session, tmp_path, action):
    from duckets.services.categories import delete_category
    from tests.importers.test_source_records import _apply

    pantry = StatementCategory("pantry", "Pantry", None)
    spare = StatementCategory("spare", "Spare", None)
    statement = replace(_statement(tmp_path), categories=(pantry, spare), transactions=())
    if action == "change":
        _apply(session, statement)
        statement = replace(statement, categories=(replace(pantry, name="Spare"), spare))
    run = _apply(session, statement)
    row = session.scalars(select(Category).filter_by(name="Spare")).one()
    delete_category(session, row.id, move_to=None)
    before = _dump(session)
    assert not can_undo(session, run)
    with pytest.raises(UndoConflicts):
        undo_import(session, run.id)
    assert _dump(session) == before


@pytest.mark.parametrize("rename", ["pantry", "Meals"])
def test_undo_conflicts_after_rename_of_added_category(session, tmp_path, rename):
    from duckets.services.categories import rename_category
    from tests.importers.test_source_records import _apply

    statement = replace(
        _statement(tmp_path),
        categories=(StatementCategory("pantry", "Pantry", None),),
        transactions=(),
    )
    run = _apply(session, statement)
    row = session.scalars(select(Category).filter_by(name="Pantry")).one()
    rename_category(session, row.id, rename)
    assert not can_undo(session, run)
    with pytest.raises(UndoConflicts):
        undo_import(session, run.id)


def test_undo_after_rename_back_succeeds(session, tmp_path):
    from duckets.services.categories import rename_category
    from tests.importers.test_source_records import _apply

    statement = replace(
        _statement(tmp_path),
        categories=(StatementCategory("pantry", "Pantry", None),),
        transactions=(),
    )
    run = _apply(session, statement)
    row = session.scalars(select(Category).filter_by(name="Pantry")).one()
    rename_category(session, row.id, "Meals")
    assert not can_undo(session, run)
    rename_category(session, row.id, "Pantry")
    assert can_undo(session, run)
    assert undo_import(session, run.id).status == "undone"
    assert session.scalars(select(Category)).all() == []


@pytest.mark.parametrize("action", ["renamed", "deleted_and_reused"])
def test_undo_conflicts_after_edit_to_imported_tag(session, tmp_path, action):
    from duckets.services.categories import delete_tag, rename_tag

    run = _import(session, tmp_path, split_purchase())
    row = session.scalars(select(Tag).filter_by(name="Vacation")).one()
    if action == "renamed":
        rename_tag(session, row.id, "vacation")
    else:
        row_id = row.id
        delete_tag(session, row_id)
        session.add(Tag(id=row_id, name="Vacation"))
        session.flush()
    assert not can_undo(session, run)
    with pytest.raises(UndoConflicts):
        undo_import(session, run.id)


def test_undo_preflight_conflicts_on_a_category_key_kept_by_an_earlier_step(session, tmp_path):
    from duckets.services.categories import rename_category
    from tests.importers.test_source_records import _apply

    pantry = StatementCategory("pantry", "Pantry", None)
    spare = StatementCategory("spare", "Spare", None)
    statement = replace(_statement(tmp_path), categories=(pantry, spare), transactions=())
    _apply(session, statement)
    renamed = replace(
        statement, categories=(replace(pantry, name="Market"), replace(spare, name="Other"))
    )
    run = _apply(session, renamed)
    row = session.scalars(select(Category).filter_by(name="Other")).one()
    rename_category(session, row.id, "pantry")
    before = _dump(session)
    assert not can_undo(session, run)
    with pytest.raises(UndoConflicts):
        undo_import(session, run.id)
    assert _dump(session) == before


@pytest.mark.parametrize("hand_move", [True, False])
def test_undo_rejects_a_projected_category_cycle(session, tmp_path, hand_move):
    from duckets.models.portfolio import SourceCategory
    from duckets.services.categories import rename_category
    from tests.importers.test_source_records import _apply

    statement = _statement(tmp_path, split_purchase())
    _apply(session, statement)
    parent, child = statement.categories
    root = replace(parent, parent_ref=None if hand_move else child.ref)
    detached = replace(child, parent_ref=None)
    changed = _apply(session, replace(statement, categories=(detached, root)))
    links = _by_ref(session, SourceCategory)
    food_id, child_id = links[parent.ref].category_id, links[child.ref].category_id
    if hand_move:
        rename_category(session, food_id, parent_id=child_id)
    else:
        rename_category(session, food_id, "My Food")
    snapshot = _dump(session)
    assert not can_undo(session, changed)
    with pytest.raises(UndoConflicts):
        undo_import(session, changed.id)
    assert _dump(session) == snapshot


def test_undo_rejects_a_projected_source_category_cycle(session, tmp_path):
    from duckets.models.portfolio import SourceCategory
    from duckets.services.categories import rename_category
    from tests.importers.test_source_records import _apply

    alpha = StatementCategory("a", "Alpha", None)
    beta = StatementCategory("b", "Beta", "a")
    initial = replace(_statement(tmp_path), categories=(alpha, beta), transactions=())
    _apply(session, initial)
    detached = _apply(session, replace(initial, categories=(replace(beta, parent_ref=None),)))
    links = _by_ref(session, SourceCategory)
    rename_category(session, links["a"].category_id, "My Alpha")
    moved = _apply(session, replace(initial, categories=(replace(alpha, parent_ref="b"),)))
    assert links["b"].parent_ref is None
    assert session.get(Category, links["b"].category_id).parent_id is None
    snapshot = _dump(session)
    assert not can_undo(session, detached)
    with pytest.raises(UndoBlocked) as exc:
        undo_import(session, detached.id)
    assert exc.value.later_run_id == moved.id
    assert _dump(session) == snapshot
