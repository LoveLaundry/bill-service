"""Shared helpers, constants and router(s) for `monthly`.

Split from `monthly.py`; feature modules import from here and
`monthly.py` re-exports attributes via ``__getattr__``.
"""
import calendar
import logging
import re
from ..app_time import month_bounds
from ..crypto_helper import decrypt_dict, get_search_token
from ..database.main_db import deliveries_collection, gatepasses_collection, monthly_entries_collection, rewashes_collection
from ..services import balance_engine as be, operations_context as ops_ctx
from ..services.hotel_code import format_bill_number
from ..tenancy import scoped_query
from bson import ObjectId
from bson.errors import InvalidId
from datetime import datetime, timezone
from fastapi import APIRouter, HTTPException, status
from pydantic import BaseModel
from typing import Dict, List, Optional


router = APIRouter(prefix="/monthly", tags=["monthly"])

log = logging.getLogger("bill_service")


MONTH_SENSITIVE_FIELDS = ["client_name", "notes"]

MONTH_SENSITIVE_FIELDS = ["client_name", "notes"]
REWASH_SENSITIVE_FIELDS = ["client_name", "notes"]

REWASH_SENSITIVE_FIELDS = ["client_name", "notes"]
DELIVERY_SENSITIVE_FIELDS = ["client_name", "items", "notes"]

DELIVERY_SENSITIVE_FIELDS = ["client_name", "items", "notes"]
GATEPASS_SENSITIVE_FIELDS = ["client_name", "items", "notes"]

GATEPASS_SENSITIVE_FIELDS = ["client_name", "items", "notes"]
QUOTATION_SENSITIVE_FIELDS = ["client_name", "quotation_title", "line_items"]


# --------------------------------------------------------------------------
# Serialization / document helpers
# --------------------------------------------------------------------------
def _serialize_month(doc: dict) -> dict:
    decrypted = decrypt_dict(doc, MONTH_SENSITIVE_FIELDS)
    decrypted["id"] = str(decrypted["_id"])
    del decrypted["_id"]
    decrypted.pop("client_name_search", None)
    return decrypted


def _parse_month_numbers(year: int, month: int) -> int:
    try:
        return calendar.monthrange(year, month)[1]
    except (ValueError, OverflowError):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid year/month {year}-{month}.",
        )


async def _find_gate_pass(gp_id: str) -> Optional[dict]:
    try:
        oid = ObjectId(gp_id)
    except InvalidId:
        return None
    doc = await gatepasses_collection.find_one({"_id": oid})
    if not doc:
        return None
    return decrypt_dict(doc, GATEPASS_SENSITIVE_FIELDS)


async def _find_quotation(quotation_id: Optional[str], laundry_id: str) -> Optional[dict]:
    """Read a quotation from the MAIN cluster (mirrors bills.py)."""
    from ..database.connection_manager import get_client

    if not quotation_id:
        return None
    try:
        q_oid = ObjectId(quotation_id)
    except Exception:
        return None
    motor_client = get_client("MAIN")
    for db_name in ("quotations_db", "quotations", "laundry_db"):
        try:
            coll = motor_client[db_name]["quotations"]
            qu = await coll.find_one(scoped_query({"_id": q_oid}, laundry_id))
            if qu:
                return decrypt_dict(qu, QUOTATION_SENSITIVE_FIELDS)
        except Exception as exc:
            # Never silent: a decrypt/read failure here is exactly what makes
            # every price in the monthly grid disappear.
            log.warning(
                "monthly: could not read quotation %s from %s: %s",
                quotation_id,
                db_name,
                exc,
            )
            continue
    log.debug("monthly: quotation %s not found for laundry %s", quotation_id, laundry_id)
    return None


def _item_key(name: str, spec: Optional[str]) -> str:
    return be.item_key(name, spec)


def _split_key(key: str):
    name, _, spec = key.partition("||")
    return name, spec or None


