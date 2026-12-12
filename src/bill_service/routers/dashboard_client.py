"""dashboard client.py.

Split from `dashboard.py`; shares router(s) from
`dashboard_common`.
"""
import asyncio
from ..app_time import lkt, month_start, today
from ..auth_helper import require_capability
from ..crypto_helper import get_search_token
from ..database.main_db import bills_collection, deliveries_collection, gatepasses_collection, payments_collection, shop_bills_collection
from ..money import money
from ..services import balance_engine as be, operations_context as ctx
from ..tenancy import scoped_query
from datetime import datetime
from fastapi import Depends, Query
from typing import Dict, List
from .dashboard_common import _decrypt_bill, _decrypt_del, _decrypt_gp, _decrypt_pay, _decrypt_shop_bill, _delivered_by_pass_by_name, _flatten_returned_by_name, _get_returned_items_by_gate_pass, _tid, router
import logging
logger = logging.getLogger(__name__)


@router.get("/balances/client")
async def get_client_balances(
    client_name: str = Query(..., min_length=1),
    include_closed: bool = Query(False),
    current_user: dict = Depends(require_capability("dashboard:read")),
):
    laundry_id = _tid(current_user)
    """Single authoritative source for a client's linen balances.

    Computed entirely by the balance engine from the raw gate pass,
    delivery and return documents. Nothing on the frontend should
    calculate these numbers independently.
    """
    from ..services import balance_engine as be

    query: dict = {"client_name_search": get_search_token(client_name)}
    if not include_closed:
        query["status"] = {"$nin": ["CANCELLED"]}
    gp_cursor = gatepasses_collection.find(scoped_query(query, laundry_id)).sort("receiving_date", -1)

    gp_ids: List[str] = []
    gp_docs: List[dict] = []
    for gd in await gp_cursor.to_list(length=None):
        try:
            decced = _decrypt_gp(gd)
        except Exception:
            continue
        gp_docs.append(decced)
        gp_ids.append(decced["id"])

    # Deliveries and returns, attributed per gate pass by the shared context.
    # This used to be a hand-rolled load-and-group loop that keyed deliveries
    # off the document-level gate_pass_id, so a delivery spanning two passes
    # charged all of its lines to the primary pass and starved the other.
    delivered_by_gp, returned_by_gp = await ctx.movement_maps(gp_ids)

    result_gps = []
    totals = {
        "expected_qty": 0,
        "received_qty": 0,
        "delivered_qty": 0,
        "effective_delivered_qty": 0,
        "outstanding_delivery_qty": 0,
        "returned_back_qty": 0,
        "not_received_qty": 0,
    }
    for gp in gp_docs:
        balance = be.compute_gate_pass_balance(
            gp["items"],
            delivered_by_gp.get(gp["id"], {}),
            returned_by_gp.get(gp["id"], {}),
            marked_delivered=bool(gp.get("marked_delivered")),
        )
        derived = be.derive_gate_pass_status(balance, gp.get("status", ""))
        for k, v in balance["totals"].items():
            totals[k] = totals.get(k, 0) + v
        result_gps.append(
            {
                "gate_pass_id": gp["id"],
                "gate_pass_number": gp.get("gate_pass_number"),
                "receiving_date": gp.get("receiving_date"),
                "status": gp.get("status"),
                "derived_status": derived,
                "marked_delivered": bool(gp.get("marked_delivered")),
                "items": list(balance["items"].values()),
                "totals": balance["totals"],
                "flags": balance["flags"],
            }
        )

    return {
        "client_name": client_name,
        "gate_passes": result_gps,
        "totals": totals,
    }


