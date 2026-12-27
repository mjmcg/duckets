"""The whole Quicken read, end to end, on synthetic bundles."""

import json
import shutil
import sqlite3
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import asdict, replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import event, func, select, text
from sqlalchemy.exc import IntegrityError

from duckets.engine.errors import EngineError
from duckets.households import settings as household_settings
from duckets.households.errors import HouseholdUnavailable
from duckets.households.registry import HouseholdRegistry
from duckets.households.settings import set_quicken_path
from duckets.importers import pipeline
from duckets.importers.pipeline import (
    FILE_LABEL,
    ReadResult,
    read_quicken_now,
    refresh_prices_now,
    summary_lines,
)
from duckets.importers.quicken import importer
from duckets.importers.quicken.importer import _Summary
from duckets.importers.quicken.reader import QuickenEncrypted, QuickenError, snapshot_copy
from duckets.models.household import Account
from duckets.models.portfolio import Activity, HoldingSnapshot, ImportRun, Lot, Price, Security
from duckets.models.results import EngineRun, ReconciliationRow
from duckets.portfolio import runner
from duckets.prices.provider import Quote
from duckets.prices.service import PriceRefresh
from tests.quicken.synth import (
    SAccount,
    SLot,
    SLotAssignment,
    SPosition,
    SQuote,
    SSecurity,
    STxn,
    SynthQuicken,
    build_quicken,
    write_encrypted_stub,
)

# The approved words for each reason a read failed, written out here rather than imported.
FAILURE_WORDS = {
    "file_missing": "Duckets couldn't find the Quicken file. Nothing was changed.",
    "locked": "Quicken's file is locked while Quicken is closed. Open Quicken, then read again.",
    "changing": "Quicken's file changed while it was being copied. Read again.",
    "not_quicken": "This isn't a Quicken file.",
    "unreadable": "Duckets couldn't read the Quicken file. Nothing was changed.",
    "currency": (
        "An account already in Duckets isn't in US dollars in this file; "
        "the read stopped and nothing changed."
    ),
    "not_saved": "Duckets couldn't save this read. Nothing was changed.",
}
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
def bundle(tmp_path) -> Path:
    return build_quicken(tmp_path / "Zanzibar Quokka", _BUNDLE)


@pytest.fixture
def household(settings):
    registry = HouseholdRegistry(settings)
    try:
        opened = registry.open(registry.create("Pipeline household"))
        yield opened
    finally:
        registry.close()


@pytest.fixture
def factory(household):
    return household.factory


@pytest.fixture
def configured(settings, bundle, household):
    settings.denylist.write_text("", encoding="utf-8")
    with household.writing(), household.factory() as session:
        set_quicken_path(session, bundle)
        session.commit()
    return settings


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


def test_pipeline_end_to_end_synthetic(configured, factory, household):
    result = read_quicken_now(household, configured, today=TODAY)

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


def test_read_quicken_uses_household_path(settings, bundle):
    settings.denylist.write_text("", encoding="utf-8")
    registry = HouseholdRegistry(settings)
    try:
        configured = registry.open(registry.create("Configured"))
        unconfigured = registry.open(registry.create("Unconfigured"))
        with configured.writing(), configured.factory() as session:
            set_quicken_path(session, bundle)
            session.commit()

        result = read_quicken_now(configured, settings, today=TODAY)

        assert result.ok is True
        with configured.factory() as session:
            assert session.scalar(select(func.count()).select_from(Account)) > 0
        with unconfigured.factory() as session:
            assert session.scalar(select(func.count()).select_from(Account)) == 0
        with pytest.raises(ValueError, match="^quicken_path is not set$"):
            read_quicken_now(unconfigured, settings, today=TODAY)
    finally:
        registry.close()


def test_read_quicken_bundle_is_not_saved(settings, factory, bundle, household):
    from duckets.households.settings import read_settings

    settings.denylist.write_text("", encoding="utf-8")
    result = read_quicken_now(household, settings, bundle=bundle, today=TODAY)

    assert result.ok is True
    with factory() as session:
        assert read_settings(session).quicken_path is None


def test_read_quicken_busy_household(settings, bundle, household):
    with ThreadPoolExecutor() as executor, household.writing():
        future = executor.submit(
            read_quicken_now,
            household,
            settings,
            bundle=bundle,
            today=TODAY,
        )
        result = future.result(timeout=1)

    assert household.write_lock.locked() is False
    assert result == ReadResult(
        None,
        None,
        0,
        "The household is busy. Try again.",
        False,
        "busy",
    )


def test_price_key_per_household(settings, monkeypatch):
    from duckets.households.settings import set_finnhub_api_key

    keys = []

    class RecordingFinnhub:
        id = "finnhub"
        priority = 1

        def __init__(self, key):
            keys.append(key)

    def refresh_under_gate(session, provider_registry, today, **kwargs):
        assert plain.write_lock.locked() or keyed.write_lock.locked()
        return PriceRefresh(0, [], False)

    monkeypatch.setattr(pipeline, "FinnhubProvider", RecordingFinnhub)
    monkeypatch.setattr(pipeline, "refresh_prices", refresh_under_gate)
    registry = HouseholdRegistry(settings.model_copy(update={"prices_enabled": True}))
    try:
        plain = registry.open(registry.create("Plain"))
        keyed = registry.open(registry.create("Keyed"))
        with keyed.writing(), keyed.factory() as session:
            set_finnhub_api_key(session, "made-up-price-key")
            session.commit()

        refresh_prices_now(plain, registry.settings, today=TODAY)
        refresh_prices_now(keyed, registry.settings, today=TODAY)

        assert keys == ["made-up-price-key"]
    finally:
        registry.close()


def test_read_quicken_uses_household_time_zone(settings, bundle, monkeypatch):
    from duckets.households.settings import set_time_zone

    settings.denylist.write_text("", encoding="utf-8")
    zones = []
    real_run_engine = pipeline.run_engine

    def record_zone(session, today, time_zone, imported):
        zones.append(time_zone)
        return real_run_engine(session, today, time_zone, imported)

    monkeypatch.setattr(pipeline, "run_engine", record_zone)
    registry = HouseholdRegistry(settings)
    try:
        household = registry.open(registry.create("Kiritimati"))
        with household.writing(), household.factory() as session:
            set_time_zone(session, "Pacific/Kiritimati")
            set_quicken_path(session, bundle)
            session.commit()

        result = read_quicken_now(household, settings, today=TODAY)

        assert result.ok is True
        assert zones == ["Pacific/Kiritimati"]
    finally:
        registry.close()


