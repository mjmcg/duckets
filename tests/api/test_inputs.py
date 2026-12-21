from datetime import date
from decimal import Decimal

import pytest
from pydantic import TypeAdapter, ValidationError

from duckets.api import inputs
from duckets.api.inputs import DecimalText


def test_decimal_text_refuses_non_finite_and_non_text():
    adapter = TypeAdapter(DecimalText)
    assert adapter.validate_python("0.5") == Decimal("0.5")
    assert adapter.validate_python("-12.30") == Decimal("-12.30")

    for value in ("NaN", "sNaN", "Infinity", "-Infinity", "abc", "", 0.5, 1, True):
        with pytest.raises(ValidationError):
            adapter.validate_python(value)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (".5", Decimal("0.5")),
        ("1.", Decimal("1")),
    ],
)
def test_short_decimal_forms_are_accepted(value, expected):
    assert TypeAdapter(DecimalText).validate_python(value) == expected


@pytest.mark.parametrize("value", ["NaN", "Infinity", "-Infinity", "1e3", "1E+3", "1e0"])
def test_decimal_text_reports_invalid_number_for_nonfinite_and_exponent(value):
    with pytest.raises(ValidationError) as error:
        TypeAdapter(DecimalText).validate_python(value)
    assert error.value.errors()[0]["type"] == "invalid_number"


@pytest.mark.parametrize("value", ["1e-1000000000", "1e31"])
def test_huge_exponent_refused(value):
    with pytest.raises(ValidationError, match="valid number"):
        TypeAdapter(DecimalText).validate_python(value)


def test_long_decimal_refused():
    with pytest.raises(ValidationError, match="valid number"):
        TypeAdapter(DecimalText).validate_python("1" * 41)


@pytest.mark.parametrize("value", ["1_000", " 1", "1 ", "١"])
def test_decimal_text_requires_plain_ascii_number(value):
    with pytest.raises(ValidationError, match="valid number"):
        TypeAdapter(DecimalText).validate_python(value)


@pytest.mark.parametrize("value", [" abc ", " ", "", "\u00a01", "1 ", "1\u00a0"])
def test_padded_or_empty_decimal_is_invalid_number_without_parsing(value, monkeypatch):
    def unexpected_parse(*_args):
        pytest.fail("Padded or empty number reached Decimal")

    monkeypatch.setattr(inputs, "Decimal", unexpected_parse)
    with pytest.raises(ValidationError) as error:
        TypeAdapter(DecimalText).validate_python(value)
    assert error.value.errors()[0]["type"] == "invalid_number"


@pytest.mark.parametrize(("prefix", "zeros"), [(".", 10), ("-.", 9)])
def test_leading_dot_length_counts_the_encoded_zero(prefix, zeros):
    adapter = TypeAdapter(DecimalText)
    longest = prefix + "0" * zeros + "1" * 28
    encoded = format(adapter.validate_python(longest), "f")

    assert len(longest) == 39
    assert len(encoded) == 40
    assert adapter.validate_python(encoded) == Decimal(encoded)
    too_long = prefix + "0" * (zeros + 1) + "1" * 28
    assert len(too_long) == 40
    with pytest.raises(ValidationError) as error:
        adapter.validate_python(too_long)
    assert error.value.errors()[0]["type"] == "invalid_number"


def test_duckets_caller_hides_c_backed_value_error(api_app, api_client):
    namespace = {"__name__": "duckets.test_probe", "date": date}
    exec(
        "def invalid():\n    return date.fromisoformat('nope')",
        namespace,
    )
    api_app.add_api_route("/api/test/c-value-error", namespace["invalid"])

    response = api_client.get("/api/test/c-value-error")

    assert response.status_code == 422
    assert response.json() == {"error": {"code": "invalid", "message": "The request isn't valid."}}


def test_decimal_text_caps_significant_digits_but_not_trailing_zeros():
    adapter = TypeAdapter(DecimalText)
    assert adapter.validate_python("1234567890123456789012345678.000") == Decimal(
        "1234567890123456789012345678"
    )
    with pytest.raises(ValidationError, match="valid number"):
        adapter.validate_python("12345678901234567890123456789")
