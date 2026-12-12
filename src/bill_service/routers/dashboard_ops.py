"""dashboard ops.py.

Split from `dashboard.py`; shares router(s) from
`dashboard_common`.
"""
import asyncio
from ..auth_helper import require_capability
from ..database.main_db import audit_collection, bills_collection, deliveries_collection, gatepasses_collection
from ..money import money
from ..services import balance_engine as be
from ..tenancy import scoped_query
from fastapi import Depends, Query
from typing import Dict, List
from .dashboard_common import _audit_visible, _decrypt_bill, _decrypt_del, _decrypt_gp, _delivered_by_pass_by_name, _flatten_returned_by_name, _get_returned_items_by_gate_pass, _tid, router
import logging
logger = logging.getLogger(__name__)


# --- 3. Item-wise Report ---
@router.get(
    "/reports/item-wise",
    dependencies=[Depends(require_capability("dashboard:read"))],
)
async def get_item_wise_report(current_user: dict = Depends(require_capability("dashboard:read"))):
    laundry_id = _tid(current_user)
    # Fetch the independent full-collection scans concurrently, then aggregate.
    gp_fut = gatepasses_collection.find(scoped_query({}, laundry_id)).to_list(length=None)
    del_fut = deliveries_collection.find(scoped_query({"status": {"$ne": "CANCELLED"}}, laundry_id)).to_list(length=None)
    md_fut = gatepasses_collection.find(scoped_query({"marked_delivered": {"$exists": True}}, laundry_id)).to_list(length=None)
    ret_fut = _get_returned_items_by_gate_pass(laundry_id)
    gp_docs, del_docs, md_docs, returned_by_gp = await asyncio.gather(
        gp_fut, del_fut, md_fut, ret_fut
    )

    items_map: Dict[str, dict] = {}

    for doc in gp_docs:
        try:
            gp = _decrypt_gp(doc)
            for item in gp.get("items", []):
                name = item["item_name"]
                if name not in items_map:
                    items_map[name] = {
                        "item_name": name,
                        "total_received": 0,
                        "total_delivered": 0,
                        "pending": 0,
                        "mismatch_count": 0,
                        "clients": set()
                    }
                items_map[name]["total_received"] += item.get("received_qty", 0)
                if item.get("difference", 0) != 0:
                    items_map[name]["mismatch_count"] += 1
                items_map[name]["clients"].add(gp.get("client_name", ""))
        except Exception:
            logger.warning("non-fatal error suppressed", exc_info=True)

    for doc in del_docs:
        try:
            dl = _decrypt_del(doc)
            for item in dl.get("items", []):
                name = item["item_name"]
                if name in items_map:
                    items_map[name]["total_delivered"] += item.get("quantity", 0)
        except Exception:
            logger.warning("non-fatal error suppressed", exc_info=True)

    # Gate passes completed via catch-up mark-delivered count as fully delivered.
    # Only add the un-recorded remainder per item so recorded deliveries on the
    # same gate pass are not double counted.
    decrypted_dels = []
    for doc in del_docs:
        try:
            decrypted_dels.append(_decrypt_del(doc))
        except Exception:
            continue
    recorded_by_gp = _delivered_by_pass_by_name(decrypted_dels)
    for doc in md_docs:
        try:
            gp = _decrypt_gp(doc)
            if not gp.get("marked_delivered"):
                continue
            recorded = recorded_by_gp.get(gp["id"], {})
            for item in gp.get("items", []):
                name = item["item_name"]
                extra = max(0, item.get("received_qty", 0) - recorded.get(name, 0))
                if name in items_map and extra > 0:
                    items_map[name]["total_delivered"] += extra
        except Exception:
            logger.warning("non-fatal error suppressed", exc_info=True)

    # Add returned items — returned by client, need re-sending
    returned_global = _flatten_returned_by_name(returned_by_gp)

    results = []
    for name, stats in items_map.items():
        ret_qty = returned_global.get(name, 0)
        stats["returned"] = ret_qty
        stats["pending"] = max(0, stats["total_received"] - stats["total_delivered"] + ret_qty)
        stats["client_count"] = len(stats["clients"])
        del stats["clients"]  # Remove the set before returning
        results.append(stats)

    return results