def test_read_quicken_date_follows_the_bundle_read(settings, bundle, household, monkeypatch):
    from duckets.households.settings import set_time_zone

    settings.denylist.write_text("", encoding="utf-8")
    with household.writing(), household.factory() as session:
        set_time_zone(session, "America/New_York")
        session.commit()

    instants = [datetime(2026, 1, 2, 4, 59, tzinfo=UTC)]

    class CrossingMidnight(datetime):
        @classmethod
        def now(cls, tz=None):
            instant = instants[0]
            return instant.astimezone(tz) if tz is not None else instant.replace(tzinfo=None)

    real_read_bundle = pipeline._read_bundle

    def read_across_midnight(selected_bundle):
        data = real_read_bundle(selected_bundle)
        instants[0] = datetime(2026, 1, 2, 5, 1, tzinfo=UTC)
        return data

    engine_dates = []
    real_run_engine = pipeline.run_engine

    def record_date(session, today, time_zone, imported):
        engine_dates.append(today)
        return real_run_engine(session, today, time_zone, imported)

    monkeypatch.setattr(household_settings, "datetime", CrossingMidnight)
    monkeypatch.setattr(pipeline, "_read_bundle", read_across_midnight)
    monkeypatch.setattr(pipeline, "run_engine", record_date)

    result = read_quicken_now(household, settings, bundle=bundle)

    assert result.ok is True
    assert engine_dates == [date(2026, 1, 2)]
    with household.factory() as session:
        assert set(
            session.scalars(select(HoldingSnapshot.date).where(HoldingSnapshot.origin == "quicken"))
        ) == {date(2026, 1, 2)}


def test_second_read_changes_nothing(configured, factory, household):
    read_quicken_now(household, configured, today=TODAY)
    with factory() as session:
        before = (
            session.scalar(select(func.count()).select_from(Activity)),
            session.scalar(select(func.count()).select_from(Lot)),
        )

    second = read_quicken_now(household, configured, today=TODAY)

    assert second.message == "Read Quicken: 0 added, 0 changed, 0 removed; 0 differences."
    with factory() as session:
        assert session.scalar(select(func.count()).select_from(ImportRun)) == 2
        assert session.scalar(select(func.count()).select_from(EngineRun)) == 2
        assert (
            session.scalar(select(func.count()).select_from(Activity)),
            session.scalar(select(func.count()).select_from(Lot)),
        ) == before


def test_encrypted_file_message(configured, bundle, tmp_path, household):
    write_encrypted_stub(bundle)
    with pytest.raises(QuickenEncrypted) as raised:
        snapshot_copy(bundle, tmp_path / "probe")

    result = read_quicken_now(household, configured, today=TODAY)

    assert result.message == str(raised.value)
    assert result.ok is False
    assert result.import_run_id is not None
    assert result.engine_run_id is None


def test_missing_file_message_has_no_path(settings, tmp_path, household):
    missing = tmp_path / "Zanzibar Quokka" / "Absent.quicken"
    with household.writing(), household.factory() as session:
        set_quicken_path(session, missing)
        session.commit()

    result = read_quicken_now(household, settings, today=TODAY)

    assert result.message == FAILURE_WORDS["file_missing"]
    assert "Zanzibar" not in result.message
    assert str(missing) not in result.message


def test_failed_read_changes_nothing(configured, factory, bundle, tmp_path, household):
    configured.denylist.write_text("# synthetic\n123456\n", encoding="utf-8")
    denylist_bytes = configured.denylist.read_bytes()
    before = _counts(factory)

    write_encrypted_stub(bundle)
    read_quicken_now(household, configured, today=TODAY)
    with household.writing(), household.factory() as session:
        set_quicken_path(session, tmp_path / "Absent.quicken")
        session.commit()
    read_quicken_now(household, configured, today=TODAY)

    # Two reads failed, so there are two new rows in the list of imports, and nothing else.
    assert _counts(factory) == before | {"import_run": before["import_run"] + 2}
    assert configured.denylist.read_bytes() == denylist_bytes


def _break_bundle(bundle, code, monkeypatch) -> None:
    """Make the next read of this bundle fail with this code, the way a real one would."""

    def copy_fails(source, _target):
        raise (FileNotFoundError if code == "changing" else PermissionError)(source)

    store = bundle / "data"
    if code == "locked":
        write_encrypted_stub(bundle)
    elif code in {"changing", "unreadable"}:
        monkeypatch.setattr(shutil, "copyfile", copy_fails)
    else:
        store.unlink()
        if code == "not_quicken":
            with closing(sqlite3.connect(store)) as connection:
                connection.execute("VACUUM")


def _rows(factory) -> list[ImportRun]:
    with factory() as session:
        return list(session.scalars(select(ImportRun).order_by(ImportRun.id)))


def _add_runs(factory, *runs: tuple[str, str]) -> list[int]:
    """Store past imports in this order. Later ones have earlier times, so only IDs order them."""
    with factory() as session:
        rows = [
            ImportRun(
                source=source,
                status=status,
                started_at=datetime(2025, 1, 1, tzinfo=UTC) - timedelta(days=age),
                summary='{"error": "ValueError"}' if status == "failed" else None,
            )
            for age, (source, status) in enumerate(runs)
        ]
        for row in rows:
            session.add(row)
            session.flush()
        session.commit()
        return [row.id for row in rows]


@pytest.mark.parametrize(
    ("code", "error_class"),
    [
        ("file_missing", "QuickenNotFound"),
        ("locked", "QuickenEncrypted"),
        ("changing", "QuickenChanging"),
        ("not_quicken", "NotQuicken"),
        ("unreadable", "QuickenError"),
    ],
)
def test_failed_read_is_listed(
    configured, factory, household, bundle, monkeypatch, caplog, code, error_class
):
    _break_bundle(bundle, code, monkeypatch)
    entered = []
    real_read_bundle = pipeline._read_bundle

    def note_the_time(selected):
        entered.append(datetime.now(UTC))
        return real_read_bundle(selected)

    monkeypatch.setattr(pipeline, "_read_bundle", note_the_time)

    result = read_quicken_now(household, configured, today=TODAY)

    (row,) = _rows(factory)
    assert result == ReadResult(row.id, None, 0, FAILURE_WORDS[code], False, code)
    assert (row.source, row.file_label, row.status) == ("quicken", FILE_LABEL, "failed")
    assert (row.added, row.changed, row.removed) == (0, 0, 0)
    assert json.loads(row.summary) == {"error": code}
    assert row.started_at <= entered[0] <= row.finished_at
    assert [record.getMessage() for record in caplog.records] == [
        f"Quicken read failed: {code} ({error_class})"
    ]
    assert not household.write_lock.locked()
    assert summary_lines(household, result) == [FAILURE_WORDS[code]]


@pytest.mark.parametrize(
    ("statement", "error_class"),
    [
        (None, "DatabaseError"),
        ("UPDATE ZTRANSACTION SET ZAMOUNT = 'Zanzibar 1234'", "InvalidOperation"),
        ("UPDATE ZTRANSACTION SET ZENTEREDDATE = 'Zanzibar'", "TypeError"),
        ("UPDATE ZTRANSACTION SET ZENTEREDDATE = 9e999", "ValueError"),
        ("UPDATE ZTRANSACTION SET ZENTEREDDATE = 1e300", "OverflowError"),
    ],
    ids=["damaged-store", "text-amount", "text-date", "endless-date", "huge-date"],
)
def test_unreadable_store_is_listed(
    configured, factory, household, bundle, caplog, statement, error_class
):
    store = bundle / "data"
    if statement is None:
        store.write_bytes(b"SQLite format 3\x00" + b"Zanzibar" * 1024)
    else:
        with closing(sqlite3.connect(store)) as connection, connection:
            connection.execute(statement)
    before = _counts(factory)

    result = read_quicken_now(household, configured, today=TODAY)

    (row,) = _rows(factory)
    assert result == ReadResult(row.id, None, 0, FAILURE_WORDS["unreadable"], False, "unreadable")
    assert json.loads(row.summary) == {"error": "unreadable"}
    assert [record.getMessage() for record in caplog.records] == [
        f"Quicken read failed: unreadable ({error_class})"
    ]
    assert _counts(factory) == before | {"import_run": 1}
    assert "Zanzibar" not in caplog.text + repr(result)


