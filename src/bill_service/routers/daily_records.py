"""Daily records workbook — the data behind the A3 two-page daily report.

Page 1 (balance record): linen counts per client location for stock that is
in hotel custody (``AT_CLIENT`` / ``DELIVERED`` — linen confirmed at, or
delivered to, the client and not yet back in the laundry cycle).

Page 2 (daily report): shop bill deliveries, the vehicle log, hotel pieces
received, payments collected, and the free-text remarks block.

Vehicle logs and remarks are the only hand-entered sections — everything
else is aggregated live from the operational collections so the printed
sheet always reflects the books.
"""
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from pymongo.errors import DuplicateKeyError

from ..app_time import day_bounds, parse_day, today
from ..auth_helper import require_capability
from ..crypto_helper import decrypt_dict
from ..database.main_db import (
    client_accounts_collection,
    daily_records_collection,
    gatepasses_collection,
    linens_collection,
    payments_collection,
    shop_bills_collection,
    vehicle_logs_collection,
)
from ..tenancy import resolve_laundry_id, scoped_query
from .bills_common import _serialize_payment, log_audit
from .shop_bill_common import SENSITIVE_FIELDS as SHOP_BILL_SENSITIVE_FIELDS

router = APIRouter(prefix="/daily-records", tags=["daily-records"])

# Linen physically in hotel hands: delivered to the client and either
# confirmed received (AT_CLIENT) or still awaiting confirmation (DELIVERED).
HOTEL_CUSTODY_STATUSES = ["AT_CLIENT", "DELIVERED"]

SHOP_DELIVERY_STATUSES = ["DELIVERED", "COMPLETED"]

GATEPASS_ACTIVE_STATUSES = ["RECEIVED", "PROCESSING", "READY_FOR_DELIVERY", "PARTIALLY_DELIVERED"]


def _parse_date_param(value: Optional[str]) -> Any:
    if not value:
        return today()
    try:
        return parse_day(value)
    except (ValueError, TypeError):
        raise HTTPException(status_code=400, detail="Invalid date format. Use YYYY-MM-DD.")


def _norm(value: Any) -> str:
    return " ".join(str(value or "").casefold().split())


def _num(value: Any) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def _decrypt_if_needed(doc: dict, fields: List[str]) -> dict:
    if "encryption_metadata" not in doc:
        return doc
    try:
        return decrypt_dict(doc, fields)
    except Exception:
        return doc


# ---------------------------------------------------------------------------
# Vehicle logs
# ---------------------------------------------------------------------------
class VehicleLogUpsert(BaseModel):
    log_date: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    vehicle_no: str = Field(min_length=1, max_length=60)
    driver: Optional[str] = Field(default=None, max_length=120)
    trips: int = Field(default=0, ge=0)
    start_km: Optional[float] = Field(default=None, ge=0)
    end_km: Optional[float] = Field(default=None, ge=0)
    fuel_liters: Optional[float] = Field(default=None, ge=0)
    fuel_amount: Optional[float] = Field(default=None, ge=0)
    note: Optional[str] = Field(default=None, max_length=500)


def _serialize_vehicle_log(doc: dict) -> dict:
    out = {k: v for k, v in doc.items() if k not in {"_id", "laundry_id"}}
    out["id"] = str(doc["_id"])
    return out


@router.get("/vehicle-logs")
async def list_vehicle_logs(
    date: Optional[str] = Query(None),
    current_user: dict = Depends(require_capability("report:read")),
):
    laundry_id = resolve_laundry_id(current_user)
    _parse_date_param(date)  # validate format
    query: Dict[str, Any] = {}
    if date:
        query["log_date"] = date
    cursor = vehicle_logs_collection.find(scoped_query(query, laundry_id)).sort(
        [("log_date", -1), ("vehicle_no", 1)]
    )
    return [_serialize_vehicle_log(doc) async for doc in cursor]


