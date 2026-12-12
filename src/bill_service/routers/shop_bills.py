"""Shop-bill core endpoints.

Bill lifecycle, items, notes, tags, payments and attachments live here;
feature endpoints live in shop_bills_{legacy,templates,reporting}.py and
share this module's router via shop_bill_common.
"""

from ..auth_helper import require_capability
from ..database.main_db import bill_templates_collection, shop_bills_collection
from ..models import ShopBillBulkStatus, ShopBillCreate, ShopBillMerge, ShopBillPayment, ShopBillSplit, ShopBillUpdate
from ..money import add as money_add, money, sub as money_sub
from ..repositories.main_repository import bump_version, enqueue_delete, enqueue_sync
from ..router_utils import log_audit, parse_object_id
from ..services import idempotency
from ..services.hotel_code import prefix_bill_number
from ..services.manual_references import reserve_references
from ..tenancy import assert_same_laundry, owned_filter, resolve_laundry_id, scoped_query
from datetime import datetime, timedelta, timezone
from fastapi import Body, Depends, HTTPException, Query, Request, status
from typing import Optional
from uuid import uuid4
from .shop_bill_common import RECURRING_INTERVALS, SHOP_BILL_STATUSES, _as_dt, _build_bill_doc, _calc_item_line_total, _calc_totals, _cas_update_shop_bill, _create_bill_body, _dec, _dec_template, _enc, _find_bill, _generate_bill_number, _get_search_token, _prepare_items, _search_pattern, router
from . import shop_bill_common as _shop_bill_common
from . import shop_bills_legacy as _shop_bills_legacy
from . import shop_bills_templates as _shop_bills_templates
from . import shop_bills_reporting as _shop_bills_reporting
create_legacy_invoice = _shop_bills_legacy.create_legacy_invoice
delete_legacy_invoice = _shop_bills_legacy.delete_legacy_invoice
get_legacy_invoice = _shop_bills_legacy.get_legacy_invoice
list_legacy_invoices = _shop_bills_legacy.list_legacy_invoices
mark_legacy_invoice_paid = _shop_bills_legacy.mark_legacy_invoice_paid
print_legacy_invoice_data = _shop_bills_legacy.print_legacy_invoice_data
update_legacy_invoice = _shop_bills_legacy.update_legacy_invoice
create_template = _shop_bills_templates.create_template
delete_template = _shop_bills_templates.delete_template
dup_template = _shop_bills_templates.dup_template
get_template = _shop_bills_templates.get_template
list_templates = _shop_bills_templates.list_templates
tpl_usage = _shop_bills_templates.tpl_usage
update_tpl = _shop_bills_templates.update_tpl
advanced_search = _shop_bills_reporting.advanced_search
all_tags = _shop_bills_reporting.all_tags
api_info = _shop_bills_reporting.api_info
attention_needed = _shop_bills_reporting.attention_needed
audit_trail = _shop_bills_reporting.audit_trail
avg_value = _shop_bills_reporting.avg_value
bill_count = _shop_bills_reporting.bill_count
bill_diff = _shop_bills_reporting.bill_diff
bill_timeline = _shop_bills_reporting.bill_timeline
bills_by_client = _shop_bills_reporting.bills_by_client
bills_this_month = _shop_bills_reporting.bills_this_month
bills_this_week = _shop_bills_reporting.bills_this_week
bills_today = _shop_bills_reporting.bills_today
bulk_print = _shop_bills_reporting.bulk_print
by_number = _shop_bills_reporting.by_number
by_tag = _shop_bills_reporting.by_tag
client_cnt = _shop_bills_reporting.client_cnt
client_statement = _shop_bills_reporting.client_statement
collection_rate = _shop_bills_reporting.collection_rate
csv_ids = _shop_bills_reporting.csv_ids
daily_summary = _shop_bills_reporting.daily_summary
dashboard_summary = _shop_bills_reporting.dashboard_summary
date_range_stats = _shop_bills_reporting.date_range_stats
expiring_bills = _shop_bills_reporting.expiring_bills
export_csv = _shop_bills_reporting.export_csv
export_csv_selected = _shop_bills_reporting.export_csv_selected
export_summary = _shop_bills_reporting.export_summary
fulltext = _shop_bills_reporting.fulltext
health_check = _shop_bills_reporting.health_check
json_export = _shop_bills_reporting.json_export
list_archived = _shop_bills_reporting.list_archived
list_overdue = _shop_bills_reporting.list_overdue
lookup = _shop_bills_reporting.lookup
loyalty = _shop_bills_reporting.loyalty
monthly_summary = _shop_bills_reporting.monthly_summary
monthly_trends = _shop_bills_reporting.monthly_trends
pay_methods = _shop_bills_reporting.pay_methods
payment_history = _shop_bills_reporting.payment_history
payment_summary = _shop_bills_reporting.payment_summary
print_data = _shop_bills_reporting.print_data
projection = _shop_bills_reporting.projection
recent_activity = _shop_bills_reporting.recent_activity
schema_info = _shop_bills_reporting.schema_info
search_clients = _shop_bills_reporting.search_clients
stats_by_client = _shop_bills_reporting.stats_by_client
stats_by_status = _shop_bills_reporting.stats_by_status
stats_overview = _shop_bills_reporting.stats_overview
stats_revenue = _shop_bills_reporting.stats_revenue
tag_summary = _shop_bills_reporting.tag_summary
tax_report = _shop_bills_reporting.tax_report
top_items = _shop_bills_reporting.top_items
turnaround = _shop_bills_reporting.turnaround
versions = _shop_bills_reporting.versions
weekly_summary = _shop_bills_reporting.weekly_summary
yearly_summary = _shop_bills_reporting.yearly_summary

SENSITIVE_FIELDS = _shop_bill_common.SENSITIVE_FIELDS


# ══════════════════════════════════════════════════════════════════════════════
# Features 1-50
# ══════════════════════════════════════════════════════════════════════════════

@router.post("", status_code=status.HTTP_201_CREATED)
async def create_bill(
    payload: ShopBillCreate,
    current_user: dict = Depends(require_capability("bill:write")),
    request: Request = None,
):
    now = datetime.now(timezone.utc)
    laundry_id = resolve_laundry_id(current_user)
    auth_id = current_user.get("auth_id", "system")

    owns_key, replay = await idempotency.begin(
        request, auth_id, laundry_id, "shop_bill", shop_bills_collection
    )
    if replay is not None:
        return _dec(replay)
    try:
        return await _create_bill_body(payload, current_user, now, laundry_id, auth_id, request, owns_key)
    except Exception:
        if owns_key:
            await idempotency.clear(request, auth_id, laundry_id, "shop_bill")
        raise


@router.get("")
async def list_bills(
    skip: int = Query(0, ge=0),
    limit: int = Query(20, ge=1, le=500),
    status_filter: Optional[str] = Query(None, alias="status"),
    payment_status: Optional[str] = Query(None),
    client_name: Optional[str] = Query(None),
    search: Optional[str] = Query(None),
    sort_by: str = Query("created_at"),
    sort_order: str = Query("desc"),
    current_user: dict = Depends(require_capability("bill:read")),
):
    query: dict = {}
    if status_filter:
        query["status"] = status_filter
    if payment_status:
        query["payment_status"] = payment_status
    if client_name:
        query["client_name_search"] = _get_search_token(client_name)
    if search:
        query["$or"] = [
            {"bill_number": {"$regex": _search_pattern(search), "$options": "i"}},
            {"client_name_search": {"$regex": _get_search_token(search), "$options": "i"}},
            {"notes": {"$regex": _search_pattern(search), "$options": "i"}},
        ]

    sort_field = sort_by if sort_by in ("created_at", "updated_at", "grand_total", "bill_number") else "created_at"
    direction = 1 if str(sort_order).lower() == "asc" else -1

    query = scoped_query(query, resolve_laundry_id(current_user))
    total = await shop_bills_collection.count_documents(query)
    items = []
    async for doc in (
        shop_bills_collection.find(query).sort(sort_field, direction).skip(skip).limit(limit)
    ):
        items.append(_dec(doc))

    return {"items": items, "total": total}


