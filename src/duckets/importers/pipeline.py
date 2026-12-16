"""One whole Quicken read, and the price refresh, behind two functions the CLI and app share.

No message, log line or stored text here may hold the bundle's path, a name, an amount or an
account number: a failure keeps only fixed texts and class names.
"""

from __future__ import annotations

import json
import logging
import tempfile
import threading
from collections import Counter
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from duckets.importers.quicken.importer import import_quicken
from duckets.importers.quicken.reader import (
    QuickenError,
    QuickenNotFound,
    open_readonly,
    read_quicken,
    snapshot_copy,
)
from duckets.importers.resolve import ExceptionAnswer
from duckets.importers.undo import undo_import
from duckets.models.portfolio import ImportChange
from duckets.models.results import EngineDiagnostic, EngineRun, ReconciliationRow
from duckets.portfolio.numbers import reconcile
from duckets.portfolio.runner import run_engine
from duckets.prices.finnhub import FinnhubProvider
from duckets.prices.registry import ProviderRegistry
from duckets.prices.service import PriceRefresh, refresh_prices
from duckets.prices.yahoo import YahooProvider
from duckets.services.transactions import answer_exception
from duckets.settings import Settings

log = logging.getLogger(__name__)

FILE_LABEL = "Quicken file"
MISSING_FILE = "Quicken file not found. Check DUCKETS_QUICKEN_PATH or --file."
READ_LOCK = threading.Lock()
EDIT_BUSY = "Duckets is busy; try again in a moment."


@dataclass(frozen=True)
class ReadResult:
    import_run_id: int | None
    engine_run_id: int | None
    differences: int
    message: str
    ok: bool


@dataclass(frozen=True)
class EditResult[T]:
    value: T
    engine_run_id: int | None


class EditBusy(Exception):
    pass


def _today(settings: Settings) -> date:
    return datetime.now(ZoneInfo(settings.timezone)).date()


def _read_bundle(bundle: Path):
    with tempfile.TemporaryDirectory() as tmp:
        copy = snapshot_copy(bundle, Path(tmp) / "copy")
        with closing(open_readonly(copy)) as connection:
            return read_quicken(connection)


def read_quicken_now(
    settings: Settings, session_factory: sessionmaker[Session], *, today: date | None = None
) -> ReadResult:
    bundle = settings.quicken_path
    if bundle is None:
        raise ValueError("quicken_path is not set")
    if not READ_LOCK.acquire(blocking=False):
        return ReadResult(None, None, 0, "A Quicken read is already running.", False)
    try:
        return _read_quicken_locked(bundle, settings, session_factory, today=today)
    finally:
        READ_LOCK.release()


def _read_quicken_locked(
    bundle: Path, settings: Settings, session_factory: sessionmaker[Session], *, today: date | None
) -> ReadResult:
    try:
        data = _read_bundle(bundle)
    except QuickenNotFound:
        return ReadResult(None, None, 0, MISSING_FILE, False)
    except QuickenError as error:
        return ReadResult(None, None, 0, str(error), False)

    today = today or _today(settings)
    read_at = datetime.now(UTC)
    with session_factory() as session:
        run = import_quicken(
            session, data, file_label=FILE_LABEL, read_at=read_at, denylist=settings.denylist
        )
        if run.status != "ok":
            error = json.loads(run.summary or "{}").get("error", "unknown")
            session.commit()
            return ReadResult(
                run.id, None, 0, f"The import failed ({error}); nothing was imported.", False
            )
        counts = f"{run.added} added, {run.changed} changed, {run.removed} removed"
        engine_run = run_engine(session, today, settings.timezone, run)
        if engine_run.status != "ok":
            # The runner stores str(error), which can carry private values; keep a fixed code.
            engine_run.summary = json.dumps({"error": "EngineError"})
            session.commit()
            return ReadResult(
                run.id, engine_run.id, 0, f"Read Quicken: {counts}; the engine run failed.", False
            )
        rows = reconcile(session, engine_run)
        differences = sum(row.status != "match" for row in rows)
        held = json.loads(run.summary or "{}").get("records", {}).get("held", 0)
        ending = f"; {held} import exceptions held." if held else "."
        result = ReadResult(
            run.id,
            engine_run.id,
            differences,
            f"Read Quicken: {counts}; {differences} differences{ending}",
            True,
        )
        session.commit()
        return result


