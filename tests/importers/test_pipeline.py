"""The whole Quicken read, end to end, on synthetic bundles."""

import tempfile
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import func, select, text

from duckets.db import session_factory
from duckets.engine.errors import EngineError
from duckets.importers import pipeline
from duckets.importers.pipeline import (
    FILE_LABEL,
    MISSING_FILE,
    read_quicken_now,
    refresh_prices_now,
    summary_lines,
)
from duckets.importers.quicken import importer
from duckets.importers.quicken.reader import QuickenEncrypted, snapshot_copy
from duckets.models.household import Account
from duckets.models.portfolio import Activity, HoldingSnapshot, ImportRun, Lot, Price, Security
from duckets.models.results import EngineRun, ReconciliationRow
from duckets.portfolio import runner
from duckets.prices.provider import Quote
from tests.quicken.synth import (
    SAccount,
    SLot,
    SPosition,
    SQuote,
    SSecurity,
    STxn,
    SynthQuicken,
    build_quicken,
    write_encrypted_stub,
)

TODAY = date(2025, 1, 10)
_DAY1 = date(2025, 1, 2)
_DAY2 = date(2025, 1, 3)
_BUNDLE = SynthQuicken(
    accounts=(
        SAccount("brk", "Test Brokerage", institution="Test Firm", account_number="000000700010"),
        SAccount("cash", "Test Cash", institution="Test Firm"),
    ),
    securities=(SSecurity("abc", "Test Stock", "abc", 7),),
    positions=(SPosition("pos", "brk", "abc"),),
    transactions=(
        STxn("buy", "brk", 3, _DAY1, -100, 10, "pos"),
        STxn("sell", "brk", 19, _DAY2, 50, -4, "pos"),
        STxn("div", "brk", 10, _DAY2, 5, position="pos"),
        STxn("out", "brk", 1, _DAY2, -20, transfer="in"),
        STxn("in", "cash", 1, _DAY2, 20, transfer="out"),
    ),
    lots=(SLot("lot", "pos", _DAY1, 10, 100, 6, 60),),
    quotes=(SQuote("abc", _DAY2, 12),),
)


@pytest.fixture
def factory(engine):
    return session_factory(engine)


@pytest.fixture
def bundle(tmp_path) -> Path:
    return build_quicken(tmp_path / "Zanzibar Quokka", _BUNDLE)


@pytest.fixture
def configured(settings, bundle):
    settings.denylist.write_text("", encoding="utf-8")
    return settings.model_copy(update={"quicken_path": bundle})


def _counts(factory) -> dict[str, int]:
    with factory() as session:
        names = session.scalars(
            text("SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name")
        ).all()
        return {
            name: session.execute(text(f'SELECT COUNT(*) FROM "{name}"')).scalar_one()
            for name in names
        }


def _all_text(factory) -> str:
    with factory() as session:
        names = session.scalars(text("SELECT name FROM sqlite_master WHERE type = 'table'")).all()
        cells = []
        for name in names:
            for row in session.execute(text(f'SELECT * FROM "{name}"')):
                cells.extend(str(cell) for cell in row)
    return "\n".join(cells)


def test_pipeline_end_to_end_synthetic(configured, factory):
    result = read_quicken_now(configured, factory, today=TODAY)

    with factory() as session:
        run = session.scalars(select(ImportRun)).one()
        engine_run = session.scalars(select(EngineRun)).one()
        rows = session.scalars(
            select(ReconciliationRow).where(ReconciliationRow.engine_run_id == engine_run.id)
        ).all()
        held = session.scalars(
            select(HoldingSnapshot)
            .join(Security, Security.id == HoldingSnapshot.security_id)
            .where(HoldingSnapshot.origin == "engine", Security.symbol == "abc")
        ).one()
        assert result.ok is True
        assert run.status == "ok"
        assert engine_run.status == "ok"
        assert engine_run.as_of == TODAY
        assert rows
        assert {row.status for row in rows} == {"match"}
        assert result.differences == 0
        assert held.quantity == Decimal(6)
        assert run.added > 0
        assert result.message == (
            f"Read Quicken: {run.added} added, 0 changed, 0 removed; 0 differences."
        )
        assert result.import_run_id == run.id
        assert result.engine_run_id == engine_run.id
    assert "000000700010" in configured.denylist.read_text(encoding="utf-8").split()