@router.patch("/{bill_id}")
async def update_bill(
    bill_id: str,
    payload: ShopBillUpdate,
    current_user: dict = Depends(require_capability("bill:write")),
):
    raw = await _find_bill(bill_id, resolve_laundry_id(current_user))
    doc = _dec(raw)

    if doc.get("locked"):
        raise HTTPException(status_code=400, detail="Cannot modify a locked bill")

    now = datetime.now(timezone.utc)

    def _build(dec: dict):
        if dec.get("locked"):
            raise HTTPException(status_code=400, detail="Cannot modify a locked bill")
        update_fields: dict = {}
        for field in ("status", "payment_status", "notes", "delivery_date", "discounts", "transport_fee", "taxes", "tags", "locked"):
            val = getattr(payload, field)
            if val is not None:
                update_fields[field] = val

        if payload.items is not None:
            items = [i.model_dump() for i in payload.items]
            _prepare_items(items)
            update_fields["items"] = items

        existing_items = update_fields.get("items", dec.get("items", []))
        discounts = update_fields.get("discounts", dec.get("discounts", 0)) or 0
        transport_fee = update_fields.get("transport_fee", dec.get("transport_fee", 0)) or 0
        taxes = update_fields.get("taxes", dec.get("taxes", 0)) or 0
        totals = _calc_totals(existing_items, discounts, transport_fee, taxes)

        update_fields["total_quantity"] = totals["total_quantity"]
        update_fields["total_amount"] = totals["total_amount"]
        update_fields["grand_total"] = totals["grand_total"]
        update_fields["outstanding_amount"] = money_sub(
            totals["grand_total"], dec.get("paid_amount", 0)
        )
        update_fields["updated_at"] = now
        return update_fields, None

    if not any(
        getattr(payload, f) is not None
        for f in ("status", "payment_status", "notes", "delivery_date", "discounts", "transport_fee", "taxes", "tags", "locked", "items")
    ):
        raise HTTPException(status_code=400, detail="No fields to update")

    _, committed = await _cas_update_shop_bill(raw, _build)
    if not committed:
        raise HTTPException(status_code=400, detail="No fields to update")

    new_version = await bump_version("shop_bill", raw["_id"])
    await enqueue_sync("shop_bill", raw["_id"], new_version)

    await log_audit(
        current_user.get("auth_id", "system"),
        "BILL_UPDATE",
        "shop_bill",
        str(raw["_id"]),
        details={"edited_fields": [f for f in ("status", "payment_status", "notes", "delivery_date", "discounts", "transport_fee", "taxes", "tags", "locked", "items") if getattr(payload, f) is not None]},
    )

    updated = await shop_bills_collection.find_one({"_id": raw["_id"]})
    return _dec(updated)


@router.delete("/{bill_id}")
async def delete_bill(
    bill_id: str,
    current_user: dict = Depends(require_capability("bill:write")),
):
    raw = await _find_bill(bill_id, resolve_laundry_id(current_user))
    doc = _dec(raw)

    if doc.get("locked"):
        raise HTTPException(status_code=400, detail="Cannot delete a locked bill")

    # Bump before deleting: bump_version needs the document to still exist.
    new_version = await bump_version("shop_bill", raw["_id"])
    await shop_bills_collection.delete_one(owned_filter(raw["_id"], resolve_laundry_id(current_user)))
    await enqueue_delete("shop_bill", raw["_id"], new_version)

    await log_audit(
        current_user.get("auth_id", "system"),
        "BILL_DELETE",
        "shop_bill",
        str(raw["_id"]),
    )
    return {"message": "Bill deleted"}


@router.post("/{bill_id}/status")
async def change_status(
    bill_id: str,
    body: dict = Body(...),
    current_user: dict = Depends(require_capability("bill:write")),
):
    new_status = body.get("status", "")
    if new_status not in SHOP_BILL_STATUSES:
        raise HTTPException(status_code=400, detail=f"Invalid status. Must be one of {SHOP_BILL_STATUSES}")

    raw = await _find_bill(bill_id, resolve_laundry_id(current_user))
    now = datetime.now(timezone.utc)

    def _build(dec: dict):
        return {"status": new_status, "updated_at": now}, None

    await _cas_update_shop_bill(raw, _build)

    new_version = await bump_version("shop_bill", raw["_id"])
    await enqueue_sync("shop_bill", raw["_id"], new_version)

    await log_audit(
        current_user.get("auth_id", "system"),
        "BILL_STATUS_CHANGE",
        "shop_bill",
        str(raw["_id"]),
        details={"new_status": new_status},
    )
    return _dec(await shop_bills_collection.find_one({"_id": raw["_id"]}))


@router.post("/{bill_id}/lock")
async def lock_bill(
    bill_id: str,
    current_user: dict = Depends(require_capability("bill:write")),
):
    raw = await _find_bill(bill_id, resolve_laundry_id(current_user))
    now = datetime.now(timezone.utc)

    await shop_bills_collection.update_one(
        {"_id": raw["_id"]},
        {"$set": {"locked": True, "updated_at": now}},
    )

    new_version = await bump_version("shop_bill", raw["_id"])
    await enqueue_sync("shop_bill", raw["_id"], new_version)

    await log_audit(
        current_user.get("auth_id", "system"),
        "BILL_LOCK",
        "shop_bill",
        str(raw["_id"]),
    )
    return _dec(await shop_bills_collection.find_one({"_id": raw["_id"]}))


@router.post("/{bill_id}/unlock")
async def unlock_bill(
    bill_id: str,
    current_user: dict = Depends(require_capability("bill:write")),
):
    raw = await _find_bill(bill_id, resolve_laundry_id(current_user))
    now = datetime.now(timezone.utc)

    await shop_bills_collection.update_one(
        {"_id": raw["_id"]},
        {"$set": {"locked": False, "updated_at": now}},
    )

    new_version = await bump_version("shop_bill", raw["_id"])
    await enqueue_sync("shop_bill", raw["_id"], new_version)

    await log_audit(
        current_user.get("auth_id", "system"),
        "BILL_UNLOCK",
        "shop_bill",
        str(raw["_id"]),
    )
    return _dec(await shop_bills_collection.find_one({"_id": raw["_id"]}))


@router.post("/{bill_id}/record-payment")
async def record_payment(
    bill_id: str,
    payload: ShopBillPayment,
    current_user: dict = Depends(require_capability("bill:write")),
    request: Request = None,
):
    laundry_id = resolve_laundry_id(current_user)
    raw = await _find_bill(bill_id, laundry_id)
    auth_id = current_user.get("auth_id", "system")

    owns_key, replay = await idempotency.begin(
        request, auth_id, laundry_id, "shop_bill_payment", shop_bills_collection
    )
    if replay is not None:
        return _dec(replay)

    now = datetime.now(timezone.utc)
    payment_entry = {
        "amount": payload.amount,
        "payment_method": payload.payment_method,
        "payment_date": payload.payment_date.isoformat() if isinstance(payload.payment_date, datetime) else str(payload.payment_date),
        "reference": payload.reference,
        "notes": payload.notes,
        "recorded_at": now.isoformat(),
    }

    def _build(dec: dict):
        if dec.get("payment_status") in ("PAID", "CANCELLED", "REFUNDED"):
            raise HTTPException(status_code=400, detail="Cannot record payment on this bill")

        outstanding = dec.get("outstanding_amount", 0) or 0
        if payload.amount > outstanding + 0.01:
            raise HTTPException(status_code=400, detail=f"Payment amount {payload.amount} exceeds outstanding {outstanding}")

        new_paid = money_add(dec.get("paid_amount", 0), payload.amount)
        new_outstanding = money_sub(dec.get("grand_total", 0), new_paid)
        if new_outstanding < 0.01:
            new_outstanding = 0.0
            new_payment_status = "PAID"
        elif new_paid > 0:
            new_payment_status = "PARTIALLY_PAID"
        else:
            new_payment_status = dec.get("payment_status", "PENDING")

        return {
            "paid_amount": new_paid,
            "outstanding_amount": new_outstanding,
            "payment_status": new_payment_status,
            "updated_at": now,
        }, {"payments": payment_entry}

    try:
        await _cas_update_shop_bill(raw, _build)
    except Exception:
        if owns_key:
            await idempotency.clear(request, auth_id, laundry_id, "shop_bill_payment")
        raise

    if owns_key:
        await idempotency.record_created(
            request, auth_id, "shop_bill_payment", str(raw["_id"]), laundry_id
        )

    new_version = await bump_version("shop_bill", raw["_id"])
    await enqueue_sync("shop_bill", raw["_id"], new_version)

    await log_audit(
        current_user.get("auth_id", "system"),
        "BILL_PAYMENT_RECORD",
        "shop_bill",
        str(raw["_id"]),
        details={"amount": payload.amount, "method": payload.payment_method},
    )
    return _dec(await shop_bills_collection.find_one({"_id": raw["_id"]}))


