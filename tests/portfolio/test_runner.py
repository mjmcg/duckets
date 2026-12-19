import json
import logging
from datetime import date
from decimal import Decimal as D

import pytest
from sqlalchemy import select

from duckets.db.types import utcnow
from duckets.engine import run
from duckets.models import (
    Account,
    AccountValuation,
    Activity,
    EngineDiagnostic,
    EngineRun,
    HoldingSnapshot,
    ImportRun,
    Lot,
    ReconciliationRow,
    Security,
)
from duckets.portfolio.facts import build_facts
from duckets.portfolio.numbers import reconcile
from duckets.portfolio.runner import run_engine

START = date(2025, 1, 1)
SECOND = date(2025, 1, 2)
THIRD = date(2025, 1, 3)
AS_OF = date(2025, 1, 4)
ZONE = "UTC"


def _store(session, record):
    session.add(record)
    session.flush()
    return record


def _account(session, name, tracking_mode="transactions"):
    return _store(
        session,
        Account(name=name, tracking_mode=tracking_mode, account_type="BROKERAGE", source="manual"),
    )


def _security(session, name):
    return _store(session, Security(name=name, security_type="stock", source="manual"))


def _trade(session, account, security, kind, day, units):
    return _store(
        session,
        Activity(
            account_id=account.id,
            security_id=security.id,
            activity_type=kind,
            date=day,
            source="manual",
            quantity=D(units),
            unit_price=D(10),
            amount=D(units) * D(10),
        ),
    )


def _snapshot(session, account, security, day, origin, units, cost=None):
    return _store(
        session,
        HoldingSnapshot(
            account_id=account.id,
            security_id=security.id if security else None,
            date=day,
            origin=origin,
            quantity=D(units),
            cost_basis=None if cost is None else D(cost),
        ),
    )


def _run(session, import_run=None):
    return run_engine(session, AS_OF, ZONE, import_run=import_run)


def _rows(session, model):
    return [tuple(row) for row in session.execute(select(model.__table__).order_by(model.id))]


@pytest.fixture
def records(session):
    account = _account(session, "Brokerage example")
    security = _security(session, "abc")
    closed_security = _security(session, "fund")
    _trade(session, account, closed_security, "buy", START, 1)
    _trade(session, account, closed_security, "sell", SECOND, 1)
    opened = _trade(session, account, security, "buy", SECOND, 3)
    _trade(session, account, security, "sell", THIRD, 1)
    return account, security, opened


def test_run_engine_stores_results(session, records):
    account, security, opened = records
    empty = _account(session, "Empty example")
    observed = _account(session, "Holdings example", tracking_mode="holdings")
    zero = _security(session, "cf")
    _snapshot(session, observed, security, START, "snapshot", 1, 10)
    _snapshot(session, observed, security, THIRD, "snapshot", 2, 20)
    _snapshot(session, observed, zero, THIRD, "snapshot", 0, 0)
    _snapshot(session, observed, None, THIRD, "snapshot", 40)
    _snapshot(session, observed, security, date(2025, 1, 5), "snapshot", 3, 30)
    import_run = _store(session, ImportRun(source="quicken", started_at=utcnow(), status="ok"))

    result = run(build_facts(session, AS_OF, ZONE))
    stored = _run(session, import_run)
    valuations = list(session.scalars(select(AccountValuation)))
    lots = list(session.scalars(select(Lot).where(Lot.origin == "engine")))
    holdings = list(
        session.scalars(select(HoldingSnapshot).where(HoldingSnapshot.origin == "engine"))
    )
    diagnostics = list(session.scalars(select(EngineDiagnostic).order_by(EngineDiagnostic.id)))
    assert stored.as_of == AS_OF
    assert stored.import_run_id == import_run.id
    assert stored.status == "ok"
    assert stored.finished_at >= stored.started_at
    assert {row.engine_run_id for row in valuations + diagnostics} == {stored.id}
    assert {
        (row.account_id, row.date, row.cash, row.market_value, row.cost_basis, row.status)
        for row in valuations
    } == {
        (
            int(account_id.removeprefix("acct")),
            v.date,
            v.cash_balance,
            v.investment_market_value,
            v.cost_basis,
            v.value_status,
        )
        for account_id, engine_account in result.accounts.items()
        for v in engine_account.valuations
    }
    (lot,) = lots
    acct_id = f"acct{account.id}"
    (engine_lot,) = [lot for lot in result.accounts[acct_id].lots if not lot.is_closed]
    assert lot.source == "engine"
    assert lot.source_ref == f"{acct_id}/act{opened.id}"
    assert (lot.account_id, lot.security_id, lot.acquired) == (account.id, security.id, SECOND)
    assert (
        (lot.quantity, lot.open_quantity, lot.cost_basis)
        == (
            engine_lot.original_quantity,
            engine_lot.remaining_quantity,
            engine_lot.remaining_cost_basis,
        )
        == (D(3), D(2), D(20))
    )
    assert {row.date for row in holdings} == {AS_OF}
    assert all(row.market_value is None for row in holdings)
    assert {
        (row.account_id, row.security_id, row.quantity, row.cost_basis) for row in holdings
    } == {
        (account.id, security.id, D(2), D(20)),
        (account.id, None, D(-20), None),
        (observed.id, security.id, D(2), D(20)),
        (observed.id, None, D(40), None),
    }
    for stored_account in (account, observed):
        frame = result.accounts[f"acct{stored_account.id}"].keyframes[-1]
        position = frame.positions[f"sec{security.id}"]
        assert (position.quantity, position.total_cost_basis) == (D(2), D(20))
    assert result.accounts[f"acct{empty.id}"].keyframes == []
    assert diagnostics
    assert [(d.code, d.account_id, d.subject, d.message) for d in diagnostics] == [
        (
            d.code,
            int(d.account_id.removeprefix("acct")) if d.account_id else None,
            d.activity_id,
            d.message,
        )
        for d in result.diagnostics
    ]
    assert json.loads(stored.summary) == {
        "accounts": 3,
        "activities": 4,
        "lots": 1,
        "holdings": 4,
        "valuations": len(valuations),
        "diagnostics": len(diagnostics),
    }


