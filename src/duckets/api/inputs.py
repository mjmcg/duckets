"""Request input types shared by write routes."""

import re
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Annotated

from pydantic import BeforeValidator
from pydantic_core import PydanticCustomError

_NUMBER_TEXT = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)")
_EXPONENT_TEXT = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)[eE][+-]?[0-9]+")


def _invalid_number() -> PydanticCustomError:
    return PydanticCustomError("invalid_number", "A valid number is required.")


def _decimal_text(value: object) -> Decimal:
    if not isinstance(value, str):
        raise ValueError("A decimal must be sent as a string.")
    if not value or value[0].isspace() or value[-1].isspace():
        raise _invalid_number()
    encoded_length = len(value) + int(value.startswith((".", "-.")))
    if encoded_length > 40:
        raise _invalid_number()
    if _NUMBER_TEXT.fullmatch(value) is None:
        if _EXPONENT_TEXT.fullmatch(value) is not None:
            raise _invalid_number()
        try:
            Decimal(value)
        except InvalidOperation as error:
            raise ValueError("A decimal string is required.") from error
        raise _invalid_number()
    try:
        decimal = Decimal(value)
    except InvalidOperation as error:
        raise ValueError("A decimal string is required.") from error
    if not decimal.is_finite():
        raise _invalid_number()
    if not -30 <= decimal.adjusted() <= 30:
        raise _invalid_number()
    digits = decimal.as_tuple().digits
    significant_digits = len(digits)
    while significant_digits > 1 and digits[significant_digits - 1] == 0:
        significant_digits -= 1
    if significant_digits > 28:
        raise _invalid_number()
    return decimal


DecimalText = Annotated[Decimal, BeforeValidator(_decimal_text, json_schema_input_type=str)]


def _date_text(value: object) -> date:
    if not isinstance(value, str) or len(value) != 10:
        raise ValueError("A date must be sent as an ISO date string.")
    return date.fromisoformat(value)


DateText = Annotated[date, BeforeValidator(_date_text, json_schema_input_type=str)]
