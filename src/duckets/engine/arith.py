# Ported from Wealthfolio (https://github.com/afadil/wealthfolio),
# crates/portfolio-engine/src/arith.rs, model/scalar.rs and the constants of project.rs at commit
# b756a98, AGPL-3.0. Copyright the Wealthfolio contributors. Modified for Duckets: Python Decimal.
"""Bounded decimal arithmetic and the engine's numeric thresholds."""

from __future__ import annotations

from decimal import ROUND_HALF_EVEN, Context, Decimal

# Python's context keeps 28 significant digits; rust_decimal instead caps scale at 28 places.
CONTEXT = Context(prec=28, rounding=ROUND_HALF_EVEN)
ZERO = Decimal(0)
ONE = Decimal(1)
STORED_PRECISION = 8
MAX_MAGNITUDE = Decimal("100000000000000000000")
MIN_RATE = Decimal("0.00000000000000000001")
# A remaining quantity below this is dust: the lot closes.
QUANTITY_THRESHOLD = Decimal("0.00000001")
# Unit costs compare at this many significant digits (HIFO ordering, WAC pooling).
UNIT_COST_DIGITS = 15


def is_significant(quantity: Decimal) -> bool:
    return abs(quantity) >= QUANTITY_THRESHOLD


# rust_decimal keeps at most 28 decimal places: anything finer rounds away (half to even).
MAX_SCALE = Decimal("1e-28")


def bounded(value: Decimal) -> Decimal | None:
    """`value` in rust_decimal's shape (at most 28 places), or None outside the kernel range."""
    if abs(value) > MAX_MAGNITUDE:
        return None
    if value.as_tuple().exponent < -28:
        return value.quantize(MAX_SCALE, rounding=ROUND_HALF_EVEN)
    return value


def mul(left: Decimal, right: Decimal) -> Decimal | None:
    return bounded(CONTEXT.multiply(left, right))


def div(numerator: Decimal, denominator: Decimal) -> Decimal | None:
    if denominator.is_zero():
        return None
    return bounded(CONTEXT.divide(numerator, denominator))


def product(factors) -> Decimal | None:
    total: Decimal | None = ONE
    for factor in factors:
        total = mul(total, factor)
        if total is None:
            return None
    return total


def proportional(amount: Decimal, part: Decimal, total: Decimal) -> Decimal | None:
    """amount × part / total, dividing first when the product would be out of range."""
    if part == total:
        return amount
    scaled = mul(amount, part)
    if scaled is not None:
        result = div(scaled, total)
        if result is not None:
            return result
    share = div(amount, total)
    return None if share is None else mul(share, part)


def round_sf(value: Decimal, digits: int) -> Decimal:
    """Round to `digits` significant digits, half to even (rust_decimal round_sf)."""
    if value.is_zero():
        return value
    exponent = value.adjusted() - digits + 1
    return value.quantize(Decimal(1).scaleb(exponent), rounding=ROUND_HALF_EVEN)
