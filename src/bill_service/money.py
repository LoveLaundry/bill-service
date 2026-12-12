"""Backward-compatible shim — implementation lives in ``ll_common``.

Canonical source: ``system-manegment/ll_common`` (synced by
``scripts/sync_ll_common.sh``). This module forwards attribute access to
the vendored implementation so existing imports keep working.
"""
from .ll_common import money as _impl

__all__ = [
    "CENT",
    "Decimal",
    "ROUND_HALF_UP",
    "ZERO",
    "add",
    "bill_totals",
    "dec",
    "item_line_total",
    "money",
    "mul2",
    "q2",
    "sub",
    "sum_amounts",
]

CENT = _impl.CENT
Decimal = _impl.Decimal
ROUND_HALF_UP = _impl.ROUND_HALF_UP
ZERO = _impl.ZERO
add = _impl.add
bill_totals = _impl.bill_totals
dec = _impl.dec
item_line_total = _impl.item_line_total
money = _impl.money
mul2 = _impl.mul2
q2 = _impl.q2
sub = _impl.sub
sum_amounts = _impl.sum_amounts

def __getattr__(name: str):
    return getattr(_impl, name)