def _item_unit(item_name: str) -> str:
    return "kg" if "curtain" in item_name.casefold() else "pcs"


def _normalized_item(name: str, spec: Optional[str]) -> tuple[str, str]:
    """Case/whitespace-insensitive identity used to reconcile history with a
    quotation. Display names stay untouched; only matching uses this."""
    def squash(value: Optional[str]) -> str:
        return re.sub(r"\s+", " ", value or "").strip().casefold()
    return squash(name), squash(spec)


def _align_usage_with_quotation(
    usage: Dict[str, float], row_map: Dict[str, dict]
) -> Dict[str, float]:
    """Point historical usage at the quotation row that denotes the same item.

    Gate passes and quotations are typed independently, so "Bed Sheet" and
    "Bed sheet" (or a missing vs. blank specification) used to produce two
    rows: a priced quotation row with no quantity and an unpriced history row
    carrying all of it. Matching normalizes both sides and falls back to the
    item name only when the quotation has exactly one row for it.
    """
    if not row_map:
        return usage
    by_identity: Dict[tuple[str, str], str] = {}
    by_name: Dict[str, List[str]] = {}
    for key, row in row_map.items():
        name, spec = _normalized_item(row["item_name"], row["specification"])
        by_identity[(name, spec)] = key
        by_name.setdefault(name, []).append(key)

    aligned: Dict[str, float] = {}
    for key, qty in usage.items():
        target = key if key in row_map else None
        if target is None:
            name, spec = _split_key(key)
            normalized = _normalized_item(name, spec)
            target = by_identity.get(normalized)
            if target is None:
                candidates = by_name.get(normalized[0], [])
                if len(candidates) == 1:
                    candidate = row_map[candidates[0]]
                    candidate_spec = _normalized_item(candidate["item_name"], candidate["specification"])[1]
                    # Only bridge a missing/blank specification, never one
                    # named variant into another ("Blue" must not become "White").
                    if not normalized[1] or not candidate_spec:
                        target = candidates[0]
        final = target or key
        aligned[final] = aligned.get(final, 0) + qty
    return aligned


def _next_month_doc(client_name: str, kind: str, year: int, month: int, laundry_id: str) -> dict:
    now = datetime.now(timezone.utc)
    return {
        "laundry_id": laundry_id,
        "client_name": client_name,
        "client_name_search": get_search_token(client_name),
        "kind": kind,
        "year": year,
        "month": month,
        "quotation_id": None,
        "days": {},
        "created_at": now,
        "updated_at": now,
    }


async def _find_month_doc(
    client_name: str, kind: str, year: int, month: int, laundry_id: Optional[str] = None
) -> Optional[dict]:
    query: dict = {
        "client_name_search": get_search_token(client_name),
        "kind": kind,
        "year": year,
        "month": month,
    }
    if laundry_id:
        return await monthly_entries_collection.find_one(scoped_query(query, laundry_id))
    return await monthly_entries_collection.find_one(query)


async def _require_month_doc(
    client_name: str, kind: str, year: int, month: int, message: str, laundry_id: Optional[str] = None
) -> dict:
    doc = await _find_month_doc(client_name, kind, year, month, laundry_id)
    if not doc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=message)
    return doc


# --------------------------------------------------------------------------
# Item rows: quotation prices + per-client historical usage ordering
# --------------------------------------------------------------------------
async def _historical_usage(client_name: str, laundry_id: str | None = None) -> Dict[str, float]:
    """Sum of received_qty per item_key across the client's gate passes."""
    usage: Dict[str, float] = {}
    base: dict = {
        "client_name_search": get_search_token(client_name),
        "status": {"$ne": "CANCELLED"},
    }
    cursor = gatepasses_collection.find(
        scoped_query(base, laundry_id) if laundry_id else base
    )
    async for gp in cursor:
        try:
            decrypted = decrypt_dict(gp, GATEPASS_SENSITIVE_FIELDS)
        except Exception:
            continue
        for it in decrypted.get("items", []):
            key = _item_key(it.get("item_name", ""), it.get("specification"))
            usage[key] = usage.get(key, 0) + float(it.get("received_qty", 0) or 0)
    return usage


