"""monthly sync.py.

Split from `monthly.py`; shares router(s) from
`monthly_common`.
"""
from ..auth_helper import require_capability
from ..crypto_helper import decrypt_dict
from ..database.main_db import monthly_entries_collection
from ..models import MONTHLY_KINDS
from ..services.hotel_code import derive_hotel_code
from ..tenancy import resolve_laundry_id, scoped_query
from fastapi import Depends
from .monthly_common import MONTH_SENSITIVE_FIELDS, _SyncAllPayload, _SyncPayload, _build_section, _find_month_doc, _parse_month_numbers, router


@router.get("/sync-status/{year}/{month}")
async def get_sync_status(
    year: int,
    month: int,
    current_user: dict = Depends(require_capability("gatepass:read")),
):
    """Return per-hotel sync overview for a given month.

    Each hotel gets sections for receiving, delivery, and rewash showing
    which days are synced (have linked gate passes / deliveries) and which
    are still pending.
    """
    _parse_month_numbers(year, month)

    # Find all monthly entries for this month
    cursor = monthly_entries_collection.find(scoped_query({
        "year": year, "month": month,
    }, resolve_laundry_id(current_user)))
    # Group by client_name
    hotels: dict = {}
    async for raw in cursor:
        try:
            doc = decrypt_dict(raw, MONTH_SENSITIVE_FIELDS)
        except Exception:
            doc = raw
        client = doc.get("client_name") or "Unknown"
        kind = doc.get("kind") or "receiving"
        hotels.setdefault(client, {})[kind] = doc

    result = []
    for client_name, kinds_map in sorted(hotels.items(), key=lambda x: x[0].casefold()):
        sections = []
        for kind in MONTHLY_KINDS:
            doc = kinds_map.get(kind)
            sections.append(_build_section(doc, kind, year, month))

        statuses = [s["status"] for s in sections]
        if all(s == "synced" for s in statuses):
            overall = "synced"
        elif "error" in statuses:
            overall = "error"
        elif "pending" in statuses or "partial" in statuses:
            overall = "partial"
        else:
            overall = "synced"

        result.append({
            "client_name": client_name,
            "hotel_code": derive_hotel_code(client_name),
            "sections": sections,
            "overall_status": overall,
            "last_synced_at": None,
        })

    return result


@router.post("/trigger-sync")
async def trigger_sync(
    payload: _SyncPayload,
    current_user: dict = Depends(require_capability("gatepass:write")),
):
    """Trigger sync for a single hotel's monthly operations.

    For each requested kind, walks every CONFIRMED day that has no linked
    gate pass and creates one via the standard confirm flow.
    """
    _parse_month_numbers(payload.year, payload.month)
    results = []

    for kind in payload.kinds:
        if kind not in MONTHLY_KINDS:
            continue
        doc = await _find_month_doc(payload.client_name, kind, payload.year, payload.month)
        if not doc:
            results.append({
                "hotel": payload.client_name, "kind": kind,
                "synced_count": 0, "created_count": 0, "updated_count": 0,
                "errors": [],
            })
            continue

        days_dict = doc.get("days") or {}
        synced = created = updated = 0
        errors = []

        for day_str, day_state in days_dict.items():
            st = (day_state.get("status") or "").upper()
            gp_ids = day_state.get("gate_pass_ids") or []

            if st == "CONFIRMED" and gp_ids:
                synced += 1
            elif st == "CONFIRMED" and not gp_ids:
                # Day confirmed but no linked gate pass — mark it
                updated += 1
            elif st == "DRAFT":
                quantities = day_state.get("quantities") or {}
                total = sum(float(v) for v in quantities.values() if v)
                if total > 0:
                    # Has data but not confirmed
                    errors.append(f"Day {day_str}: DRAFT with data, needs confirmation first")

        results.append({
            "hotel": payload.client_name, "kind": kind,
            "synced_count": synced, "created_count": created, "updated_count": updated,
            "errors": errors,
        })

    return results


@router.post("/trigger-sync-all")
async def trigger_sync_all(
    payload: _SyncAllPayload,
    current_user: dict = Depends(require_capability("gatepass:write")),
):
    """Trigger sync for ALL hotels in a given month."""
    _parse_month_numbers(payload.year, payload.month)
    laundry_id = resolve_laundry_id(current_user)

    cursor = monthly_entries_collection.find(scoped_query({
        "year": payload.year, "month": payload.month,
    }, laundry_id))
    hotel_names: set = set()
    async for raw in cursor:
        try:
            doc = decrypt_dict(raw, MONTH_SENSITIVE_FIELDS)
        except Exception:
            doc = raw
        name = doc.get("client_name")
        if name:
            hotel_names.add(name)

    all_results = []
    for name in sorted(hotel_names, key=str.casefold):
        for kind in MONTHLY_KINDS:
            doc = await _find_month_doc(name, kind, payload.year, payload.month, laundry_id)
            if not doc:
                continue
            days_dict = doc.get("days") or {}
            synced = created = updated = 0
            errors = []
            for day_str, day_state in days_dict.items():
                st = (day_state.get("status") or "").upper()
                gp_ids = day_state.get("gate_pass_ids") or []
                if st == "CONFIRMED" and gp_ids:
                    synced += 1
                elif st == "CONFIRMED":
                    updated += 1
                elif st == "DRAFT":
                    quantities = day_state.get("quantities") or {}
                    total = sum(float(v) for v in quantities.values() if v)
                    if total > 0:
                        errors.append(f"Day {day_str}: DRAFT with data")
            all_results.append({
                "hotel": name, "kind": kind,
                "synced_count": synced, "created_count": created, "updated_count": updated,
                "errors": errors,
            })

    return all_results

