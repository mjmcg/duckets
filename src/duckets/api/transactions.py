"""Editable register transactions and import exceptions."""

from collections.abc import Callable
from dataclasses import replace
from typing import Annotated

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, ValidationError
from sqlalchemy.orm import Session

from duckets.api.deps import get_session, get_settings
from duckets.api.encode import respond
from duckets.api.errors import error_response
from duckets.api.inputs import DateText, DecimalText
from duckets.importers.pipeline import EDIT_BUSY, EditBusy, answer_exception_now, edit_now
from duckets.importers.resolve import ExceptionAnswer
from duckets.models.portfolio import ACTIVITY_TYPES
from duckets.services.transactions import (
    EDITABLE_FIELDS,
    AccountNotFound,
    ExceptionNotFound,
    ExceptionNotOpen,
    InvalidReference,
    InvalidValue,
    NoSourceRecord,
    TransactionNotFound,
    TransactionRow,
    UnknownField,
    clear_ignored,
    delete_transaction,
    list_exceptions,
    revert_transaction,
    update_transaction,
)
from duckets.settings import Settings
from duckets.text import mask_numbers

router = APIRouter()
DbSession = Annotated[Session, Depends(get_session)]
AppSettings = Annotated[Settings, Depends(get_settings)]


class _LineEdit(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    category_id: int | None
    amount: DecimalText | None
    is_transfer: bool


class _Edit(BaseModel):
    model_config = ConfigDict(strict=True)

    date: DateText | None = None
    activity_type: str | None = None
    subtype: str | None = None
    amount: DecimalText | None = None
    fee: DecimalText | None = None
    payee: str | None = None
    memo: str | None = None
    quantity: DecimalText | None = None
    unit_price: DecimalText | None = None
    acquired: DateText | None = None
    security_id: int | None = None
    lines: list[_LineEdit] | None = None
    tags: list[int] | None = None


class _Answer(BaseModel):
    model_config = ConfigDict(extra="forbid")

    answer: ExceptionAnswer


def _mask(value: str | None) -> str | None:
    return mask_numbers(value) if value is not None else None


def _edit_response(
    request: Request,
    settings: Settings,
    edit: Callable[[Session], TransactionRow | None],
    *,
    reverting: bool = False,
) -> JSONResponse:
    try:
        result = edit_now(settings, request.app.state.session_factory, edit)
    except EditBusy:
        return error_response(409, "import_running", EDIT_BUSY)
    except TransactionNotFound:
        return error_response(404, "not_found", "Transaction not found.")
    except UnknownField as error:
        return error_response(422, "unknown_field", f"Unknown field: {mask_numbers(error.name)}.")
    except InvalidValue as error:
        return error_response(422, "invalid", f"{error.field} is outside the supported range.")
    except InvalidReference:
        if reverting:
            return error_response(409, "source_reference_missing", "A source reference is missing.")
        return error_response(422, "invalid_reference", "A transaction reference was not found.")
    except NoSourceRecord:
        return error_response(409, "no_source_record", "This transaction has no source record.")
    if result.value is None:
        return respond({"engine_run_id": result.engine_run_id})
    row = result.value
    return respond(
        {
            "transaction": replace(
                row,
                payee=_mask(row.payee),
                memo=_mask(row.memo),
                source=_mask(row.source),
                tags=tuple(mask_numbers(name) for name in row.tags),
            ),
            "engine_run_id": result.engine_run_id,
        }
    )


@router.patch("/transactions/{activity_id}")
def patch(
    activity_id: int, body: dict[str, object], request: Request, settings: AppSettings
) -> JSONResponse:
    try:
        changes = _Edit.model_validate(body).model_dump(exclude_unset=True)
    except ValidationError:
        return error_response(422, "invalid", "Invalid transaction fields.")
    if any(name in changes and changes[name] is None for name in ("date", "lines", "tags")) or (
        "activity_type" in changes and changes["activity_type"] not in ACTIVITY_TYPES
    ):
        return error_response(422, "invalid", "Invalid transaction fields.")
    changes.update({name: value for name, value in body.items() if name not in EDITABLE_FIELDS})
    return _edit_response(
        request, settings, lambda session: update_transaction(session, activity_id, changes)
    )


@router.post("/transactions/{activity_id}/revert")
def revert(activity_id: int, request: Request, settings: AppSettings) -> JSONResponse:
    return _edit_response(
        request, settings, lambda session: revert_transaction(session, activity_id), reverting=True
    )


@router.delete("/transactions/{activity_id}")
def delete(activity_id: int, request: Request, settings: AppSettings) -> JSONResponse:
    return _edit_response(
        request, settings, lambda session: delete_transaction(session, activity_id)
    )


@router.get("/import-exceptions")
def exceptions(session: DbSession) -> JSONResponse:
    return respond(
        [
            replace(row, source=mask_numbers(row.source), payee=_mask(row.payee))
            for row in list_exceptions(session)
        ]
    )


@router.post("/import-exceptions/{source_record_id}")
def answer(
    source_record_id: int, body: _Answer, request: Request, settings: AppSettings
) -> JSONResponse:
    try:
        result = answer_exception_now(
            settings, request.app.state.session_factory, source_record_id, body.answer
        )
    except EditBusy:
        return error_response(409, "import_running", EDIT_BUSY)
    except ExceptionNotFound:
        return error_response(404, "not_found", "Import exception not found.")
    except ExceptionNotOpen:
        return error_response(409, "exception_not_open", "This import exception is not open.")
    return respond(
        {
            "ok": result.ok,
            "message": mask_numbers(result.message),
            "import_run_id": result.import_run_id,
            "engine_run_id": result.engine_run_id,
        }
    )


@router.post("/accounts/{account_id}/ignored/clear")
def clear(account_id: int, request: Request, settings: AppSettings) -> JSONResponse:
    try:
        result = edit_now(
            settings,
            request.app.state.session_factory,
            lambda session: clear_ignored(session, account_id),
        )
    except EditBusy:
        return error_response(409, "import_running", EDIT_BUSY)
    except AccountNotFound:
        return error_response(404, "not_found", "Account not found.")
    return respond({"cleared": result.value})