async def _build_rows(
    client_name: str, quotation_id: Optional[str], laundry_id: str | None = None
) -> List[dict]:
    """Rows = quotation line items (expanded by specification) + historical
    extras, ordered by usage desc, priced first, then name."""
    quotation = await _find_quotation(quotation_id, laundry_id) if laundry_id else None
    row_map: Dict[str, dict] = {}
    # The line's base price is the default agreement price, specs or not.
    default_prices: Dict[str, float] = {}

    if quotation:
        for li in quotation.get("line_items", []):
            name = li.get("item_name", "")
            category = li.get("category")
            base_price = float(li.get("unit_price") or li.get("price") or 0.0)
            if name and base_price > 0:
                default_prices[_normalized_item(name, None)[0]] = base_price
            specs = li.get("specifications") or []
            if specs:
                for spec in specs:
                    key = _item_key(name, spec.get("specification"))
                    spec_price = float(spec.get("unit_price") or 0.0)
                    price = spec_price if spec_price > 0 else base_price
                    row_map[key] = {
                        "item_name": name,
                        "specification": spec.get("specification") or "",
                        "category": category,
                        "unit_price": price,
                        "has_price": price > 0,
                    }
            else:
                key = _item_key(name, None)
                row_map[key] = {
                    "item_name": name,
                    "specification": "",
                    "category": category,
                    "unit_price": base_price,
                    "has_price": base_price > 0,
                }

    usage = _align_usage_with_quotation(await _historical_usage(client_name, laundry_id), row_map)
    for key in usage:
        if key in row_map:
            continue
        name, spec = _split_key(key)
        # A specification the quotation does not list still belongs to the
        # item: price it from the line's default instead of showing 'No price'.
        default_price = default_prices.get(_normalized_item(name, None)[0], 0.0)
        row_map[key] = {
            "item_name": name,
            "specification": spec or "",
            "category": None,
            "unit_price": default_price,
            "has_price": default_price > 0,
        }

    rows = [
        {
            "item_name": r["item_name"],
            "specification": r["specification"],
            "category": r["category"],
            "unit_price": r["unit_price"],
            "has_price": r["has_price"],
            "unit": _item_unit(r["item_name"]),
            "usage_qty": usage.get(_item_key(r["item_name"], r["specification"] or None), 0),
        }
        for r in row_map.values()
    ]
    rows.sort(key=lambda r: (-r["usage_qty"], not r["has_price"], r["item_name"].lower()))
    return rows


def _row_lookup(rows: List[dict]) -> Dict[str, dict]:
    return {_item_key(r["item_name"], r["specification"] or None): r for r in rows}


