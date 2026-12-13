from decimal import Decimal

import pytest
from pydantic import TypeAdapter, ValidationError

from duckets.api.inputs import DecimalText


def test_decimal_text_refuses_non_finite_and_non_text():
    adapter = TypeAdapter(DecimalText)
    assert adapter.validate_python("0.5") == Decimal("0.5")
    assert adapter.validate_python("-12.30") == Decimal("-12.30")

    for value in ("NaN", "sNaN", "Infinity", "-Infinity", "abc", "", 0.5, 1, True):
        with pytest.raises(ValidationError):
            adapter.validate_python(value)
