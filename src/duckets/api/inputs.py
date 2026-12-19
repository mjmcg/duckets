"""Request input types shared by write routes."""

from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Annotated

from pydantic import BeforeValidator


def _decimal_text(value: object) -> Decimal:
    if not isinstance(value, str):
        raise ValueError("A decimal must be sent as a string.")
    try:
        decimal = Decimal(value)
    except InvalidOperation as error:
        raise ValueError("A decimal string is required.") from error
    if not decimal.is_finite():
        raise ValueError("A decimal must be finite.")
    return decimal


DecimalText = Annotated[Decimal, BeforeValidator(_decimal_text, json_schema_input_type=str)]


def _date_text(value: object) -> date:
    if not isinstance(value, str) or len(value) != 10:
        raise ValueError("A date must be sent as an ISO date string.")
    return date.fromisoformat(value)


DateText = Annotated[date, BeforeValidator(_date_text, json_schema_input_type=str)]
