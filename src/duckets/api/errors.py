"""Error responses shared by the API and request middleware."""

import dis
import logging
from collections.abc import Mapping

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, PlainTextResponse
from starlette.exceptions import HTTPException

from duckets.api.access import DirectoryUnavailable
from duckets.backups.full import BackupFailed
from duckets.households.errors import (
    HouseholdBusy,
    HouseholdNameTaken,
    HouseholdUnavailable,
    MaintenanceBusy,
    UnknownHousehold,
)
from duckets.households.store import HouseholdListError
from duckets.text import mask_numbers

logger = logging.getLogger("duckets")

_BACKUP_FAILED = {
    "folder_missing": "The backup folder isn't there.",
    "folder_empty": "The backup folder is suddenly empty.",
    "folder_unusable": "The backup folder can't be used.",
    "no_space": "There isn't enough space for the backup.",
}


def _raised_directly_in_duckets(error: BaseException) -> bool:
    traceback = error.__traceback__
    if traceback is None:
        return False
    while traceback.tb_next is not None:
        traceback = traceback.tb_next
    module = traceback.tb_frame.f_globals.get("__name__", "")
    if not isinstance(module, str) or not module.startswith("duckets."):
        return False
    # CPython's RAISE_VARARGS distinguishes a direct raise from a failing library call.
    instruction = next(
        (
            instruction
            for instruction in dis.get_instructions(traceback.tb_frame.f_code)
            if instruction.offset == traceback.tb_lasti
        ),
        None,
    )
    return instruction is not None and instruction.opname == "RAISE_VARARGS"


def error_response(
    status: int,
    code: str,
    message: str,
    *,
    headers: Mapping[str, str] | None = None,
    details: Mapping[str, object] | None = None,
) -> JSONResponse:
    return JSONResponse(
        {"error": {"code": code, "message": message, **(details or {})}},
        status_code=status,
        headers=headers,
    )


def unexpected_error_response(error: Exception) -> PlainTextResponse:
    logger.error("Unexpected error: %s", type(error).__name__)
    return PlainTextResponse("Internal Server Error", status_code=500)


def install(app: FastAPI) -> None:
    @app.exception_handler(HTTPException)
    async def http_error(_request: Request, error: HTTPException) -> JSONResponse:
        status = error.status_code
        code = "not_found" if status == 404 else f"http_{status}"
        return error_response(status, code, mask_numbers(str(error.detail)), headers=error.headers)

    @app.exception_handler(RequestValidationError)
    async def validation_error(_request: Request, error: RequestValidationError) -> JSONResponse:
        for detail in error.errors():
            if detail["type"] != "invalid_number":
                continue
            field = next(
                (str(part) for part in reversed(detail["loc"]) if isinstance(part, str)),
                None,
            )
            response = {"code": "invalid_number", "message": "The request isn't valid."}
            if field is not None:
                response["field"] = field
            return JSONResponse({"error": response}, status_code=422)
        return error_response(422, "invalid", "The request isn't valid.")

    @app.exception_handler(ValueError)
    async def value_error(_request: Request, error: ValueError) -> JSONResponse:
        if _raised_directly_in_duckets(error):
            return error_response(422, "invalid", mask_numbers(str(error)))
        logger.warning("Rejected input: %s", type(error).__name__)
        return error_response(422, "invalid", "The request isn't valid.")

    @app.exception_handler(UnknownHousehold)
    async def unknown_household(_request: Request, _error: UnknownHousehold) -> JSONResponse:
        return error_response(404, "unknown_household", "No such household.")

    @app.exception_handler(HouseholdUnavailable)
    @app.exception_handler(HouseholdListError)
    async def household_unavailable(
        _request: Request, _error: HouseholdUnavailable | HouseholdListError
    ) -> JSONResponse:
        return error_response(503, "household_unavailable", "This household can't be opened.")

    @app.exception_handler(HouseholdBusy)
    async def household_busy(_request: Request, _error: HouseholdBusy) -> JSONResponse:
        return error_response(503, "household_busy", "The household is busy. Try again.")

    @app.exception_handler(MaintenanceBusy)
    async def maintenance_busy(_request: Request, _error: MaintenanceBusy) -> JSONResponse:
        return error_response(
            503, "maintenance_busy", "Another backup or restore is under way. Try again."
        )

    @app.exception_handler(BackupFailed)
    async def backup_failed(_request: Request, error: BackupFailed) -> JSONResponse:
        message = _BACKUP_FAILED.get(error.code, "The backup couldn't be made.")
        return error_response(409, error.code, message)

    @app.exception_handler(DirectoryUnavailable)
    async def directory_unavailable(_request: Request, error: DirectoryUnavailable) -> JSONResponse:
        cause = error.__cause__
        logger.warning(
            "Directory unavailable: %s",
            type(cause).__name__ if cause is not None else "Exception",
        )
        return error_response(503, "busy_try_again", "Duckets is busy. Try again.")

    @app.exception_handler(HouseholdNameTaken)
    async def household_name_taken(_request: Request, error: HouseholdNameTaken) -> JSONResponse:
        return error_response(409, "household_name_taken", str(error))

    @app.exception_handler(Exception)
    async def unexpected_error(_request: Request, error: Exception) -> PlainTextResponse:
        return unexpected_error_response(error)