# --- 4. Gate Pass-wise Report ---
@router.get(
    "/reports/gatepass-wise",
    dependencies=[Depends(require_capability("dashboard:read"))],
)
async def get_gatepass_wise_report(
    current_user: dict = Depends(require_capability("dashboard:read")),
):
    laundry_id = _tid(current_user)
    gp_docs = await gatepasses_collection.find(scoped_query({}, laundry_id)).sort("receiving_date", -1).to_list(length=None)

    # Batched delivery lookup: fetch all non-cancelled deliveries for every
    # gate pass in a single query instead of one query per gate pass.
    gp_by_id: Dict[str, dict] = {}
    for doc in gp_docs:
        try:
            gp = _decrypt_gp(doc)
            gp_by_id[gp["id"]] = gp
        except Exception:
            continue
    del_docs = await deliveries_collection.find(
        scoped_query({"status": {"$ne": "CANCELLED"}}, laundry_id)
    ).to_list(length=None) if gp_by_id else []

    # A delivery that drew lines from two passes must appear under BOTH, and
    # contribute only the lines that came from each. Bucketing on the
    # document-level gate_pass_id (as this used to) listed the delivery once and
    # summed every line into the primary pass.
    dels_by_gp: Dict[str, List[dict]] = {}
    for d_doc in del_docs:
        try:
            dl = _decrypt_del(d_doc)
        except Exception:
            continue
        for gp_id in be.source_gate_pass_ids(dl):
            if gp_id in gp_by_id:
                dels_by_gp.setdefault(gp_id, []).append(dl)

    results = []

    for doc in gp_docs:
        try:
            gp = _decrypt_gp(doc)
            gp_id = gp["id"]

            total_received = sum(x.get("received_qty", 0) for x in gp.get("items", []))
            mismatch_count = sum(1 for x in gp.get("items", []) if x.get("difference", 0) != 0)

            del_ids = []
            total_delivered = 0
            for dl in dels_by_gp.get(gp_id, []):
                del_ids.append(dl["id"])
                total_delivered += sum(x.get("quantity", 0) for x in dl.get("items", []))
            if gp.get("marked_delivered"):
                total_delivered = max(total_delivered, total_received)

            results.append(
                {
                    "gate_pass_number": gp["gate_pass_number"],
                    "client_name": gp["client_name"],
                    "receiving_date": gp.get("receiving_date"),
                    "received_by": gp.get("received_by"),
                    "total_received": total_received,
                    "total_delivered": total_delivered,
                    "mismatch_count": mismatch_count,
                    "status": gp.get("status"),
                }
            )
        except Exception:
            logger.warning("non-fatal error suppressed", exc_info=True)

    return results


# --- 5. Billing Summary Report ---
@router.get(
    "/reports/billing",
    dependencies=[Depends(require_capability("dashboard:read"))],
)
async def get_billing_report(
    current_user: dict = Depends(require_capability("dashboard:read")),
):
    laundry_id = _tid(current_user)
    cursor = bills_collection.find(
        scoped_query({"payment_status": {"$ne": "CANCELLED"}}, laundry_id)
    )
    total_sales = 0.0
    pending_amount = 0.0
    paid_amount = 0.0
    outstanding_amt = 0.0

    async for doc in cursor:
        try:
            bill = _decrypt_bill(doc)
            total_sales += bill.get("grand_total", 0.0)
            paid_amount += bill.get("paid_amount", 0.0)
            outstanding_amt += bill.get("outstanding_amount", 0.0)
            if bill.get("payment_status") != "PAID":
                pending_amount += bill.get("outstanding_amount", 0.0)
        except Exception:
            logger.warning("non-fatal error suppressed", exc_info=True)

    return {
        "total_sales": money(total_sales),
        "pending_bills_amount": money(pending_amount),
        "paid_bills_amount": money(paid_amount),
        "outstanding_amount": money(outstanding_amt),
    }


# --- 6. Audit Logs ---
@router.get(
    "/audit-logs",
    dependencies=[Depends(require_capability("dashboard:read"))],
)
async def get_audit_logs(
    limit: int = Query(50, ge=1, le=200),
    current_user: dict = Depends(require_capability("dashboard:read")),
):
    laundry_id = _tid(current_user)
    is_platform = bool(current_user.get("platform_admin")) or current_user.get("role") == "PLATFORM_ADMIN"
    cursor = audit_collection.find().sort("timestamp", -1).limit(limit * 4)
    logs = []
    for doc in await cursor.to_list(length=None):
        if not await _audit_visible(doc, laundry_id, is_platform):
            continue
        doc["id"] = str(doc["_id"])
        del doc["_id"]
        logs.append(doc)
        if len(logs) >= limit:
            break
    return logs

