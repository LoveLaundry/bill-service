"""Property-style tests for the shared money module (Phase 3.13).

Guards: Decimal 2dp ROUND_HALF_UP semantics, 0.1+0.2-style drift, line vs
total rounding levels, and backward-compatible float output.
"""
from decimal import Decimal

from bill_service.money import (
    bill_totals,
    dec,
    item_line_total,
    money,
    q2,
    sum_amounts,
)


def test_dec_tolerates_bad_input():
    assert dec(None) == 0
    assert dec("") == 0
    assert dec("abc") == 0
    assert dec("12.34") == Decimal("12.34")
    assert dec(12.34) == Decimal("12.34")


def test_q2_rounds_half_up_not_bankers():
    # Python round() would give 2.67 -> 2.67? No: round(2.675,2)=2.67 (float
    # repr). Decimal HALF_UP gives the invoice-correct 2.68.
    assert q2("2.675") == Decimal("2.68")
    assert q2("2.685") == Decimal("2.69")
    assert q2("0.125") == Decimal("0.13")


def test_point_one_plus_point_two_has_no_drift():
    assert sum_amounts([0.1, 0.2]) == 0.3
    assert money(0.1 + 0.2) == 0.3
    # Repeated accumulation stays exact at 2dp.
    assert sum_amounts([0.1] * 10) == 1.0
    assert sum_amounts(["0.10", "0.20", "0.30"]) == 0.6


def test_item_line_total_fixed_and_percent():
    assert item_line_total({"unit_price": 100, "quantity": 2}) == 200.0
    assert item_line_total(
        {"unit_price": 100, "quantity": 2, "discount": 50, "discount_type": "FIXED"}
    ) == 150.0
    assert item_line_total(
        {"unit_price": 100, "quantity": 1, "discount": 10, "discount_type": "PERCENT"}
    ) == 90.0
    # Discount can never exceed the line amount.
    assert item_line_total(
        {"unit_price": 10, "quantity": 1, "discount": 500, "discount_type": "FIXED"}
    ) == 0.0
    # >100% percent discount clamps at zero instead of going negative.
    assert item_line_total(
        {"unit_price": 10, "quantity": 1, "discount": 150, "discount_type": "PERCENT"}
    ) == 0.0


def test_bill_totals_matches_legacy_float_results():
    items = [
        {"unit_price": 100.0, "quantity": 2, "line_total": 200.0},
        {"unit_price": 33.33, "quantity": 3, "line_total": 99.99},
    ]
    totals = bill_totals(items, discounts=10, transport_fee=5.5, taxes=2.25)
    assert totals["total_quantity"] == 5
    assert totals["total_amount"] == 299.99
    assert totals["grand_total"] == 297.74  # 299.99 - 10 + 5.5 + 2.25


def test_bill_totals_computes_lines_when_missing():
    items = [{"unit_price": 10.005, "quantity": 2}]
    totals = bill_totals(items)
    # line = round(10.005*2, 2) = 20.01 (HALF_UP on the unrounded product)
    assert totals["total_amount"] == 20.01


def test_bill_totals_grand_total_clamps_at_zero():
    totals = bill_totals(
        [{"line_total": 50.0}], discounts=100, transport_fee=0, taxes=0
    )
    assert totals["grand_total"] == 0.0
    assert totals["total_amount"] == 50.0


def test_bill_totals_explicit_total_amount():
    totals = bill_totals(
        total_amount=123.456, discounts=0, transport_fee=0, taxes=0,
        additional_charges=1.005,
    )
    assert totals["total_amount"] == 123.46
    assert totals["grand_total"] == 124.47  # 123.46 + 1.01 (HALF_UP)
    assert totals["total_quantity"] == 0


def test_output_is_json_friendly_float():
    totals = bill_totals([{"unit_price": 0.1, "quantity": 3}])
    for key in ("total_quantity", "total_amount", "grand_total"):
        assert isinstance(totals[key], (int, float))
    assert totals["total_amount"] == 0.3