def test_read_without_temporary_space_is_listed(configured, factory, household, monkeypatch):
    def full(*_args, **_kwargs):
        raise OSError("No space left: Zanzibar")

    monkeypatch.setattr(pipeline.tempfile, "TemporaryDirectory", full)

    result = read_quicken_now(household, configured, today=TODAY)

    (row,) = _rows(factory)
    assert (result.import_run_id, result.reason) == (row.id, "unreadable")


def _refuse(factory, statement) -> None:
    """Make the database refuse to add or delete an import, as a disk fault would."""
    with factory() as session:
        session.execute(
            text(
                f"CREATE TRIGGER refuse BEFORE {statement} ON import_run "
                "BEGIN SELECT RAISE(ABORT, 'Zanzibar'); END"
            )
        )
        session.commit()


def _refuse_after_clean_up(household, step, monkeypatch) -> None:
    """Make the first commit or rollback fail once old failures have been, or can't be, dropped."""

    def fail(_connection):
        raise OSError("Zanzibar")

    def drop(session):
        event.listen(household.engine, step, fail, once=True)
        real_drop(session)

    real_drop = pipeline._drop_old_failures
    monkeypatch.setattr(pipeline, "_drop_old_failures", drop)


def _stop_import(code, tmp_path, monkeypatch) -> Path | None:
    """Make the next import fail with this code; the bundle to read, if it isn't the usual one."""

    def boom(_data):
        raise ValueError("Zanzibar")

    if code == "currency":
        accounts = (replace(_BUNDLE.accounts[0], currency="GBP"), _BUNDLE.accounts[1])
        return build_quicken(tmp_path / "foreign", replace(_BUNDLE, accounts=accounts))
    monkeypatch.setattr(importer.mapping, "map_transactions", boom)
    return None


@pytest.mark.parametrize(
    ("code", "error_class", "statement", "step", "save_error"),
    [
        ("locked", "QuickenEncrypted", "INSERT", None, "IntegrityError"),
        ("locked", "QuickenEncrypted", "DELETE", None, "IntegrityError"),
        ("locked", "QuickenEncrypted", "DELETE", "rollback", "OSError"),
        ("currency", "ExistingAccountCurrencyChanged", "DELETE", None, "IntegrityError"),
        ("currency", "ExistingAccountCurrencyChanged", None, "commit", "OSError"),
        ("not_saved", "ValueError", "DELETE", None, "IntegrityError"),
    ],
)
def test_failed_row_that_cannot_be_saved(
    configured,
    factory,
    household,
    bundle,
    tmp_path,
    monkeypatch,
    caplog,
    code,
    error_class,
    statement,
    step,
    save_error,
):
    good = read_quicken_now(household, configured, today=TODAY)
    stored = [good.import_run_id, *_add_runs(factory, *[("quicken", "failed")] * 10)]
    broken = None
    if code == "locked":
        _break_bundle(bundle, "locked", monkeypatch)
    else:
        broken = _stop_import(code, tmp_path, monkeypatch)
    if statement is not None:
        _refuse(factory, statement)
    if step is not None:
        _refuse_after_clean_up(household, step, monkeypatch)
    before = _counts(factory)

    result = read_quicken_now(household, configured, bundle=broken, today=TODAY)

    assert result == ReadResult(None, None, 0, FAILURE_WORDS[code], False, code)
    # The new row and the clean-up are one change: neither happens without the other.
    assert [row.id for row in _rows(factory)] == stored
    assert _counts(factory) == before
    assert [record.getMessage() for record in caplog.records] == [
        f"Quicken read failed: {code} ({error_class})",
        f"Failed Quicken read not saved: {save_error}",
    ]
    assert "Zanzibar" not in caplog.text
    assert not household.write_lock.locked()


@pytest.mark.parametrize("code", [None, "currency", "not_saved"])
def test_import_that_cannot_add_its_row_raises(
    configured, factory, household, tmp_path, monkeypatch, code
):
    good = read_quicken_now(household, configured, today=TODAY)
    stored = [good.import_run_id, *_add_runs(factory, *[("quicken", "failed")] * 10)]
    broken = None if code is None else _stop_import(code, tmp_path, monkeypatch)
    _refuse(factory, "INSERT")
    before = _counts(factory)

    with pytest.raises(IntegrityError):
        read_quicken_now(household, configured, bundle=broken, today=TODAY)

    assert [row.id for row in _rows(factory)] == stored
    assert _counts(factory) == before
    assert not household.write_lock.locked()


@pytest.mark.parametrize("way", ["reading", "importing"])
@pytest.mark.parametrize("stored", [9, 10, 15])
def test_only_ten_failures_are_kept(
    configured, factory, household, bundle, monkeypatch, way, stored
):
    def boom(_data):
        raise ValueError

    good_ids, failed_ids, other_ids = [], [], []
    for _ in range(stored):
        good, failed, other = _add_runs(
            factory, ("quicken", "ok"), ("quicken", "failed"), ("snapshot", "failed")
        )
        good_ids.append(good)
        failed_ids.append(failed)
        other_ids.append(other)
    if way == "reading":
        _break_bundle(bundle, "locked", monkeypatch)
    else:
        monkeypatch.setattr(importer.mapping, "map_transactions", boom)

    result = read_quicken_now(household, configured, today=TODAY)

    rows = _rows(factory)
    assert result.ok is False
    assert result.import_run_id == rows[-1].id
    assert [row.id for row in rows if (row.source, row.status) == ("quicken", "failed")] == [
        *failed_ids,
        result.import_run_id,
    ][-10:]
    assert [row.id for row in rows if row.status == "ok"] == good_ids
    assert [row.id for row in rows if row.source == "snapshot"] == other_ids


def test_good_read_drops_no_failures(configured, factory, household):
    stored = _add_runs(factory, *[("quicken", "failed")] * 12)

    assert read_quicken_now(household, configured, today=TODAY).ok is True

    assert [row.id for row in _rows(factory) if row.status == "failed"] == stored


