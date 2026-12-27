"""Read Quicken, refresh prices, and upload holdings snapshots."""

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Annotated

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, Response
from sqlalchemy import select
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from duckets.api import deps
from duckets.api.access import check_again, needs
from duckets.api.deps import get_household, get_session, get_settings, today
from duckets.api.encode import respond
from duckets.api.errors import error_response
from duckets.api.security_log import actor
from duckets.households.registry import OpenHousehold
from duckets.importers.pipeline import (
    FAILURE_MESSAGES,
    QuickenPathNotSet,
    commit_snapshot_now,
    failure_reason,
    read_quicken_now,
    refresh_prices_now,
)
from duckets.importers.snapshot import (
    SnapshotRefused,
    parse_snapshot_capped,
    preview_snapshot,
    template_csv,
)
from duckets.models.access import Need
from duckets.models.portfolio import ImportRun
from duckets.prices.service import price_status
from duckets.services.security_log import record_household
from duckets.settings import Settings
from duckets.text import mask_numbers

router = APIRouter()
DbSession = Annotated[Session, Depends(get_session)]
AppSettings = Annotated[Settings, Depends(get_settings)]
OpenedHousehold = Annotated[OpenHousehold, Depends(get_household)]


class _CheckedHousehold:
    """A household whose writer checks the person again before anything is done with it."""

    def __init__(
        self,
        request: Request,
        household: OpenHousehold,
        admission: deps.WriteAdmission | None = None,
    ) -> None:
        self._request = request
        self._household = household
        self._admission = admission
        self.factory = household.factory

    @contextmanager
    def writing(self, timeout: float | None = None) -> Iterator[None]:
        with self._household.writing(timeout=timeout):
            if self._admission is not None:
                self._admission.release()
            check_again(self._request)
            yield


@router.post("/imports/quicken", dependencies=[needs(Need.WRITE)])
def read_quicken(
    request: Request, household: OpenedHousehold, settings: AppSettings
) -> JSONResponse:
    def record(session: Session) -> None:
        record_household(session, actor(request), "quicken_sync_started")

    try:
        checked = _CheckedHousehold(request, household)
        result = read_quicken_now(checked, settings, record=record)
    except QuickenPathNotSet:
        return error_response(409, "no_quicken_path", "No Quicken file is set.")
    return respond(
        {
            "ok": result.ok,
            "message": mask_numbers(result.message),
            "differences": result.differences,
            "import_run_id": result.import_run_id,
            "reason": result.reason,
        }
    )


@router.post(
    "/prices/refresh",
    dependencies=[needs(Need.WRITE)],
)
def refresh_prices(
    request: Request, household: OpenedHousehold, settings: AppSettings
) -> JSONResponse:
    if not settings.prices_enabled:
        result = refresh_prices_now(household, settings, wait=deps.WRITE_WAIT_SECONDS)
    else:
        admission = deps.acquire_write_admission(request, household)
        try:
            checked = _CheckedHousehold(request, household, admission)
            result = refresh_prices_now(checked, settings, wait=deps.WRITE_WAIT_SECONDS)
        finally:
            admission.release()
    return respond(
        {
            "fetched": result.fetched,
            "failed": len(result.failed),
            "asked": result.asked,
            "skipped_disabled": result.skipped_disabled,
        }
    )


@router.get("/prices/status", dependencies=[needs(Need.READ)])
def get_price_status(session: DbSession, settings: AppSettings) -> JSONResponse:
    return respond(price_status(session, today(session), enabled=settings.prices_enabled))


def _snapshot_response(session: Session, body: bytearray, commit: bool) -> JSONResponse:
    try:
        text = body.decode("utf-8-sig")
    except UnicodeDecodeError:
        return error_response(
            422, "invalid", "Duckets can't read this file. Save it as CSV (UTF-8)."
        )
    file, errors, total = parse_snapshot_capped(text, 100)
    if errors:
        return respond(
            {
                "error": {
                    "code": "invalid_snapshot",
                    "message": "This file has mistakes. Nothing was imported.",
                    "lines": [
                        {"line": error.line, "message": mask_numbers(error.message)}
                        for error in errors
                    ],
                    "total": total,
                }
            },
            status=422,
        )
    try:
        if commit:
            result = commit_snapshot_now(session, file, file_label="Uploaded snapshot")
            session.commit()
            return respond(
                {
                    "import_run_id": result.import_run_id,
                    "added": result.added,
                    "changed": result.changed,
                    "removed": result.removed,
                    "recalculated": result.recalculated,
                }
            )
        preview = preview_snapshot(session, file)
    except SnapshotRefused as error:
        return error_response(409, "snapshot_refused", mask_numbers(str(error)))
    return respond(
        {
            "accounts": [
                {"name": mask_numbers(name), "state": state} for name, state in preview.accounts
            ],
            "added": preview.added,
            "changed": preview.changed,
            "removed": preview.removed,
        }
    )


@router.post("/imports/snapshot", dependencies=[needs(Need.WRITE)])
async def upload_snapshot(
    request: Request, session: DbSession, commit: bool = False
) -> JSONResponse:
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
    return await run_in_threadpool(_snapshot_response, session, body, commit)


@router.get("/imports", dependencies=[needs(Need.READ)])
def list_imports(session: DbSession) -> JSONResponse:
    import json

    def reject_json_constant(_value: str) -> object:
        raise ValueError("invalid JSON constant")

    def quicken_summary(run: ImportRun) -> dict[str, list[str] | int]:
        defaults: dict[str, list[str] | int] = {
            "warnings": [],
            "lots_skipped": 0,
            "lot_assignments_dropped": 0,
        }
        if run.source != "quicken" or run.status != "ok" or run.summary is None:
            return defaults
        try:
            summary = json.loads(run.summary, parse_constant=reject_json_constant)
        except (TypeError, ValueError, RecursionError):
            return defaults
        if not isinstance(summary, dict):
            return defaults

        warnings = summary.get("warnings")
        if isinstance(warnings, list):
            for warning in warnings:
                if not isinstance(warning, str):
                    continue
                try:
                    warning.encode("utf-8")
                except UnicodeEncodeError:
                    continue
                defaults["warnings"].append(warning)
        lots = summary.get("lots")
        if isinstance(lots, dict):
            skipped = lots.get("skipped")
            if type(skipped) is int and skipped >= 0:
                defaults["lots_skipped"] = skipped
        dropped = summary.get("lot_assignments_dropped")
        if type(dropped) is int and dropped >= 0:
            defaults["lot_assignments_dropped"] = dropped
        return defaults

    def failure(run: ImportRun) -> dict[str, str | None]:
        # Only a code and its fixed words: what's stored can be an error's own class name.
        reason = failure_reason(run.summary) if run.status == "failed" else None
        return {"reason": reason, "message": FAILURE_MESSAGES[reason] if reason else None}

    runs = session.scalars(select(ImportRun).order_by(ImportRun.id.desc()).limit(50))
    return respond(
        {
            "imports": [
                {
                    "id": run.id,
                    "source": run.source,
                    "started_at": run.started_at,
                    "finished_at": run.finished_at,
                    "file_label": mask_numbers(run.file_label)
                    if run.file_label is not None
                    else None,
                    "added": run.added,
                    "changed": run.changed,
                    "removed": run.removed,
                    "status": run.status,
                    **quicken_summary(run),
                    **failure(run),
                }
                for run in runs
            ]
        }
    )


@router.get("/snapshot-template", dependencies=[needs(Need.READ)])
def snapshot_template() -> Response:
    return Response(template_csv(), media_type="text/csv")