@router.post("/{bill_id}/split-bill")
async def split_bill(
    bill_id: str,
    payload: ShopBillSplit,
    current_user: dict = Depends(require_capability("bill:write")),
):
    raw = await _find_bill(bill_id, resolve_laundry_id(current_user))
    doc = _dec(raw)

    if doc.get("locked"):
        raise HTTPException(status_code=400, detail="Cannot split a locked bill")

    indices = sorted(payload.item_indices, reverse=True)
    items_check = doc.get("items", [])
    if any(i < 0 or i >= len(items_check) for i in indices):
        raise HTTPException(status_code=400, detail="Invalid item index")

    now = datetime.now(timezone.utc)
    moved_items: list = []

    def _build(dec: dict):
        if dec.get("locked"):
            raise HTTPException(status_code=400, detail="Cannot split a locked bill")
        items = list(dec.get("items", []))
        moved = []
        for idx in indices:
            moved.append(items.pop(idx))
        remaining_totals = _calc_totals(items, dec.get("discounts", 0), dec.get("transport_fee", 0), dec.get("taxes", 0))
        set_fields = {
            "items": items,
            "total_quantity": remaining_totals["total_quantity"],
            "total_amount": remaining_totals["total_amount"],
            "grand_total": remaining_totals["grand_total"],
            "outstanding_amount": money_sub(remaining_totals["grand_total"], dec.get("paid_amount", 0)),
            "updated_at": now,
        }
        moved_items.clear()
        moved_items.extend(moved)
        return set_fields, None

    await _cas_update_shop_bill(raw, _build)

    moved_totals_data = _calc_totals(moved_items)
    moved_grand = moved_totals_data["grand_total"]
    new_bn = await _generate_bill_number()

    new_doc = {
        "laundry_id": raw.get("laundry_id") or resolve_laundry_id(current_user),
        "bill_number": new_bn,
        "client_name": doc.get("client_name", ""),
        "client_name_search": _get_search_token(doc.get("client_name", "")),
        "quotation_id": doc.get("quotation_id"),
        "items": moved_items,
        "total_quantity": moved_totals_data["total_quantity"],
        "total_amount": moved_totals_data["total_amount"],
        "discounts": 0,
        "transport_fee": 0,
        "taxes": 0,
        "grand_total": moved_grand,
        "status": "PENDING",
        "payment_status": "DRAFT",
        "paid_amount": 0,
        "outstanding_amount": moved_grand,
        "notes": f"Split from bill {doc.get('bill_number', '')}",
        "notes_history": [],
        "delivery_date": None,
        "tags": [],
        "locked": False,
        "is_recurring": False,
        "recurring_interval": None,
        "recurring_end_date": None,
        "parent_bill_id": str(raw["_id"]),
        "created_at": now,
        "updated_at": now,
    }

    result = await shop_bills_collection.insert_one(_enc(new_doc))
    new_doc["id"] = str(result.inserted_id)

    new_version = await bump_version("shop_bill", result.inserted_id)
    await enqueue_sync("shop_bill", result.inserted_id, new_version)

    await log_audit(
        current_user.get("auth_id", "system"),
        "BILL_SPLIT",
        "shop_bill",
        str(raw["_id"]),
        details={"new_bill_number": new_bn, "items_moved": len(moved_items)},
    )
    return {"original": _dec(await shop_bills_collection.find_one({"_id": raw["_id"]})), "new_bill": _dec(new_doc)}


@router.post("/{bill_id}/merge-bills")
async def merge_bills(
    bill_id: str,
    payload: ShopBillMerge,
    current_user: dict = Depends(require_capability("bill:write")),
):
    raw = await _find_bill(bill_id, resolve_laundry_id(current_user))
    base = _dec(raw)

    if base.get("locked"):
        raise HTTPException(status_code=400, detail="Cannot merge into a locked bill")

    now = datetime.now(timezone.utc)
    other_items: list = []
    merged_ids = [bill_id]

    for other_id in payload.bill_ids:
        if other_id == bill_id:
            continue
        other_raw = await _find_bill(other_id, resolve_laundry_id(current_user))
        other_doc = _dec(other_raw)

        if other_doc.get("locked"):
            raise HTTPException(status_code=400, detail=f"Bill {other_id} is locked")

        other_items.extend(other_doc.get("items", []))
        merged_ids.append(other_id)

    def _build(dec: dict):
        if dec.get("locked"):
            raise HTTPException(status_code=400, detail="Cannot merge into a locked bill")
        all_items = list(dec.get("items", [])) + [dict(i) for i in other_items]
        _prepare_items(all_items)
        totals = _calc_totals(all_items, dec.get("discounts", 0), dec.get("transport_fee", 0), dec.get("taxes", 0))
        return {
            "items": all_items,
            "total_quantity": totals["total_quantity"],
            "total_amount": totals["total_amount"],
            "grand_total": totals["grand_total"],
            "outstanding_amount": money_sub(totals["grand_total"], dec.get("paid_amount", 0)),
            "updated_at": now,
        }, None

    await _cas_update_shop_bill(raw, _build)

    new_version = await bump_version("shop_bill", raw["_id"])
    await enqueue_sync("shop_bill", raw["_id"], new_version)

    await log_audit(
        current_user.get("auth_id", "system"),
        "BILL_MERGE",
        "shop_bill",
        str(raw["_id"]),
        details={"merged_ids": merged_ids},
    )
    return _dec(await shop_bills_collection.find_one({"_id": raw["_id"]}))


@router.post("/{bill_id}/duplicate")
async def duplicate_bill(
    bill_id: str,
    current_user: dict = Depends(require_capability("bill:write")),
):
    src = await _find_bill(bill_id, resolve_laundry_id(current_user))
    src_doc = _dec(src)
    now = datetime.now(timezone.utc)

    items = [i.copy() for i in src_doc.get("items", [])]
    _prepare_items(items)
    totals = _calc_totals(items)
    new_bn = await _generate_bill_number()

    doc = {
        "laundry_id": src_doc.get("laundry_id") or resolve_laundry_id(current_user),
        "bill_number": new_bn,
        "client_name": src_doc.get("client_name", ""),
        "client_name_search": _get_search_token(src_doc.get("client_name", "")),
        "quotation_id": src_doc.get("quotation_id"),
        "items": items,
        "total_quantity": totals["total_quantity"],
        "total_amount": totals["total_amount"],
        "discounts": 0,
        "transport_fee": 0,
        "taxes": 0,
        "grand_total": totals["grand_total"],
        "status": "PENDING",
        "payment_status": "DRAFT",
        "paid_amount": 0,
        "outstanding_amount": totals["grand_total"],
        "notes": f"Duplicated from {src_doc.get('bill_number', '')}",
        "notes_history": [],
        "delivery_date": None,
        "tags": [],
        "locked": False,
        "is_recurring": False,
        "recurring_interval": None,
        "recurring_end_date": None,
        "parent_bill_id": str(src["_id"]),
        "created_at": now,
        "updated_at": now,
    }

    result = await shop_bills_collection.insert_one(_enc(doc))
    doc["id"] = str(result.inserted_id)

    new_version = await bump_version("shop_bill", result.inserted_id)
    await enqueue_sync("shop_bill", result.inserted_id, new_version)

    await log_audit(
        current_user.get("auth_id", "system"),
        "BILL_DUPLICATE",
        "shop_bill",
        doc["id"],
    )
    return _dec(doc)


@router.post("/{bill_id}/make-recurring")
async def make_recurring(
    bill_id: str,
    body: dict = Body(...),
    current_user: dict = Depends(require_capability("bill:write")),
):
    interval = body.get("recurring_interval", "MONTHLY")
    if interval not in RECURRING_INTERVALS:
        raise HTTPException(status_code=400, detail=f"Invalid interval. Must be one of {RECURRING_INTERVALS}")

    raw = await _find_bill(bill_id, resolve_laundry_id(current_user))
    now = datetime.now(timezone.utc)

    def _build(dec: dict):
        return {
            "is_recurring": True,
            "recurring_interval": interval,
            "recurring_end_date": body.get("recurring_end_date"),
            "updated_at": now,
        }, None

    await _cas_update_shop_bill(raw, _build)

    new_version = await bump_version("shop_bill", raw["_id"])
    await enqueue_sync("shop_bill", raw["_id"], new_version)

    await log_audit(
        current_user.get("auth_id", "system"),
        "BILL_MAKE_RECURRING",
        "shop_bill",
        str(raw["_id"]),
        details={"interval": interval},
    )
    return _dec(await shop_bills_collection.find_one({"_id": raw["_id"]}))


@router.post("/{bill_id}/cancel-recurring")
async def cancel_recurring(
    bill_id: str,
    current_user: dict = Depends(require_capability("bill:write")),
):
    raw = await _find_bill(bill_id, resolve_laundry_id(current_user))
    now = datetime.now(timezone.utc)

    def _build(dec: dict):
        return {
            "is_recurring": False,
            "recurring_interval": None,
            "recurring_end_date": None,
            "updated_at": now,
        }, None

    await _cas_update_shop_bill(raw, _build)

    new_version = await bump_version("shop_bill", raw["_id"])
    await enqueue_sync("shop_bill", raw["_id"], new_version)

    await log_audit(
        current_user.get("auth_id", "system"),
        "BILL_CANCEL_RECURRING",
        "shop_bill",
        str(raw["_id"]),
    )
    return _dec(await shop_bills_collection.find_one({"_id": raw["_id"]}))


@router.get("/recurring/due")
async def get_recurring_due(
    current_user: dict = Depends(require_capability("bill:read")),
):
    now = datetime.now(timezone.utc)
    dm = {
        "DAILY": timedelta(days=1),
        "WEEKLY": timedelta(weeks=1),
        "BIWEEKLY": timedelta(weeks=2),
        "MONTHLY": timedelta(days=30),
    }

    due = []
    laundry_id = resolve_laundry_id(current_user)
    async for raw in shop_bills_collection.find(scoped_query({"is_recurring": True}, laundry_id)):
        doc = _dec(raw)
        end_date = doc.get("recurring_end_date")
        if end_date and isinstance(end_date, str):
            try:
                end_date = datetime.fromisoformat(end_date)
            except (ValueError, TypeError):
                end_date = None
        if end_date and now > end_date:
            continue

        interval = doc.get("recurring_interval", "MONTHLY")
        last_date = doc.get("updated_at") or doc.get("created_at", now)
        if isinstance(last_date, str):
            try:
                last_date = datetime.fromisoformat(last_date)
            except (ValueError, TypeError):
                last_date = now

        next_due = last_date + dm.get(interval, timedelta(days=30))
        if next_due <= now:
            due.append({
                "bill_number": doc.get("bill_number"),
                "client_name": doc.get("client_name"),
                "interval": interval,
                "grand_total": doc.get("grand_total", 0),
                "next_due": next_due.isoformat(),
            })

    return {"items": due, "total": len(due)}


