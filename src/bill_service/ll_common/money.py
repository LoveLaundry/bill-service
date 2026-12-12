"""Decimal money helpers — single rounding rule for the whole service.

All monetary arithmetic goes through :class:`Decimal` quantized to 2 dp with
``ROUND_HALF_UP``. Public helpers return ``float`` so stored documents and API
JSON stay backward-compatible (JSON has no Decimal type).

Line totals round at the line; document totals round once at the total —
mixing the two is how 0.1 + 0.2 invoices drift a cent.
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any, Iterable, Mapping

CENT = Decimal("0.01")
ZERO = Decimal("0")


def dec(value: Any) -> Decimal:
    """Tolerant conversion to Decimal; invalid/None input becomes 0."""
    if value is None or value == "":
        return ZERO
    if isinstance(value, Decimal):
        return value
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return ZERO


def q2(value: Any) -> Decimal:
    """Quantize to 2 dp, ROUND_HALF_UP."""
    return dec(value).quantize(CENT, rounding=ROUND_HALF_UP)


def money(value: Any) -> float:
    """2 dp float for storage/JSON output."""
    return float(q2(value))


def item_line_total(item: Mapping[str, Any]) -> float:
    """Line total for one bill item (2 dp).

    Honors ``discount``/``discount_type`` (FIXED amount or PERCENT) exactly
    like the previous float implementation, then clamps at zero so a
    percent discount above 100 can never produce a negative line.
    """
    raw = dec(item.get("unit_price")) * dec(item.get("quantity"))
    discount = dec(item.get("discount") or 0)
    if discount > 0:
        if str(item.get("discount_type") or "FIXED").upper() == "PERCENT":
            discount_amt = q2(raw * discount / Decimal(100))
        else:
            discount_amt = min(discount, raw)
        raw = raw - discount_amt
    if raw < 0:
        raw = ZERO
    return float(q2(raw))


def sum_amounts(values: Iterable[Any]) -> float:
    """Sum monetary values with a single 2 dp rounding at the end."""
    total = sum((dec(v) for v in values), ZERO)
    return float(q2(total))


def add(*values: Any) -> float:
    """Decimal addition, single 2 dp rounding (replaces ``round(a + b, 2)``)."""
    return float(q2(sum((dec(v) for v in values), ZERO)))


def sub(a: Any, b: Any) -> float:
    """Decimal subtraction, single 2 dp rounding."""
    return float(q2(dec(a) - dec(b)))


def mul2(a: Any, b: Any) -> float:
    """Decimal multiplication, single 2 dp rounding (replaces ``round(a*b,2)``)."""
    return float(q2(dec(a) * dec(b)))


def bill_totals(
    items: Iterable[Mapping[str, Any]] | None = None,
    *,
    discounts: Any = 0,
    transport_fee: Any = 0,
    taxes: Any = 0,
    additional_charges: Any = 0,
    total_amount: Any = None,
) -> dict[str, Any]:
    """THE bill-totals function — used by create, update, monthly and shop bills.

    ``items`` may carry ``line_total`` (already-rounded stored lines) or raw
    ``unit_price``/``quantity``/``discount`` fields. When ``total_amount`` is
    given it is used verbatim (already a document-level figure); otherwise it
    is summed from the items.

    Returns ``{"total_quantity", "total_amount", "grand_total"}`` as floats.
    ``grand_total`` is clamped at zero, matching invoice semantics.
    """
    item_list = list(items or [])
    qty = sum((dec(i.get("quantity")) for i in item_list), ZERO)
    total_quantity = (
        int(qty) if qty == qty.to_integral_value() else float(qty)
    )

    if total_amount is None:
        amounts = []
        for item in item_list:
            lt = item.get("line_total")
            amounts.append(lt if lt is not None else item_line_total(item))
        subtotal = q2(sum((dec(a) for a in amounts), ZERO))
    else:
        subtotal = q2(total_amount)

    grand = q2(
        subtotal
        - dec(discounts)
        + dec(transport_fee)
        + dec(taxes)
        + dec(additional_charges)
    )
    if grand < 0:
        grand = ZERO
    return {
        "total_quantity": total_quantity,
        "total_amount": float(subtotal),
        "grand_total": float(grand),
    }