def test_second_read_changes_nothing(configured, factory):
    read_quicken_now(configured, factory, today=TODAY)
    with factory() as session:
        before = (
            session.scalar(select(func.count()).select_from(Activity)),
            session.scalar(select(func.count()).select_from(Lot)),
        )

    second = read_quicken_now(configured, factory, today=TODAY)

    assert second.message == "Read Quicken: 0 added, 0 changed, 0 removed; 0 differences."
    with factory() as session:
        assert session.scalar(select(func.count()).select_from(ImportRun)) == 2
        assert session.scalar(select(func.count()).select_from(EngineRun)) == 2
        assert (
            session.scalar(select(func.count()).select_from(Activity)),
            session.scalar(select(func.count()).select_from(Lot)),
        ) == before


def test_encrypted_file_message(configured, factory, bundle, tmp_path):
    write_encrypted_stub(bundle)
    with pytest.raises(QuickenEncrypted) as raised:
        snapshot_copy(bundle, tmp_path / "probe")

    result = read_quicken_now(configured, factory, today=TODAY)

    assert result.message == str(raised.value)
    assert result.ok is False
    assert result.import_run_id is None
    assert result.engine_run_id is None


def test_missing_file_message_has_no_path(settings, factory, tmp_path):
    missing = tmp_path / "Zanzibar Quokka" / "Absent.quicken"
    result = read_quicken_now(
        settings.model_copy(update={"quicken_path": missing}), factory, today=TODAY
    )

    assert result.message == MISSING_FILE
    assert "Zanzibar" not in result.message
    assert str(missing) not in result.message


def test_failed_read_changes_nothing(configured, factory, bundle, tmp_path):
    configured.denylist.write_text("# synthetic\n123456\n", encoding="utf-8")
    denylist_bytes = configured.denylist.read_bytes()
    before = _counts(factory)

    write_encrypted_stub(bundle)
    read_quicken_now(configured, factory, today=TODAY)
    missing = configured.model_copy(update={"quicken_path": tmp_path / "Absent.quicken"})
    read_quicken_now(missing, factory, today=TODAY)

    assert _counts(factory) == before
    assert configured.denylist.read_bytes() == denylist_bytes


def test_failed_import_keeps_only_its_run(configured, factory, monkeypatch):
    def boom(*_args):
        raise ValueError("Synthetic private text")

    monkeypatch.setattr(importer.commit_stage, "_activities", boom)

    result = read_quicken_now(configured, factory, today=TODAY)

    assert result.ok is False
    assert result.message == "The import failed (ValueError); nothing was imported."
    assert "Synthetic private text" not in _all_text(factory)
    with factory() as session:
        assert session.scalars(select(ImportRun.status)).all() == ["failed"]
        assert session.scalar(select(func.count()).select_from(EngineRun)) == 0
        assert session.scalar(select(func.count()).select_from(Account)) == 0


def test_failed_engine_run_keeps_the_import(configured, factory, monkeypatch):
    def boom(facts):
        raise EngineError("synthetic")

    monkeypatch.setattr(runner.engine, "run", boom)

    result = read_quicken_now(configured, factory, today=TODAY)

    assert result.ok is False
    assert result.message.endswith("; the engine run failed.")
    with factory() as session:
        assert session.scalars(select(ImportRun.status)).all() == ["ok"]
        assert session.scalar(select(func.count()).select_from(Activity)) > 0
        assert session.scalars(select(EngineRun.status)).all() == ["failed"]
        assert session.scalar(select(func.count()).select_from(ReconciliationRow)) == 0