@router.post("/quick-bill", status_code=status.HTTP_201_CREATED)
async def quick_bill(
    body: dict = Body(...),
    current_user: dict = Depends(require_capability("bill:write")),
):
    now = datetime.now(timezone.utc)
    bn = await _generate_bill_number()
    laundry_id = resolve_laundry_id(current_user)

    items = [dict(i) for i in (body.get("items", []) or [])]
    if not items and body.get("template_id"):
        tpl_raw = await bill_templates_collection.find_one({"_id": parse_object_id(body["template_id"], "Template ID")})
        assert_same_laundry(tpl_raw, laundry_id, "Template")
        if tpl_raw:
            tpl = _dec_template(tpl_raw)
            items = [dict(i) for i in tpl.get("items", [])]
            await bill_templates_collection.update_one({"_id": tpl_raw["_id"]}, {"$inc": {"use_count": 1}})
    _prepare_items(items)
    totals = _calc_totals(items)
    grand_total = totals["grand_total"]

    doc = {
        "laundry_id": resolve_laundry_id(current_user),
        "bill_number": bn,
        "client_name": body.get("client_name", ""),
        "client_name_search": _get_search_token(body.get("client_name", "")),
        "quotation_id": None,
        "items": items,
        "total_quantity": totals["total_quantity"],
        "total_amount": totals["total_amount"],
        "discounts": 0,
        "transport_fee": 0,
        "taxes": 0,
        "grand_total": grand_total,
        "status": "PENDING",
        "payment_status": "DRAFT",
        "paid_amount": 0,
        "outstanding_amount": grand_total,
        "notes": body.get("notes"),
        "notes_history": [],
        "delivery_date": None,
        "tags": [],
        "locked": False,
        "is_recurring": False,
        "recurring_interval": None,
        "recurring_end_date": None,
        "parent_bill_id": None,
        "created_at": now,
        "updated_at": now,
    }

    result = await shop_bills_collection.insert_one(_enc(doc))
    doc["id"] = str(result.inserted_id)

    new_version = await bump_version("shop_bill", result.inserted_id)
    await enqueue_sync("shop_bill", result.inserted_id, new_version)

    await log_audit(
        current_user.get("auth_id", "system"),
        "BILL_QUICK_CREATE",
        "shop_bill",
        doc["id"],
    )
    return _dec(doc)


@router.post("/manual-bill", status_code=status.HTTP_201_CREATED)
async def manual_bill(
    body: dict = Body(...),
    current_user: dict = Depends(require_capability("bill:write")),
):
    now = datetime.now(timezone.utc)
    bn = await _generate_bill_number()

    doc = _build_bill_doc(body, bn, now)
    doc["laundry_id"] = resolve_laundry_id(current_user)
    doc["status"] = body.get("status", "PENDING")
    doc["payment_status"] = body.get("payment_status", "DRAFT")
    doc["client_name_search"] = _get_search_token(doc.get("client_name", ""))

    result = await shop_bills_collection.insert_one(_enc(doc))
    doc["id"] = str(result.inserted_id)

    new_version = await bump_version("shop_bill", result.inserted_id)
    await enqueue_sync("shop_bill", result.inserted_id, new_version)

    await log_audit(
        current_user.get("auth_id", "system"),
        "BILL_MANUAL_CREATE",
        "shop_bill",
        doc["id"],
    )
    return _dec(doc)


@router.post("/{bill_id}/notes")
async def update_notes(
    bill_id: str,
    body: dict = Body(...),
    current_user: dict = Depends(require_capability("bill:write")),
):
    raw = await _find_bill(bill_id, resolve_laundry_id(current_user))
    now = datetime.now(timezone.utc)
    new_notes = body.get("notes", "")

    def _build(dec: dict):
        history = list(dec.get("notes_history", []))
        history.append({
            "old_notes": dec.get("notes", ""),
            "new_notes": new_notes,
            "category": body.get("category", "general"),
            "changed_by": current_user.get("auth_id", "system"),
            "changed_at": now.isoformat(),
        })
        return {"notes": new_notes, "notes_history": history, "updated_at": now}, None

    await _cas_update_shop_bill(raw, _build)

    new_version = await bump_version("shop_bill", raw["_id"])
    await enqueue_sync("shop_bill", raw["_id"], new_version)

    await log_audit(
        current_user.get("auth_id", "system"),
        "BILL_NOTES_UPDATE",
        "shop_bill",
        str(raw["_id"]),
    )
    return _dec(await shop_bills_collection.find_one({"_id": raw["_id"]}))


@router.get("/{bill_id}/notes-history")
async def get_notes_history(
    bill_id: str,
    current_user: dict = Depends(require_capability("bill:read")),
):
    doc = await _find_bill(bill_id, resolve_laundry_id(current_user))
    dec = _dec(doc)
    return {"notes_history": dec.get("notes_history", [])}


@router.post("/{bill_id}/tag")
async def add_tag(
    bill_id: str,
    body: dict = Body(...),
    current_user: dict = Depends(require_capability("bill:write")),
):
    raw = await _find_bill(bill_id, resolve_laundry_id(current_user))
    now = datetime.now(timezone.utc)
    tag = body.get("tag", "").strip()

    if not tag:
        raise HTTPException(status_code=400, detail="Tag cannot be empty")

    def _build(dec: dict):
        tags = list(dec.get("tags", []))
        if tag not in tags:
            tags.append(tag)
        return {"tags": tags, "updated_at": now}, None

    await _cas_update_shop_bill(raw, _build)

    new_version = await bump_version("shop_bill", raw["_id"])
    await enqueue_sync("shop_bill", raw["_id"], new_version)

    await log_audit(current_user.get("auth_id", "system"), "BILL_TAG_ADD", "shop_bill", bill_id, {"tag": tag})

    return _dec(await shop_bills_collection.find_one({"_id": raw["_id"]}))


@router.delete("/{bill_id}/tag/{tag}")
async def remove_tag(
    bill_id: str,
    tag: str,
    current_user: dict = Depends(require_capability("bill:write")),
):
    raw = await _find_bill(bill_id, resolve_laundry_id(current_user))
    now = datetime.now(timezone.utc)

    def _build(dec: dict):
        tags = [t for t in dec.get("tags", []) if t != tag]
        return {"tags": tags, "updated_at": now}, None

    await _cas_update_shop_bill(raw, _build)

    new_version = await bump_version("shop_bill", raw["_id"])
    await enqueue_sync("shop_bill", raw["_id"], new_version)

    await log_audit(current_user.get("auth_id", "system"), "BILL_TAG_REMOVE", "shop_bill", bill_id, {"tag": tag})

    return _dec(await shop_bills_collection.find_one({"_id": raw["_id"]}))


@router.post("/{bill_id}/item")
async def add_item(
    bill_id: str,
    body: dict = Body(...),
    current_user: dict = Depends(require_capability("bill:write")),
):
    raw = await _find_bill(bill_id, resolve_laundry_id(current_user))
    doc = _dec(raw)
    if doc.get("locked"):
        raise HTTPException(status_code=400, detail="Cannot modify a locked bill")

    now = datetime.now(timezone.utc)
    new_item = {
        "item_name": body.get("item_name", ""),
        "specification": body.get("specification"),
        "category": body.get("category"),
        "unit_price": body.get("unit_price", 0),
        "quantity": body.get("quantity", 1),
        "discount": body.get("discount", 0),
        "discount_type": body.get("discount_type", "FIXED"),
    }
    new_item["line_total"] = _calc_item_line_total(new_item)

    def _build(dec: dict):
        if dec.get("locked"):
            raise HTTPException(status_code=400, detail="Cannot modify a locked bill")
        items = list(dec.get("items", [])) + [dict(new_item)]
        _prepare_items(items)
        totals = _calc_totals(items, dec.get("discounts", 0), dec.get("transport_fee", 0), dec.get("taxes", 0))
        return {
            "items": items,
            "total_quantity": totals["total_quantity"],
            "total_amount": totals["total_amount"],
            "grand_total": totals["grand_total"],
            "outstanding_amount": money_sub(totals["grand_total"], dec.get("paid_amount", 0)),
            "updated_at": now,
        }, None

    await _cas_update_shop_bill(raw, _build)

    new_version = await bump_version("shop_bill", raw["_id"])
    await enqueue_sync("shop_bill", raw["_id"], new_version)

    await log_audit(current_user.get("auth_id", "system"), "BILL_ITEM_ADD", "shop_bill", bill_id, {"item_name": new_item.get("item_name"), "quantity": new_item.get("quantity")})

    return _dec(await shop_bills_collection.find_one({"_id": raw["_id"]}))


