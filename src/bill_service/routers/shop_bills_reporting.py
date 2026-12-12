"""Shop-bill reporting/search endpoints.

Shop-bill reporting/search endpoints. Routes attach to the shared router
from ``shop_bill_common``; helpers live there too.
"""

import csv
import io
from ..app_time import MONGO_TIME_ZONE, day_bounds, day_start, month_bounds, month_start, parse_day, this_month_number, this_year, today, week_start, year_bounds
from ..auth_helper import require_capability
from ..crypto_helper import get_search_token
from ..database.main_db import audit_collection, bill_templates_collection, shop_bills_collection
from ..money import money, sub as money_sub, sum_amounts
from ..router_utils import parse_object_id
from ..services.hotel_code import format_bill_number
from ..tenancy import assert_same_laundry, laundry_match, match_stage, resolve_laundry_id, scoped_query
from datetime import datetime, timedelta, timezone
from fastapi import Body, Depends, HTTPException, Query
from fastapi.responses import StreamingResponse
from typing import Optional
from .shop_bill_common import RECURRING_INTERVALS, SHOP_BILL_STATUSES, SHOP_PAYMENT_STATUSES, _as_dt, _bounded_limit, _dec, _find_bill, _get_search_token, _search_pattern, router

import logging
logger = logging.getLogger(__name__)


@router.get("/stats/overview")
async def stats_overview(
    current_user: dict = Depends(require_capability("bill:read")),
):
    lid = resolve_laundry_id(current_user)
    pipeline = [match_stage(lid),
        {
            "$group": {
                "_id": None,
                "total_bills": {"$sum": 1},
                "total_revenue": {"$sum": "$grand_total"},
                "total_paid": {"$sum": "$paid_amount"},
                "total_outstanding": {"$sum": "$outstanding_amount"},
            }
        }
    ]
    result = await shop_bills_collection.aggregate(pipeline).to_list(1)
    r = result[0] if result else {"total_bills": 0, "total_revenue": 0, "total_paid": 0, "total_outstanding": 0}

    status_counts = {}
    async for doc in shop_bills_collection.aggregate(
        [match_stage(lid), {"$group": {"_id": "$status", "count": {"$sum": 1}}}]
    ):
        status_counts[doc["_id"]] = doc["count"]

    return {
        "total_bills": r["total_bills"],
        "total_revenue": money(r["total_revenue"]),
        "total_paid": money(r["total_paid"]),
        "total_outstanding": money(r["total_outstanding"]),
        "status_counts": status_counts,
    }


@router.get("/stats/by-status")
async def stats_by_status(
    current_user: dict = Depends(require_capability("bill:read")),
):
    result = []
    async for doc in shop_bills_collection.aggregate([match_stage(resolve_laundry_id(current_user)), {"$group": {"_id": "$status", "count": {"$sum": 1}, "total": {"$sum": "$grand_total"}}}]):
        result.append({"status": doc["_id"], "count": doc["count"], "total": money(doc["total"])})
    return {"items": result, "counts": result}


@router.get("/stats/by-client")
async def stats_by_client(
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=200),
    current_user: dict = Depends(require_capability("bill:read")),
):
    result = []
    pipeline = [match_stage(resolve_laundry_id(current_user)),
        {"$group": {"_id": "$client_name_search", "count": {"$sum": 1}, "total": {"$sum": "$grand_total"}, "paid": {"$sum": "$paid_amount"}}},
        {"$sort": {"total": -1}},
        {"$skip": skip},
        {"$limit": limit},
    ]
    async for doc in shop_bills_collection.aggregate(pipeline):
        result.append({
            "client_name_search": doc["_id"],
            "bill_count": doc["count"],
            "total_revenue": money(doc["total"]),
            "total_paid": money(doc["paid"]),
        })
    return {"items": result}


@router.get("/stats/revenue")
async def stats_revenue(
    current_user: dict = Depends(require_capability("bill:read")),
):
    pipeline = [match_stage(resolve_laundry_id(current_user)),
        {
            "$group": {
                "_id": {
                    "year": {"$year": "$created_at"},
                    "month": {"$month": "$created_at"},
                },
                "revenue": {"$sum": "$grand_total"},
                "paid": {"$sum": "$paid_amount"},
                "count": {"$sum": 1},
            }
        },
        {"$sort": {"_id.year": -1, "_id.month": -1}},
        {"$limit": 12},
    ]
    result = []
    async for doc in shop_bills_collection.aggregate(pipeline):
        result.append({
            "year": doc["_id"]["year"],
            "month": doc["_id"]["month"],
            "revenue": money(doc["revenue"]),
            "paid": money(doc["paid"]),
            "bill_count": doc["count"],
        })
    return {"items": result}


@router.get("/stats/payment-summary")
async def payment_summary(
    current_user: dict = Depends(require_capability("bill:read")),
):
    pipeline = [match_stage(resolve_laundry_id(current_user)),
        {"$group": {"_id": "$payment_status", "count": {"$sum": 1}, "total": {"$sum": "$grand_total"}, "paid": {"$sum": "$paid_amount"}}}
    ]
    result = []
    async for doc in shop_bills_collection.aggregate(pipeline):
        result.append({
            "payment_status": doc["_id"],
            "count": doc["count"],
            "total": money(doc["total"]),
            "paid": money(doc["paid"]),
            "total_outstanding": money(doc["total"] - doc["paid"]),
        })
    return {"items": result, "summary": result}