def test_reads_that_never_started_are_not_listed(settings, factory, household, bundle):
    with pytest.raises(pipeline.QuickenPathNotSet):
        read_quicken_now(household, settings, today=TODAY)

    stop = threading.Event()
    stop.set()
    stopped = read_quicken_now(household, settings, bundle=bundle, today=TODAY, stop=stop)
    assert (stopped.ok, stopped.import_run_id, stopped.reason) == (False, None, None)

    with household.writing(), ThreadPoolExecutor() as executor:
        busy = executor.submit(
            read_quicken_now, household, settings, bundle=bundle, today=TODAY
        ).result(timeout=5)
    assert (busy.ok, busy.import_run_id, busy.reason) == (False, None, "busy")

    assert _rows(factory) == []


def test_a_read_is_recorded_by_itself_before_the_file_is_opened(
    configured, factory, household, monkeypatch
):
    seen = []

    def record(session):
        assert household.write_lock.locked()
        set_quicken_path(session, Path("/recorded"))  # Any row will do.

    def open_bundle(_bundle):
        with factory() as session:
            seen.append(household_settings.read_settings(session).quicken_path)
        raise RuntimeError

    monkeypatch.setattr(pipeline, "_read_bundle", open_bundle)

    with pytest.raises(RuntimeError):
        read_quicken_now(household, configured, today=TODAY, record=record)

    assert seen == [Path("/recorded")]


def test_a_read_that_never_starts_records_nothing(settings, household, bundle):
    recorded = []  # Not an exception: a read catches those, and says only that it failed.
    record = recorded.append

    with pytest.raises(pipeline.QuickenPathNotSet):
        read_quicken_now(household, settings, today=TODAY, record=record)
    stop = threading.Event()
    stop.set()
    stopped = read_quicken_now(household, settings, bundle=bundle, stop=stop, record=record)
    assert (stopped.ok, stopped.reason) == (False, None)
    with household.writing(), ThreadPoolExecutor() as executor:
        busy = executor.submit(
            read_quicken_now, household, settings, bundle=bundle, record=record
        ).result(timeout=5)
    assert busy.reason == "busy"
    assert recorded == []


def test_fault_in_duckets_during_a_read_is_not_listed(configured, factory, household, monkeypatch):
    def boom(_connection):
        raise RuntimeError

    monkeypatch.setattr(pipeline, "read_quicken", boom)

    with pytest.raises(RuntimeError):
        read_quicken_now(household, configured, today=TODAY)

    assert _rows(factory) == []


@pytest.mark.parametrize("error_type", [None, QuickenError, OSError, ValueError])
def test_failed_read_stores_no_path(
    settings, factory, household, bundle, monkeypatch, caplog, error_type
):
    def fail_with_the_path(_connection):
        raise error_type(f"Can't read {bundle}")

    if error_type is None:
        (bundle / "data").unlink()  # The reader's own error for this one holds the path.
    else:
        monkeypatch.setattr(pipeline, "read_quicken", fail_with_the_path)

    result = read_quicken_now(household, settings, bundle=bundle, today=TODAY)

    assert len(_rows(factory)) == 1
    shown = "\n".join(
        (_all_text(factory), repr(result), *summary_lines(household, result), caplog.text)
    )
    for private in ("Zanzibar", "Quokka", bundle.name, str(bundle)):
        assert private not in shown


def test_failed_read_is_never_taken_for_the_last_good_one(
    configured, factory, household, bundle, monkeypatch
):
    from duckets.services.standing import where_you_stand

    good = read_quicken_now(household, configured, today=TODAY)
    with factory() as session:
        read_at = where_you_stand(session, TODAY).freshness.quicken_read_at
    assert read_at is not None
    _break_bundle(bundle, "locked", monkeypatch)
    failed = read_quicken_now(household, configured, today=TODAY)
    assert failed.import_run_id > good.import_run_id

    with factory() as session:
        assert where_you_stand(session, TODAY).freshness.quicken_read_at == read_at
        # A new time zone works the figures out again, from the last read that worked. At this
        # instant it's the 10th in New York and the 11th in the new zone, so there's work to do.
        instant = datetime(2025, 1, 10, 12, tzinfo=UTC)
        assert pipeline.change_time_zone(session, "Etc/GMT-14", now=instant) is True
        newest = session.scalars(select(EngineRun).order_by(EngineRun.id.desc())).first()
        assert newest.id > good.engine_run_id
        assert newest.import_run_id == good.import_run_id


def test_failed_import_keeps_only_its_run(configured, factory, household, monkeypatch, caplog):
    def boom(data):
        raise ValueError("Synthetic private text")

    monkeypatch.setattr(importer.mapping, "map_transactions", boom)

    result = read_quicken_now(household, configured, today=TODAY)

    assert result.ok is False
    assert (result.reason, result.message) == ("not_saved", FAILURE_WORDS["not_saved"])
    assert "Synthetic private text" not in _all_text(factory)
    assert [record.getMessage() for record in caplog.records] == [
        "Quicken read failed: not_saved (ValueError)"
    ]
    with factory() as session:
        assert session.scalars(select(ImportRun.status)).all() == ["failed"]
        assert session.scalars(select(ImportRun.summary)).all() == ['{"error": "ValueError"}']
        assert session.scalar(select(func.count()).select_from(EngineRun)) == 0
        assert session.scalar(select(func.count()).select_from(Account)) == 0


def test_an_existing_account_that_turns_non_usd_stops_the_read(
    configured, factory, household, tmp_path
):
    first = read_quicken_now(household, configured, today=TODAY)
    assert first.ok is True
    with factory() as session:
        before = {
            model: session.scalar(select(func.count()).select_from(model))
            for model in (Account, Activity, Lot, HoldingSnapshot, EngineRun)
        }
    foreign = build_quicken(
        tmp_path / "foreign",
        replace(
            _BUNDLE,
            accounts=(
                replace(_BUNDLE.accounts[0], currency="GBP"),
                _BUNDLE.accounts[1],
            ),
        ),
    )

    stopped = read_quicken_now(household, configured, bundle=foreign, today=TODAY)

    message = (
        "An account already in Duckets isn't in US dollars in this file; "
        "the read stopped and nothing changed."
    )
    assert stopped.ok is False
    assert (stopped.reason, stopped.message) == ("currency", message)
    assert stopped.engine_run_id is None
    with factory() as session:
        assert {
            model: session.scalar(select(func.count()).select_from(model))
            for model in (Account, Activity, Lot, HoldingSnapshot, EngineRun)
        } == before
        failed = session.get(ImportRun, stopped.import_run_id)
        assert failed.status == "failed"
        assert json.loads(failed.summary) == {"error": message}


def test_failed_engine_run_keeps_the_import(configured, factory, household, monkeypatch):
    def boom(facts):
        raise EngineError("synthetic")

    monkeypatch.setattr(runner.engine, "run", boom)

    result = read_quicken_now(household, configured, today=TODAY)

    assert result.ok is False
    assert result.reason == "not_recalculated"
    assert result.message.startswith("Read Quicken: ")
    assert result.message.endswith("; the figures couldn't be worked out.")
    with factory() as session:
        assert session.scalars(select(ImportRun.status)).all() == ["ok"]
        assert session.scalar(select(func.count()).select_from(Activity)) > 0
        assert session.scalars(select(EngineRun.status)).all() == ["failed"]
        assert session.scalar(select(func.count()).select_from(ReconciliationRow)) == 0