# --- 1. Client Dashboard Summary ---
@router.get(
    "/dashboard/linen-flow",
    dependencies=[Depends(require_capability("dashboard:read"))],
)
async def get_linen_flow(
    period: str = Query("all", pattern="^(all|month|quarter|year)$"),
    current_user: dict = Depends(require_capability("dashboard:read")),
):
    laundry_id = _tid(current_user)
    """Per-hotel linen flow, with every quantity computed by the balance engine.

    The hotel linen flow screen used to pull *every* gate pass and *every*
    delivery into the browser and then work out the numbers itself:

        const deliveries = rawDeliveries.filter(d => d.gate_pass_id === gpKey(gp))

    That single line is the multi-pass bug — a delivery drawing from two passes
    was credited entirely to whichever pass happened to be its primary one — and
    the surrounding `marked_delivered` special case and `received - delivered`
    subtotal re-implemented rules the engine already owns, so the screen could
    disagree with the delivery form. Period filtering also happened client-side,
    which meant loading the whole collection to draw one quarter.

    The screen now renders exactly what this returns.
    """
    cutoff = ""
    if period != "all":
        # Start of the current Sri Lankan quarter (or year).
        now = today()
        start_month = 1 if period == "year" else (now.month - 1) // 3 * 3 + 1
        cutoff = month_start(now.year, start_month)

    def in_period(value) -> bool:
        if not cutoff or not value:
            return True
        if isinstance(value, datetime):
            return lkt(value) >= cutoff
        # A bare YYYY-MM-DD is already a Sri Lankan calendar date.
        return str(value)[:10] >= cutoff.strftime("%Y-%m-%d")

    gp_query: dict = {"status": {"$ne": "CANCELLED"}}
    gp_docs: List[dict] = []
    for gd in await gatepasses_collection.find(scoped_query(gp_query, laundry_id)).sort("receiving_date", -1).to_list(
        length=None
    ):
        try:
            decced = _decrypt_gp(gd)
        except Exception:
            continue
        if in_period(decced.get("receiving_date")):
            gp_docs.append(decced)

    gp_ids = [gp["id"] for gp in gp_docs]
    if gp_ids:
        delivered_by_gp, returned_by_gp = await ctx.movement_maps(gp_ids)
    else:
        # No passes in the window. There may still be unlinked deliveries to
        # report below, so this must not short-circuit the whole response.
        delivered_by_gp, returned_by_gp = {}, {}

    hotels: Dict[str, dict] = {}
    for gp in gp_docs:
        balance = be.compute_gate_pass_balance(
            gp.get("items", []),
            delivered_by_gp.get(gp["id"], {}),
            returned_by_gp.get(gp["id"], {}),
            marked_delivered=bool(gp.get("marked_delivered")),
        )
        name = gp.get("client_name") or "Unknown"
        hotel = hotels.setdefault(
            name,
            {"client_name": name, "gate_passes": [], "totals": {
                "received_qty": 0, "delivered_qty": 0, "outstanding_delivery_qty": 0,
            }},
        )
        for key in hotel["totals"]:
            hotel["totals"][key] += balance["totals"].get(key, 0)
        hotel["gate_passes"].append(
            {
                "gate_pass_id": gp["id"],
                "gate_pass_number": gp.get("gate_pass_number"),
                "receiving_date": gp.get("receiving_date"),
                "status": gp.get("status"),
                "derived_status": be.derive_gate_pass_status(balance, gp.get("status", "")),
                "marked_delivered": bool(gp.get("marked_delivered")),
                "totals": balance["totals"],
                # Only the lines still owing linen, so the screen can label a
                # shortfall with the right item instead of listing everything the
                # pass was received with.
                "outstanding_items": [
                    {
                        "item_key": row["item_key"],
                        "item_name": row["item_name"],
                        "specification": row.get("specification") or "",
                        "received_qty": row["received_qty"],
                        "delivered_qty": row["delivered_qty"],
                        "returned_back_qty": row["returned_back_qty"],
                        "outstanding_delivery_qty": row["outstanding_delivery_qty"],
                    }
                    for row in balance["items"].values()
                    if row["outstanding_delivery_qty"] > 0
                ],
            }
        )

    # Deliveries in the window whose origin passes are not in the set. They are
    # surfaced separately rather than silently dropped, because an unlinked
    # delivery is a real discrepancy an operator has to see.
    known = set(gp_ids)
    for dd in await deliveries_collection.find(scoped_query({"status": {"$ne": "CANCELLED"}}, laundry_id)).to_list(length=None):
        try:
            decced = _decrypt_del(dd)
        except Exception:
            continue
        if not in_period(decced.get("delivery_date")):
            continue
        if known.intersection(be.source_gate_pass_ids(decced)):
            continue
        name = decced.get("client_name") or "Unknown"
        hotel = hotels.setdefault(
            name,
            {"client_name": name, "gate_passes": [], "totals": {
                "received_qty": 0, "delivered_qty": 0, "outstanding_delivery_qty": 0,
            }},
        )
        hotel.setdefault("unlinked_deliveries", []).append(
            {
                "delivery_id": decced["id"],
                "delivery_date": decced.get("delivery_date"),
                "pieces": sum(float(i.get("quantity", 0) or 0) for i in decced.get("items", [])),
            }
        )

    totals = {"received_qty": 0, "delivered_qty": 0, "outstanding_delivery_qty": 0}
    for hotel in hotels.values():
        for key in totals:
            totals[key] += hotel["totals"][key]

    return {
        "period": period,
        "hotels": sorted(hotels.values(), key=lambda h: (h["client_name"] or "").lower()),
        "totals": totals,
    }


