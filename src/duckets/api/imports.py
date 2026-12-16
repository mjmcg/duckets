"""Read Quicken, manage imports, refresh prices, and upload holdings snapshots."""

import json
from typing import Annotated

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, Response
from sqlalchemy import select
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from duckets.api.deps import get_session, get_settings, today
from duckets.api.encode import respond
from duckets.api.errors import error_response
from duckets.importers.pipeline import read_quicken_now, refresh_prices_now, undo_import_now
from duckets.importers.snapshot import (
    SnapshotRefused,
    commit_snapshot,
    parse_snapshot,
    preview_snapshot,
    template_csv,
)
from duckets.importers.undo import (
    ImportNotFound,
    NotUndoable,
    UndoBlocked,
    UndoConflicts,
    UndoFailed,
    can_undo,
    edited_lost,
)
from duckets.models.portfolio import ImportRun
from duckets.prices.service import price_status
from duckets.services.accounts import _sqlite_id
from duckets.settings import Settings
from duckets.text import mask_numbers

router = APIRouter()
DbSession = Annotated[Session, Depends(get_session)]
AppSettings = Annotated[Settings, Depends(get_settings)]
_SNAPSHOT_LIMIT = 1_048_576


@router.post("/imports/quicken")
def read_quicken(request: Request, settings: AppSettings) -> JSONResponse:
    if settings.quicken_path is None:
        return error_response(409, "no_quicken_path", "No Quicken file is set.")
    result = read_quicken_now(settings, request.app.state.session_factory)
    return respond(
        {
            "ok": result.ok,
            "message": mask_numbers(result.message),
            "differences": result.differences,
            "import_run_id": result.import_run_id,
        }
    )


@router.post("/prices/refresh")
def refresh_prices(request: Request, settings: AppSettings) -> JSONResponse:
    result = refresh_prices_now(settings, request.app.state.session_factory)
    return respond(
        {
            "fetched": result.fetched,
            "failed": len(result.failed),
            "skipped_disabled": result.skipped_disabled,
        }
    )


@router.get("/prices/status")
def get_price_status(session: DbSession, settings: AppSettings) -> JSONResponse:
    return respond(price_status(session, today(settings), enabled=settings.prices_enabled))


def _snapshot_response(session: Session, body: bytearray, commit: bool) -> JSONResponse:
    try:
        text = body.decode("utf-8-sig")
    except UnicodeDecodeError:
        return error_response(422, "invalid", "The file isn't UTF-8 text.")
    file, errors = parse_snapshot(text)
    if errors:
        return respond(
            {
                "error": {
                    "code": "invalid_snapshot",
                    "message": "The snapshot has problems.",
                    "lines": [
                        {"line": error.line, "message": mask_numbers(error.message)}
                        for error in errors
                    ],
                }
            },
            status=422,
        )
    try:
        if commit:
            run = commit_snapshot(session, file, file_label="Uploaded snapshot")
            session.commit()
            return respond({"import_run_id": run.id, "added": run.added, "changed": run.changed})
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
        }
    )


@router.post("/imports/snapshot")
async def upload_snapshot(
    request: Request, session: DbSession, commit: bool = False
) -> JSONResponse:
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > _SNAPSHOT_LIMIT:
            return error_response(413, "too_large", "The file is larger than 1 MB.")
        body.extend(chunk)
    return await run_in_threadpool(_snapshot_response, session, body, commit)


def _import_fields(run: ImportRun) -> dict:
    return {
        "id": run.id,
        "source": run.source,
        "started_at": run.started_at,
        "finished_at": run.finished_at,
        "file_label": mask_numbers(run.file_label) if run.file_label is not None else None,
        "added": run.added,
        "changed": run.changed,
        "removed": run.removed,
        "status": run.status,
    }


@router.get("/imports")
def list_imports(session: DbSession) -> JSONResponse:
    runs = session.scalars(select(ImportRun).order_by(ImportRun.id.desc()).limit(50))
    return respond({"imports": [_import_fields(run) for run in runs]})


@router.get("/imports/{import_run_id}")
def get_import(import_run_id: int, session: DbSession) -> JSONResponse:
    run = session.get(ImportRun, import_run_id) if _sqlite_id(import_run_id) else None
    if run is None:
        return error_response(404, "not_found", "Import not found.")
    undoable = can_undo(session, run)
    return respond(
        {
            **_import_fields(run),
            "summary": json.loads(run.summary) if run.summary is not None else None,
            "undoable": undoable,
            "edited_lost": edited_lost(session, run) if undoable else 0,
        }
    )


@router.post("/imports/{import_run_id}/undo")
def undo_import(import_run_id: int, request: Request, settings: AppSettings) -> JSONResponse:
    if not _sqlite_id(import_run_id):
        return error_response(404, "not_found", "Import not found.")
    try:
        result = undo_import_now(settings, request.app.state.session_factory, import_run_id)
    except ImportNotFound:
        return error_response(404, "not_found", "Import not found.")
    except NotUndoable:
        return error_response(409, "not_undoable", "This import can't be undone.")
    except UndoConflicts:
        return error_response(
            409,
            "undo_conflicts",
            "Records changed since this import, so it can't be undone.",
        )
    except UndoFailed:
        return error_response(500, "undo_failed", "The undo failed; nothing was changed.")
    except UndoBlocked as error:
        response = error_response(
            409,
            "undo_blocked",
            f"Import {error.later_run_id} changed the same records; undo it first.",
        )
        body = json.loads(response.body)
        body["error"]["later_run_id"] = error.later_run_id
        return respond(body, status=response.status_code)
    if result.import_run_id is None:
        return error_response(409, "import_running", result.message)
    return respond(
        {
            "ok": result.ok,
            "message": mask_numbers(result.message),
            "engine_run_id": result.engine_run_id,
            "import_run_id": result.import_run_id,
        }
    )


@router.get("/snapshot-template")
def snapshot_template() -> Response:
    return Response(template_csv(), media_type="text/csv")
