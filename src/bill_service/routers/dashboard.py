"""`dashboard` facade.

Core routes remain here; feature routes live in sibling modules
sharing router(s) from `dashboard_common`. Module attributes
are re-exported through ``__getattr__`` for backward compatibility.
"""
from ..app_time import add_months, day_bounds, lkt, today
from ..auth_helper import require_capability
from ..crypto_helper import decrypt_dict, get_search_token
from ..database.main_db import audit_collection, bills_collection, deliveries_collection, gatepasses_collection, returns_collection
from ..money import money
from ..tenancy import resolve_laundry_id, scoped_query
from datetime import datetime, timezone
from fastapi import Depends, Query
from typing import Dict, List
from .dashboard_common import SENSITIVE_FIELDS_GP, _audit_visible, _decrypt_del, _decrypt_gp, _delivered_by_pass_by_name, _fetch_bills, _fetch_deliveries, _fetch_gate_passes, _get_returned_items_by_gate_pass, _tid, _utc, _windows, aggregate, router
from . import dashboard_client as _dashboard_client
from . import dashboard_ops as _dashboard_ops
from . import dashboard_exports as _dashboard_exports
from . import dashboard_common as _dashboard_common

_FEATURE_MODULES = (_dashboard_client, _dashboard_ops, _dashboard_exports, _dashboard_common)

def __getattr__(name):
    for _m in _FEATURE_MODULES:
        try:
            return getattr(_m, name)
        except AttributeError:
            pass
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


@router.get("/dashboard/summary")
async def get_dashboard_summary(
    period: str = Query("month", pattern="^(day|week|month|quarter|year)$"),
    current_user: dict = Depends(require_capability("dashboard:read")),
):
    cur_start, cur_end, prev_start, prev_end = _windows(period)

    laundry_id = _tid(current_user)
    cur_bills = await _fetch_bills(cur_start, cur_end, laundry_id)
    prev_bills = await _fetch_bills(prev_start, prev_end, laundry_id)
    cur_gps = await _fetch_gate_passes(cur_start, cur_end, laundry_id)
    cur_dels = await _fetch_deliveries([gp["id"] for gp in cur_gps])
    prev_gps = await _fetch_gate_passes(prev_start, prev_end, laundry_id)
    prev_dels = await _fetch_deliveries([gp["id"] for gp in prev_gps])

    returned_by_gp = await _get_returned_items_by_gate_pass()

    current = aggregate(cur_bills, cur_gps, cur_dels, period, returned_by_gp)
    previous = aggregate(prev_bills, prev_gps, prev_dels, period, returned_by_gp)

    cur_clients = {b["client_name"] for b in cur_bills}
    prev_clients = {b["client_name"] for b in prev_bills}
    current["newClients"] = len(cur_clients - prev_clients)
    previous["newClients"] = 0

    for m in (current, previous):
        m["quotationsDraft"] = 0
        m["quotationsSent"] = 0
        m["quotationsAccepted"] = 0
        m["quotationAcceptedValue"] = 0.0

    return {"current": current, "previous": previous}

# ── Recent Activity ───────────────────────────────────────────────────────────

@router.get("/dashboard/recent-activity")
async def recent_activity(
    limit: int = Query(default=10, ge=1, le=50),
    current_user: dict = Depends(require_capability("dashboard:read")),
):
    laundry_id = _tid(current_user)
    is_platform = bool(current_user.get("platform_admin")) or current_user.get("role") == "PLATFORM_ADMIN"
    cursor = audit_collection.find().sort("timestamp", -1).limit(limit * 4)
    activities = []
    async for doc in cursor:
        if not await _audit_visible(doc, laundry_id, is_platform):
            continue
        if len(activities) >= limit:
            break
        ts = doc.get("timestamp")
        activities.append({
            "id": str(doc.get("_id", "")),
            "user_id": doc.get("user_id") or doc.get("auth_id") or "system",
            "action": doc.get("action") or "UNKNOWN",
            "entity": doc.get("entity_type") or doc.get("entity") or "",
            "entity_id": str(doc.get("entity_id", "")),
            "details": doc.get("details") or {},
            "timestamp": ts.isoformat() if ts else None,
        })
    return activities