def test_failed_engine_run_stores_no_error_text(configured, factory, monkeypatch):
    def boom(facts):
        raise EngineError("Zanzibar 000000987654 /Users/marmoset/Family.quicken")

    monkeypatch.setattr(runner.engine, "run", boom)

    result = read_quicken_now(configured, factory, today=TODAY)

    assert result.ok is False
    with factory() as session:
        summaries = session.scalars(select(EngineRun.summary)).all()
        assert summaries == ['{"error": "EngineError"}']
        assert session.scalars(select(EngineRun.status)).all() == ["failed"]
        assert session.scalars(select(ImportRun.status)).all() == ["ok"]
        assert session.scalar(select(func.count()).select_from(ReconciliationRow)) == 0
    shown = result.message + "".join(summary_lines(factory, result))
    for secret in ("Zanzibar", "987654", "marmoset"):
        assert secret not in shown


def test_unexpected_error_commits_nothing(configured, factory, monkeypatch):
    def boom(session, engine_run):
        raise RuntimeError

    monkeypatch.setattr(pipeline, "reconcile", boom)

    with pytest.raises(RuntimeError):
        read_quicken_now(configured, factory, today=TODAY)

    with factory() as session:
        assert session.scalar(select(func.count()).select_from(ImportRun)) == 0
        assert session.scalar(select(func.count()).select_from(EngineRun)) == 0
        assert session.scalar(select(func.count()).select_from(Activity)) == 0


def test_temp_copy_removed(configured, factory, bundle, tmp_path, monkeypatch):
    scratch = tmp_path / "tmp"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))

    read_quicken_now(configured, factory, today=TODAY)
    assert list(scratch.iterdir()) == []

    def boom(connection):
        raise RuntimeError

    with monkeypatch.context() as patch:
        patch.setattr(pipeline, "read_quicken", boom)
        with pytest.raises(RuntimeError):
            read_quicken_now(configured, factory, today=TODAY)
    assert list(scratch.iterdir()) == []

    write_encrypted_stub(bundle)
    read_quicken_now(configured, factory, today=TODAY)
    assert list(scratch.iterdir()) == []


def test_file_label_and_summary_hold_no_path(configured, factory, bundle):
    read_quicken_now(configured, factory, today=TODAY)

    with factory() as session:
        assert session.scalars(select(ImportRun.file_label)).one() == FILE_LABEL == "Quicken file"
    stored = _all_text(factory)
    assert "Zanzibar" not in stored
    assert str(bundle) not in stored
    result = read_quicken_now(configured, factory, today=TODAY)
    lines = "\n".join(summary_lines(factory, result))
    assert "Zanzibar" not in lines
    assert str(bundle) not in lines


def test_refresh_prices_now_disabled_builds_no_registry(settings, factory, monkeypatch):
    def fail(settings):
        pytest.fail("a registry was built")

    monkeypatch.setattr(pipeline, "build_registry", fail)

    result = refresh_prices_now(settings, factory, today=TODAY)

    assert result.skipped_disabled is True


class FakeRegistry:
    def latest(self, symbol):
        return Quote(symbol, TODAY, Decimal("13"), "fake")

    def history(self, symbol, start, end):
        return []


def test_refresh_prices_now_commits(configured, factory):
    read_quicken_now(configured, factory, today=TODAY)
    on = configured.model_copy(update={"prices_enabled": True})

    result = refresh_prices_now(on, factory, today=TODAY, registry=FakeRegistry())

    assert result.fetched >= 1
    with factory() as session:
        assert Decimal("13") in session.scalars(select(Price.close)).all()


def test_undo_import_now_runs_the_engine(settings, factory, tmp_path):
    from tests.quicken.test_importer import _import

    with factory.begin() as session:
        run = _import(session, tmp_path)
        assert run.status == "ok"
        run_id = run.id
    result = pipeline.undo_import_now(settings, factory, run_id, today=TODAY)
    assert result.ok and result.import_run_id == run_id and result.engine_run_id is not None
    assert result.message.startswith(f"Undid import {run_id}: ")
    with factory() as session:
        assert session.get(ImportRun, run_id).status == "undone"
        assert session.get(EngineRun, result.engine_run_id).status == "ok"


def test_undo_import_now_busy(settings, factory):
    with pipeline.READ_LOCK:
        result = pipeline.undo_import_now(settings, factory, 1, today=TODAY)
    assert result == pipeline.ReadResult(None, None, 0, "A Quicken read is already running.", False)