@router.delete("/{bill_id}/item/{item_index}")
async def remove_item(
    bill_id: str,
    item_index: int,
    current_user: dict = Depends(require_capability("bill:write")),
):
    raw = await _find_bill(bill_id, resolve_laundry_id(current_user))
    doc = _dec(raw)
    if doc.get("locked"):
        raise HTTPException(status_code=400, detail="Cannot modify a locked bill")

    items = doc.get("items", [])
    if item_index < 0 or item_index >= len(items):
        raise HTTPException(status_code=400, detail="Invalid item index")

    now = datetime.now(timezone.utc)

    def _build(dec: dict):
        if dec.get("locked"):
            raise HTTPException(status_code=400, detail="Cannot modify a locked bill")
        current = list(dec.get("items", []))
        if item_index < 0 or item_index >= len(current):
            raise HTTPException(status_code=400, detail="Invalid item index")
        current.pop(item_index)
        _prepare_items(current)
        totals = _calc_totals(current, dec.get("discounts", 0), dec.get("transport_fee", 0), dec.get("taxes", 0))
        return {
            "items": current,
            "total_quantity": totals["total_quantity"],
            "total_amount": totals["total_amount"],
            "grand_total": totals["grand_total"],
            "outstanding_amount": money_sub(totals["grand_total"], dec.get("paid_amount", 0)),
            "updated_at": now,
        }, None

    await _cas_update_shop_bill(raw, _build)

    new_version = await bump_version("shop_bill", raw["_id"])
    await enqueue_sync("shop_bill", raw["_id"], new_version)

    await log_audit(current_user.get("auth_id", "system"), "BILL_ITEM_REMOVE", "shop_bill", bill_id, {"item_index": item_index})

    return _dec(await shop_bills_collection.find_one({"_id": raw["_id"]}))


@router.post("/bulk-status")
async def bulk_status(
    payload: ShopBillBulkStatus,
    current_user: dict = Depends(require_capability("bill:write")),
):
    if payload.status not in SHOP_BILL_STATUSES:
        raise HTTPException(status_code=400, detail=f"Invalid status: {payload.status}")

    now = datetime.now(timezone.utc)
    updated = 0

    laundry_id = resolve_laundry_id(current_user)
    for bid in payload.bill_ids:
        raw = await shop_bills_collection.find_one({"_id": parse_object_id(bid, "Bill ID")})
        if not raw:
            continue
        try:
            assert_same_laundry(raw, laundry_id, "Shop bill")
        except HTTPException:
            continue
        try:
            def _build(dec: dict):
                if dec.get("locked"):
                    return None
                return {"status": payload.status, "updated_at": now}, None

            if not (await _cas_update_shop_bill(raw, _build))[1]:
                continue
        except HTTPException as exc:
            if exc.status_code == status.HTTP_409_CONFLICT:
                raise
            continue
        vi = await bump_version("shop_bill", raw["_id"])
        await enqueue_sync("shop_bill", raw["_id"], vi)
        updated += 1

    await log_audit(
        current_user.get("auth_id", "system"),
        "BILL_BULK_STATUS",
        "shop_bill",
        "multiple",
        details={"count": updated, "status": payload.status},
    )
    return {"updated": updated}


@router.post("/bulk-delete")
async def bulk_delete(
    body: dict = Body(...),
    current_user: dict = Depends(require_capability("bill:write")),
):
    bill_ids = body.get("bill_ids", [])
    deleted = 0
    laundry_id = resolve_laundry_id(current_user)

    for bid in bill_ids:
        raw = await shop_bills_collection.find_one({"_id": parse_object_id(bid, "Bill ID")})
        if not raw:
            continue
        try:
            assert_same_laundry(raw, laundry_id, "Shop bill")
        except HTTPException:
            continue
        doc = _dec(raw)
        if doc.get("locked"):
            continue

        vi = await bump_version("shop_bill", raw["_id"])
        await shop_bills_collection.delete_one({"_id": raw["_id"]})
        await enqueue_delete("shop_bill", raw["_id"], vi)
        deleted += 1

    await log_audit(
        current_user.get("auth_id", "system"),
        "BILL_BULK_DELETE",
        "shop_bill",
        "multiple",
        details={"count": deleted},
    )
    return {"deleted": deleted}


@router.post("/{bill_id}/mark-delivered")
async def mark_delivered(
    bill_id: str,
    current_user: dict = Depends(require_capability("bill:write")),
):
    raw = await _find_bill(bill_id, resolve_laundry_id(current_user))
    now = datetime.now(timezone.utc)

    def _build(dec: dict):
        return {"status": "DELIVERED", "updated_at": now}, None

    await _cas_update_shop_bill(raw, _build)

    new_version = await bump_version("shop_bill", raw["_id"])
    await enqueue_sync("shop_bill", raw["_id"], new_version)

    await log_audit(
        current_user.get("auth_id", "system"),
        "BILL_MARK_DELIVERED",
        "shop_bill",
        str(raw["_id"]),
    )
    return _dec(await shop_bills_collection.find_one({"_id": raw["_id"]}))


# ══════════════════════════════════════════════════════════════════════════════
# Features 51-100
# ══════════════════════════════════════════════════════════════════════════════

@router.patch("/{bill_id}/transport-fee")
async def update_transport_fee(bill_id: str, body: dict = Body(...), current_user: dict = Depends(require_capability("bill:write"))):
    raw = await _find_bill(bill_id, resolve_laundry_id(current_user))
    now = datetime.now(timezone.utc); new_fee = body.get("transport_fee", 0)
    def _build(dec: dict):
        if dec.get("locked"): raise HTTPException(status_code=400, detail="Cannot modify a locked bill")
        totals = _calc_totals(dec.get("items", []), dec.get("discounts", 0), new_fee, dec.get("taxes", 0))
        return {"transport_fee": new_fee, "total_quantity": totals["total_quantity"], "total_amount": totals["total_amount"], "grand_total": totals["grand_total"], "outstanding_amount": money_sub(totals["grand_total"], dec.get("paid_amount", 0)), "updated_at": now}, None
    await _cas_update_shop_bill(raw, _build)
    v = await bump_version("shop_bill", raw["_id"]); await enqueue_sync("shop_bill", raw["_id"], v)
    await log_audit(current_user.get("auth_id", "system"), "BILL_TRANSPORT_FEE", "shop_bill", bill_id, {"transport_fee": new_fee})
    return _dec(await shop_bills_collection.find_one({"_id": raw["_id"]}))


@router.patch("/{bill_id}/taxes")
async def update_taxes(bill_id: str, body: dict = Body(...), current_user: dict = Depends(require_capability("bill:write"))):
    raw = await _find_bill(bill_id, resolve_laundry_id(current_user))
    now = datetime.now(timezone.utc); new_taxes = body.get("taxes", 0)
    def _build(dec: dict):
        if dec.get("locked"): raise HTTPException(status_code=400, detail="Cannot modify a locked bill")
        totals = _calc_totals(dec.get("items", []), dec.get("discounts", 0), dec.get("transport_fee", 0), new_taxes)
        return {"taxes": new_taxes, "total_quantity": totals["total_quantity"], "total_amount": totals["total_amount"], "grand_total": totals["grand_total"], "outstanding_amount": money_sub(totals["grand_total"], dec.get("paid_amount", 0)), "updated_at": now}, None
    await _cas_update_shop_bill(raw, _build)
    v = await bump_version("shop_bill", raw["_id"]); await enqueue_sync("shop_bill", raw["_id"], v)
    await log_audit(current_user.get("auth_id", "system"), "BILL_TAXES", "shop_bill", bill_id, {"taxes": new_taxes})
    return _dec(await shop_bills_collection.find_one({"_id": raw["_id"]}))


@router.patch("/{bill_id}/items/{item_index}")
async def update_item(bill_id: str, item_index: int, body: dict = Body(...), current_user: dict = Depends(require_capability("bill:write"))):
    raw = await _find_bill(bill_id, resolve_laundry_id(current_user))
    now = datetime.now(timezone.utc)
    def _build(dec: dict):
        if dec.get("locked"): raise HTTPException(status_code=400, detail="Cannot modify a locked bill")
        items = [dict(i) for i in dec.get("items", [])]
        if item_index < 0 or item_index >= len(items): raise HTTPException(status_code=400, detail="Invalid item index")
        item = items[item_index]
        for f in ("item_name", "specification", "category", "unit_price", "quantity", "discount", "discount_type"):
            if f in body: item[f] = body[f]
        item["line_total"] = _calc_item_line_total(item); _prepare_items(items)
        totals = _calc_totals(items, dec.get("discounts", 0), dec.get("transport_fee", 0), dec.get("taxes", 0))
        return {"items": items, "total_quantity": totals["total_quantity"], "total_amount": totals["total_amount"], "grand_total": totals["grand_total"], "outstanding_amount": money_sub(totals["grand_total"], dec.get("paid_amount", 0)), "updated_at": now}, None
    await _cas_update_shop_bill(raw, _build)
    v = await bump_version("shop_bill", raw["_id"]); await enqueue_sync("shop_bill", raw["_id"], v)
    await log_audit(current_user.get("auth_id", "system"), "BILL_ITEM_UPDATE", "shop_bill", bill_id, {"item_index": item_index})
    return _dec(await shop_bills_collection.find_one({"_id": raw["_id"]}))