@router.get(
    "/dashboard/client-summary",
    dependencies=[Depends(require_capability("dashboard:read"))],
)
async def get_client_summary(
    client_name: str = Query(...),
    current_user: dict = Depends(require_capability("dashboard:read")),
):
    token = get_search_token(client_name)

    laundry_id = _tid(current_user)
    gp_cursor = gatepasses_collection.find(scoped_query({"client_name_search": token}, laundry_id))
    del_cursor = deliveries_collection.find(scoped_query({"client_name_search": token}, laundry_id))
    bill_cursor = bills_collection.find(scoped_query({"client_name_search": token}, laundry_id))
    pay_cursor = payments_collection.find(scoped_query({"client_name_search": token}, laundry_id))
    sb_cursor = shop_bills_collection.find(scoped_query({"client_name_search": token}, laundry_id))

    gps = []
    async for d in gp_cursor:
        try:
            gps.append(_decrypt_gp(d))
        except Exception:
            logger.warning("non-fatal error suppressed", exc_info=True)

    deliveries = []
    async for d in del_cursor:
        try:
            deliveries.append(_decrypt_del(d))
        except Exception:
            logger.warning("non-fatal error suppressed", exc_info=True)

    bills = []
    async for d in bill_cursor:
        try:
            bills.append(_decrypt_bill(d))
        except Exception:
            logger.warning("non-fatal error suppressed", exc_info=True)

    payments = []
    async for d in pay_cursor:
        try:
            payments.append(_decrypt_pay(d))
        except Exception:
            logger.warning("non-fatal error suppressed", exc_info=True)

    shop_bills = []
    async for d in sb_cursor:
        try:
            shop_bills.append(_decrypt_shop_bill(d))
        except Exception:
            logger.warning("non-fatal error suppressed", exc_info=True)

    # Compute stats
    total_received = 0
    open_mismatches = 0
    mismatches_list = []
    balances_map: Dict[str, dict] = {}

    for gp in gps:
        for item in gp.get("items", []):
            name = item["item_name"]
            client_qty = item.get("client_qty", 0)
            rec_qty = item.get("received_qty", 0)
            diff = item.get("difference", 0)
            total_received += rec_qty

            if diff != 0:
                open_mismatches += 1
                mismatches_list.append(
                    {
                        "gate_pass_id": gp["id"],
                        "gate_pass_number": gp["gate_pass_number"],
                        "item_name": name,
                        "expected": client_qty,
                        "received": rec_qty,
                        "difference": diff,
                        "reason": item.get("mismatch_reason", "OTHER"),
                        "notes": item.get("mismatch_notes"),
                        "date": gp.get("receiving_date"),
                    }
                )

            if name not in balances_map:
                balances_map[name] = {"received": 0, "delivered": 0, "pending": 0}
            balances_map[name]["received"] += rec_qty

    total_delivered = 0
    for dl in deliveries:
        if dl.get("status") == "CANCELLED":
            continue
        for item in dl.get("items", []):
            name = item["item_name"]
            qty = item["quantity"]
            total_delivered += qty
            if name not in balances_map:
                balances_map[name] = {"received": 0, "delivered": 0, "pending": 0}
            balances_map[name]["delivered"] += qty

    # Gate passes completed via catch-up mark-delivered count as fully delivered.
    # A marked GP might also have real delivery rows; only add the un-recorded
    # remainder so those quantities are not double counted.
    recorded_by_gp = _delivered_by_pass_by_name(deliveries)

    for gp in gps:
        if not gp.get("marked_delivered"):
            continue
        recorded = recorded_by_gp.get(gp["id"], {})
        for item in gp.get("items", []):
            name = item["item_name"]
            qty = float(item.get("received_qty", 0) or 0)
            extra = max(0, qty - recorded.get(name, 0))
            if extra <= 0:
                continue
            total_delivered += extra
            if name not in balances_map:
                balances_map[name] = {"received": 0, "delivered": 0, "pending": 0}
            balances_map[name]["delivered"] += extra

    # Add returned items to pending — items returned by client need re-sending
    returned_by_gp = await _get_returned_items_by_gate_pass()
    returned_global = _flatten_returned_by_name(returned_by_gp)

    pending_items_sum = 0
    for name, item_bal in balances_map.items():
        ret_qty = returned_global.get(name, 0)
        item_bal["pending"] = max(0, item_bal["received"] - item_bal["delivered"] + ret_qty)
        pending_items_sum += item_bal["pending"]

    total_billed = 0.0
    total_paid = 0.0
    outstanding_amt = 0.0
    pending_bills_count = 0
    for bill in bills:
        if bill.get("payment_status") == "CANCELLED":
            continue
        total_billed += bill.get("grand_total", 0.0)
        total_paid += bill.get("paid_amount", 0.0)
        outstanding_amt += bill.get("outstanding_amount", 0.0)
        if bill.get("payment_status") not in ["PAID"]:
            pending_bills_count += 1

    total_shop_billed = 0.0
    total_shop_paid = 0.0
    shop_outstanding = 0.0
    pending_shop_bills = 0
    for sb in shop_bills:
        if sb.get("status") == "CANCELLED":
            continue
        total_shop_billed += sb.get("grand_total", 0.0)
        total_shop_paid += sb.get("paid_amount", 0.0)
        shop_outstanding += sb.get("outstanding_amount", 0.0)
        if sb.get("payment_status") not in ["PAID"]:
            pending_shop_bills += 1

    return {
        "stats": {
            "total_gate_passes": len(gps),
            "total_items_received": total_received,
            "total_items_delivered": total_delivered,
            "pending_items": pending_items_sum,
            "open_mismatches": open_mismatches,
            "pending_bills": pending_bills_count,
            "total_billed": money(total_billed),
            "total_paid": money(total_paid),
            "outstanding_amount": money(outstanding_amt),
            "total_shop_bills": len(shop_bills),
            "total_shop_billed": money(total_shop_billed),
            "total_shop_paid": money(total_shop_paid),
            "shop_outstanding": money(shop_outstanding),
            "pending_shop_bills": pending_shop_bills,
        },
        "gatepasses": gps,
        "recent_gate_passes": gps,
        "deliveries": deliveries,
        "mismatches": mismatches_list,
        "pending_balances": [
            {"item_name": k, **v} for k, v in balances_map.items()
        ],
        "bills": bills,
        "recent_bills": bills,
        "payments": payments,
        "shop_bills": shop_bills,
    }