def test_second_run_replaces_previous(session, records):
    account, security, _ = records
    snapshot = _snapshot(session, account, security, AS_OF, "quicken", 2, 20)
    quicken_lot = _store(
        session,
        Lot(
            account_id=account.id,
            security_id=security.id,
            origin="quicken",
            source="quicken",
            acquired=SECOND,
            quantity=D(3),
            open_quantity=D(2),
            cost_basis=D(20),
        ),
    )
    first = _run(session)
    reconcile(session, first)
    first_reconciliation = _rows(session, ReconciliationRow)
    assert first_reconciliation
    models = (Lot, HoldingSnapshot, AccountValuation, EngineDiagnostic)
    first_payloads = {model: [row[1:] for row in _rows(session, model)] for model in models[:2]}
    first_sizes = {model: len(_rows(session, model)) for model in models}
    assert first_sizes[AccountValuation] > 0 and first_sizes[EngineDiagnostic] > 0

    second = _run(session)

    assert second.id != first.id
    assert first.status == second.status == "ok"
    assert set(session.scalars(select(EngineRun.id))) == {first.id, second.id}
    assert len(_rows(session, Lot)) == first_sizes[Lot] == 2
    assert len(_rows(session, HoldingSnapshot)) == first_sizes[HoldingSnapshot] == 3
    for model in models[:2]:
        assert [row[1:] for row in _rows(session, model)] == first_payloads[model]
    for model in models[2:]:
        assert len(_rows(session, model)) == first_sizes[model]
        assert set(session.scalars(select(model.engine_run_id))) == {second.id}
    assert session.get(HoldingSnapshot, snapshot.id) is snapshot
    assert session.get(Lot, quicken_lot.id) is quicken_lot
    assert _rows(session, ReconciliationRow) == first_reconciliation
    assert json.loads(second.summary) == json.loads(first.summary)


def test_engine_error_marks_run_failed(session, records):
    account, security, _ = records
    _snapshot(session, account, security, AS_OF, "quicken", 2, 20)
    first = _run(session)
    reconcile(session, first)
    result_tables = (Lot, HoldingSnapshot, AccountValuation, EngineDiagnostic, ReconciliationRow)
    before = {model: _rows(session, model) for model in result_tables}
    assert all(before.values())
    old_run = _rows(session, EngineRun)[0]
    security.currency = "CAD"
    session.flush()

    failed = _run(session)

    assert failed.status == "failed"
    assert failed.finished_at >= failed.started_at
    assert json.loads(failed.summary) == {
        "error": f"Phase 1 computes USD only: asset sec{security.id}'s quote currency is CAD"
    }
    assert _rows(session, EngineRun)[0] == old_run
    assert set(session.scalars(select(EngineRun.id))) == {first.id, failed.id}
    assert {model: _rows(session, model) for model in result_tables} == before