@router.patch("/{bill_id}/items/reorder")
async def reorder_items(bill_id: str, body: dict = Body(...), current_user: dict = Depends(require_capability("bill:write"))):
    raw = await _find_bill(bill_id, resolve_laundry_id(current_user))
    order = body.get("order", [])
    now = datetime.now(timezone.utc)
    def _build(dec: dict):
        if dec.get("locked"): raise HTTPException(status_code=400, detail="Cannot modify a locked bill")
        items = dec.get("items", [])
        if len(order) != len(items): raise HTTPException(status_code=400, detail="Order must match items")
        reordered = [dict(items[i]) for i in order if 0 <= i < len(items)]
        _prepare_items(reordered)
        totals = _calc_totals(reordered, dec.get("discounts", 0), dec.get("transport_fee", 0), dec.get("taxes", 0))
        return {"items": reordered, "total_quantity": totals["total_quantity"], "total_amount": totals["total_amount"], "grand_total": totals["grand_total"], "updated_at": now}, None
    await _cas_update_shop_bill(raw, _build)
    v = await bump_version("shop_bill", raw["_id"]); await enqueue_sync("shop_bill", raw["_id"], v)
    await log_audit(current_user.get("auth_id", "system"), "BILL_ITEMS_REORDER", "shop_bill", bill_id, {"order": order})
    return _dec(await shop_bills_collection.find_one({"_id": raw["_id"]}))


@router.patch("/{bill_id}/link-quotation")
async def link_quotation(bill_id: str, body: dict = Body(...), current_user: dict = Depends(require_capability("bill:write"))):
    raw = await _find_bill(bill_id, resolve_laundry_id(current_user))
    now = datetime.now(timezone.utc); qid = body.get("quotation_id")
    def _build(dec: dict):
        return {"quotation_id": qid, "updated_at": now}, None
    await _cas_update_shop_bill(raw, _build)
    v = await bump_version("shop_bill", raw["_id"]); await enqueue_sync("shop_bill", raw["_id"], v)
    await log_audit(current_user.get("auth_id", "system"), "BILL_LINK_QUOTATION", "shop_bill", bill_id, {"quotation_id": body.get("quotation_id")})
    return _dec(await shop_bills_collection.find_one({"_id": raw["_id"]}))


@router.delete("/{bill_id}/link-quotation")
async def unlink_quotation(bill_id: str, current_user: dict = Depends(require_capability("bill:write"))):
    raw = await _find_bill(bill_id, resolve_laundry_id(current_user))
    now = datetime.now(timezone.utc)
    def _build(dec: dict):
        return {"quotation_id": None, "updated_at": now}, None
    await _cas_update_shop_bill(raw, _build)
    v = await bump_version("shop_bill", raw["_id"]); await enqueue_sync("shop_bill", raw["_id"], v)
    await log_audit(current_user.get("auth_id", "system"), "BILL_UNLINK_QUOTATION", "shop_bill", bill_id)
    return _dec(await shop_bills_collection.find_one({"_id": raw["_id"]}))


@router.post("/bulk-status-notes")
async def bulk_status_notes(body: dict = Body(...), current_user: dict = Depends(require_capability("bill:write"))):
    _bulk_laundry = resolve_laundry_id(current_user)
    bill_ids, status_val, notes = body.get("bill_ids", []), body.get("status"), body.get("notes", "")
    if not bill_ids or not status_val: raise HTTPException(status_code=400, detail="bill_ids and status required")
    if status_val not in SHOP_BILL_STATUSES: raise HTTPException(status_code=400, detail=f"Invalid status: {status_val}")
    now = datetime.now(timezone.utc); updated = 0
    for bid in bill_ids:
        raw = await shop_bills_collection.find_one({"_id": parse_object_id(bid, "Bill ID")})
        if not raw: continue
        try:
            assert_same_laundry(raw, _bulk_laundry, "Shop bill")
            def _build(dec: dict):
                if dec.get("locked"): return None
                set_fields = {"status": status_val, "updated_at": now}
                if notes: set_fields["notes"] = (dec.get("notes") or "") + f"\n[STATUS] {notes}"
                return set_fields, None
            if not (await _cas_update_shop_bill(raw, _build))[1]: continue
        except HTTPException as exc:
            if exc.status_code == status.HTTP_409_CONFLICT: raise
            continue
        vi = await bump_version("shop_bill", raw["_id"]); await enqueue_sync("shop_bill", raw["_id"], vi); updated += 1
    await log_audit(current_user.get("auth_id", "system"), "bulk_status_notes", "shop_bill", "multiple", details={"count": updated, "status": status_val})
    return {"updated": updated}


@router.post("/{bill_id}/duplicate-options")
async def dup_opts(bill_id: str, body: dict = Body(...), current_user: dict = Depends(require_capability("bill:write"))):
    raw = await _find_bill(bill_id, resolve_laundry_id(current_user)); src = _dec(raw); now = datetime.now(timezone.utc)
    items = [i.copy() for i in src.get("items", [])] if body.get("keep_items", True) else []
    bn = await _generate_bill_number(); gt = sum(i.get("line_total", 0) for i in items)
    doc = {"laundry_id": src.get("laundry_id") or resolve_laundry_id(current_user), "bill_number": bn, "client_name": body.get("client_name", src.get("client_name")), "quotation_id": src.get("quotation_id"), "items": items, "total_quantity": sum(i.get("quantity", 0) for i in items), "total_amount": gt, "discounts": 0, "transport_fee": 0, "taxes": 0, "grand_total": gt, "status": "PENDING", "payment_status": "DRAFT", "paid_amount": 0, "outstanding_amount": gt, "notes": None, "notes_history": [], "delivery_date": None, "tags": [], "locked": False, "is_recurring": False, "recurring_interval": None, "recurring_end_date": None, "parent_bill_id": src["id"], "created_at": now, "updated_at": now}
    result = await shop_bills_collection.insert_one(_enc(doc)); doc["id"] = str(result.inserted_id)
    v = await bump_version("shop_bill", result.inserted_id); await enqueue_sync("shop_bill", result.inserted_id, v)
    await log_audit(current_user.get("auth_id", "system"), "BILL_DUPLICATE", "shop_bill", doc["id"], {"source_bill_id": src.get("id")})
    return _dec(doc)


@router.post("/{bill_id}/notes-category")
async def note_cat(bill_id: str, body: dict = Body(...), current_user: dict = Depends(require_capability("bill:write"))):
    raw = await _find_bill(bill_id, resolve_laundry_id(current_user))
    now = datetime.now(timezone.utc); new_note = body.get("note", "")
    def _build(dec: dict):
        history = list(dec.get("notes_history", []))
        history.append({"old_notes": dec.get("notes", ""), "new_notes": new_note, "category": body.get("category", "general"), "changed_by": current_user.get("auth_id", "system"), "changed_at": now.isoformat()})
        return {"notes": new_note, "notes_history": history, "updated_at": now}, None
    await _cas_update_shop_bill(raw, _build)
    v = await bump_version("shop_bill", raw["_id"]); await enqueue_sync("shop_bill", raw["_id"], v)
    await log_audit(current_user.get("auth_id", "system"), "BILL_NOTES_UPDATE", "shop_bill", bill_id, {"category": body.get("category", "general")})
    return _dec(await shop_bills_collection.find_one({"_id": raw["_id"]}))


@router.post("/from-quotation/{quotation_id}", status_code=201)
async def from_quotation(quotation_id: str, current_user: dict = Depends(require_capability("bill:write"))):
    from ..database.connection_manager import get_client
    from ..crypto_helper import decrypt_dict as _dd
    laundry_id = resolve_laundry_id(current_user)
    q_oid = parse_object_id(quotation_id, "Quotation ID")
    # Quotations live in quotation-service's MAIN collections, whose database
    # name differs by deployment; mirror the lookup used elsewhere in this
    # service. The tenant predicate is applied in the query itself so a
    # foreign quotation id reads as 404 rather than leaking another tenant's
    # client/items into the new bill.
    q_raw = None
    for db_name in ("quotations_db", "quotations", "laundry_db"):
        try:
            q_raw = await get_client("MAIN")[db_name]["quotations"].find_one(
                scoped_query({"_id": q_oid}, laundry_id)
            )
        except Exception:
            continue
        if q_raw:
            break
    if not q_raw: raise HTTPException(status_code=404, detail="Quotation not found")
    try: q_doc = _dd(q_raw, ["client_name", "items", "notes"])
    except Exception: q_doc = q_raw
    now = datetime.now(timezone.utc)
    items_data = [{"item_name": qi.get("item_name", ""), "specification": qi.get("specification"), "category": qi.get("category"), "unit_price": qi.get("unit_price", 0), "quantity": qi.get("quantity", 1), "discount": 0, "discount_type": "FIXED"} for qi in q_doc.get("items", [])]
    _prepare_items(items_data); totals = _calc_totals(items_data); bn = await _generate_bill_number()
    doc = {"laundry_id": laundry_id, "bill_number": bn, "client_name": q_doc.get("client_name", ""), "quotation_id": quotation_id, "items": items_data, "total_quantity": totals["total_quantity"], "total_amount": totals["total_amount"], "discounts": 0, "transport_fee": 0, "taxes": 0, "grand_total": totals["grand_total"], "status": "PENDING", "payment_status": "DRAFT", "paid_amount": 0, "outstanding_amount": totals["grand_total"], "notes": q_doc.get("notes"), "notes_history": [], "delivery_date": None, "tags": [], "locked": False, "is_recurring": False, "recurring_interval": None, "recurring_end_date": None, "parent_bill_id": None, "created_at": now, "updated_at": now}
    result = await shop_bills_collection.insert_one(_enc(doc)); doc["id"] = str(result.inserted_id)
    v = await bump_version("shop_bill", result.inserted_id); await enqueue_sync("shop_bill", result.inserted_id, v)
    await log_audit(current_user.get("auth_id", "system"), "BILL_FROM_QUOTATION", "shop_bill", doc["id"], {"quotation_id": quotation_id})
    return _dec(doc)