# --------------------------------------------------------------------------
# Matrix read
# --------------------------------------------------------------------------
def _day_states(doc: Optional[dict], month_length: int) -> List[dict]:
    """Serialize every day of the month.

    Every day carries the FULL shape - including its quantities and the IDs of
    the records it generated - because the grid's day dialog reads them to
    re-open a day as it was entered and to offer "Activate" on the records a
    confirmed day created. Returning a partial dict here would not error: the
    response model would silently substitute empty defaults, and the operator
    would see a day they had entered as blank with nothing to activate.
    """
    days_map = (doc or {}).get("days") or {}
    out = []
    for day in range(1, month_length + 1):
        st = days_map.get(str(day))
        if not st:
            out.append(
                {
                    "day": day,
                    "date": "",
                    "status": "EMPTY",
                    "total_qty": 0,
                    "quantities": {},
                    "piece_quantities": {},
                    "bill_number": None,
                    "gate_pass_number": None,
                    "alrs_number": None,
                    "gate_pass_ids": [],
                    "delivery_ids": [],
                    "rewash_ids": [],
                    "confirmed_by": None,
                    "confirmed_at": None,
                    "notes": None,
                }
            )
            continue
        out.append(
            {
                "day": day,
                "date": st.get("date", ""),
                "status": st.get("status", "DRAFT"),
                "total_qty": float(st.get("total_qty", 0) or 0),
                "quantities": {
                    str(k): float(v) for k, v in (st.get("quantities") or {}).items()
                },
                "piece_quantities": {
                    str(k): int(v) for k, v in (st.get("piece_quantities") or {}).items()
                },
                "bill_number": st.get("bill_number"),
                "gate_pass_number": st.get("gate_pass_number"),
                "alrs_number": st.get("alrs_number"),
                "gate_pass_ids": list(st.get("gate_pass_ids") or []),
                "delivery_ids": list(st.get("delivery_ids") or []),
                "rewash_ids": list(st.get("rewash_ids") or []),
                "confirmed_by": st.get("confirmed_by"),
                "confirmed_at": st.get("confirmed_at"),
                "notes": st.get("notes"),
            }
        )
    return out


def _cells_from_days(doc: Optional[dict]) -> Dict[str, Dict[str, float]]:
    cells: Dict[str, Dict[str, float]] = {}
    days_map = (doc or {}).get("days") or {}
    for st in days_map.values():
        q = st.get("quantities") or {}
        for key, qty in q.items():
            if qty <= 0:
                continue
            cells.setdefault(str(key), {})[str(st["day"])] = float(qty)
    return cells


async def _live_operations_summary(
    client_name: str, year: int, month: int, laundry_id: str | None = None
) -> dict:
    """Return month activity plus the client's current live gate-pass balance."""
    receiving_month = await _find_month_doc(client_name, "receiving", year, month, laundry_id)
    receiving_days = (receiving_month or {}).get("days") or {}
    gate_pass_ids = list(
        dict.fromkeys(
            gate_pass_id
            for day_state in receiving_days.values()
            for gate_pass_id in (day_state.get("gate_pass_ids") or [])
        )
    )
    month_gate_pass_ids = set(gate_pass_ids)
    all_gate_pass_ids = set(gate_pass_ids)
    _gp_query: dict = {"client_name_search": get_search_token(client_name)}
    if laundry_id:
        _gp_query = scoped_query(_gp_query, laundry_id)
    async for gate_pass_doc in gatepasses_collection.find(
        _gp_query
    ):
        all_gate_pass_ids.add(str(gate_pass_doc["_id"]))
    gate_passes = await ops_ctx.load_gate_passes(list(all_gate_pass_ids))
    month_gate_passes = [
        gp for gp in gate_passes
        if str(gp.get("id")) in month_gate_pass_ids
    ]
    draft_count = sum(1 for gp in month_gate_passes if gp.get("status") == "DRAFT")
    active_gate_passes = [
        gp for gp in gate_passes if gp.get("status") not in ("DRAFT", "CANCELLED")
    ]
    active_ids = [str(gp["id"]) for gp in active_gate_passes]
    deliveries, returns = await ops_ctx.load_movements(active_ids)
    delivered_by_gp = be.compute_delivered_by_gate_pass(deliveries)
    returned_by_gp = ops_ctx.returned_by_gate_pass(returns)
    balances = ops_ctx.balances_for(
        active_gate_passes, delivered_by_gp, returned_by_gp
    )
    totals = {
        metric: {"pcs": 0.0, "kg": 0.0}
        for metric in (
            "received_qty",
            "delivered_qty",
            "returned_back_qty",
            "outstanding_delivery_qty",
        )
    }
    month_start, month_end = month_bounds(year, month)
    _delivery_query: dict = {"delivery_date": {"$gte": month_start, "$lt": month_end}}
    if laundry_id:
        _delivery_query = scoped_query(_delivery_query, laundry_id)
    async for delivery_doc in deliveries_collection.find(
        _delivery_query
    ):
        delivery = decrypt_dict(delivery_doc, DELIVERY_SENSITIVE_FIELDS)
        if (delivery.get("client_name") or "").strip().casefold() != client_name.strip().casefold():
            continue
        if delivery.get("status") in ("DRAFT", "CANCELLED"):
            continue
        for item in delivery.get("items") or []:
            unit = _item_unit(item.get("item_name", ""))
            totals["delivered_qty"][unit] += float(item.get("quantity", 0) or 0)

    for gp in active_gate_passes:
        gp_id = str(gp["id"])
        balance = balances[gp_id]
        units = {
            be.item_key(item.get("item_name", ""), item.get("specification")):
                item.get("unit")
                or ("kg" if "curtain" in item.get("item_name", "").casefold() else "pcs")
            for item in gp.get("items", [])
        }
        for item_key, item_balance in balance["items"].items():
            unit = "kg" if units.get(item_key) == "kg" else "pcs"
            if gp_id in month_gate_pass_ids:
                totals["received_qty"][unit] += float(
                    item_balance.get("received_qty", 0) or 0
                )
            for metric in ("returned_back_qty", "outstanding_delivery_qty"):
                totals[metric][unit] += float(item_balance.get(metric, 0) or 0)
    return {
        "gate_pass_count": sum(
            1 for gp in month_gate_passes
            if gp.get("status") not in ("DRAFT", "CANCELLED")
        ),
        "draft_gate_pass_count": draft_count,
        "totals": {
            metric: {unit: round(value, 2) for unit, value in values.items()}
            for metric, values in totals.items()
        },
    }