def test_failed_engine_run_stores_no_error_text(configured, factory, household, monkeypatch):
    def boom(facts):
        raise EngineError("Zanzibar 000000987654 /Users/marmoset/Family.quicken")

    monkeypatch.setattr(runner.engine, "run", boom)

    result = read_quicken_now(household, configured, today=TODAY)

    assert result.ok is False
    with factory() as session:
        summaries = session.scalars(select(EngineRun.summary)).all()
        assert summaries == ['{"error": "EngineError"}']
        assert session.scalars(select(EngineRun.status)).all() == ["failed"]
        assert session.scalars(select(ImportRun.status)).all() == ["ok"]
        assert session.scalar(select(func.count()).select_from(ReconciliationRow)) == 0
    shown = result.message + "".join(summary_lines(household, result))
    for secret in ("Zanzibar", "987654", "marmoset"):
        assert secret not in shown


def test_unexpected_error_commits_nothing(configured, factory, household, monkeypatch):
    def boom(session, engine_run):
        raise RuntimeError

    monkeypatch.setattr(pipeline, "reconcile", boom)

    with pytest.raises(RuntimeError):
        read_quicken_now(household, configured, today=TODAY)

    with factory() as session:
        assert session.scalar(select(func.count()).select_from(ImportRun)) == 0
        assert session.scalar(select(func.count()).select_from(EngineRun)) == 0
        assert session.scalar(select(func.count()).select_from(Activity)) == 0


def test_temp_copy_removed(configured, bundle, tmp_path, household, monkeypatch):
    scratch = tmp_path / "tmp"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))

    read_quicken_now(household, configured, today=TODAY)
    assert list(scratch.iterdir()) == []

    def boom(connection):
        raise RuntimeError

    with monkeypatch.context() as patch:
        patch.setattr(pipeline, "read_quicken", boom)
        with pytest.raises(RuntimeError):
            read_quicken_now(household, configured, today=TODAY)
    assert list(scratch.iterdir()) == []

    write_encrypted_stub(bundle)
    read_quicken_now(household, configured, today=TODAY)
    assert list(scratch.iterdir()) == []


def test_file_label_and_summary_hold_no_path(settings, factory, bundle, household):
    settings.denylist.write_text("", encoding="utf-8")
    read_quicken_now(household, settings, bundle=bundle, today=TODAY)

    with factory() as session:
        assert session.scalars(select(ImportRun.file_label)).one() == FILE_LABEL == "Quicken file"
    stored = _all_text(factory)
    assert "Zanzibar" not in stored
    assert str(bundle) not in stored
    result = read_quicken_now(household, settings, bundle=bundle, today=TODAY)
    lines = "\n".join(summary_lines(household, result))
    assert "Zanzibar" not in lines
    assert str(bundle) not in lines


def test_summary_lines_show_warnings_and_counts(configured, tmp_path, household):
    missing_date = replace(_BUNDLE.transactions[0], day=None)
    spec = replace(
        _BUNDLE,
        transactions=(missing_date, *_BUNDLE.transactions[1:]),
        lot_assignments=(SLotAssignment("assignment", "buy", "sell", 4),),
    )
    warning_bundle = build_quicken(tmp_path / "warning", spec)
    with household.writing(), household.factory() as session:
        set_quicken_path(session, warning_bundle)
        session.commit()

    result = read_quicken_now(household, configured, today=TODAY)

    assert result.ok is True
    assert summary_lines(household, result)[-2:] == [
        "warning: Transactions left out, with no date (1)",
        "lot assignments dropped: 1",
    ]


def test_summary_lines_of_a_failed_read_need_no_household(settings, tmp_path):
    registry = HouseholdRegistry(settings)
    try:
        household = registry.open(registry.create("Example"))
        result = read_quicken_now(household, settings, bundle=tmp_path / "Absent.quicken")
    finally:
        registry.close()
    assert result.import_run_id is not None
    with pytest.raises(HouseholdUnavailable), household.factory() as session:
        session.scalars(select(ImportRun)).all()

    assert summary_lines(household, result) == [FAILURE_WORDS["file_missing"]]


def test_summary_lines_show_stored_quicken_counts_without_engine(factory, household):
    created = datetime(2026, 6, 15, tzinfo=UTC)
    summary = _Summary(
        warnings=["transactions without a date skipped (12345)"],
        lot_assignments_dropped=2,
    )
    summary.lots.skipped = 3
    with factory() as session:
        run = ImportRun(
            source="quicken",
            started_at=created,
            finished_at=created,
            status="ok",
            summary=json.dumps(asdict(summary)),
        )
        session.add(run)
        session.commit()
        run_id = run.id
    result = ReadResult(run_id, None, 0, "Read Quicken: done.", True)

    assert summary_lines(household, result) == [
        "Read Quicken: done.",
        "warning: transactions without a date skipped (12345)",
        "lots skipped: 3",
        "lot assignments dropped: 2",
    ]


def test_summary_lines_drop_bad_warnings_one_at_a_time(factory, household):
    created = datetime(2026, 6, 15, tzinfo=UTC)
    summary = json.dumps(
        {
            "warnings": ["first warning (1)", "\ud800", 7, "last warning (1)"],
            "lots": {"skipped": 0},
            "lot_assignments_dropped": 0,
        }
    )
    with factory() as session:
        run = ImportRun(
            source="quicken",
            started_at=created,
            finished_at=created,
            status="ok",
            summary=summary,
        )
        session.add(run)
        session.commit()
        run_id = run.id
    result = ReadResult(run_id, None, 0, "Read Quicken: done.", True)

    assert summary_lines(household, result) == [
        "Read Quicken: done.",
        "warning: first warning (1)",
        "warning: last warning (1)",
    ]


def test_summary_lines_omit_zero_counts(factory, household):
    created = datetime(2026, 6, 15, tzinfo=UTC)
    summary = json.dumps(asdict(_Summary(warnings=["only warning (1)"])))
    with factory() as session:
        run = ImportRun(
            source="quicken",
            started_at=created,
            finished_at=created,
            status="ok",
            summary=summary,
        )
        session.add(run)
        session.commit()
        run_id = run.id
    result = ReadResult(run_id, None, 0, "Read Quicken: done.", True)

    assert summary_lines(household, result) == [
        "Read Quicken: done.",
        "warning: only warning (1)",
    ]


@pytest.mark.parametrize(
    ("source", "status", "summary"),
    [
        ("quicken", "ok", None),
        ("quicken", "ok", "not json"),
        ("quicken", "ok", "[]"),
        ("quicken", "ok", "{}"),
        ("quicken", "ok", '{"warnings": ["Not public"], "unused": NaN}'),
        ("quicken", "ok", '{"unused": ' + ("9" * 5000) + "}"),
        (
            "quicken",
            "ok",
            '{"warnings": [1], "lots": {"skipped": "3"}, "lot_assignments_dropped": true}',
        ),
        ("quicken", "failed", '{"error": "ValueError"}'),
        (
            "quicken",
            "failed",
            '{"warnings": ["Not public"], "lots": {"skipped": 3}, "lot_assignments_dropped": 2}',
        ),
        ("snapshot", "ok", json.dumps(asdict(_Summary(warnings=["Not public"])))),
    ],
)
def test_summary_lines_ignore_unavailable_quicken_details(
    factory, household, source, status, summary
):
    created = datetime(2026, 6, 15, tzinfo=UTC)
    with factory() as session:
        run = ImportRun(
            source=source,
            started_at=created,
            finished_at=created,
            status=status,
            summary=summary,
        )
        session.add(run)
        session.commit()
        run_id = run.id
    result = ReadResult(run_id, None, 0, "Read Quicken: done.", True)

    assert summary_lines(household, result) == ["Read Quicken: done."]