@router.post("/{bill_id}/attachments")
async def add_att(bill_id: str, body: dict = Body(...), current_user: dict = Depends(require_capability("bill:write"))):
    raw = await _find_bill(bill_id, resolve_laundry_id(current_user))
    now = datetime.now(timezone.utc)
    def _build(dec: dict):
        atts = list(dec.get("attachments", []))
        atts.append({"name": body.get("name", ""), "url": body.get("url", ""), "added_at": now.isoformat()})
        return {"attachments": atts, "updated_at": now}, None
    await _cas_update_shop_bill(raw, _build)
    v = await bump_version("shop_bill", raw["_id"]); await enqueue_sync("shop_bill", raw["_id"], v)
    await log_audit(current_user.get("auth_id", "system"), "BILL_ATTACHMENT_ADD", "shop_bill", bill_id, {"name": body.get("name", "")})
    return _dec(await shop_bills_collection.find_one({"_id": raw["_id"]}))


@router.get("/{bill_id}/attachments")
async def get_att(bill_id: str, current_user: dict = Depends(require_capability("bill:read"))):
    return {"attachments": _dec(await _find_bill(bill_id, resolve_laundry_id(current_user))).get("attachments", [])}


@router.delete("/{bill_id}/attachments/{index}")
async def del_att(bill_id: str, index: int, current_user: dict = Depends(require_capability("bill:write"))):
    raw = await _find_bill(bill_id, resolve_laundry_id(current_user))
    now = datetime.now(timezone.utc)
    def _build(dec: dict):
        atts = list(dec.get("attachments", []))
        if index < 0 or index >= len(atts): raise HTTPException(status_code=400, detail="Invalid index")
        atts.pop(index)
        return {"attachments": atts, "updated_at": now}, None
    await _cas_update_shop_bill(raw, _build)
    v = await bump_version("shop_bill", raw["_id"]); await enqueue_sync("shop_bill", raw["_id"], v)
    await log_audit(current_user.get("auth_id", "system"), "BILL_ATTACHMENT_REMOVE", "shop_bill", bill_id, {"index": index})
    return {"message": "Attachment deleted"}


@router.post("/calculate-tax")
async def calc_tax(body: dict = Body(...), current_user: dict = Depends(require_capability("bill:read"))):
    sub, rate = body.get("subtotal", 0), body.get("tax_rate", 0); amt = money(sub * rate / 100)
    return {"subtotal": sub, "tax_rate": rate, "tax_amount": amt, "total": money_add(sub, amt)}


@router.post("/calculate-discount")
async def calc_disc(body: dict = Body(...), current_user: dict = Depends(require_capability("bill:read"))):
    sub, disc, dt = body.get("subtotal", 0), body.get("discount", 0), body.get("discount_type", "FIXED")
    amt = money(sub * disc / 100) if dt == "PERCENT" else disc
    return {"subtotal": sub, "discount": disc, "discount_type": dt, "discount_amount": amt, "total": money_sub(sub, amt)}


@router.post("/batch-create", status_code=201)
async def batch(body: dict = Body(...), current_user: dict = Depends(require_capability("bill:write"))):
    now = datetime.now(timezone.utc); created = []
    laundry_id = resolve_laundry_id(current_user)
    for bd in body.get("bills", [])[:20]:
        client_name = bd.get("client_name", "")
        if bd.get("bill_number"):
            bn = str(bd["bill_number"]).strip()
            bn = prefix_bill_number(client_name, bn)
            try:
                await reserve_references(
                    f"shop-bill:{uuid4().hex}", {"bill_number": bn},
                    client_name=client_name,
                    laundry_id=laundry_id,
                )
            except ValueError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
        else:
            bn = await _generate_bill_number()
        doc = _build_bill_doc(bd, bn, now)
        doc["laundry_id"] = laundry_id
        result = await shop_bills_collection.insert_one(_enc(doc)); doc["id"] = str(result.inserted_id)
        v = await bump_version("shop_bill", result.inserted_id); await enqueue_sync("shop_bill", result.inserted_id, v)
        created.append({"bill_number": bn, "id": doc["id"]})
    await log_audit(current_user.get("auth_id", "system"), "BILL_BATCH_CREATE", "shop_bill", "batch", {"count": len(created)})
    return {"created": len(created), "bills": created}


@router.post("/{bill_id}/refund")
async def refund(bill_id: str, body: dict = Body(...), current_user: dict = Depends(require_capability("payment:write"))):
    raw = await _find_bill(bill_id, resolve_laundry_id(current_user))
    now = datetime.now(timezone.utc); amt = body.get("amount", 0)
    def _build(dec: dict):
        new_paid = max(0, dec.get("paid_amount", 0) - amt)
        outstanding = money_sub(dec.get("grand_total", 0), new_paid)
        return {
            "paid_amount": money(new_paid),
            "outstanding_amount": outstanding,
            "payment_status": "PAID" if outstanding <= 0.01 else "PARTIALLY_PAID" if new_paid > 0 else "PENDING",
            "notes": (dec.get("notes") or "") + f"\n[REFUND] Rs. {amt:,.2f}",
            "updated_at": now,
        }, None
    await _cas_update_shop_bill(raw, _build)
    v = await bump_version("shop_bill", raw["_id"]); await enqueue_sync("shop_bill", raw["_id"], v)
    await log_audit(current_user.get("auth_id", "system"), "BILL_REFUND", "shop_bill", bill_id, {"amount": amt})
    return _dec(await shop_bills_collection.find_one({"_id": raw["_id"]}))


@router.post("/{bill_id}/credit-note")
async def credit_note(bill_id: str, body: dict = Body(...), current_user: dict = Depends(require_capability("bill:write"))):
    src = _dec(await _find_bill(bill_id, resolve_laundry_id(current_user))); now = datetime.now(timezone.utc); amt = body.get("amount", 0); bn = await _generate_bill_number()
    doc = {"laundry_id": src.get("laundry_id") or resolve_laundry_id(current_user), "bill_number": bn, "client_name": src["client_name"], "quotation_id": None, "items": [], "total_quantity": 0, "total_amount": -amt, "discounts": 0, "transport_fee": 0, "taxes": 0, "grand_total": -amt, "status": "COMPLETED", "payment_status": "PAID", "paid_amount": -amt, "outstanding_amount": 0, "notes": f"Credit note for {src.get('bill_number')}: {body.get(chr(114)+chr(101)+chr(97)+chr(115)+chr(111)+chr(110), '')}", "notes_history": [], "delivery_date": None, "tags": ["credit-note"], "locked": True, "is_recurring": False, "recurring_interval": None, "recurring_end_date": None, "parent_bill_id": src["id"], "created_at": now, "updated_at": now}
    result = await shop_bills_collection.insert_one(_enc(doc)); doc["id"] = str(result.inserted_id)
    v = await bump_version("shop_bill", result.inserted_id); await enqueue_sync("shop_bill", result.inserted_id, v)
    await log_audit(current_user.get("auth_id", "system"), "BILL_CREDIT_NOTE", "shop_bill", doc["id"], {"source_bill_id": src["id"], "amount": amt})
    return _dec(doc)


@router.patch("/{bill_id}/items/bulk-update")
async def bulk_items(bill_id: str, body: dict = Body(...), current_user: dict = Depends(require_capability("bill:write"))):
    raw = await _find_bill(bill_id, resolve_laundry_id(current_user))
    now = datetime.now(timezone.utc)
    def _build(dec: dict):
        if dec.get("locked"): raise HTTPException(status_code=400, detail="Cannot modify a locked bill")
        items = [dict(i) for i in dec.get("items", [])]
        for u in body.get("items", []):
            idx = u.get("index")
            if idx is not None and 0 <= idx < len(items):
                for f in ("unit_price", "quantity", "discount", "discount_type"):
                    if f in u: items[idx][f] = u[f]
                items[idx]["line_total"] = _calc_item_line_total(items[idx])
        _prepare_items(items); totals = _calc_totals(items, dec.get("discounts", 0), dec.get("transport_fee", 0), dec.get("taxes", 0))
        return {"items": items, "total_quantity": totals["total_quantity"], "total_amount": totals["total_amount"], "grand_total": totals["grand_total"], "outstanding_amount": money_sub(totals["grand_total"], dec.get("paid_amount", 0)), "updated_at": now}, None
    await _cas_update_shop_bill(raw, _build)
    v = await bump_version("shop_bill", raw["_id"]); await enqueue_sync("shop_bill", raw["_id"], v)
    await log_audit(current_user.get("auth_id", "system"), "BILL_ITEMS_BULK_UPDATE", "shop_bill", bill_id, {"count": len(body.get("items", []))})
    return _dec(await shop_bills_collection.find_one({"_id": raw["_id"]}))