def undo_import_now(
    settings: Settings,
    session_factory: sessionmaker[Session],
    import_run_id: int,
    *,
    today: date | None = None,
) -> ReadResult:
    if not READ_LOCK.acquire(blocking=False):
        return ReadResult(None, None, 0, "A Quicken read is already running.", False)
    try:
        as_of = today or _today(settings)
        with session_factory() as session:
            run = undo_import(session, import_run_id)
            counts = Counter(
                session.scalars(
                    select(ImportChange.action).where(ImportChange.import_run_id == run.id)
                )
            )
            removed, restored = counts["add"], counts["change"] + counts["remove"]
            message = (
                f"Undid import {run.id}: {removed} added rows removed, {restored} rows restored."
            )
            engine_run = run_engine(session, as_of, settings.timezone, run)
            if engine_run.status != "ok":
                session.rollback()
                log.warning(
                    "Undo of import %s rolled back after the engine run failed.", import_run_id
                )
                return ReadResult(
                    import_run_id,
                    None,
                    0,
                    "Undo couldn't finish: the engine run failed. Nothing changed.",
                    False,
                )
            rows = reconcile(session, engine_run)
            differences = sum(row.status != "match" for row in rows)
            result = ReadResult(run.id, engine_run.id, differences, message, True)
            session.commit()
            return result
    finally:
        READ_LOCK.release()


def lock_now[T](session_factory: sessionmaker[Session], edit: Callable[[Session], T]) -> T:
    if not READ_LOCK.acquire(blocking=False):
        raise EditBusy()
    try:
        with session_factory() as session:
            value = edit(session)
            session.commit()
            return value
    finally:
        READ_LOCK.release()


def edit_now[T](
    settings: Settings,
    session_factory: sessionmaker[Session],
    edit: Callable[[Session], T],
    *,
    today: date | None = None,
) -> EditResult[T]:
    if not READ_LOCK.acquire(blocking=False):
        raise EditBusy()
    try:
        with session_factory() as session:
            value = edit(session)
            run = run_engine(session, today or _today(settings), settings.timezone)
            if run.status == "ok":
                reconcile(session, run)
                engine_run_id = run.id
            else:
                run.summary = json.dumps({"error": "EngineError"})
                engine_run_id = None
            session.commit()
            return EditResult(value, engine_run_id)
    finally:
        READ_LOCK.release()


def answer_exception_now(
    settings: Settings,
    session_factory: sessionmaker[Session],
    source_record_id: int,
    answer: ExceptionAnswer,
    *,
    today: date | None = None,
) -> ReadResult:
    if not READ_LOCK.acquire(blocking=False):
        raise EditBusy()
    try:
        with session_factory() as session:
            run = answer_exception(session, source_record_id, answer, started_at=datetime.now(UTC))
            if run.status != "ok":
                result = ReadResult(
                    run.id, None, 0, "The import exception couldn't be answered.", False
                )
            else:
                engine_run = run_engine(session, today or _today(settings), settings.timezone, run)
                if engine_run.status == "ok":
                    differences = sum(
                        row.status != "match" for row in reconcile(session, engine_run)
                    )
                    result = ReadResult(
                        run.id, engine_run.id, differences, "Answered 1 import exception.", True
                    )
                else:
                    engine_run.summary = json.dumps({"error": "EngineError"})
                    result = ReadResult(
                        run.id,
                        engine_run.id,
                        0,
                        "Answered 1 import exception; the engine run failed.",
                        False,
                    )
            session.commit()
            return result
    finally:
        READ_LOCK.release()


def build_registry(settings: Settings) -> ProviderRegistry:
    providers: list = [YahooProvider()]
    if settings.finnhub_api_key:
        providers.append(FinnhubProvider(settings.finnhub_api_key))
    return ProviderRegistry(providers)


def refresh_prices_now(
    settings: Settings,
    session_factory: sessionmaker[Session],
    *,
    today: date | None = None,
    registry: ProviderRegistry | None = None,
) -> PriceRefresh:
    today = today or _today(settings)
    with session_factory() as session:
        if not settings.prices_enabled:
            return refresh_prices(session, None, today, enabled=False)
        result = refresh_prices(session, registry or build_registry(settings), today, enabled=True)
        session.commit()
        return result


def summary_lines(session_factory: sessionmaker[Session], result: ReadResult) -> list[str]:
    lines = [result.message]
    if result.engine_run_id is None:
        return lines
    with session_factory() as session:
        engine_run = session.get(EngineRun, result.engine_run_id)
        if engine_run is None:
            return lines
        lines.append(f"engine: {engine_run.status}")
        statuses = Counter(
            session.scalars(
                select(ReconciliationRow.status).where(
                    ReconciliationRow.engine_run_id == engine_run.id
                )
            )
        )
        lines.extend(f"{status}: {n}" for status, n in sorted(statuses.items()))
        codes = Counter(
            session.scalars(
                select(EngineDiagnostic.code).where(EngineDiagnostic.engine_run_id == engine_run.id)
            )
        )
        lines.extend(f"{code}: {n}" for code, n in sorted(codes.items()))
    return lines