@router.post("/vehicle-logs", status_code=201)
async def create_vehicle_log(
    payload: VehicleLogUpsert,
    current_user: dict = Depends(require_capability("bill:write")),
):
    laundry_id = resolve_laundry_id(current_user)
    now = datetime.now(timezone.utc)
    start_km, end_km = payload.start_km, payload.end_km
    total_km = (
        round(end_km - start_km, 2)
        if start_km is not None and end_km is not None and end_km >= start_km
        else None
    )
    doc = {
        "laundry_id": laundry_id,
        "log_date": payload.log_date,
        "vehicle_no": payload.vehicle_no.strip(),
        "driver": (payload.driver or "").strip() or None,
        "trips": payload.trips,
        "start_km": start_km,
        "end_km": end_km,
        "total_km": total_km,
        "fuel_liters": payload.fuel_liters,
        "fuel_amount": payload.fuel_amount,
        "note": (payload.note or "").strip() or None,
        "created_by": str(current_user.get("auth_id") or current_user.get("sub") or ""),
        "created_at": now,
        "updated_at": now,
    }
    result = await vehicle_logs_collection.insert_one(doc)
    doc["_id"] = result.inserted_id
    await log_audit(current_user.get("auth_id", "system"), "VEHICLE_LOG_CREATE", "vehicle_log", str(result.inserted_id), laundry_id=laundry_id)
    return _serialize_vehicle_log(doc)


@router.put("/vehicle-logs/{log_id}")
async def update_vehicle_log(
    log_id: str,
    payload: VehicleLogUpsert,
    current_user: dict = Depends(require_capability("bill:write")),
):
    from bson import ObjectId
    from bson.errors import InvalidId

    laundry_id = resolve_laundry_id(current_user)
    try:
        oid = ObjectId(log_id)
    except (InvalidId, TypeError):
        raise HTTPException(status_code=404, detail="Vehicle log not found")

    start_km, end_km = payload.start_km, payload.end_km
    total_km = (
        round(end_km - start_km, 2)
        if start_km is not None and end_km is not None and end_km >= start_km
        else None
    )
    update = {
        "$set": {
            "log_date": payload.log_date,
            "vehicle_no": payload.vehicle_no.strip(),
            "driver": (payload.driver or "").strip() or None,
            "trips": payload.trips,
            "start_km": start_km,
            "end_km": end_km,
            "total_km": total_km,
            "fuel_liters": payload.fuel_liters,
            "fuel_amount": payload.fuel_amount,
            "note": (payload.note or "").strip() or None,
            "updated_at": datetime.now(timezone.utc),
        }
    }
    result = await vehicle_logs_collection.update_one(
        scoped_query({"_id": oid}, laundry_id), update
    )
    if result.matched_count == 0:
        raise HTTPException(status_code=404, detail="Vehicle log not found")
    doc = await vehicle_logs_collection.find_one({"_id": oid})
    await log_audit(current_user.get("auth_id", "system"), "VEHICLE_LOG_UPDATE", "vehicle_log", log_id, laundry_id=laundry_id)
    return _serialize_vehicle_log(doc)


@router.delete("/vehicle-logs/{log_id}", status_code=204)
async def delete_vehicle_log(
    log_id: str,
    current_user: dict = Depends(require_capability("bill:write")),
):
    from bson import ObjectId
    from bson.errors import InvalidId

    laundry_id = resolve_laundry_id(current_user)
    try:
        oid = ObjectId(log_id)
    except (InvalidId, TypeError):
        raise HTTPException(status_code=404, detail="Vehicle log not found")
    result = await vehicle_logs_collection.delete_one(scoped_query({"_id": oid}, laundry_id))
    if result.deleted_count == 0:
        raise HTTPException(status_code=404, detail="Vehicle log not found")
    await log_audit(current_user.get("auth_id", "system"), "VEHICLE_LOG_DELETE", "vehicle_log", log_id, laundry_id=laundry_id)


# ---------------------------------------------------------------------------
# Remarks
# ---------------------------------------------------------------------------
class RemarksPayload(BaseModel):
    date: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    remarks: str = Field(default="", max_length=4000)


