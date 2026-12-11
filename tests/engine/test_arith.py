"""arith: Python Decimal made to behave like rust_decimal where the engine can tell."""

from decimal import Decimal as D

from duckets.engine import arith


def test_results_keep_at_most_28_decimal_places():
    # rust_decimal's scale stops at 28: a third of 1e-28 is zero, not 3.3e-29 (EDGE-POS-05).
    assert arith.div(D("1e-28"), D(3)) == 0
    assert arith.div(D(1), D(3)) == D("0.3333333333333333333333333333")
    assert arith.mul(D("1e-20"), D("1.5e-8")) == D("2E-28")
    assert arith.mul(D("1e-20"), D("2.5e-9")) == D("0E-28")  # 2.5e-29: half to even


def test_out_of_range_is_none():
    assert arith.mul(D("1e20"), D(2)) is None
    assert arith.div(D(1), D(0)) is None