def test_undo_after_engine_run(configured, factory):
    read = read_quicken_now(configured, factory, today=TODAY)
    assert read.ok
    result = pipeline.undo_import_now(configured, factory, read.import_run_id, today=TODAY)
    assert result.ok and result.engine_run_id != read.engine_run_id
    with factory() as session:
        assert session.get(EngineRun, result.engine_run_id).status == "ok"
        assert session.get(EngineRun, read.engine_run_id).status == "ok"
        assert session.scalars(select(Account)).all() == []
        assert session.scalars(select(Security)).all() == []
        assert session.scalars(select(ReconciliationRow)).all() == []
        assert session.execute(text("PRAGMA foreign_key_check")).all() == []


def test_mapping_failure_still_adds_account_numbers(configured, factory, monkeypatch):
    def boom(*_args):
        raise ValueError("Synthetic mapping failure")

    monkeypatch.setattr(importer, "quicken_statement", boom)

    result = read_quicken_now(configured, factory, today=TODAY)

    assert result.ok is False
    assert result.message == "The import failed (ValueError); nothing was imported."
    with factory() as session:
        assert session.scalars(select(ImportRun.status)).all() == ["failed"]
    assert "000000700010" in configured.denylist.read_text(encoding="utf-8").split()


def test_undo_engine_failure_changes_nothing(configured, factory, monkeypatch, caplog):
    import logging

    from duckets.importers.undo import can_undo

    def boom(facts):
        raise EngineError("synthetic")

    read = read_quicken_now(configured, factory, today=TODAY)
    assert read.ok
    run_id = read.import_run_id
    assert run_id is not None
    before = _counts(factory)
    with monkeypatch.context() as patch:
        patch.setattr(runner.engine, "run", boom)
        caplog.clear()

        result = pipeline.undo_import_now(configured, factory, run_id, today=TODAY)

        assert _counts(factory) == before
        assert result == pipeline.ReadResult(
            run_id, None, 0, "Undo couldn't finish: the engine run failed. Nothing changed.", False
        )
        with factory() as session:
            run = session.get(ImportRun, run_id)
            assert run is not None and run.status == "ok"
            assert can_undo(session, run)
        (warning,) = [record for record in caplog.records if record.levelno == logging.WARNING]
        assert f"import {run_id}" in warning.getMessage()
        assert "synthetic" not in caplog.text

    assert pipeline.undo_import_now(configured, factory, run_id, today=TODAY).ok


def test_undo_unexpected_engine_error_changes_nothing(configured, factory, monkeypatch, caplog):
    import logging
    import re

    from duckets.importers.undo import can_undo

    def boom(_facts):
        raise ValueError("synthetic")

    read = read_quicken_now(configured, factory, today=TODAY)
    assert read.ok
    run_id = read.import_run_id
    assert run_id is not None
    before = _counts(factory)
    with monkeypatch.context() as patch:
        patch.setattr(runner.engine, "run", boom)
        caplog.clear()

        result = pipeline.undo_import_now(configured, factory, run_id, today=TODAY)

        assert _counts(factory) == before
        assert result == pipeline.ReadResult(
            run_id, None, 0, "Undo couldn't finish: the engine run failed. Nothing changed.", False
        )
        with factory() as session:
            run = session.get(ImportRun, run_id)
            assert run is not None and run.status == "ok"
            assert can_undo(session, run)
        warnings = [record for record in caplog.records if record.levelno == logging.WARNING]
        assert len(warnings) == 2
        (runner_warning,) = [
            record for record in warnings if record.name == "duckets.portfolio.runner"
        ]
        assert re.search(r"\bEngine run \d+\b", runner_warning.getMessage())
        assert "ValueError" in runner_warning.getMessage()
        (undo_warning,) = [
            record for record in warnings if record.name == "duckets.importers.pipeline"
        ]
        assert f"import {run_id}" in undo_warning.getMessage()
        assert "synthetic" not in caplog.text
        assert "synthetic" not in result.message

    assert pipeline.undo_import_now(configured, factory, run_id, today=TODAY).ok