# ── Outstanding Aging ─────────────────────────────────────────────────────────

@router.get("/dashboard/outstanding-aging")
async def outstanding_aging(
    current_user: dict = Depends(require_capability("dashboard:read")),
):
    now = datetime.now(timezone.utc)
    buckets = {"current": 0.0, "30_day": 0.0, "60_day": 0.0, "90_day": 0.0, "over_90": 0.0}
    laundry_id = _tid(current_user)

    cursor = bills_collection.find(
        scoped_query({"payment_status": {"$in": ["PENDING", "PARTIALLY_PAID", "ISSUED"]}}, laundry_id),
        {"outstanding_amount": 1, "created_at": 1, "_id": 0},
    )
    async for doc in cursor:
        outstanding = float(doc.get("outstanding_amount") or 0)
        if outstanding <= 0:
            continue
        created = doc.get("created_at")
        if not created:
            buckets["current"] += outstanding
            continue
        created_utc = _utc(created)
        if not created_utc:
            buckets["current"] += outstanding
            continue
        age_days = (now - created_utc).days
        if age_days <= 0:
            buckets["current"] += outstanding
        elif age_days <= 30:
            buckets["30_day"] += outstanding
        elif age_days <= 60:
            buckets["60_day"] += outstanding
        elif age_days <= 90:
            buckets["90_day"] += outstanding
        else:
            buckets["over_90"] += outstanding

    return {
        "current": money(buckets["current"]),
        "30_day": money(buckets["30_day"]),
        "60_day": money(buckets["60_day"]),
        "90_day": money(buckets["90_day"]),
        "over_90": money(buckets["over_90"]),
    }

# ── 12-Month Trend ───────────────────────────────────────────────────────────

@router.get("/dashboard/yearly-trend")
async def yearly_trend(
    current_user: dict = Depends(require_capability("dashboard:read")),
):
    months = []
    # Step back whole months on the Sri Lankan calendar rather than by 30-day
    # chunks, so every bucket lines up with a real calendar month.
    for i in range(11, -1, -1):
        d = add_months(today(), -i)
        months.append({
            "key": d.strftime("%Y-%m"),
            "label": d.strftime("%b %y"),
            "revenue": 0.0,
            "collected": 0.0,
            "bills": 0,
        })

    month_index = {m["key"]: m for m in months}
    laundry_id = _tid(current_user)

    cursor = bills_collection.find(
        scoped_query({"payment_status": {"$ne": "CANCELLED"}}, laundry_id),
        {"grand_total": 1, "paid_amount": 1, "created_at": 1, "_id": 0},
    )
    async for doc in cursor:
        created = doc.get("created_at")
        if not created:
            continue
        created_utc = _utc(created)
        if not created_utc:
            continue
        key = created_utc.strftime("%Y-%m")
        if key in month_index:
            month_index[key]["revenue"] += float(doc.get("grand_total") or 0)
            month_index[key]["collected"] += float(doc.get("paid_amount") or 0)
            month_index[key]["bills"] += 1

    for m in months:
        m["revenue"] = money(m["revenue"])
        m["collected"] = money(m["collected"])

    return months

# ── Today's Deliveries ────────────────────────────────────────────────────────

