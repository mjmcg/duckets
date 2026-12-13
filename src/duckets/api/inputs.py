"""Request input types shared by write routes."""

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
