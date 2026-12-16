"""`monthly` facade.

Core routes remain here; feature routes live in sibling modules
sharing router(s) from `monthly_common`. Module attributes
are re-exported through ``__getattr__`` for backward compatibility.
"""
from ..auth_helper import require_capability
from ..models import MONTHLY_KINDS, MonthlyMatrixResponse
from ..tenancy import resolve_laundry_id
from fastapi import Depends, HTTPException, Query, status
from typing import Optional
from .monthly_common import _build_rows, _cells_from_days, _day_states, _find_month_doc, _live_operations_summary, _parse_month_numbers, _strip_day_prefixes, router
from . import monthly_days as _monthly_days
from . import monthly_sync as _monthly_sync
from . import monthly_common as _monthly_common

_FEATURE_MODULES = (_monthly_days, _monthly_sync, _monthly_common)

def __getattr__(name):
    for _m in _FEATURE_MODULES:
        try:
            return getattr(_m, name)
        except AttributeError:
            pass
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


@router.get("/{kind}/{client_name}/{year}/{month}", response_model=MonthlyMatrixResponse)
async def get_monthly_matrix(
    kind: str,
    client_name: str,
    year: int,
    month: int,
    quotation_id: Optional[str] = Query(None),
    current_user: dict = Depends(require_capability("gatepass:read")),
):
    if kind not in MONTHLY_KINDS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Kind must be one of {', '.join(MONTHLY_KINDS)}.",
        )
    month_length = _parse_month_numbers(year, month)
    laundry_id = resolve_laundry_id(current_user)
    doc = await _find_month_doc(client_name, kind, year, month, laundry_id)
    effective_quotation = quotation_id or (doc or {}).get("quotation_id")
    days = _day_states(doc, month_length)
    cells = _cells_from_days(doc)
    # Keys saved on days must always have a row, or entered quantities vanish
    # from the grid as soon as the quotation's specifications change.
    extra_keys = set(cells) | {
        key for state in days for key in (state.get("piece_quantities") or {})
    }
    rows = await _build_rows(client_name, effective_quotation, laundry_id, extra_keys)

    return {
        "client_name": client_name,
        "kind": kind,
        "year": year,
        "month": month,
        "month_length": month_length,
        "quotation_id": effective_quotation,
        "rows": rows,
        "days": days,
        "cells": cells,
        "operations_summary": await _live_operations_summary(
            client_name, year, month, laundry_id
        ),
    }


@router.get("/{kind}/{client_name}/{year}/{month}/print-data")
async def get_monthly_print_data(
    kind: str,
    client_name: str,
    year: int,
    month: int,
    quotation_id: Optional[str] = Query(None),
    include_prefix: bool = Query(
        False, description="Include hotel-code prefix in bill / gate-pass numbers"
    ),
    current_user: dict = Depends(require_capability("gatepass:read")),
):
    """Return the monthly matrix formatted for printing.

    Identical to the normal GET matrix, but reference numbers on each day
    (bill_number, gate_pass_number, alrs_number) are formatted with or
    without the hotel-code prefix according to ``include_prefix``.
    """
    if kind not in MONTHLY_KINDS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Kind must be one of {', '.join(MONTHLY_KINDS)}.",
        )
    month_length = _parse_month_numbers(year, month)
    laundry_id = resolve_laundry_id(current_user)
    doc = await _find_month_doc(client_name, kind, year, month, laundry_id)
    effective_quotation = quotation_id or (doc or {}).get("quotation_id")
    days = _day_states(doc, month_length)
    cells = _cells_from_days(doc)
    extra_keys = set(cells) | {
        key for state in days for key in (state.get("piece_quantities") or {})
    }
    rows = await _build_rows(client_name, effective_quotation, laundry_id, extra_keys)

    days = _strip_day_prefixes(days, include_prefix)

    return {
        "client_name": client_name,
        "kind": kind,
        "year": year,
        "month": month,
        "month_length": month_length,
        "quotation_id": effective_quotation,
        "rows": rows,
        "days": days,
        "cells": cells,
        "operations_summary": await _live_operations_summary(
            client_name, year, month, laundry_id
        ),
    }

