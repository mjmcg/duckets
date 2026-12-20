"""Encode API values without rounding monetary amounts."""

from dataclasses import fields, is_dataclass
from datetime import date, datetime
from decimal import Decimal

from fastapi.responses import JSONResponse


def _encode(value: object) -> object:
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if is_dataclass(value) and not isinstance(value, type):
        return {field.name: _encode(getattr(value, field.name)) for field in fields(value)}
    if isinstance(value, dict):
        return {_encode(key): _encode(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_encode(item) for item in value]
    raise TypeError(f"Unsupported API value type: {type(value).__name__}")


def respond(obj: object, status: int = 200) -> JSONResponse:
    return JSONResponse(_encode(obj), status_code=status)