@router.get("/export/csv")
async def export_csv(
    status_filter: Optional[str] = Query(None, alias="status"),
    current_user: dict = Depends(require_capability("bill:read")),
):
    query = scoped_query({"status": status_filter} if status_filter else {}, resolve_laundry_id(current_user))
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["Bill Number", "Client", "Status", "Payment Status", "Grand Total", "Paid", "Outstanding", "Created At"])

    async for doc in shop_bills_collection.find(query).sort("created_at", -1):
        d = _dec(doc)
        writer.writerow([
            d.get("bill_number"),
            d.get("client_name"),
            d.get("status"),
            d.get("payment_status"),
            d.get("grand_total", 0),
            d.get("paid_amount", 0),
            d.get("outstanding_amount", 0),
            d.get("created_at"),
        ])

    output.seek(0)
    return StreamingResponse(
        iter([output.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=shop-bills.csv"},
    )


@router.post("/export/csv-selected")
async def export_csv_selected(
    body: dict = Body(...),
    current_user: dict = Depends(require_capability("bill:read")),
):
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["Bill Number", "Client", "Status", "Payment Status", "Grand Total", "Paid", "Outstanding"])

    _export_laundry = resolve_laundry_id(current_user)
    for bid in body.get("bill_ids", []):
        raw = await shop_bills_collection.find_one({"_id": parse_object_id(bid, "Bill ID")})
        if raw:
            try:
                assert_same_laundry(raw, _export_laundry, "Shop bill")
            except HTTPException:
                continue
            d = _dec(raw)
            writer.writerow([
                d.get("bill_number"),
                d.get("client_name"),
                d.get("status"),
                d.get("payment_status"),
                d.get("grand_total", 0),
                d.get("paid_amount", 0),
                d.get("outstanding_amount", 0),
            ])

    output.seek(0)
    return StreamingResponse(
        iter([output.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=selected-bills.csv"},
    )


@router.get("/overdue")
async def list_overdue(
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=200),
    current_user: dict = Depends(require_capability("bill:read")),
):
    query = scoped_query({"payment_status": {"$in": ["PENDING", "PARTIALLY_PAID", "OVERDUE"]}, "outstanding_amount": {"$gt": 0}}, resolve_laundry_id(current_user))
    total = await shop_bills_collection.count_documents(query)
    items = []
    async for doc in shop_bills_collection.find(query).sort("created_at", -1).skip(skip).limit(limit):
        items.append(_dec(doc))
    return {"items": items, "total": total}


@router.get("/clients/search")
async def search_clients(
    q: str = Query(..., min_length=1),
    limit: int = Query(20, ge=1, le=100),
    current_user: dict = Depends(require_capability("bill:read")),
):
    needle = q.strip().lower()
    found: dict = {}
    async for raw in shop_bills_collection.find(scoped_query({}, resolve_laundry_id(current_user))).sort("created_at", -1).limit(500):
        d = _dec(raw)
        name = (d.get("client_name") or "").strip()
        if needle and needle in name.lower():
            key = name.lower()
            if key not in found:
                found[key] = {"client_name": name, "bill_count": 0, "total_revenue": 0.0}
            found[key]["bill_count"] += 1
            found[key]["total_revenue"] += d.get("grand_total", 0)
    items = sorted(found.values(), key=lambda x: x["total_revenue"], reverse=True)[:limit]
    for it in items:
        it["total_revenue"] = money(it["total_revenue"])
    return {"items": items, "total": len(items)}


@router.get("/clients/{client_name}")
async def bills_by_client(
    client_name: str,
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=200),
    current_user: dict = Depends(require_capability("bill:read")),
):
    token = _get_search_token(client_name)
    query = scoped_query({"client_name_search": token}, resolve_laundry_id(current_user))
    total = await shop_bills_collection.count_documents(query)
    items = []
    async for doc in shop_bills_collection.find(query).sort("created_at", -1).skip(skip).limit(limit):
        items.append(_dec(doc))
    return {"items": items, "total": total}


@router.get("/clients/{client_name}/statement")
async def client_statement(
    client_name: str,
    current_user: dict = Depends(require_capability("bill:read")),
):
    token = _get_search_token(client_name)
    total_bills = 0
    total_revenue = 0.0
    total_paid = 0.0
    bills = []

    async for doc in shop_bills_collection.find(scoped_query({"client_name_search": token}, resolve_laundry_id(current_user))).sort("created_at", -1):
        d = _dec(doc)
        total_bills += 1
        total_revenue += d.get("grand_total", 0)
        total_paid += d.get("paid_amount", 0)
        bills.append(d)

    return {
        "client_name": client_name,
        "total_bills": total_bills,
        "total_revenue": money(total_revenue),
        "total_paid": money(total_paid),
        "total_outstanding": money_sub(total_revenue, total_paid),
        "bills": bills,
    }


@router.get("/audit-trail/{bill_id}")
async def audit_trail(
    bill_id: str,
    current_user: dict = Depends(require_capability("bill:read")),
):
    logs = []
    # Ownership gate first: a foreign bill id must 404, never leak its trail.
    await _find_bill(bill_id, resolve_laundry_id(current_user))
    async for doc in audit_collection.find({"entity_id": bill_id}).sort("timestamp", -1).limit(100):
        doc["id"] = str(doc.pop("_id", ""))
        logs.append(doc)
    return {"items": logs, "total": len(logs)}


@router.post("/search")
async def advanced_search(
    body: dict = Body(...),
    current_user: dict = Depends(require_capability("bill:read")),
):
    q = body.get("query", "")
    filters = body.get("filters", {})
    query: dict = {}

    if q:
        query["$or"] = [
            {"bill_number": {"$regex": _search_pattern(q), "$options": "i"}},
            {"client_name_search": {"$regex": _search_pattern(q), "$options": "i"}},
            {"notes": {"$regex": _search_pattern(q), "$options": "i"}},
        ]

    for f in ("status", "payment_status"):
        if filters.get(f):
            query[f] = filters[f]

    items = []
    async for doc in shop_bills_collection.find(scoped_query(query, resolve_laundry_id(current_user))).sort("created_at", -1).limit(_bounded_limit(body)):
        items.append(_dec(doc))
    return {"items": items, "total": len(items)}


@router.get("/recent-activity")
async def recent_activity(
    limit: int = Query(20, ge=1, le=100),
    current_user: dict = Depends(require_capability("bill:read")),
):
    items = []
    async for doc in shop_bills_collection.find(scoped_query({}, resolve_laundry_id(current_user))).sort("updated_at", -1).limit(limit):
        d = _dec(doc)
        items.append({
            "id": d.get("id"),
            "bill_number": d.get("bill_number"),
            "client_name": d.get("client_name"),
            "status": d.get("status"),
            "grand_total": d.get("grand_total"),
            "updated_at": d.get("updated_at"),
        })
    return {"items": items}


@router.get("/dashboard/summary")
async def dashboard_summary(
    days: int = Query(30, ge=1, le=3650),
    current_user: dict = Depends(require_capability("bill:read")),
):
    now = datetime.now(timezone.utc)
    today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    week_start = (now - timedelta(days=now.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
    month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    period_start = now - timedelta(days=days)
    laundry_id = resolve_laundry_id(current_user)

    total_bills = await shop_bills_collection.count_documents(scoped_query({}, laundry_id))

    total_revenue = 0.0
    period_count = 0
    period_revenue = 0.0
    today_count = today_revenue = 0.0
    week_count = week_revenue = 0.0
    month_count = month_revenue = 0.0
    async for doc in shop_bills_collection.find(scoped_query({}, laundry_id)):
        d = _dec(doc)
        gt = d.get("grand_total", 0) or 0
        total_revenue += gt
        created = d.get("created_at")
        if created is not None:
            try:
                if created >= period_start:
                    period_count += 1
                    period_revenue += gt
                if created >= today_start:
                    today_count += 1
                    today_revenue += gt
                if created >= week_start:
                    week_count += 1
                    week_revenue += gt
                if created >= month_start:
                    month_count += 1
                    month_revenue += gt
            except TypeError:
                logger.debug("non-fatal error suppressed", exc_info=True)

    outstanding = 0.0
    overdue_count = 0
    overdue_amount = 0.0
    async for doc in shop_bills_collection.find(scoped_query(
        {"outstanding_amount": {"$gt": 0}, "status": {"$ne": "CANCELLED"}}, laundry_id
    )):
        d = _dec(doc)
        out = d.get("outstanding_amount", 0) or 0
        outstanding += out
        if d.get("payment_status") in ("OVERDUE", "PENDING"):
            overdue_count += 1
            overdue_amount += out

    return {
        "total_bills": total_bills,
        "total_revenue": money(total_revenue),
        "total_outstanding": money(outstanding),
        "period_days": days,
        "period_bills": period_count,
        "period_revenue": money(period_revenue),
        "overdue_count": overdue_count,
        "overdue_amount": money(overdue_amount),
        "today": {"count": int(today_count), "revenue": money(today_revenue)},
        "this_week": {"count": int(week_count), "revenue": money(week_revenue)},
        "this_month": {"count": int(month_count), "revenue": money(month_revenue)},
        "outstanding": money(outstanding),
    }


@router.post("/fulltext-search")
async def fulltext(body: dict = Body(...), current_user: dict = Depends(require_capability("bill:read"))):
    q = body.get("q", "")
    if not q: return {"items": [], "total": 0}
    items = []
    async for doc in shop_bills_collection.find(scoped_query({"$or": [{"bill_number": {"$regex": _search_pattern(q), "$options": "i"}}, {"client_name": {"$regex": _search_pattern(q), "$options": "i"}}, {"notes": {"$regex": _search_pattern(q), "$options": "i"}}]}, resolve_laundry_id(current_user))).limit(_bounded_limit(body)):
        items.append(_dec(doc))
    return {"items": items, "total": len(items)}


@router.get("/tags")
async def all_tags(current_user: dict = Depends(require_capability("bill:read"))):
    all_t: set = set()
    async for doc in shop_bills_collection.find(scoped_query({"tags": {"$exists": True, "$ne": []}}, resolve_laundry_id(current_user)), {"tags": 1}):
        for t in doc.get("tags", []): all_t.add(t)
    return {"tags": sorted(all_t)}


@router.get("/by-tag/{tag}")
async def by_tag(tag: str, skip: int = Query(0, ge=0), limit: int = Query(50, ge=1, le=200), current_user: dict = Depends(require_capability("bill:read"))):
    query = scoped_query({"tags": tag}, resolve_laundry_id(current_user))
    total = await shop_bills_collection.count_documents(query)
    items = []
    async for doc in shop_bills_collection.find(query).sort("created_at", -1).skip(skip).limit(limit):
        items.append(_dec(doc))
    return {"items": items, "total": total}


@router.get("/stats/daily")
async def daily_summary(date: Optional[str] = Query(None), current_user: dict = Depends(require_capability("bill:read"))):
    target = parse_day(date) if date else today()
    start, end = day_bounds(target)
    result = await shop_bills_collection.aggregate([{"$match": {**{"created_at": {"$gte": start, "$lt": end}}, **laundry_match(resolve_laundry_id(current_user))}}, {"$group": {"_id": "$status", "count": {"$sum": 1}, "total": {"$sum": "$grand_total"}}}]).to_list(length=20)
    return {"date": start.strftime("%Y-%m-%d"), "total_bills": sum(r["count"] for r in result), "total_revenue": sum_amounts(r["total"] for r in result)}


@router.get("/stats/weekly")
async def weekly_summary(current_user: dict = Depends(require_capability("bill:read"))):
    start = week_start(today())
    result = await shop_bills_collection.aggregate([
        {"$match": {**{"created_at": {"$gte": start, "$lt": start + timedelta(days=7)}}, **laundry_match(resolve_laundry_id(current_user))}},
        # $dayOfWeek is UTC-only, so bucket on a Sri Lankan-local date string.
        {"$group": {"_id": {"day": {"$dateToString": {"format": "%Y-%m-%d", "date": "$created_at", "timezone": MONGO_TIME_ZONE}}}, "count": {"$sum": 1}, "total": {"$sum": "$grand_total"}}},
    ]).to_list(length=7)
    return {"week_start": start.strftime("%Y-%m-%d"), "total_bills": sum(r["count"] for r in result), "total_revenue": sum_amounts(r["total"] for r in result)}


@router.get("/stats/monthly")
async def monthly_summary(year: Optional[int] = Query(None), month: Optional[int] = Query(None), current_user: dict = Depends(require_capability("bill:read"))):
    y, m = year or this_year(), month or this_month_number()
    start, end = month_bounds(y, m)
    result = await shop_bills_collection.aggregate([{"$match": {**{"created_at": {"$gte": start, "$lt": end}}, **laundry_match(resolve_laundry_id(current_user))}}, {"$group": {"_id": None, "count": {"$sum": 1}, "revenue": {"$sum": "$grand_total"}, "paid": {"$sum": "$paid_amount"}}}]).to_list(length=1)
    r = result[0] if result else {"count": 0, "revenue": 0, "paid": 0}
    return {"year": y, "month": m, "total_bills": r["count"], "total_revenue": money(r["revenue"]), "total_paid": money(r["paid"]), "outstanding": money_sub(r["revenue"], r["paid"])}


@router.get("/stats/yearly")
async def yearly_summary(year: Optional[int] = Query(None), current_user: dict = Depends(require_capability("bill:read"))):
    y = year or this_year(); start, end = year_bounds(y)
    result = await shop_bills_collection.aggregate([
        {"$match": {**{"created_at": {"$gte": start, "$lt": end}}, **laundry_match(resolve_laundry_id(current_user))}},
        # $month is UTC-only; bucket on a Sri Lankan-local month string instead.
        {"$group": {"_id": {"month": {"$dateToString": {"format": "%m", "date": "$created_at", "timezone": MONGO_TIME_ZONE}}}, "count": {"$sum": 1}, "revenue": {"$sum": "$grand_total"}, "paid": {"$sum": "$paid_amount"}}},
    ]).to_list(length=12)
    total, rev, paid = sum(r["count"] for r in result), sum(r["revenue"] for r in result), sum(r["paid"] for r in result)
    return {"year": y, "total_bills": total, "total_revenue": money(rev), "total_paid": money(paid), "outstanding": money_sub(rev, paid)}


@router.get("/client-loyalty/{client_name}")
async def loyalty(client_name: str, current_user: dict = Depends(require_capability("bill:read"))):
    token = get_search_token(client_name); total_bills, total_spent = 0, 0.0; fb = lb = None
    async for raw in shop_bills_collection.find(scoped_query({"client_name_search": token}, resolve_laundry_id(current_user))):
        doc = _dec(raw); total_bills += 1; total_spent += doc.get("grand_total", 0); dt = doc.get("created_at")
        if dt:
            if fb is None or dt < fb: fb = dt
            if lb is None or dt > lb: lb = dt
    return {"client_name": client_name, "total_bills": total_bills, "total_spent": money(total_spent), "first_bill_date": fb, "last_bill_date": lb, "avg_bill": money(total_spent / total_bills) if total_bills > 0 else 0}


@router.get("/{bill_id}/versions")
async def versions(bill_id: str, current_user: dict = Depends(require_capability("bill:read"))):
    from ..database.main_db import versions_collection
    # Ownership gate: version history must not leak across laundries.
    await _find_bill(bill_id, resolve_laundry_id(current_user))
    vs = []
    async for doc in versions_collection.find({"entity_type": "shop_bill", "entity_id": bill_id}).sort("version", -1).limit(20):
        vs.append({"version": doc.get("version"), "timestamp": doc.get("timestamp"), "user": doc.get("user")})
    return {"versions": vs}


@router.get("/{bill_id}/print-data")
async def print_data(
    bill_id: str,
    include_prefix: bool = Query(False, description="Include hotel-code prefix in bill number"),
    current_user: dict = Depends(require_capability("bill:read")),
):
    doc = _dec(await _find_bill(bill_id, resolve_laundry_id(current_user)))
    result = {k: doc.get(k) for k in (
        "bill_number", "client_name", "delivery_date", "items",
        "total_amount", "discounts", "transport_fee", "taxes",
        "grand_total", "paid_amount", "outstanding_amount", "notes", "created_at"
    )}
    result["bill_number"] = format_bill_number(result.get("bill_number"), include_prefix)
    return result


@router.post("/bulk-print-data")
async def bulk_print(
    body: dict = Body(...),
    include_prefix: bool = Query(False, description="Include hotel-code prefix in bill number"),
    current_user: dict = Depends(require_capability("bill:read")),
):
    bills = []
    _bulk_print_laundry = resolve_laundry_id(current_user)
    for bid in body.get("bill_ids", [])[:10]:
        raw = await shop_bills_collection.find_one({"_id": parse_object_id(bid, "Bill ID")})
        if raw:
            try:
                assert_same_laundry(raw, _bulk_print_laundry, "Shop bill")
            except HTTPException:
                continue
            d = _dec(raw)
            bills.append({
                "bill_number": format_bill_number(d.get("bill_number"), include_prefix),
                "client_name": d.get("client_name"),
                "items": d.get("items", []),
                "grand_total": d.get("grand_total", 0),
            })
    return {"bills": bills}


@router.get("/lookup")
async def lookup(q: str = Query(..., min_length=1), current_user: dict = Depends(require_capability("bill:read"))):
    items = []
    async for doc in shop_bills_collection.find(scoped_query({"$or": [{"bill_number": {"$regex": _search_pattern(q), "$options": "i"}}, {"client_name_search": {"$regex": _search_pattern(q), "$options": "i"}}]}, resolve_laundry_id(current_user))).limit(10):
        d = _dec(doc); items.append({"id": d.get("id"), "bill_number": d.get("bill_number"), "client_name": d.get("client_name"), "grand_total": d.get("grand_total", 0)})
    return {"items": items}


@router.get("/client-count/{client_name}")
async def client_cnt(client_name: str, current_user: dict = Depends(require_capability("bill:read"))):
    count = await shop_bills_collection.count_documents(scoped_query({"client_name_search": get_search_token(client_name)}, resolve_laundry_id(current_user)))
    return {"client_name": client_name, "bill_count": count}


@router.get("/today")
async def bills_today(current_user: dict = Depends(require_capability("bill:read"))):
    start, end = day_bounds(today())
    items = []
    async for doc in shop_bills_collection.find(scoped_query({"created_at": {"$gte": start, "$lt": end}}, resolve_laundry_id(current_user))).sort("created_at", -1): items.append(_dec(doc))
    return {"items": items, "total": len(items)}


@router.get("/this-week")
async def bills_this_week(current_user: dict = Depends(require_capability("bill:read"))):
    start = week_start(today())
    items = []
    async for doc in shop_bills_collection.find(scoped_query({"created_at": {"$gte": start}}, resolve_laundry_id(current_user))).sort("created_at", -1): items.append(_dec(doc))
    return {"items": items, "total": len(items)}


@router.get("/this-month")
async def bills_this_month(current_user: dict = Depends(require_capability("bill:read"))):
    start = month_start(this_year(), this_month_number())
    items = []
    async for doc in shop_bills_collection.find(scoped_query({"created_at": {"$gte": start}}, resolve_laundry_id(current_user))).sort("created_at", -1): items.append(_dec(doc))
    return {"items": items, "total": len(items)}


@router.get("/stats/client-turnaround")
async def turnaround(current_user: dict = Depends(require_capability("bill:read"))):
    ts = []
    async for raw in shop_bills_collection.find(scoped_query({"delivery_date": {"$exists": True, "$ne": None}}, resolve_laundry_id(current_user))):
        doc = _dec(raw); c, d = doc.get("created_at"), doc.get("delivery_date")
        if c and d:
            try:
                if isinstance(d, str): d = datetime.fromisoformat(d)
                delta = (d - c).days
                if delta >= 0: ts.append(delta)
            except (ValueError, TypeError): pass
    return {"avg_days": round(sum(ts) / len(ts), 1) if ts else 0, "sample_size": len(ts)}


@router.get("/stats/payment-methods")
async def pay_methods(current_user: dict = Depends(require_capability("bill:read"))):
    return {"message": "Payment method tracking available via audit logs"}


@router.get("/export/json")
async def json_export(status: Optional[str] = Query(None), current_user: dict = Depends(require_capability("bill:read"))):
    query = scoped_query({"status": status} if status else {}, resolve_laundry_id(current_user)); items = []
    async for doc in shop_bills_collection.find(query).sort("created_at", -1).limit(1000): items.append(_dec(doc))
    return {"bills": items, "total": len(items), "exported_at": datetime.now(timezone.utc).isoformat()}


@router.post("/diff")
async def bill_diff(body: dict = Body(...), current_user: dict = Depends(require_capability("bill:read"))):
    laundry_id = resolve_laundry_id(current_user)
    d1 = _dec(await _find_bill(body.get("bill_id_1"), laundry_id)); d2 = _dec(await _find_bill(body.get("bill_id_2"), laundry_id))
    diff = {}
    for key in ("client_name", "grand_total", "total_amount", "discounts", "transport_fee", "taxes", "status", "payment_status"):
        v1, v2 = d1.get(key), d2.get(key)
        if v1 != v2: diff[key] = {"bill_1": v1, "bill_2": v2}
    diff["items_count"] = {"bill_1": len(d1.get("items", [])), "bill_2": len(d2.get("items", []))}
    return {"bill_1": d1.get("bill_number"), "bill_2": d2.get("bill_number"), "diff": diff}


@router.get("/health")
async def health_check(current_user: dict = Depends(require_capability("bill:read"))):
    laundry_id = resolve_laundry_id(current_user)
    return {"status": "ok", "bills_count": await shop_bills_collection.count_documents(scoped_query({}, laundry_id)), "templates_count": await bill_templates_collection.count_documents(scoped_query({}, laundry_id))}


@router.get("/schema")
async def schema_info(current_user: dict = Depends(require_capability("bill:read"))):
    return {"bill_statuses": SHOP_BILL_STATUSES, "payment_statuses": SHOP_PAYMENT_STATUSES, "recurring_intervals": RECURRING_INTERVALS, "discount_types": ["FIXED", "PERCENT"]}


@router.post("/export/csv-by-ids")
async def csv_ids(body: dict = Body(...), current_user: dict = Depends(require_capability("bill:read"))):
    output = io.StringIO(); writer = csv.writer(output)
    writer.writerow(["Bill Number", "Client", "Grand Total", "Paid", "Outstanding", "Status"])
    laundry_id = resolve_laundry_id(current_user)
    for bid in body.get("bill_ids", []):
        raw = await shop_bills_collection.find_one({"_id": parse_object_id(bid, "Bill ID")})
        if raw:
            try:
                assert_same_laundry(raw, laundry_id, "Shop bill")
            except HTTPException:
                continue
            d = _dec(raw); writer.writerow([d.get("bill_number"), d.get("client_name"), d.get("grand_total", 0), d.get("paid_amount", 0), d.get("outstanding_amount", 0), d.get("status")])
    output.seek(0)
    return StreamingResponse(iter([output.getvalue()]), media_type="text/csv", headers={"Content-Disposition": "attachment; filename=selected-bills.csv"})


@router.get("/stats/payment-projection")
async def projection(days: int = Query(30, ge=1, le=90), current_user: dict = Depends(require_capability("bill:read"))):
    total = 0.0
    async for raw in shop_bills_collection.find(scoped_query({"outstanding_amount": {"$gt": 0}, "status": {"$ne": "CANCELLED"}}, resolve_laundry_id(current_user))): total += _dec(raw).get("outstanding_amount", 0)
    return {"total_outstanding": money(total), "projected_days": days, "avg_daily_collection": money(total / days) if days > 0 else 0}


@router.get("/export/summary")
async def export_summary(current_user: dict = Depends(require_capability("bill:read"))):
    result = await shop_bills_collection.aggregate([match_stage(resolve_laundry_id(current_user)), {"$group": {"_id": None, "total_bills": {"$sum": 1}, "total_revenue": {"$sum": "$grand_total"}, "total_paid": {"$sum": "$paid_amount"}, "total_outstanding": {"$sum": "$outstanding_amount"}}}]).to_list(length=1)
    r = result[0] if result else {"total_bills": 0, "total_revenue": 0, "total_paid": 0, "total_outstanding": 0}
    return {"total_bills": r["total_bills"], "total_revenue": money(r["total_revenue"]), "total_paid": money(r["total_paid"]), "total_outstanding": money(r["total_outstanding"]), "exported_at": datetime.now(timezone.utc).isoformat()}


@router.get("/info")
async def api_info(current_user: dict = Depends(require_capability("bill:read"))):
    return {"module": "Shop Bills", "version": "2.0.0", "total_features": 100}


@router.get("/expiring")
async def expiring_bills(
    days: int = Query(7, ge=1, le=365),
    current_user: dict = Depends(require_capability("bill:read")),
):
    now = datetime.now(timezone.utc)
    horizon = now + timedelta(days=days)
    items = []
    async for doc in shop_bills_collection.find(scoped_query({"status": {"$nin": ["DELIVERED", "CANCELLED"]}}, resolve_laundry_id(current_user))):
        d = _dec(doc)
        dd = d.get("delivery_date")
        if dd is None:
            continue
        try:
            if isinstance(dd, str):
                dd = datetime.fromisoformat(dd)
            if dd.tzinfo is None:
                dd = dd.replace(tzinfo=timezone.utc)
        except (ValueError, TypeError):
            continue
        if now <= dd <= horizon:
            items.append(d)
    return {"items": items, "total": len(items)}


@router.get("/attention-needed")
async def attention_needed(
    current_user: dict = Depends(require_capability("bill:read")),
):
    now = datetime.now(timezone.utc)
    items = []
    async for doc in shop_bills_collection.find(scoped_query({"outstanding_amount": {"$gt": 0}, "status": {"$ne": "CANCELLED"}}, resolve_laundry_id(current_user))):
        d = _dec(doc)
        reasons = []
        if d.get("payment_status") == "OVERDUE":
            reasons.append("OVERDUE")
        dd = d.get("delivery_date")
        try:
            if isinstance(dd, str):
                dd = datetime.fromisoformat(dd)
            if dd is not None and dd.tzinfo is None:
                dd = dd.replace(tzinfo=timezone.utc)
        except (ValueError, TypeError):
            dd = None
        if dd is not None and dd < now and d.get("status") not in ("DELIVERED",):
            reasons.append("DELIVERY_OVERDUE")
        if (d.get("outstanding_amount", 0) or 0) > 0:
            reasons.append("UNPAID")
        if reasons:
            d["reasons"] = reasons
            items.append(d)
    return {"items": items, "total": len(items)}


@router.get("/archived")
async def list_archived(
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=200),
    current_user: dict = Depends(require_capability("bill:read")),
):
    query = scoped_query({"archived": True}, resolve_laundry_id(current_user))
    total = await shop_bills_collection.count_documents(query)
    items = []
    async for doc in shop_bills_collection.find(query).sort("updated_at", -1).skip(skip).limit(limit):
        items.append(_dec(doc))
    return {"items": items, "total": total}


@router.get("/stats/collection-rate")
async def collection_rate(current_user: dict = Depends(require_capability("bill:read"))):
    total_revenue = 0.0; total_paid = 0.0
    async for doc in shop_bills_collection.find(scoped_query({}, resolve_laundry_id(current_user))):
        d = _dec(doc); total_revenue += d.get("grand_total", 0) or 0; total_paid += d.get("paid_amount", 0) or 0
    rate = money((total_paid / total_revenue) * 100) if total_revenue > 0 else 0.0
    return {"total_revenue": money(total_revenue), "total_paid": money(total_paid), "collection_rate": rate}


@router.get("/stats/monthly-trends")
async def monthly_trends(
    months: int = Query(12, ge=1, le=60),
    current_user: dict = Depends(require_capability("bill:read")),
):
    buckets: dict = {}
    async for doc in shop_bills_collection.find(scoped_query({}, resolve_laundry_id(current_user))):
        d = _dec(doc); created = _as_dt(d.get("created_at"))
        if created is None:
            continue
        key = f"{created.year:04d}-{created.month:02d}"
        b = buckets.setdefault(key, {"month": key, "count": 0, "revenue": 0.0, "paid": 0.0})
        b["count"] += 1
        b["revenue"] += d.get("grand_total", 0) or 0
        b["paid"] += d.get("paid_amount", 0) or 0
    ordered = sorted(buckets.values(), key=lambda x: x["month"], reverse=True)[:months]
    for b in ordered:
        b["revenue"] = money(b["revenue"]); b["paid"] = money(b["paid"])
    return {"items": ordered, "total": len(ordered)}


@router.get("/stats/top-items")
async def top_items(
    limit: int = Query(20, ge=1, le=100),
    current_user: dict = Depends(require_capability("bill:read")),
):
    agg: dict = {}
    async for doc in shop_bills_collection.find(scoped_query({}, resolve_laundry_id(current_user))):
        for item in _dec(doc).get("items", []):
            name = item.get("item_name") or "(unnamed)"
            a = agg.setdefault(name, {"item_name": name, "quantity": 0, "revenue": 0.0, "bill_count": 0})
            a["quantity"] += item.get("quantity", 0) or 0
            a["revenue"] += item.get("line_total", 0) or 0
            a["bill_count"] += 1
    items = sorted(agg.values(), key=lambda x: x["revenue"], reverse=True)[:limit]
    for it in items:
        it["revenue"] = money(it["revenue"])
    return {"items": items, "total": len(items)}


@router.get("/stats/tag-summary")
async def tag_summary(current_user: dict = Depends(require_capability("bill:read"))):
    agg: dict = {}
    async for doc in shop_bills_collection.find(scoped_query({"tags": {"$exists": True, "$ne": []}}, resolve_laundry_id(current_user)), {"tags": 1, "grand_total": 1}):
        gt = doc.get("grand_total", 0) or 0
        for t in doc.get("tags", []):
            a = agg.setdefault(t, {"tag": t, "count": 0, "total": 0.0})
            a["count"] += 1; a["total"] += gt
    items = sorted(agg.values(), key=lambda x: x["count"], reverse=True)
    for it in items:
        it["total"] = money(it["total"])
    return {"items": items, "total": len(items)}


@router.get("/stats/avg-value")
async def avg_value(
    days: int = Query(30, ge=1, le=3650),
    current_user: dict = Depends(require_capability("bill:read")),
):
    start = datetime.now(timezone.utc) - timedelta(days=days)
    count = 0; total = 0.0
    async for doc in shop_bills_collection.find(scoped_query({}, resolve_laundry_id(current_user))):
        d = _dec(doc); created = _as_dt(d.get("created_at"))
        if created is not None and created >= start:
            count += 1; total += d.get("grand_total", 0) or 0
    return {"days": days, "bill_count": count, "total": money(total), "avg_value": money(total / count) if count else 0.0}


@router.get("/stats/date-range")
async def date_range_stats(
    start_date: str = Query(...),
    end_date: str = Query(...),
    current_user: dict = Depends(require_capability("bill:read")),
):
    start = day_start(parse_day(start_date))
    end = day_start(parse_day(end_date)) + timedelta(days=1)
    count = 0; revenue = 0.0; paid = 0.0
    async for doc in shop_bills_collection.find(scoped_query({}, resolve_laundry_id(current_user))):
        d = _dec(doc); created = _as_dt(d.get("created_at"))
        if created is not None and start <= created < end:
            count += 1; revenue += d.get("grand_total", 0) or 0; paid += d.get("paid_amount", 0) or 0
    return {"start_date": start_date, "end_date": end_date, "total_bills": count, "total_revenue": money(revenue), "total_paid": money(paid), "outstanding": money_sub(revenue, paid)}


@router.get("/reports/tax")
async def tax_report(
    start_date: Optional[str] = Query(None),
    end_date: Optional[str] = Query(None),
    current_user: dict = Depends(require_capability("bill:read")),
):
    start = day_start(parse_day(start_date)) if start_date else None
    end = (day_start(parse_day(end_date)) + timedelta(days=1)) if end_date else None
    taxes = 0.0; revenue = 0.0; count = 0
    async for doc in shop_bills_collection.find(scoped_query({}, resolve_laundry_id(current_user))):
        d = _dec(doc); created = _as_dt(d.get("created_at"))
        if start is not None and (created is None or created < start):
            continue
        if end is not None and (created is None or created >= end):
            continue
        taxes += d.get("taxes", 0) or 0; revenue += d.get("grand_total", 0) or 0; count += 1
    return {"start_date": start_date, "end_date": end_date, "bill_count": count, "total_tax": money(taxes), "total_revenue": money(revenue)}


@router.get("/count")
async def bill_count(
    status: Optional[str] = Query(None),
    payment_status: Optional[str] = Query(None),
    current_user: dict = Depends(require_capability("bill:read")),
):
    query: dict = {}
    if status:
        query["status"] = status
    if payment_status:
        query["payment_status"] = payment_status
    return {"count": await shop_bills_collection.count_documents(scoped_query(query, resolve_laundry_id(current_user)))}


@router.get("/by-number/{bill_number}")
async def by_number(bill_number: str, current_user: dict = Depends(require_capability("bill:read"))):
    laundry_id = resolve_laundry_id(current_user)
    raw = await shop_bills_collection.find_one({"bill_number": bill_number})
    assert_same_laundry(raw, laundry_id, "Shop bill")
    if not raw:
        raise HTTPException(status_code=404, detail="Shop bill not found")
    return _dec(raw)


@router.get("/{bill_id}/timeline")
async def bill_timeline(bill_id: str, current_user: dict = Depends(require_capability("bill:read"))):
    # Ownership gate first: a foreign bill id must 404, never leak its trail.
    await _find_bill(bill_id, resolve_laundry_id(current_user))
    events = []
    async for doc in audit_collection.find({"entity_id": bill_id}).sort("timestamp", 1).limit(200):
        doc["id"] = str(doc.pop("_id", ""))
        events.append(doc)
    return {"bill_id": bill_id, "items": events, "total": len(events)}


@router.get("/{bill_id}/payment-history")
async def payment_history(bill_id: str, current_user: dict = Depends(require_capability("bill:read"))):
    raw = await _find_bill(bill_id, resolve_laundry_id(current_user))
    doc = _dec(raw)
    history = [
        h for h in doc.get("notes_history", [])
        if "payment" in str(h.get("category", "")).lower() or "payment" in str(h.get("new_notes", "")).lower()
    ]
    return {"bill_id": bill_id, "paid_amount": doc.get("paid_amount", 0), "items": history, "total": len(history)}