def test_refresh_prices_now_disabled_builds_no_registry(settings, household, monkeypatch):
    def fail(finnhub_api_key):
        pytest.fail("a registry was built")

    monkeypatch.setattr(pipeline, "build_registry", fail)

    result = refresh_prices_now(household, settings, today=TODAY)

    assert result.skipped_disabled is True


class FakeRegistry:
    def latest(self, symbol):
        return Quote(symbol, TODAY, Decimal("13"), "fake")

    def history(self, symbol, start, end):
        return []


def test_refresh_prices_now_commits(configured, factory, household):
    read_quicken_now(household, configured, today=TODAY)
    on = configured.model_copy(update={"prices_enabled": True})

    result = refresh_prices_now(household, on, today=TODAY, registry=FakeRegistry())

    assert result.fetched >= 1
    with factory() as session:
        assert Decimal("13") in session.scalars(select(Price.close)).all()


def test_change_time_zone_reruns_when_the_same_instant_has_a_different_day(factory):
    from duckets.dev.demo import seed_demo
    from duckets.households.settings import household_today_in_zone, set_time_zone

    instant = datetime(2026, 1, 2, 12, tzinfo=UTC)
    with factory() as session:
        seed_demo(session)
        set_time_zone(session, "Etc/GMT+12")
        assert household_today_in_zone("Etc/GMT+12", instant) != household_today_in_zone(
            "Etc/GMT-14", instant
        )

        assert pipeline.change_time_zone(session, "Etc/GMT-14", now=instant) is True
        session.commit()

    with factory() as session:
        runs = session.scalars(select(EngineRun).order_by(EngineRun.id)).all()
        assert len(runs) == 2
        assert runs[-1].as_of == household_today_in_zone("Etc/GMT-14", instant)
        assert json.loads(runs[-1].summary).get("reconcile") != "unavailable"
        assert (
            session.scalar(
                select(func.count())
                .select_from(ReconciliationRow)
                .where(ReconciliationRow.engine_run_id == runs[-1].id)
            )
            == 0
        )


def test_time_zone_rerun_reconciles_current_quicken_accounts(factory):
    from duckets.dev.demo import seed_demo
    from duckets.households.settings import household_today_in_zone, set_time_zone

    instant = datetime(2026, 1, 2, 12, tzinfo=UTC)
    old_zone = "Etc/GMT+12"
    new_zone = "Etc/GMT-14"
    new_today = household_today_in_zone(new_zone, instant)
    with factory() as session:
        ids = seed_demo(session)
        set_time_zone(session, old_zone)
        account = session.get(Account, ids.joint_brokerage)
        account.tracking_mode = "transactions"
        imported = ImportRun(
            source="quicken",
            started_at=instant,
            finished_at=instant,
            status="ok",
        )
        session.add(imported)
        session.flush()
        session.add(
            HoldingSnapshot(
                account_id=account.id,
                date=new_today,
                origin="quicken",
                quantity=Decimal("1"),
            )
        )

        assert pipeline.change_time_zone(session, new_zone, now=instant) is True
        run = session.scalars(select(EngineRun).order_by(EngineRun.id.desc())).first()
        assert run is not None
        assert run.as_of == new_today
        assert json.loads(run.summary).get("reconcile") != "unavailable"
        assert (
            session.scalar(
                select(func.count())
                .select_from(ReconciliationRow)
                .where(ReconciliationRow.engine_run_id == run.id)
            )
            > 0
        )


def test_time_zone_rerun_does_not_mark_future_quicken_snapshots_unavailable(factory):
    from duckets.dev.demo import seed_demo
    from duckets.households.settings import household_today_in_zone, set_time_zone

    instant = datetime(2026, 1, 2, 12, tzinfo=UTC)
    old_zone = "Etc/GMT-14"
    new_zone = "Etc/GMT+12"
    future_day = household_today_in_zone(old_zone, instant)
    new_today = household_today_in_zone(new_zone, instant)
    assert future_day > new_today
    with factory() as session:
        ids = seed_demo(session)
        set_time_zone(session, old_zone)
        account = session.get(Account, ids.joint_brokerage)
        account.tracking_mode = "transactions"
        imported = ImportRun(
            source="quicken",
            started_at=instant,
            finished_at=instant,
            status="ok",
        )
        session.add(imported)
        session.flush()
        session.add(
            HoldingSnapshot(
                account_id=account.id,
                date=future_day,
                origin="quicken",
                quantity=Decimal("1"),
            )
        )

        assert pipeline.change_time_zone(session, new_zone, now=instant) is True
        run = session.scalars(select(EngineRun).order_by(EngineRun.id.desc())).first()
        assert run is not None
        assert run.as_of == new_today
        assert json.loads(run.summary).get("reconcile") != "unavailable"
        assert (
            session.scalar(
                select(func.count())
                .select_from(ReconciliationRow)
                .where(ReconciliationRow.engine_run_id == run.id)
            )
            == 0
        )


@pytest.mark.parametrize("first_offset", (0, -1))
def test_rerun_reconciles_current_account_beside_a_later_snapshot(
    factory, monkeypatch, first_offset
):
    from duckets.dev.demo import seed_demo
    from duckets.households.settings import household_today_in_zone, set_time_zone

    instant = datetime(2026, 1, 2, 12, tzinfo=UTC)
    old_zone = "Etc/GMT+12"
    new_zone = "Etc/GMT-14"
    new_today = household_today_in_zone(new_zone, instant)
    calls = []
    real_reconcile = pipeline.reconcile

    def reconcile_spy(session, engine_run):
        calls.append(engine_run.id)
        return real_reconcile(session, engine_run)

    monkeypatch.setattr(pipeline, "reconcile", reconcile_spy)
    with factory() as session:
        ids = seed_demo(session)
        set_time_zone(session, old_zone)
        current = session.get(Account, ids.joint_brokerage)
        later = session.get(Account, ids.alex_401k)
        current.tracking_mode = later.tracking_mode = "transactions"
        imported = ImportRun(
            source="quicken",
            started_at=instant,
            finished_at=instant,
            status="ok",
        )
        session.add(imported)
        session.flush()
        session.add_all(
            (
                HoldingSnapshot(
                    account_id=current.id,
                    date=new_today + timedelta(days=first_offset),
                    origin="quicken",
                    quantity=Decimal("1"),
                ),
                HoldingSnapshot(
                    account_id=later.id,
                    date=new_today + timedelta(days=1),
                    origin="quicken",
                    quantity=Decimal("1"),
                ),
            )
        )

        assert pipeline.change_time_zone(session, new_zone, now=instant) is True
        run = session.scalars(select(EngineRun).order_by(EngineRun.id.desc())).first()
        assert run is not None
        assert run.as_of == new_today
        assert calls == [run.id]
        assert json.loads(run.summary).get("reconcile") != "unavailable"
        reconciled_accounts = set(
            session.scalars(
                select(ReconciliationRow.account_id).where(
                    ReconciliationRow.engine_run_id == run.id
                )
            )
        )
        assert reconciled_accounts == ({current.id} if first_offset == 0 else set())