# --- 2. Client-wise Report ---
@router.get(
    "/reports/client-wise",
    dependencies=[Depends(require_capability("dashboard:read"))],
)
async def get_client_wise_report(current_user: dict = Depends(require_capability("dashboard:read"))):
    laundry_id = _tid(current_user)
    # Fetch the independent full-collection scans concurrently (they no longer
    # run back-to-back), then process in the same order as before.
    gp_fut = gatepasses_collection.find(scoped_query({}, laundry_id)).to_list(length=None)
    del_fut = deliveries_collection.find(scoped_query({"status": {"$ne": "CANCELLED"}}, laundry_id)).to_list(length=None)
    md_fut = gatepasses_collection.find(scoped_query({"marked_delivered": {"$exists": True}}, laundry_id)).to_list(length=None)
    ret_fut = _get_returned_items_by_gate_pass(laundry_id)
    gp_docs, del_docs, md_docs, returned_by_gp = await asyncio.gather(
        gp_fut, del_fut, md_fut, ret_fut
    )

    clients_map: Dict[str, dict] = {}
    gp_client_map: Dict[str, str] = {}

    for doc in gp_docs:
        try:
            gp = _decrypt_gp(doc)
            c_label = gp["client_name"].strip()
            if not c_label:
                continue
            if c_label not in clients_map:
                clients_map[c_label] = {
                    "client_name": c_label,
                    "total_received": 0,
                    "total_delivered": 0,
                    "total_pending": 0,
                    "total_mismatches": 0,
                    "total_billed": 0.0,
                    "paid_amount": 0.0,
                    "outstanding": 0.0,
                    "gate_pass_count": 0,
                    "items_detail": {},
                    "gate_passes": [],
                }
            clients_map[c_label]["gate_pass_count"] += 1
            gp_client_map[gp["id"]] = c_label
            gp_items = []
            for item in gp.get("items", []):
                clients_map[c_label]["total_received"] += item.get("received_qty", 0)
                if item.get("difference", 0) != 0:
                    clients_map[c_label]["total_mismatches"] += 1
                item_key = item.get("item_name", "")
                spec = item.get("specification") or ""
                detail_key = f"{item_key}||{spec}" if spec else item_key
                if detail_key not in clients_map[c_label]["items_detail"]:
                    clients_map[c_label]["items_detail"][detail_key] = {
                        "item_name": item_key,
                        "specification": spec,
                        "category": item.get("category") or "",
                        "received": 0,
                        "delivered": 0,
                    }
                clients_map[c_label]["items_detail"][detail_key]["received"] += item.get("received_qty", 0)
                gp_items.append({
                    "item_name": item_key,
                    "specification": spec,
                    "received": item.get("received_qty", 0),
                })
            clients_map[c_label]["gate_passes"].append({
                "gate_pass_number": gp.get("gate_pass_number", ""),
                "receiving_date": str(gp.get("receiving_date", ""))[:10],
                "items": gp_items,
            })
        except Exception:
            continue

    for doc in del_docs:
        try:
            dl = _decrypt_del(doc)
            client = dl["client_name"].strip()
            if client in clients_map:
                for item in dl.get("items", []):
                    clients_map[client]["total_delivered"] += item.get("quantity", 0)
                    item_key = item.get("item_name", "")
                    spec = item.get("specification") or ""
                    detail_key = f"{item_key}||{spec}" if spec else item_key
                    if detail_key in clients_map[client]["items_detail"]:
                        clients_map[client]["items_detail"][detail_key]["delivered"] += item.get("quantity", 0)
        except Exception:
            continue

    decrypted_dels = []
    for doc in del_docs:
        try:
            decrypted_dels.append(_decrypt_del(doc))
        except Exception:
            continue
    recorded_by_gp = _delivered_by_pass_by_name(decrypted_dels)

    # Gate passes completed via catch-up mark-delivered count as fully delivered.
    # Only add the un-recorded remainder per item so recorded deliveries on the
    # same gate pass are not double counted.
    for doc in md_docs:
        try:
            gp = _decrypt_gp(doc)
            if not gp.get("marked_delivered"):
                continue
            client = gp["client_name"].strip()
            if client in clients_map:
                recorded = recorded_by_gp.get(gp["id"], {})
                for item in gp.get("items", []):
                    received = item.get("received_qty", 0)
                    item_key = item.get("item_name", "")
                    spec = item.get("specification") or ""
                    detail_key = f"{item_key}||{spec}" if spec else item_key
                    extra = max(0, received - recorded.get(detail_key, 0))
                    if extra <= 0:
                        continue
                    clients_map[client]["total_delivered"] += extra
                    if detail_key in clients_map[client]["items_detail"]:
                        clients_map[client]["items_detail"][detail_key]["delivered"] += extra
        except Exception:
            continue

    bill_fut = bills_collection.find(
        scoped_query({"payment_status": {"$ne": "CANCELLED"}}, laundry_id)
    ).to_list(length=None)
    bill_docs = await bill_fut
    for doc in bill_docs:
        try:
            bill = _decrypt_bill(doc)
            client = bill["client_name"].strip()
            if client in clients_map:
                clients_map[client]["total_billed"] += bill.get("grand_total", 0.0)
                clients_map[client]["paid_amount"] += bill.get("paid_amount", 0.0)
                clients_map[client]["outstanding"] += bill.get("outstanding_amount", 0.0)
        except Exception:
            continue

    # Aggregate returned items per client (spec-aware) via each return's own
    # gate pass, so a return never leaks onto another pass of the same client.
    client_returned: Dict[str, Dict[str, float]] = {}
    for gp_id, gp_items_returned in returned_by_gp.items():
        client_label = gp_client_map.get(gp_id)
        if not client_label:
            continue
        target = client_returned.setdefault(client_label, {})
        for key, qty in gp_items_returned.items():
            target[key] = target.get(key, 0) + qty

    results = []
    for c_label, stats in clients_map.items():
        creturned = client_returned.get(c_label, {})
        total_returned = sum(creturned.values())
        stats["total_pending"] = max(0, stats["total_received"] - stats["total_delivered"] + total_returned)
        stats["total_billed"] = money(stats["total_billed"])
        stats["paid_amount"] = money(stats["paid_amount"])
        stats["outstanding"] = money(stats["outstanding"])
        items_list = list(stats.pop("items_detail").values())
        for it in items_list:
            it_key = f"{it['item_name']}||{it['specification']}" if it["specification"] else it["item_name"]
            ret_qty = creturned.get(it_key, 0)
            it["returned"] = ret_qty
            it["pending"] = max(0, it["received"] - it["delivered"] + ret_qty)
        stats["items"] = [it for it in items_list if it["pending"] > 0]
        stats["gate_passes"] = stats.pop("gate_passes", [])
        results.append(stats)

    return results

