"""One whole Quicken read, and the price refresh, behind two functions the CLI and app share.

No message, log line or stored text here may hold the bundle's path, a name, an amount or an
account number, except the household's own Quicken path setting: a failure keeps only fixed texts
and class names.
"""

from __future__ import annotations

import json
import tempfile
import threading
from collections import Counter
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session, sessionmaker

from duckets.households.errors import HouseholdBusy
from duckets.households.registry import OpenHousehold
from duckets.households.settings import (
    household_today,
    household_today_in_zone,
    read_settings,
    set_time_zone,
)
from duckets.importers.quicken.importer import (
    EXISTING_ACCOUNT_CURRENCY_MESSAGE,
    import_quicken,
)
from duckets.importers.quicken.reader import (
    QuickenError,
    QuickenNotFound,
    open_readonly,
    read_quicken,
    snapshot_copy,
)
from duckets.importers.snapshot import SnapshotFile, commit_snapshot, remove_snapshot
from duckets.models.household import Account
from duckets.models.portfolio import HoldingSnapshot, ImportRun
from duckets.models.results import EngineDiagnostic, EngineRun, ReconciliationRow
from duckets.portfolio.numbers import reconcile
from duckets.portfolio.runner import run_engine
from duckets.prices.finnhub import FinnhubProvider
from duckets.prices.registry import ProviderRegistry
from duckets.prices.service import PriceRefresh, refresh_prices
from duckets.prices.yahoo import YahooProvider
from duckets.settings import Settings

FILE_LABEL = "Quicken file"
MISSING_FILE = "Quicken file not found. Check the Quicken file setting or --file."


@dataclass(frozen=True)
class ReadResult:
    import_run_id: int | None
    engine_run_id: int | None
    differences: int
    message: str
    ok: bool


@dataclass(frozen=True)
class SnapshotResult:
    import_run_id: int | None
    engine_run_id: int
    added: int
    changed: int
    removed: int
    recalculated: bool


class QuickenPathNotSet(ValueError):
    """The household has no Quicken file configured."""


def change_time_zone(session: Session, value: str, now: datetime | None = None) -> bool:
    previous = read_settings(session).time_zone
    if value == previous:
        return True
    instant = now or datetime.now(UTC)
    previous_today = household_today_in_zone(previous, instant)
    set_time_zone(session, value)
    today = household_today(session, instant)

    latest = session.scalar(select(EngineRun).order_by(EngineRun.id.desc()).limit(1))
    if latest is None:
        return True
    if previous_today == today and latest.status != "failed":
        return True

    imported = session.scalar(
        select(ImportRun).where(ImportRun.status == "ok").order_by(ImportRun.id.desc()).limit(1)
    )
    rerun = run_engine(session, today, value, imported)
    if rerun.status == "ok":
        _reconcile_after_rerun(session, rerun)
        return True
    else:
        rerun.summary = json.dumps({"error": "EngineError"})
        return False


def _read_bundle(bundle: Path):
    with tempfile.TemporaryDirectory() as tmp:
        copy = snapshot_copy(bundle, Path(tmp) / "copy")
        with closing(open_readonly(copy)) as connection:
            return read_quicken(connection)


def commit_snapshot_now(session: Session, file: SnapshotFile, *, file_label: str) -> SnapshotResult:
    """Save a snapshot and recalculate it in the caller's transaction."""
    run = commit_snapshot(session, file, file_label=file_label)
    today = household_today(session)
    engine_run = run_engine(session, today, read_settings(session).time_zone, run)
    if engine_run.status == "ok":
        _reconcile_after_rerun(session, engine_run)
    else:
        engine_run.summary = json.dumps({"error": "EngineError"})
    return SnapshotResult(
        run.id,
        engine_run.id,
        run.added,
        run.changed,
        run.removed,
        engine_run.status == "ok",
    )


def remove_snapshot_now(session: Session, account_id: int, day: date) -> SnapshotResult:
    """Remove a snapshot day and recalculate it in the caller's transaction."""
    removed = remove_snapshot(session, account_id, day)
    today = household_today(session)
    engine_run = run_engine(session, today, read_settings(session).time_zone)
    if engine_run.status == "ok":
        _reconcile_after_rerun(session, engine_run)
    else:
        engine_run.summary = json.dumps({"error": "EngineError"})
    return SnapshotResult(
        None,
        engine_run.id,
        0,
        0,
        removed,
        engine_run.status == "ok",
    )


def _reconcile_after_rerun(session: Session, engine_run: EngineRun) -> None:
    latest_quicken_day = session.scalar(
        select(func.max(HoldingSnapshot.date))
        .join(Account, Account.id == HoldingSnapshot.account_id)
        .where(
            Account.is_included.is_(True),
            Account.tracking_mode == "transactions",
            HoldingSnapshot.origin == "quicken",
        )
    )
    if latest_quicken_day is None or latest_quicken_day >= engine_run.as_of:
        reconcile(session, engine_run)
        return

    session.execute(
        delete(ReconciliationRow).where(ReconciliationRow.engine_run_id == engine_run.id)
    )
    if latest_quicken_day > engine_run.as_of:
        return
    summary = json.loads(engine_run.summary or "{}")
    if not isinstance(summary, dict):
        raise ValueError("engine summary is not an object")
    summary["reconcile"] = "unavailable"
    engine_run.summary = json.dumps(summary)