@router.get("/recurring/due-v2")
async def due_v2(current_user: dict = Depends(require_capability("bill:read"))):
    now = datetime.now(timezone.utc)
    dm = {"DAILY": timedelta(days=1), "WEEKLY": timedelta(weeks=1), "BIWEEKLY": timedelta(weeks=2), "MONTHLY": timedelta(days=30)}
    due = []
    laundry_id = resolve_laundry_id(current_user)
    async for raw in shop_bills_collection.find(scoped_query({"is_recurring": True}, laundry_id)):
        doc = _dec(raw); ed = doc.get("recurring_end_date")
        if ed and isinstance(ed, str):
            try: ed = datetime.fromisoformat(ed)
            except (ValueError, TypeError): ed = None
        if ed and now > ed: continue
        interval = doc.get("recurring_interval", "MONTHLY"); ld = doc.get("updated_at") or doc.get("created_at", now)
        next_due = ld + dm.get(interval, timedelta(days=30))
        if next_due <= now: due.append({"bill_number": doc.get("bill_number"), "client_name": doc.get("client_name"), "interval": interval, "grand_total": doc.get("grand_total", 0), "next_due": next_due.isoformat()})
    return {"items": due, "total": len(due)}


@router.post("/{bill_id}/archive")
async def archive_bill(bill_id: str, current_user: dict = Depends(require_capability("bill:write"))):
    raw = await _find_bill(bill_id, resolve_laundry_id(current_user))
    now = datetime.now(timezone.utc)
    def _build(dec: dict):
        return {"archived": True, "updated_at": now}, None
    await _cas_update_shop_bill(raw, _build)
    v = await bump_version("shop_bill", raw["_id"]); await enqueue_sync("shop_bill", raw["_id"], v)
    await log_audit(current_user.get("auth_id", "system"), "BILL_ARCHIVE", "shop_bill", bill_id)
    return _dec(await shop_bills_collection.find_one({"_id": raw["_id"]}))


@router.post("/{bill_id}/restore")
async def restore_bill(bill_id: str, current_user: dict = Depends(require_capability("bill:write"))):
    raw = await _find_bill(bill_id, resolve_laundry_id(current_user))
    now = datetime.now(timezone.utc)
    def _build(dec: dict):
        return {"archived": False, "updated_at": now}, None
    await _cas_update_shop_bill(raw, _build)
    v = await bump_version("shop_bill", raw["_id"]); await enqueue_sync("shop_bill", raw["_id"], v)
    await log_audit(current_user.get("auth_id", "system"), "BILL_RESTORE", "shop_bill", bill_id)
    return _dec(await shop_bills_collection.find_one({"_id": raw["_id"]}))


@router.post("/bulk-mark-paid")
async def bulk_mark_paid(body: dict = Body(...), current_user: dict = Depends(require_capability("payment:write"))):
    now = datetime.now(timezone.utc); updated = 0
    laundry_id = resolve_laundry_id(current_user)
    for bid in body.get("bill_ids", []):
        raw = await shop_bills_collection.find_one({"_id": parse_object_id(bid, "Bill ID")})
        if not raw:
            continue
        try:
            assert_same_laundry(raw, laundry_id, "Shop bill")
            def _build(dec: dict):
                if dec.get("locked"):
                    return None
                return {
                    "paid_amount": dec.get("grand_total", 0),
                    "outstanding_amount": 0.0,
                    "payment_status": "PAID",
                    "updated_at": now,
                }, None
            if not (await _cas_update_shop_bill(raw, _build))[1]:
                continue
        except HTTPException as exc:
            if exc.status_code == status.HTTP_409_CONFLICT:
                raise
            continue
        v = await bump_version("shop_bill", raw["_id"]); await enqueue_sync("shop_bill", raw["_id"], v)
        updated += 1
    await log_audit(current_user.get("auth_id", "system"), "BILL_BULK_MARK_PAID", "shop_bill", "multiple", details={"count": updated})
    return {"updated": updated}


@router.patch("/{bill_id}/discount")
async def update_discount(bill_id: str, body: dict = Body(...), current_user: dict = Depends(require_capability("bill:write"))):
    raw = await _find_bill(bill_id, resolve_laundry_id(current_user))
    now = datetime.now(timezone.utc); new_discount = body.get("discount", 0)
    def _build(dec: dict):
        if dec.get("locked"):
            raise HTTPException(status_code=400, detail="Cannot modify a locked bill")
        totals = _calc_totals(dec.get("items", []), new_discount, dec.get("transport_fee", 0), dec.get("taxes", 0))
        return {"discounts": new_discount, "total_quantity": totals["total_quantity"], "total_amount": totals["total_amount"], "grand_total": totals["grand_total"], "outstanding_amount": money_sub(totals["grand_total"], dec.get("paid_amount", 0)), "updated_at": now}, None
    await _cas_update_shop_bill(raw, _build)
    v = await bump_version("shop_bill", raw["_id"]); await enqueue_sync("shop_bill", raw["_id"], v)
    await log_audit(current_user.get("auth_id", "system"), "BILL_DISCOUNT", "shop_bill", bill_id, {"discount": new_discount})
    return _dec(await shop_bills_collection.find_one({"_id": raw["_id"]}))


@router.patch("/{bill_id}/delivery-date")
async def change_delivery_date(bill_id: str, body: dict = Body(...), current_user: dict = Depends(require_capability("bill:write"))):
    raw = await _find_bill(bill_id, resolve_laundry_id(current_user))
    now = datetime.now(timezone.utc); dd = body.get("delivery_date")
    def _build(dec: dict):
        return {"delivery_date": dd, "updated_at": now}, None
    await _cas_update_shop_bill(raw, _build)
    v = await bump_version("shop_bill", raw["_id"]); await enqueue_sync("shop_bill", raw["_id"], v)
    await log_audit(current_user.get("auth_id", "system"), "BILL_DELIVERY_DATE", "shop_bill", bill_id, {"delivery_date": body.get("delivery_date")})
    return _dec(await shop_bills_collection.find_one({"_id": raw["_id"]}))


@router.post("/{bill_id}/transfer-client")
async def transfer_client(bill_id: str, body: dict = Body(...), current_user: dict = Depends(require_capability("bill:write"))):
    raw = await _find_bill(bill_id, resolve_laundry_id(current_user))
    now = datetime.now(timezone.utc)
    new_name = (body.get("client_name") or "").strip()
    if not new_name:
        raise HTTPException(status_code=400, detail="client_name is required")
    def _build(dec: dict):
        return {"client_name": new_name, "client_name_search": _get_search_token(new_name), "updated_at": now}, None
    await _cas_update_shop_bill(raw, _build)
    v = await bump_version("shop_bill", raw["_id"]); await enqueue_sync("shop_bill", raw["_id"], v)
    await log_audit(current_user.get("auth_id", "system"), "BILL_TRANSFER_CLIENT", "shop_bill", bill_id, {"new_client_name": new_name})
    return _dec(await shop_bills_collection.find_one({"_id": raw["_id"]}))


@router.post("/{bill_id}/void")
async def void_bill(bill_id: str, body: dict = Body(...), current_user: dict = Depends(require_capability("bill:write"))):
    raw = await _find_bill(bill_id, resolve_laundry_id(current_user))
    now = datetime.now(timezone.utc); reason = body.get("reason", "")
    def _build(dec: dict):
        set_fields = {"status": "CANCELLED", "payment_status": "CANCELLED", "locked": True, "updated_at": now}
        if reason:
            set_fields["notes"] = (dec.get("notes") or "") + f"\n[VOID] {reason}"
        return set_fields, None
    await _cas_update_shop_bill(raw, _build)
    v = await bump_version("shop_bill", raw["_id"]); await enqueue_sync("shop_bill", raw["_id"], v)
    await log_audit(current_user.get("auth_id", "system"), "BILL_VOID", "shop_bill", str(raw["_id"]), details={"reason": reason})
    return _dec(await shop_bills_collection.find_one({"_id": raw["_id"]}))


@router.post("/expire-old")
async def expire_old(
    max_days: int = Query(30, ge=1, le=3650),
    current_user: dict = Depends(require_capability("bill:write")),
):
    cutoff = datetime.now(timezone.utc) - timedelta(days=max_days)
    expired = 0
    laundry_id = resolve_laundry_id(current_user)
    async for raw in shop_bills_collection.find(scoped_query({"outstanding_amount": {"$gt": 0}, "payment_status": {"$in": ["PENDING", "PARTIALLY_PAID"]}}, laundry_id)):
        doc = _dec(raw); created = _as_dt(doc.get("created_at"))
        if created is not None and created < cutoff:
            def _build(dec: dict):
                return {"payment_status": "OVERDUE"}, None
            try:
                await _cas_update_shop_bill(raw, _build)
            except HTTPException:
                continue
            v = await bump_version("shop_bill", raw["_id"]); await enqueue_sync("shop_bill", raw["_id"], v)
            expired += 1
    await log_audit(current_user.get("auth_id", "system"), "BILL_EXPIRE_OLD", "shop_bill", "batch", {"expired": expired, "max_days": max_days})
    return {"expired": expired}


# NOTE: This catch-all dynamic route MUST stay last. Any single-segment static
# GET route declared after it would be shadowed by it (Starlette matches in
# declaration order).
@router.get("/{bill_id}")
async def get_bill(
    bill_id: str,
    current_user: dict = Depends(require_capability("bill:read")),
):
    doc = await _find_bill(bill_id, resolve_laundry_id(current_user))
    return _dec(doc)