def test_run_engine_flushes_without_commit(session, records):
    account, _, _ = records
    account_id = account.id
    session.commit()

    stored = _run(session)

    table = EngineRun.__table__
    assert (
        session.connection()
        .execute(select(table.c.status).where(table.c.id == stored.id))
        .scalar_one()
        == "ok"
    )
    assert session.connection().execute(select(AccountValuation.__table__)).first() is not None
    session.rollback()
    assert not session.scalars(select(EngineRun)).all()
    assert not session.scalars(select(AccountValuation)).all()
    assert session.get(Account, account_id) is not None


def test_run_engine_links_pending_import(session):
    pending = ImportRun(source="quicken", started_at=utcnow(), status="running")
    session.add(pending)
    assert pending.id is None

    stored = _run(session, pending)

    assert stored.status == "ok"
    assert pending.id is not None and stored.import_run_id == pending.id


def test_short_rejections_are_stored_on_successful_run(session):
    account = _account(session, "Brokerage example")
    security = _security(session, "abc")
    short = _trade(session, account, security, "short_sell", START, 1)
    cover = _trade(session, account, security, "buy_to_cover", SECOND, 1)

    stored = _run(session)

    assert stored.status == "ok"
    diagnostics = list(session.scalars(select(EngineDiagnostic).order_by(EngineDiagnostic.id)))
    assert [(d.engine_run_id, d.code, d.account_id, d.subject) for d in diagnostics] == [
        (stored.id, "ACTIVITY_REJECTED", account.id, f"act{short.id}"),
        (stored.id, "ACTIVITY_REJECTED", account.id, f"act{cover.id}"),
    ]
    assert json.loads(stored.summary)["diagnostics"] == 2


_PRIVATE_ERROR_TEXT = "Zanzibar 000000987654 /Users/marmoset/Family.quicken"


def _assert_unexpected_engine_failure(session, records, monkeypatch, caplog, target, error):
    import logging

    account, security, _ = records
    _snapshot(session, account, security, AS_OF, "quicken", 2, 20)
    first = _run(session)
    reconcile(session, first)
    result_tables = (Lot, HoldingSnapshot, AccountValuation, EngineDiagnostic, ReconciliationRow)
    before = {model: _rows(session, model) for model in result_tables}
    assert all(before.values())
    old_run = _rows(session, EngineRun)[0]

    def fail(*args):
        raise error

    monkeypatch.setattr(target, fail)
    caplog.clear()
    failed = _run(session)

    assert failed.status == "failed"
    assert failed.finished_at >= failed.started_at
    assert _rows(session, EngineRun)[0] == old_run
    assert set(session.scalars(select(EngineRun.id))) == {first.id, failed.id}
    assert {model: _rows(session, model) for model in result_tables} == before
    (warning,) = [record for record in caplog.records if record.levelno == logging.WARNING]
    assert warning.name == "duckets.portfolio.runner"
    assert f"Engine run {failed.id} " in warning.getMessage()
    assert type(error).__name__ in warning.getMessage()
    for private in ("Zanzibar", "000000987654", "marmoset"):
        assert private not in failed.summary
        assert private not in caplog.text
    return failed


def test_unexpected_error_marks_run_failed(session, records, monkeypatch, caplog):
    failed = _assert_unexpected_engine_failure(
        session,
        records,
        monkeypatch,
        caplog,
        "duckets.portfolio.runner.engine.run",
        ValueError(_PRIVATE_ERROR_TEXT),
    )
    assert failed.summary == '{"error": "ValueError"}'


def test_engine_error_log_contains_only_the_error_type(session, records, monkeypatch, caplog):
    from duckets.engine.errors import EngineError

    def fail(*_args):
        raise EngineError(_PRIVATE_ERROR_TEXT)

    monkeypatch.setattr("duckets.portfolio.runner.engine.run", fail)
    with caplog.at_level(logging.WARNING, logger="duckets.portfolio.runner"):
        failed = _run(session)

    (warning,) = [
        record
        for record in caplog.records
        if record.name == "duckets.portfolio.runner" and record.levelno == logging.WARNING
    ]
    assert warning.getMessage() == f"Engine run {failed.id} failed (EngineError)."
    assert json.loads(failed.summary) == {"error": _PRIVATE_ERROR_TEXT}
    for private in ("Zanzibar", "000000987654", "marmoset"):
        assert private not in caplog.text


def test_unexpected_error_in_facts_marks_run_failed(session, records, monkeypatch, caplog):
    failed = _assert_unexpected_engine_failure(
        session,
        records,
        monkeypatch,
        caplog,
        "duckets.portfolio.runner.build_facts",
        KeyError(_PRIVATE_ERROR_TEXT),
    )
    assert failed.summary == '{"error": "KeyError"}'