def test_change_time_zone_does_not_rerun_for_a_stale_run_on_the_same_day(factory):
    from duckets.dev.demo import seed_demo
    from duckets.households.settings import set_time_zone

    instant = datetime(2026, 6, 15, 12, tzinfo=UTC)
    with factory() as session:
        seed_demo(session)
        set_time_zone(session, "UTC")
        latest = session.scalars(select(EngineRun)).one()
        latest.as_of -= timedelta(days=1)
        latest_id = latest.id

        assert pipeline.change_time_zone(session, "America/New_York", now=instant) is True
        session.commit()

    with factory() as session:
        assert session.scalars(select(EngineRun.id)).all() == [latest_id]


def test_change_time_zone_reruns_when_the_newest_engine_run_failed(factory):
    from duckets.dev.demo import seed_demo
    from duckets.households.settings import set_time_zone

    instant = datetime(2026, 6, 15, 12, tzinfo=UTC)
    with factory() as session:
        seed_demo(session)
        set_time_zone(session, "UTC")
        session.add(
            EngineRun(
                started_at=instant,
                finished_at=instant,
                as_of=date(2026, 6, 15),
                status="failed",
                summary='{"error": "EngineError"}',
            )
        )
        session.flush()

        assert pipeline.change_time_zone(session, "America/New_York", now=instant) is True
        session.commit()

    with factory() as session:
        runs = session.scalars(select(EngineRun).order_by(EngineRun.id)).all()
        assert len(runs) == 3
        assert runs[-1].status == "ok"
        assert runs[-1].as_of == date(2026, 6, 15)


def test_change_time_zone_does_not_rerun_without_an_engine_run(factory):
    from duckets.households.settings import read_settings

    instant = datetime(2026, 1, 2, 12, tzinfo=UTC)
    with factory() as session:
        assert pipeline.change_time_zone(session, "Etc/GMT-14", now=instant) is True
        session.commit()

    with factory() as session:
        assert read_settings(session).time_zone == "Etc/GMT-14"
        assert session.scalars(select(EngineRun)).first() is None


def test_committing_a_snapshot_runs_the_engine(factory, monkeypatch):
    from duckets.importers.snapshot import TEMPLATE_HEADER, parse_snapshot
    from duckets.services.standing import where_you_stand

    file, errors = parse_snapshot(f"{TEMPLATE_HEADER}\nSnapshot only,CASH,125,,,2025-01-10,,,\n")
    assert not errors
    monkeypatch.setattr(pipeline, "household_today", lambda _session: TODAY)

    with factory() as session:
        result = pipeline.commit_snapshot_now(session, file, file_label="snapshot.csv")
        session.commit()

    with factory() as session:
        standing = where_you_stand(session, TODAY)
        assert standing.net_worth == Decimal("125")
        assert session.get(ImportRun, result.import_run_id).status == "ok"
        assert session.get(EngineRun, result.engine_run_id).status == "ok"
    assert result == pipeline.SnapshotResult(
        result.import_run_id,
        result.engine_run_id,
        1,
        0,
        0,
        True,
    )


def test_a_snapshot_only_household_does_not_mark_reconciliation_unavailable(factory, monkeypatch):
    from duckets.importers.snapshot import TEMPLATE_HEADER, parse_snapshot

    file, errors = parse_snapshot(f"{TEMPLATE_HEADER}\nSnapshot only,CASH,125,,,{TODAY},,,\n")
    assert not errors
    monkeypatch.setattr(pipeline, "household_today", lambda _session: TODAY)

    with factory() as session:
        result = pipeline.commit_snapshot_now(session, file, file_label="snapshot.csv")
        run = session.get(EngineRun, result.engine_run_id)

        assert run.status == "ok"
        assert json.loads(run.summary).get("reconcile") != "unavailable"
        assert (
            session.scalar(
                select(func.count())
                .select_from(ReconciliationRow)
                .where(ReconciliationRow.engine_run_id == run.id)
            )
            == 0
        )


def test_holdings_mode_quicken_snapshots_are_not_reconciliation_eligible(factory):
    with factory() as session:
        account = Account(
            name="Stale holdings",
            account_type="BROKERAGE",
            source="manual",
            tracking_mode="holdings",
        )
        run = EngineRun(
            started_at=datetime(2025, 1, 10, tzinfo=UTC),
            as_of=TODAY,
            status="ok",
        )
        session.add_all((account, run))
        session.flush()
        session.add(
            HoldingSnapshot(
                account_id=account.id,
                date=TODAY - timedelta(days=1),
                origin="quicken",
                quantity=Decimal("1"),
            )
        )

        pipeline._reconcile_after_rerun(session, run)

        assert json.loads(run.summary or "{}").get("reconcile") != "unavailable"
        assert (
            session.scalars(
                select(ReconciliationRow).where(ReconciliationRow.engine_run_id == run.id)
            ).first()
            is None
        )


def test_remove_snapshot_removes_that_days_rows_and_reruns_the_engine(factory, monkeypatch):
    from duckets.importers.snapshot import TEMPLATE_HEADER, parse_snapshot

    file, errors = parse_snapshot(
        f"{TEMPLATE_HEADER}\n"
        f"Snapshot only,VTI,10,100,2,{TODAY.isoformat()},,,\n"
        f"Snapshot only,VTI,,,,{TODAY.isoformat()},{_DAY1.isoformat()},10,100\n"
    )
    assert not errors
    monkeypatch.setattr(pipeline, "household_today", lambda _session: TODAY)

    with factory() as session:
        committed = pipeline.commit_snapshot_now(session, file, file_label="snapshot.csv")
        account = session.scalars(select(Account).where(Account.name == "Snapshot only")).one()
        session.commit()

    with factory() as session:
        removed = pipeline.remove_snapshot_now(session, account.id, TODAY)
        assert removed == pipeline.SnapshotResult(
            None,
            removed.engine_run_id,
            0,
            0,
            1,
            True,
        )
        assert (
            session.scalar(
                select(func.count())
                .select_from(HoldingSnapshot)
                .where(
                    HoldingSnapshot.account_id == account.id,
                    HoldingSnapshot.date == TODAY,
                    HoldingSnapshot.origin == "snapshot",
                )
            )
            == 0
        )
        assert session.scalars(select(Lot).where(Lot.account_id == account.id)).first() is None
        assert session.get(EngineRun, removed.engine_run_id).import_run_id is None
        session.commit()

    assert committed.engine_run_id != removed.engine_run_id