# --------------------------------------------------------------------------
# Day confirmation — creates real records (starting in DRAFT)
# --------------------------------------------------------------------------
async def _available_per_item(gp_decrypted: dict) -> Dict[str, float]:
    """Live deliverable quantity per item on one gate pass.

    Uses the canonical balance engine: requested quantity may not exceed
    received - already delivered by ACTIVE (non-draft, non-cancelled)
    deliveries. DRAFT deliveries are invisible to availability.
    """
    gp_id = str(gp_decrypted.get("id") or gp_decrypted.get("_id"))
    active_deliveries: List[dict] = []
    dl_cursor = deliveries_collection.find(
        {"gate_pass_id": gp_id, "status": {"$nin": ["CANCELLED", "DRAFT"]}}
    )
    async for dl in dl_cursor:
        try:
            active_deliveries.append(decrypt_dict(dl, DELIVERY_SENSITIVE_FIELDS))
        except Exception:
            continue
    delivered_map = be.compute_delivered_by_item(active_deliveries)
    balance = be.compute_gate_pass_balance(gp_decrypted.get("items", []), delivered_map, {})
    return {k: v["outstanding_delivery_qty"] for k, v in balance.get("items", {}).items()}


async def _same_day_receiving_gp(
    client_name: str, year: int, month: int, day: int, laundry_id: Optional[str] = None
) -> Optional[dict]:
    receiving_doc = await _find_month_doc(client_name, "receiving", year, month, laundry_id)
    if not receiving_doc:
        return None
    day_state = (receiving_doc.get("days") or {}).get(str(day))
    if not day_state or day_state.get("status") != "CONFIRMED":
        return None
    gp_ids = day_state.get("gate_pass_ids") or []
    if not gp_ids:
        return None
    return await _find_gate_pass(gp_ids[0])


async def _next_rewash_number(date: datetime) -> str:
    base = date.strftime("RW-%Y%m%d")
    prefix = f"{base}-"
    latest = await rewashes_collection.find_one(
        {"rewash_number": {"$regex": f"^{re.escape(prefix)}"}},
        sort=[("rewash_number", -1)],
    )
    if latest:
        start = int(latest["rewash_number"].split("-")[-1]) + 1
    else:
        start = 1
    while True:
        candidate = f"{prefix}{start:04d}"
        existing = await rewashes_collection.find_one({"rewash_number": candidate})
        if not existing:
            return candidate
        start += 1