@router.put("/remarks")
async def put_remarks(
    payload: RemarksPayload,
    current_user: dict = Depends(require_capability("bill:write")),
):
    laundry_id = resolve_laundry_id(current_user)
    try:
        parse_day(payload.date)
    except (ValueError, TypeError):
        raise HTTPException(status_code=400, detail="Invalid date format. Use YYYY-MM-DD.")
    now = datetime.now(timezone.utc)
    try:
        await daily_records_collection.update_one(
            {"laundry_id": laundry_id, "date": payload.date},
            {
                "$set": {
                    "remarks": payload.remarks.strip(),
                    "updated_by": str(current_user.get("auth_id") or current_user.get("sub") or ""),
                    "updated_at": now,
                },
                "$setOnInsert": {"created_at": now},
            },
            upsert=True,
        )
    except DuplicateKeyError:
        raise HTTPException(status_code=409, detail="Concurrent remarks update; retry")
    await log_audit(current_user.get("auth_id", "system"), "DAILY_RECORD_REMARKS", "daily_record", payload.date, laundry_id=laundry_id)
    return {"date": payload.date, "remarks": payload.remarks.strip()}


# ---------------------------------------------------------------------------
# Aggregate report
# ---------------------------------------------------------------------------
@router.get("")
async def daily_records(
    date: Optional[str] = Query(None),
    current_user: dict = Depends(require_capability("report:read")),
):
    laundry_id = resolve_laundry_id(current_user)
    day = _parse_date_param(date)
    date_str = day.isoformat()
    start, end = day_bounds(day)

    # ── Linen balance: stock in hotel custody, grouped by owner + item parts ──
    linen_groups: Dict[tuple, Dict[str, Any]] = {}
    locations: set = set()
    async for doc in linens_collection.find(
        scoped_query({"status": {"$in": HOTEL_CUSTODY_STATUSES}}, laundry_id)
    ):
        client = (doc.get("client_name") or "").strip() or "Unknown"
        category = (doc.get("category") or "").strip()
        item_type = (doc.get("item_type") or "").strip()
        size = (doc.get("size") or "").strip()
        color = (doc.get("color") or "").strip()
        key = (client, category, item_type, size, color)
        group = linen_groups.setdefault(
            key,
            {
                "client_name": client,
                "hotel_id": doc.get("hotel_id"),
                "category": category,
                "item_type": item_type,
                "size": size,
                "color": color,
                "count": 0,
            },
        )
        group["count"] += 1
        locations.add(client)

    # ── Shop deliveries: bills delivered/completed on the business day ──
    shop_rows: List[Dict[str, Any]] = []
    day_filter = {"$gte": start, "$lt": end}
    shop_query = scoped_query(
        {
            "status": {"$in": SHOP_DELIVERY_STATUSES},
            "$or": [
                {"delivery_date": day_filter},
                {"delivery_date": None, "created_at": day_filter},
            ],
        },
        laundry_id,
    )
    async for doc in shop_bills_collection.find(shop_query).sort("created_at", 1):
        dec = _decrypt_if_needed(doc, SHOP_BILL_SENSITIVE_FIELDS)
        shop_rows.append(
            {
                "id": str(dec.get("_id") or dec.get("id") or ""),
                "bill_number": dec.get("bill_number"),
                "client_name": dec.get("client_name"),
                "shop_code": dec.get("shop_code"),
                "total_quantity": _num(dec.get("total_quantity")),
                "grand_total": _num(dec.get("grand_total") or dec.get("total_amount")),
                "status": dec.get("status"),
                "delivery_date": dec.get("delivery_date"),
            }
        )

    # ── Hotel receipts: gate passes received on the business day ──
    receipts: Dict[str, Dict[str, Any]] = {}
    gp_query = scoped_query(
        {
            "status": {"$in": GATEPASS_ACTIVE_STATUSES},
            "receiving_date": day_filter,
        },
        laundry_id,
    )
    async for gp in gatepasses_collection.find(gp_query).sort("receiving_date", 1):
        dec = _decrypt_if_needed(gp, ["client_name", "items", "notes"])
        client = (dec.get("client_name") or "").strip() or "Unknown"
        row = receipts.setdefault(
            client,
            {
                "client_name": client,
                "hotel_id": dec.get("hotel_id"),
                "items": {},
                "total_pcs": 0.0,
                "gate_passes": 0,
            },
        )
        row["gate_passes"] += 1
        for item in dec.get("items") or []:
            if not isinstance(item, dict):
                continue
            qty = _num(item.get("received_qty") or item.get("client_qty"))
            if qty <= 0:
                continue
            name = (item.get("item_name") or "").strip() or "Other"
            spec = (item.get("specification") or "").strip()
            key = f"{name}||{spec}".casefold()
            entry = row["items"].setdefault(
                key, {"item_name": name, "specification": spec or None, "quantity": 0.0}
            )
            entry["quantity"] += qty
            row["total_pcs"] += qty

    # ── Income: payments collected on the business day, split by client type ──
    account_types: Dict[str, str] = {}
    async for account in client_accounts_collection.find(
        scoped_query({}, laundry_id)
    ):
        name = account.get("display_name") or account.get("name") or ""
        atype = (account.get("account_type") or "").strip().lower()
        if name and atype in {"hotel", "shop"}:
            account_types[_norm(name)] = atype

    by_client: Dict[str, Dict[str, Any]] = {}
    async for pay in payments_collection.find(
        scoped_query({"payment_date": day_filter, "reversed_at": None}, laundry_id)
    ):
        try:
            dec = _serialize_payment(pay)
        except Exception:
            continue
        client = (dec.get("client_name") or "").strip() or "Unknown"
        amount = _num(dec.get("amount"))
        if amount <= 0:
            continue
        entry = by_client.setdefault(
            client, {"client_name": client, "account_type": "other", "amount": 0.0}
        )
        entry["account_type"] = account_types.get(_norm(client), "other")
        entry["amount"] += amount

    income = {"hotel_income": 0.0, "shop_income": 0.0, "other_income": 0.0}
    for entry in by_client.values():
        bucket = f"{entry['account_type']}_income"
        income[bucket] = round(income.get(bucket, 0.0) + entry["amount"], 2)
    income["total_income"] = round(sum(income.values()), 2)
    income["by_client"] = sorted(by_client.values(), key=lambda e: -e["amount"])

    # Attach the day's collected income to each hotel receipt row.
    receipt_income = {
        _norm(name): amt
        for name, amt in (
            (e["client_name"], e["amount"]) for e in income["by_client"]
        )
    }
    receipt_rows = []
    for client, row in receipts.items():
        items = sorted(row["items"].values(), key=lambda i: -i["quantity"])
        receipt_rows.append(
            {
                "client_name": client,
                "hotel_id": row["hotel_id"],
                "items": items,
                "total_pcs": round(row["total_pcs"], 2),
                "gate_passes": row["gate_passes"],
                "income": round(receipt_income.get(_norm(client), 0.0), 2),
            }
        )
    receipt_rows.sort(key=lambda r: r["client_name"])

    # ── Vehicle logs for the day ──
    vehicle_logs = [
        _serialize_vehicle_log(doc)
        async for doc in vehicle_logs_collection.find(
            scoped_query({"log_date": date_str}, laundry_id)
        ).sort("vehicle_no", 1)
    ]

    # ── Remarks ──
    remarks_doc = await daily_records_collection.find_one(
        {"laundry_id": laundry_id, "date": date_str}
    )

    shop_total_pkgs = round(sum(r["total_quantity"] for r in shop_rows), 2)
    shop_total_amount = round(sum(r["grand_total"] for r in shop_rows), 2)

    return {
        "date": date_str,
        "linen_balance": {
            "locations": sorted(locations),
            "groups": sorted(linen_groups.values(), key=lambda g: (g["client_name"], g["category"], g["item_type"], g["size"], g["color"])),
        },
        "shop_deliveries": {
            "rows": shop_rows,
            "total_pkgs": shop_total_pkgs,
            "total_amount": shop_total_amount,
        },
        "hotel_receipts": {
            "rows": receipt_rows,
            "total_pcs": round(sum(r["total_pcs"] for r in receipt_rows), 2),
            "total_income": round(sum(r["income"] for r in receipt_rows), 2),
        },
        "vehicle_logs": vehicle_logs,
        "vehicle_fuel_total": round(
            sum(_num(v.get("fuel_amount")) for v in vehicle_logs), 2
        ),
        "vehicle_km_total": round(
            sum(_num(v.get("total_km")) for v in vehicle_logs), 2
        ),
        "income": income,
        "remarks": (remarks_doc or {}).get("remarks") or "",
    }