def read_quicken_now(
    household: OpenHousehold,
    settings: Settings,
    *,
    bundle: Path | None = None,
    today: date | None = None,
    wait: float = 0,
    stop: threading.Event | None = None,
) -> ReadResult:
    try:
        with household.writing(timeout=wait):
            if stop is not None and stop.is_set():
                return ReadResult(None, None, 0, "Stopped before the read started.", False)
            with household.factory() as session:
                household_settings = read_settings(session)
            selected_bundle = bundle or household_settings.quicken_path
            if selected_bundle is None:
                raise QuickenPathNotSet("quicken_path is not set")
            return _read_quicken_locked(
                selected_bundle,
                household_settings.time_zone,
                settings,
                household.factory,
                today=today,
            )
    except HouseholdBusy:
        return ReadResult(None, None, 0, "The household is busy. Try again.", False)


def _read_quicken_locked(
    bundle: Path,
    time_zone: str,
    settings: Settings,
    session_factory: sessionmaker[Session],
    *,
    today: date | None,
) -> ReadResult:
    try:
        data = _read_bundle(bundle)
    except QuickenNotFound:
        return ReadResult(None, None, 0, MISSING_FILE, False)
    except QuickenError as error:
        return ReadResult(None, None, 0, str(error), False)

    current_today = today or household_today_in_zone(time_zone)
    read_at = datetime.now(UTC)
    with session_factory() as session:
        run = import_quicken(
            session,
            data,
            file_label=FILE_LABEL,
            read_at=read_at,
            denylist=settings.denylist,
            today=current_today,
        )
        if run.status != "ok":
            error = json.loads(run.summary or "{}").get("error", "unknown")
            session.commit()
            message = (
                error
                if error == EXISTING_ACCOUNT_CURRENCY_MESSAGE
                else f"The import failed ({error}); nothing was imported."
            )
            return ReadResult(run.id, None, 0, message, False)
        counts = f"{run.added} added, {run.changed} changed, {run.removed} removed"
        engine_run = run_engine(session, current_today, time_zone, run)
        if engine_run.status != "ok":
            # The runner stores str(error), which can carry private values; keep a fixed code.
            engine_run.summary = json.dumps({"error": "EngineError"})
            session.commit()
            return ReadResult(
                run.id, engine_run.id, 0, f"Read Quicken: {counts}; the engine run failed.", False
            )
        rows = reconcile(session, engine_run)
        differences = sum(row.status != "match" for row in rows)
        result = ReadResult(
            run.id,
            engine_run.id,
            differences,
            f"Read Quicken: {counts}; {differences} differences.",
            True,
        )
        session.commit()
        return result


def build_registry(finnhub_api_key: str | None) -> ProviderRegistry:
    providers: list = [YahooProvider()]
    if finnhub_api_key:
        providers.append(FinnhubProvider(finnhub_api_key))
    return ProviderRegistry(providers)


def refresh_prices_now(
    household: OpenHousehold,
    settings: Settings,
    *,
    today: date | None = None,
    registry: ProviderRegistry | None = None,
    wait: float | None = None,
    stop: threading.Event | None = None,
) -> PriceRefresh:
    if not settings.prices_enabled:
        with household.factory() as session:
            return refresh_prices(
                session,
                None,
                today or date.today(),
                enabled=False,
            )
    with household.writing(timeout=wait):
        with household.factory() as session:
            household_settings = read_settings(session)
            current_today = today or household_today(session)
            if stop is not None and stop.is_set():
                return refresh_prices(session, None, current_today, enabled=False)
        with household.factory() as session:
            result = refresh_prices(
                session,
                registry or build_registry(household_settings.finnhub_api_key),
                current_today,
                enabled=True,
            )
            session.commit()
            return result


def summary_lines(household: OpenHousehold, result: ReadResult) -> list[str]:
    def reject_json_constant(_value: str) -> object:
        raise ValueError("invalid JSON constant")

    lines = [result.message]
    if result.import_run_id is None and result.engine_run_id is None:
        return lines
    with household.factory() as session:
        if result.engine_run_id is not None:
            engine_run = session.get(EngineRun, result.engine_run_id)
            if engine_run is not None:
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
                        select(EngineDiagnostic.code).where(
                            EngineDiagnostic.engine_run_id == engine_run.id
                        )
                    )
                )
                lines.extend(f"{code}: {n}" for code, n in sorted(codes.items()))

        if result.import_run_id is not None:
            import_run = session.get(ImportRun, result.import_run_id)
            if (
                import_run is not None
                and import_run.source == "quicken"
                and import_run.status == "ok"
                and import_run.summary is not None
            ):
                try:
                    summary = json.loads(import_run.summary, parse_constant=reject_json_constant)
                except (TypeError, ValueError, RecursionError):
                    summary = None
                if isinstance(summary, dict):
                    warnings = summary.get("warnings")
                    if isinstance(warnings, list):
                        for warning in warnings:
                            if not isinstance(warning, str):
                                continue
                            try:
                                warning.encode("utf-8")
                            except UnicodeEncodeError:
                                continue
                            lines.append(f"warning: {warning}")
                    lots = summary.get("lots")
                    skipped = lots.get("skipped") if isinstance(lots, dict) else None
                    if type(skipped) is int and skipped > 0:
                        lines.append(f"lots skipped: {skipped}")
                    dropped = summary.get("lot_assignments_dropped")
                    if type(dropped) is int and dropped > 0:
                        lines.append(f"lot assignments dropped: {dropped}")
    return lines