class _SyncPayload(BaseModel):
    client_name: str
    year: int
    month: int
    kinds: List[str] = ["receiving", "delivery", "rewash"]


class _SyncAllPayload(BaseModel):
    year: int
    month: int


def _day_sync_detail(day_state: dict, day_num: int, year: int, month: int) -> dict:
    """Build a single day sync-detail dict from a monthly day state."""
    date_str = f"{year:04d}-{month:02d}-{day_num:02d}"
    if not day_state:
        return {
            "day": day_num, "date": date_str, "status": "empty",
            "gate_pass_ids": [], "bill_ids": [], "return_ids": [],
            "quantities_total": 0,
        }
    gp_ids = day_state.get("gate_pass_ids") or []
    bill_ids = day_state.get("bill_ids") or []
    return_ids = day_state.get("return_ids") or []
    st = day_state.get("status", "DRAFT")
    quantities = day_state.get("quantities") or {}
    total_qty = sum(float(v) for v in quantities.values() if v)

    if st == "CONFIRMED" and gp_ids:
        sync_st = "synced"
    elif st == "CONFIRMED":
        sync_st = "pending"
    elif st == "CANCELLED":
        sync_st = "synced"  # nothing to sync
    elif total_qty > 0:
        sync_st = "pending"
    else:
        sync_st = "empty"

    return {
        "day": day_num, "date": date_str, "status": sync_st,
        "gate_pass_ids": [str(i) for i in gp_ids],
        "bill_ids": [str(i) for i in bill_ids],
        "return_ids": [str(i) for i in return_ids],
        "quantities_total": round(total_qty, 2),
    }


def _build_section(doc: Optional[dict], kind: str, year: int, month: int) -> dict:
    """Build a sync section summary for one kind."""
    month_length = calendar.monthrange(year, month)[1]
    days_dict = (doc or {}).get("days") or {}
    details = []
    synced = pending = error = 0
    total_gp = total_bill = total_return = 0

    for d in range(1, month_length + 1):
        day_state = days_dict.get(str(d))
        detail = _day_sync_detail(day_state, d, year, month)
        details.append(detail)
        if detail["status"] == "synced":
            synced += 1
        elif detail["status"] == "pending":
            pending += 1
        elif detail["status"] == "error":
            error += 1
        total_gp += len(detail["gate_pass_ids"])
        total_bill += len(detail["bill_ids"])
        total_return += len(detail["return_ids"])

    if pending == 0 and error == 0 and synced > 0:
        overall = "synced"
    elif error > 0:
        overall = "error"
    elif pending > 0 and synced > 0:
        overall = "partial"
    elif pending > 0:
        overall = "pending"
    else:
        overall = "synced"

    kind_labels = {"receiving": "Receiving", "delivery": "Deliveries", "rewash": "Rewash"}
    return {
        "kind": kind,
        "label": kind_labels.get(kind, kind.title()),
        "total_days": month_length,
        "synced_days": synced,
        "pending_days": pending,
        "error_days": error,
        "gate_pass_count": total_gp,
        "bill_count": total_bill,
        "return_count": total_return,
        "status": overall,
        "details": details,
    }


# --------------------------------------------------------------------------
# Print-data: monthly matrix with optional prefix stripping
# --------------------------------------------------------------------------
def _strip_day_prefixes(day_states: list, include_prefix: bool) -> list:
    """Apply format_bill_number to every day's reference numbers."""
    for day in day_states:
        for field in ("bill_number", "gate_pass_number", "alrs_number"):
            if day.get(field):
                day[field] = format_bill_number(day[field], include_prefix)
    return day_states