def test_one_included_account_behind_marks_reconciliation_unavailable(
    configured, factory, household, monkeypatch
):
    from duckets.importers.snapshot import TEMPLATE_HEADER, parse_snapshot
    from duckets.services.insights import insights
    from duckets.services.standing import where_you_stand

    next_day = TODAY + timedelta(days=1)
    assert read_quicken_now(household, configured, today=TODAY).ok
    with factory() as session:
        cash = session.scalars(select(Account).where(Account.source_ref == "cash")).one()
        cash.is_included = False
        session.commit()
    file, errors = parse_snapshot(
        f"{TEMPLATE_HEADER}\nSnapshot only,CASH,125,,,{next_day.isoformat()},,,\n"
    )
    assert not errors
    monkeypatch.setattr(pipeline, "household_today", lambda _session: next_day)

    with factory() as session:
        stale = pipeline.commit_snapshot_now(session, file, file_label="stale.csv")
        stale_rows = session.scalar(
            select(func.count())
            .select_from(ReconciliationRow)
            .where(ReconciliationRow.engine_run_id == stale.engine_run_id)
        )
        assert stale_rows == 0
        stale_run = session.get(EngineRun, stale.engine_run_id)
        assert json.loads(stale_run.summary)["reconcile"] == "unavailable"
        assert "accounts" in json.loads(stale_run.summary)
        item = {
            insight.key: insight
            for insight in insights(session, next_day, where_you_stand(session, next_day))
        }["reconcile:unavailable"]
        assert (item.kind, item.severity) == ("reconciliation", "warn")
        assert item.title == "Reconciliation is unavailable until the next Quicken read."
        session.commit()

    assert read_quicken_now(household, configured, today=next_day).ok

    with factory() as session:
        matching = pipeline.commit_snapshot_now(session, file, file_label="matching.csv")
        assert (
            session.scalar(
                select(func.count())
                .select_from(ReconciliationRow)
                .where(ReconciliationRow.engine_run_id == matching.engine_run_id)
            )
            > 0
        )
        assert (
            json.loads(session.get(EngineRun, matching.engine_run_id).summary).get("reconcile")
            != "unavailable"
        )


def test_a_newer_snapshot_for_an_excluded_account_does_not_block_reconciliation(
    configured, factory, household, monkeypatch
):
    from duckets.importers.snapshot import TEMPLATE_HEADER, parse_snapshot

    assert read_quicken_now(household, configured, today=TODAY).ok
    with factory() as session:
        excluded = session.scalars(select(Account).where(Account.source_ref == "cash")).one()
        excluded.is_included = False
        for snapshot in session.scalars(
            select(HoldingSnapshot).where(
                HoldingSnapshot.account_id == excluded.id,
                HoldingSnapshot.origin == "quicken",
            )
        ):
            snapshot.date = TODAY + timedelta(days=1)
        session.commit()
    file, errors = parse_snapshot(
        f"{TEMPLATE_HEADER}\nSnapshot only,CASH,125,,,{TODAY.isoformat()},,,\n"
    )
    assert not errors
    monkeypatch.setattr(pipeline, "household_today", lambda _session: TODAY)

    with factory() as session:
        result = pipeline.commit_snapshot_now(session, file, file_label="snapshot.csv")
        run = session.get(EngineRun, result.engine_run_id)
        assert json.loads(run.summary).get("reconcile") != "unavailable"
        assert (
            session.scalar(
                select(func.count())
                .select_from(ReconciliationRow)
                .where(ReconciliationRow.engine_run_id == run.id)
            )
            > 0
        )


def test_an_account_deleted_in_quicken_does_not_block_reconciliation(
    configured, factory, household, monkeypatch
):
    from duckets.importers.snapshot import TEMPLATE_HEADER, parse_snapshot

    assert read_quicken_now(household, configured, today=TODAY).ok
    with factory() as session:
        deleted = session.scalars(select(Account).where(Account.source_ref == "cash")).one()
        for snapshot in session.scalars(
            select(HoldingSnapshot).where(
                HoldingSnapshot.account_id == deleted.id,
                HoldingSnapshot.origin == "quicken",
            )
        ):
            snapshot.date = TODAY - timedelta(days=1)
        session.commit()
    file, errors = parse_snapshot(
        f"{TEMPLATE_HEADER}\nSnapshot only,CASH,125,,,{TODAY.isoformat()},,,\n"
    )
    assert not errors
    monkeypatch.setattr(pipeline, "household_today", lambda _session: TODAY)

    with factory() as session:
        result = pipeline.commit_snapshot_now(session, file, file_label="snapshot.csv")
        run = session.get(EngineRun, result.engine_run_id)
        assert json.loads(run.summary).get("reconcile") != "unavailable"
        assert (
            session.scalar(
                select(func.count())
                .select_from(ReconciliationRow)
                .where(ReconciliationRow.engine_run_id == run.id)
            )
            > 0
        )


def test_a_failed_snapshot_engine_run_keeps_the_snapshot_and_stores_a_fixed_error(
    factory, monkeypatch
):
    from duckets.importers.snapshot import TEMPLATE_HEADER, parse_snapshot

    file, errors = parse_snapshot(f"{TEMPLATE_HEADER}\nSnapshot only,CASH,125,,,2025-01-10,,,\n")
    assert not errors
    monkeypatch.setattr(pipeline, "household_today", lambda _session: TODAY)

    def boom(_facts):
        raise EngineError("Synthetic private failure")

    monkeypatch.setattr(runner.engine, "run", boom)
    with factory() as session:
        result = pipeline.commit_snapshot_now(session, file, file_label="snapshot.csv")
        session.commit()

    assert result.recalculated is False
    with factory() as session:
        assert session.scalars(select(HoldingSnapshot.quantity)).all() == [Decimal("125")]
        assert session.get(ImportRun, result.import_run_id).status == "ok"
        failed = session.get(EngineRun, result.engine_run_id)
        assert failed.status == "failed"
        assert failed.summary == '{"error": "EngineError"}'
        assert session.scalar(select(func.count()).select_from(ReconciliationRow)) == 0


def test_read_with_unexpected_engine_error_stores_no_text(
    configured, factory, household, monkeypatch
):
    private_text = ("Purple Kestrel", "000000700020", "/synthetic/Example.quicken")

    def boom(facts):
        raise ValueError(" ".join(private_text))

    monkeypatch.setattr(runner.engine, "run", boom)

    result = read_quicken_now(household, configured, today=TODAY)

    assert result.ok is False
    for fragment in (*private_text, "0020", "Example.quicken"):
        assert fragment not in result.message
    with factory() as session:
        import_run = session.scalars(select(ImportRun)).one()
        engine_run = session.scalars(select(EngineRun)).one()
        assert import_run.id == result.import_run_id == engine_run.import_run_id
        assert import_run.status == "ok"
        assert engine_run.id == result.engine_run_id
        assert engine_run.status == "failed"
        assert engine_run.summary == '{"error": "EngineError"}'