@router.get("/dashboard/today-deliveries")
async def today_deliveries(
    current_user: dict = Depends(require_capability("dashboard:read")),
):
    """Today's delivery breakdown by client with pending items from ALL open gate passes."""

    laundry_id = resolve_laundry_id(current_user)
    today_start, today_end = day_bounds(today())

    # Step 1: Get today's deliveries grouped by client
    client_map: Dict[str, dict] = {}

    del_cursor = deliveries_collection.find(scoped_query({
        "created_at": {"$gte": today_start, "$lt": today_end},
        "status": {"$ne": "CANCELLED"},
    }, laundry_id))
    async for doc in del_cursor:
        try:
            dl = _decrypt_del(doc)
            client = dl.get("client_name", "").strip()
            if not client:
                continue
            if client not in client_map:
                client_map[client] = {
                    "client_name": client,
                    "items": {},
                    "total_qty": 0,
                }
            for item in dl.get("items", []):
                item_name = item.get("item_name", "")
                spec = item.get("specification") or ""
                qty = item.get("quantity", 0)
                detail_key = f"{item_name}||{spec}" if spec else item_name
                if detail_key not in client_map[client]["items"]:
                    client_map[client]["items"][detail_key] = {
                        "item_name": item_name,
                        "specification": spec,
                        "quantity": 0,
                    }
                client_map[client]["items"][detail_key]["quantity"] += qty
                client_map[client]["total_qty"] += qty
        except Exception:
            continue

    # Step 1b: Gate passes completed via catch-up note (delivery never recorded)
    # Show them on today's dashboard when the note was added today or the
    # recorded delivered date falls on today.
    note_deliveries: Dict[str, List[dict]] = {}

    def _md_in_window(cand) -> bool:
        if not isinstance(cand, datetime):
            return False
        return today_start <= lkt(cand) < today_end

    md_cursor = gatepasses_collection.find(
        scoped_query({"marked_delivered": {"$exists": True}}, laundry_id)
    )
    async for doc in md_cursor:
        md = doc.get("marked_delivered") or {}
        if not (_md_in_window(md.get("at")) or _md_in_window(md.get("delivered_date"))):
            continue
        try:
            gp = _decrypt_gp(doc)
        except Exception:
            continue
        client = (gp.get("client_name") or "").strip()
        if not client:
            continue
        if client not in client_map:
            client_map[client] = {
                "client_name": client,
                "items": {},
                "total_qty": 0,
            }
        if client not in note_deliveries:
            note_deliveries[client] = []
        note_deliveries[client].append({
            "gate_pass_number": gp.get("gate_pass_number", ""),
            "note": md.get("note", ""),
            "delivered_date": md.get("delivered_date"),
        })
        for item in gp.get("items", []):
            item_name = item.get("item_name", "")
            spec = item.get("specification") or ""
            qty = float(item.get("received_qty", 0) or 0)
            detail_key = f"{item_name}||{spec}" if spec else item_name
            if detail_key not in client_map[client]["items"]:
                client_map[client]["items"][detail_key] = {
                    "item_name": item_name,
                    "specification": spec,
                    "quantity": 0,
                }
            client_map[client]["items"][detail_key]["quantity"] += qty
            client_map[client]["total_qty"] += qty

    # Step 2: For each client with today's deliveries, get ALL open gate passes
    for client, data in client_map.items():
        # Get ALL open gate passes for this client (not just today's)
        received_map: Dict[str, dict] = {}
        gp_cursor = gatepasses_collection.find(scoped_query({
            "client_name_search": get_search_token(client),
            "status": {"$ne": "CANCELLED"},
        }, laundry_id))
        async for doc in gp_cursor:
            try:
                gp = _decrypt_gp(doc)
                for item in gp.get("items", []):
                    item_name = item.get("item_name", "")
                    spec = item.get("specification") or ""
                    qty = item.get("received_qty", 0)
                    detail_key = f"{item_name}||{spec}" if spec else item_name
                    if detail_key not in received_map:
                        received_map[detail_key] = {"item_name": item_name, "specification": spec, "received": 0}
                    received_map[detail_key]["received"] += qty
            except Exception:
                continue

        # Get ALL delivered qty for this client across ALL gate passes
        delivered_map: Dict[str, float] = {}
        del_cursor2 = deliveries_collection.find(scoped_query({
            "client_name_search": get_search_token(client),
            "status": {"$ne": "CANCELLED"},
        }, laundry_id))
        client_deliveries = []
        async for doc in del_cursor2:
            try:
                client_deliveries.append(_decrypt_del(doc))
            except Exception:
                continue
        recorded_by_gp = _delivered_by_pass_by_name(client_deliveries)

        # The client's total delivered quantity, independent of which pass each
        # line came from.
        delivered_map: Dict[str, float] = {}
        for dl in client_deliveries:
            if dl.get("status") == "CANCELLED":
                continue
            for item in dl.get("items", []):
                item_name = item.get("item_name", "")
                spec = item.get("specification") or ""
                qty = item.get("quantity", 0)
                detail_key = f"{item_name}||{spec}" if spec else item_name
                delivered_map[detail_key] = delivered_map.get(detail_key, 0) + qty

        # Mark-delivered gate passes count as fully delivered for pending math.
        # Only add the un-recorded remainder per gate pass so a marked pass that
        # shares an item name with other passes of the same client is not under
        # or over counted.
        md_cursor2 = gatepasses_collection.find(scoped_query({
            "client_name_search": get_search_token(client),
            "marked_delivered": {"$exists": True},
        }, laundry_id))
        async for doc in md_cursor2:
            try:
                gp = _decrypt_gp(doc)
                if not gp.get("marked_delivered"):
                    continue
                recorded = recorded_by_gp.get(gp["id"], {})
                for item in gp.get("items", []):
                    item_name = item.get("item_name", "")
                    spec = item.get("specification") or ""
                    qty = float(item.get("received_qty", 0) or 0)
                    detail_key = f"{item_name}||{spec}" if spec else item_name
                    extra = max(0, qty - recorded.get(detail_key, 0))
                    if extra > 0:
                        delivered_map[detail_key] = delivered_map.get(detail_key, 0) + extra
            except Exception:
                continue

        # Calculate pending = total received (all open GPs) - total delivered (all time)
        # Returned items with action RECEIVE_BACK/RE_WASH need to be re-sent, so they count as pending
        returned_map: Dict[str, float] = {}
        ret_cursor = returns_collection.find(scoped_query({
            "client_name_search": get_search_token(client),
        }, laundry_id))
        async for ret_doc in ret_cursor:
            try:
                try:
                    ret_dec = decrypt_dict(ret_doc, SENSITIVE_FIELDS_GP)
                except (ValueError, KeyError):
                    ret_dec = ret_doc
                for item in ret_dec.get("items", []) if isinstance(ret_dec.get("items"), list) else []:
                    if isinstance(item, dict) and item.get("action") in ("RECEIVE_BACK", "RE_WASH") and item.get("resend_status") != "SENT":
                        item_name = item.get("item_name", "")
                        spec = item.get("specification") or ""
                        qty = item.get("returned_qty", 0)
                        detail_key = f"{item_name}||{spec}" if spec else item_name
                        returned_map[detail_key] = returned_map.get(detail_key, 0) + qty
            except Exception:
                continue

        pending_items = []
        for dk, recv in received_map.items():
            del_qty = delivered_map.get(dk, 0)
            ret_qty = returned_map.get(dk, 0)
            # Items returned by client that need re-sending are pending
            pending = max(0, recv["received"] - del_qty + ret_qty)
            if pending > 0:
                pending_items.append({
                    "item_name": recv["item_name"],
                    "specification": recv["specification"],
                    "received": recv["received"],
                    "delivered": del_qty,
                    "returned": ret_qty,
                    "pending": pending,
                })
        data["pending_items"] = pending_items

    # Build result
    results = []
    for client, data in client_map.items():
        client_notes = note_deliveries.get(client, [])
        results.append({
            "client_name": client,
            "delivered_items": list(data["items"].values()),
            "total_qty": data["total_qty"],
            "pending_items": data.get("pending_items", []),
            "note_deliveries": client_notes,
            "has_note_delivery": len(client_notes) > 0,
        })

    results.sort(key=lambda x: x["total_qty"], reverse=True)
    return results

