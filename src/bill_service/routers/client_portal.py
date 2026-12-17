"""Hotel and shop client portal endpoints.

Isolation model
---------------
A hotel session token carries ``token_kind == "client"`` and a ``client_scope``
pair, and **no** ``laundry_id`` / ``laundries`` claim. Every staff endpoint in
this service resolves its tenant through ``resolve_laundry_id``, which fails
closed without those claims — so a hotel token is refused everywhere except
this router. Here the scope is resolved explicitly and every query is filtered
by *both* the laundry and the hotel name:

    {"client_name_search": get_search_token(name)} + {"laundry_id": ...}

``client_name`` is stored encrypted, so the filter must use the deterministic
search token (exactly like the staff endpoints do) and results must be passed
through ``decrypt_dict`` before they leave the service.

Hotel routes remain read-only except for explicitly permitted linen custody
scans. Shop order writes live in ``client_shop_orders``.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, HTTPException, Query, Request, Security
from bson import ObjectId
from pydantic import BaseModel, Field

from ..app_time import day_end, day_start, month_bounds, parse_day, today as business_today
from ..money import add as money_add, money, sub as money_sub
from ..auth_helper import get_current_client
from ..crypto_helper import decrypt_dict, get_search_token
from ..database.main_db import (
    bills_collection,
    deliveries_collection,
    gatepasses_collection,
    invoice_disputes_collection,
    invoices_collection,
    payments_collection,
    shop_bills_collection,
)
from ..repositories.main_repository import bump_version, enqueue_sync
from ..services import idempotency, quotation_links
from ..tenancy import scoped_query
from .shop_bill_common import _cas_update_shop_bill

router = APIRouter(prefix="/client-portal", tags=["client-portal"])

GP_SENSITIVE = ["client_name", "items", "notes"]
DELIVERY_SENSITIVE = ["client_name", "items", "notes"]
BILL_SENSITIVE = ["client_name", "quotation_title", "notes", "items"]

# A pass is still "with the laundry" until every piece has come back.
OPEN_GATEPASS_STATUSES = (
    "RECEIVED",
    "PROCESSING",
    "READY_FOR_DELIVERY",
    "PARTIALLY_DELIVERED",
)

# Statuses that can still carry money the hotel owes.
OUTSTANDING_STATUSES = ("PENDING", "ISSUED", "PARTIALLY_PAID")

# Hard ceiling on rows scanned for a money total, so one hotel with years of
# history cannot turn a dashboard request into an unbounded read.
_SUM_SCAN_LIMIT = 5000


def resolve_client_scope(current_user: dict = Security(get_current_client)) -> Dict[str, str]:
    """Return the (laundry, hotel) pair this request may read.

    Fails closed: a staff token, a support token, or a malformed scope is a 403
    rather than a silently empty result.
    """
    if not isinstance(current_user, dict):
        raise HTTPException(status_code=401, detail="Not authenticated")

    if current_user.get("token_kind") != "client":
        raise HTTPException(status_code=403, detail="This endpoint requires a hotel account")

    scope = current_user.get("client_scope")
    if not isinstance(scope, dict):
        raise HTTPException(status_code=403, detail="Hotel session has no account scope")

    laundry_id = str(scope.get("laundry_id") or "").strip().lower()
    client_name = str(scope.get("client_name") or "").strip()
    if not laundry_id or not client_name:
        raise HTTPException(status_code=403, detail="Hotel session has an incomplete scope")

    client_type = str(scope.get("client_type") or "HOTEL").strip().upper()
    if client_type not in ("HOTEL", "SHOP"):
        raise HTTPException(status_code=403, detail="Client session has an unknown account type")

    result = {
        "laundry_id": laundry_id,
        "client_name": client_name,
        "client_type": client_type,
    }
    # The registry id is the stable identity. Keep it out of the scope when the
    # older token shape has none, so legacy sessions still resolve by name.
    entity_field = "hotel_id" if client_type == "HOTEL" else "shop_id"
    entity_id = str(scope.get(entity_field) or "").strip().lower()
    if entity_id:
        result[entity_field] = entity_id
    return result


def resolve_hotel_scope(current_user: dict = Security(get_current_client)) -> Dict[str, str]:
    return _side_scope(current_user, "HOTEL")


def resolve_shop_scope(current_user: dict = Security(get_current_client)) -> Dict[str, str]:
    return _side_scope(current_user, "SHOP")


def _side_scope(current_user: dict, side: str) -> Dict[str, str]:
    scope = resolve_client_scope(current_user)
    require_side(scope, side)
    return scope


def require_side(scope: Dict[str, str], side: str) -> None:
    """Refuse a portal call made by the other side of the business.

    A shop login and a hotel login can belong to the same person and even the
    same laundry; the side on the token is what keeps their data apart.
    """
    if scope.get("client_type") != side:
        raise HTTPException(
            status_code=403,
            detail=f"This endpoint is for {side.lower()} accounts only",
        )


async def _client_query(scope: Dict[str, str]) -> dict:
    """Tenant + hotel filter, built in exactly one place.

    A token with a registry id uses that id first, with the name retained only
    for legacy records that predate id stamping. Gate passes and bills priced
    from a linked quotation are included even when their stored client name is
    an old walk-in value. Without an id, the name-token filter remains in force.
    """
    name_match = {"client_name_search": get_search_token(scope["client_name"])}
    entity_field = "hotel_id" if scope.get("client_type") == "HOTEL" else "shop_id"
    entity_id = scope.get(entity_field)
    if not entity_id:
        return scoped_query(name_match, scope["laundry_id"])

    if entity_field == "hotel_id":
        # Hotel links are authoritative; the same helper is used by the staff
        # lists, so a hotel sees exactly the records the laundry workspace sees.
        return scoped_query(
            await quotation_links.hotel_match(
                entity_id, scope["laundry_id"], scope["client_name"]
            ),
            scope["laundry_id"],
        )

    # Shops have no quotation link side-car; keep the original identity/name
    # behaviour for them.
    return scoped_query(
        {
            "$or": [
                {entity_field: entity_id},
                {**name_match, entity_field: {"$exists": False}},
                {**name_match, entity_field: None},
            ]
        },
        scope["laundry_id"],
    )


def _money(value: Any) -> float:
    try:
        return money(float(value or 0))
    except (TypeError, ValueError):
        return 0.0


def _stamp(value: Any) -> Any:
    return value.isoformat() if hasattr(value, "isoformat") else value


def _as_aware(value: Any) -> Optional[datetime]:
    """Normalize a stored date to an aware datetime (naive means UTC).

    Mongo hands datetimes back naive (UTC), while shop payment dates are ISO
    strings written by the payment endpoints. The statement window is
    LKT-aware, so every value is made aware before it is compared.
    """
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, date):
        return datetime.combine(value, datetime.min.time(), tzinfo=timezone.utc)
    if isinstance(value, str) and value.strip():
        try:
            parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    return None


def _object_id(value: str) -> ObjectId:
    """Parse a document id, or 404 — an unparseable id is not a 500."""
    try:
        return ObjectId(str(value))
    except Exception:
        raise HTTPException(status_code=404, detail="Not found")


# ── List filtering: server-side search, date range and sort ──────────────────

PAYMENT_SENSITIVE = ["client_name", "notes"]


def _date_range(field: str, date_from: Optional[str], date_to: Optional[str]) -> dict:
    # Bounds must be datetimes — pymongo cannot encode bare ``date`` objects.
    # LKT day bounds match how the staff routers filter the same collections.
    # Direct (non-ASGI) calls hand us the ``Query`` sentinel for omitted
    # params; treat anything that is not a string as absent.
    if not isinstance(date_from, str):
        date_from = None
    if not isinstance(date_to, str):
        date_to = None
    try:
        start = parse_day(date_from.strip()) if date_from else None
        end = parse_day(date_to.strip()) if date_to else None
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid date: expected YYYY-MM-DD")
    clause: Dict[str, Any] = {}
    if start is not None:
        clause["$gte"] = day_start(start)
    if end is not None:
        clause["$lte"] = day_end(end)
    return {field: clause} if clause else {}


def _sort_clause(
    sort: Optional[str],
    order: Optional[str],
    allowed: Dict[str, str],
    default_field: str,
) -> List[tuple]:
    """Whitelist-driven sort; unknown keys fall back to the default."""
    sort = sort if isinstance(sort, str) else ""
    order = order if isinstance(order, str) else ""
    direction = 1 if order.strip().lower() == "asc" else -1
    field = allowed.get(sort.strip().lower(), default_field)
    return [(field, direction)]


def _portal_search(q: Optional[str], clauses) -> dict:
    """Free-text filter. Encrypted fields can only match via their
    deterministic search token (exact client name); plaintext fields get a
    case-insensitive regex.

    Returns ``{"$or": [...]}`` — callers MUST merge it with ``_and`` because
    the scoped query may itself carry ``$or``/``$and`` keys."""
    term = q.strip() if isinstance(q, str) else ""
    if not term:
        return {}
    return {"$or": clauses(term)}


def _and(*clauses: dict) -> dict:
    """Merge filter clauses without ever dropping a tenant-scope operator."""
    parts = [c for c in clauses if c]
    if not parts:
        return {}
    if len(parts) == 1:
        return parts[0]
    return {"$and": parts}


@router.get("/summary")
async def portal_summary(
    scope: Dict[str, str] = Security(resolve_hotel_scope),
) -> dict:
    """Headline numbers for the hotel dashboard.

    Totals are computed from stored documents only — this service owns the
    arithmetic, the app never re-adds money.
    """
    query = await _client_query(scope)

    open_passes = await gatepasses_collection.count_documents(
        {**query, "status": {"$in": list(OPEN_GATEPASS_STATUSES)}}
    )

    today = date.today()
    start, end = month_bounds(today.year, today.month)

    deliveries_this_month = await deliveries_collection.count_documents(
        {
            **query,
            "status": {"$ne": "CANCELLED"},
            "delivery_date": {"$gte": start, "$lt": end},
        }
    )

    outstanding = 0.0
    invoiced_this_month = 0.0
    scanned = 0

    cursor = bills_collection.find(
        query,
        {
            "grand_total": 1,
            "paid_amount": 1,
            "payment_status": 1,
            "created_at": 1,
        },
    ).limit(_SUM_SCAN_LIMIT)

    async for doc in cursor:
        scanned += 1
        status = str(doc.get("payment_status") or "").upper()
        if status == "CANCELLED":
            continue
        grand = _money(doc.get("grand_total"))
        if status in OUTSTANDING_STATUSES:
            outstanding += grand - _money(doc.get("paid_amount"))

    # "Invoiced" means invoice documents issued this month, not bills created:
    # a bill is the charge, an invoice is the statement the hotel receives.
    invoice_cursor = invoices_collection.find(
        {
            **query,
            "status": {"$ne": "CANCELLED"},
            "created_at": {"$gte": start, "$lt": end},
        },
        {"total_amount": 1},
    ).limit(_SUM_SCAN_LIMIT)
    async for invoice in invoice_cursor:
        invoiced_this_month += _money(invoice.get("total_amount"))

    # Money actually received this month (reversed receipts do not count).
    payments_this_month = 0.0
    receipt_cursor = payments_collection.find(
        {
            **query,
            "payment_date": {"$gte": start, "$lt": end},
            "reversed_at": {"$exists": False},
        },
        {"amount": 1},
    ).limit(_SUM_SCAN_LIMIT)
    async for receipt in receipt_cursor:
        payments_this_month += _money(receipt.get("amount"))

    # Unpaid invoices past the 7-day term (same rule the invoice UIs show).
    overdue_invoices = await invoices_collection.count_documents(
        {
            **query,
            "status": {"$ne": "CANCELLED"},
            "payment_status": {"$nin": ["PAID", "CANCELLED"]},
            "created_at": {"$lt": datetime.now(timezone.utc) - timedelta(days=7)},
        }
    )

    return {
        "hotel": scope["client_name"],
        "laundry_id": scope["laundry_id"],
        "open_gate_passes": open_passes,
        "deliveries_this_month": deliveries_this_month,
        "outstanding_amount": _money(outstanding),
        "invoiced_this_month": _money(invoiced_this_month),
        "payments_this_month": _money(payments_this_month),
        "overdue_invoices": overdue_invoices,
        "currency": "LKR",
        # Honest about truncation instead of presenting a wrong total as exact.
        "totals_scanned": scanned,
        "totals_truncated": scanned >= _SUM_SCAN_LIMIT,
    }


GATEPASS_SORTABLE = {
    "receiving_date": "receiving_date",
    "gate_pass_number": "gate_pass_number",
    "status": "status",
}


@router.get("/gate-passes")
async def portal_gate_passes(
    status: str | None = Query(None),
    q: str | None = Query(None, max_length=120),
    date_from: str | None = Query(None),
    date_to: str | None = Query(None),
    sort: str | None = Query(None),
    order: str | None = Query(None),
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=200),
    scope: Dict[str, str] = Security(resolve_hotel_scope),
) -> dict:
    query = await _client_query(scope)
    if status:
        query = {**query, "status": status.strip().upper()}
    query = _and(
        query,
        _date_range("receiving_date", date_from, date_to),
        _portal_search(
            q,
            lambda term: [
                {"gate_pass_number": {"$regex": term, "$options": "i"}},
                {"client_name_search": get_search_token(term)},
            ],
        ),
    )

    total = await gatepasses_collection.count_documents(query)
    cursor = (
        gatepasses_collection.find(query)
        .sort(_sort_clause(sort, order, GATEPASS_SORTABLE, "receiving_date"))
        .skip(skip)
        .limit(limit)
    )

    items: List[dict] = []
    async for doc in cursor:
        decrypted = decrypt_dict(doc, GP_SENSITIVE)
        items.append(
            {
                "id": str(decrypted.get("_id") or ""),
                "gate_pass_number": decrypted.get("gate_pass_number"),
                "client_name": decrypted.get("client_name"),
                "quotation_id": decrypted.get("quotation_id"),
                "hotel_id": decrypted.get("hotel_id"),
                "receiving_date": _stamp(decrypted.get("receiving_date")),
                "received_by": decrypted.get("received_by"),
                "status": decrypted.get("status"),
                "items": decrypted.get("items") or [],
                "notes": decrypted.get("notes"),
            }
        )

    return {"total": total, "skip": skip, "limit": limit, "items": items}


DELIVERY_SORTABLE = {
    "delivery_date": "delivery_date",
    "status": "status",
    "delivered_by": "delivered_by",
}


@router.get("/deliveries")
async def portal_deliveries(
    status: str | None = Query(None),
    q: str | None = Query(None, max_length=120),
    date_from: str | None = Query(None),
    date_to: str | None = Query(None),
    sort: str | None = Query(None),
    order: str | None = Query(None),
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=200),
    scope: Dict[str, str] = Security(resolve_hotel_scope),
) -> dict:
    query = await _client_query(scope)
    if status:
        query = {**query, "status": status.strip().upper()}
    query = _and(
        query,
        _date_range("delivery_date", date_from, date_to),
        _portal_search(
            q,
            lambda term: [
                {"gate_pass_id": {"$regex": term, "$options": "i"}},
                {"client_name_search": get_search_token(term)},
            ],
        ),
    )

    total = await deliveries_collection.count_documents(query)
    cursor = (
        deliveries_collection.find(query)
        .sort(_sort_clause(sort, order, DELIVERY_SORTABLE, "delivery_date"))
        .skip(skip)
        .limit(limit)
    )

    items: List[dict] = []
    async for doc in cursor:
        decrypted = decrypt_dict(doc, DELIVERY_SENSITIVE)
        items.append(
            {
                "id": str(decrypted.get("_id") or ""),
                "gate_pass_id": decrypted.get("gate_pass_id"),
                "client_name": decrypted.get("client_name"),
                "delivery_date": _stamp(decrypted.get("delivery_date")),
                "delivered_by": decrypted.get("delivered_by"),
                "received_by": decrypted.get("received_by"),
                "status": decrypted.get("status"),
                "items": decrypted.get("items") or [],
                "corrections": decrypted.get("corrections") or [],
            }
        )

    return {"total": total, "skip": skip, "limit": limit, "items": items}


BILL_SORTABLE = {
    "created_at": "created_at",
    "grand_total": "grand_total",
    "paid_amount": "paid_amount",
    "payment_status": "payment_status",
    "manual_bill_number": "manual_bill_number",
}


@router.get("/bills")
async def portal_bills(
    payment_status: str | None = Query(None),
    q: str | None = Query(None, max_length=120),
    date_from: str | None = Query(None),
    date_to: str | None = Query(None),
    invoiced: bool | None = Query(None, description="Only bills inside an invoice (true) or outside one (false)"),
    sort: str | None = Query(None),
    order: str | None = Query(None),
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=200),
    scope: Dict[str, str] = Security(resolve_hotel_scope),
) -> dict:
    query = await _client_query(scope)
    if payment_status:
        query = {**query, "payment_status": payment_status.strip().upper()}
    if invoiced is True:
        query = _and(query, {"invoice_id": {"$exists": True, "$nin": [None, ""]}})
    elif invoiced is False:
        query = _and(
            query,
            {"$or": [{"invoice_id": {"$exists": False}}, {"invoice_id": None}, {"invoice_id": ""}]},
        )
    query = _and(
        query,
        _date_range("created_at", date_from, date_to),
        _portal_search(
            q,
            lambda term: [
                {"manual_bill_number": {"$regex": term, "$options": "i"}},
                {"client_name_search": get_search_token(term)},
            ],
        ),
    )

    total = await bills_collection.count_documents(query)
    cursor = (
        bills_collection.find(query)
        .sort(_sort_clause(sort, order, BILL_SORTABLE, "created_at"))
        .skip(skip)
        .limit(limit)
    )

    items: List[dict] = []
    async for doc in cursor:
        decrypted = decrypt_dict(doc, BILL_SENSITIVE)
        grand = _money(decrypted.get("grand_total"))
        paid = _money(decrypted.get("paid_amount"))
        items.append(
            {
                "id": str(decrypted.get("_id") or ""),
                "manual_bill_number": decrypted.get("manual_bill_number"),
                "quotation_title": decrypted.get("quotation_title"),
                "quotation_id": decrypted.get("quotation_id"),
                "hotel_id": decrypted.get("hotel_id"),
                "created_at": _stamp(decrypted.get("created_at")),
                "total_quantity": decrypted.get("total_quantity"),
                "grand_total": grand,
                "paid_amount": paid,
                "balance": _money(grand - paid),
                "payment_status": decrypted.get("payment_status"),
                "invoice_id": str(decrypted.get("invoice_id") or "") or None,
                "invoice_no": decrypted.get("invoice_no"),
                "invoice_payment_status": decrypted.get("invoice_payment_status"),
                "invoiced_at": _stamp(decrypted.get("invoiced_at")),
                "has_open_dispute": bool(decrypted.get("has_open_dispute")),
            }
        )

    return {"total": total, "skip": skip, "limit": limit, "items": items}


@router.get("/bills/{bill_id}")
async def portal_bill_detail(
    bill_id: str,
    scope: Dict[str, str] = Security(resolve_hotel_scope),
) -> dict:
    """One invoice, but only if it belongs to this hotel.

    The client filter is part of the lookup rather than a later check, so a
    guessed id from another hotel is indistinguishable from a missing one.
    """
    try:
        oid = ObjectId(bill_id)
    except Exception:
        raise HTTPException(status_code=404, detail="Invoice not found")

    doc = await bills_collection.find_one({**(await _client_query(scope)), "_id": oid})
    if not doc:
        raise HTTPException(status_code=404, detail="Invoice not found")

    decrypted = decrypt_dict(doc, BILL_SENSITIVE)
    grand = _money(decrypted.get("grand_total"))
    paid = _money(decrypted.get("paid_amount"))

    payments: List[dict] = []
    payment_cursor = (
        payments_collection.find(
            _and(await _client_query(scope), {"bill_id": bill_id})
        )
        .sort("payment_date", -1)
        .limit(200)
    )
    async for pay in payment_cursor:
        clean_pay = decrypt_dict(pay, PAYMENT_SENSITIVE)
        payments.append(
            {
                "id": str(clean_pay.get("_id") or ""),
                "amount": _money(clean_pay.get("amount")),
                "payment_date": _stamp(clean_pay.get("payment_date")),
                "payment_method": clean_pay.get("payment_method"),
                "reference": clean_pay.get("reference"),
                "status": clean_pay.get("status"),
                "notes": clean_pay.get("notes"),
            }
        )

    return {
        "id": str(decrypted.get("_id") or ""),
        "manual_bill_number": decrypted.get("manual_bill_number"),
        "quotation_title": decrypted.get("quotation_title"),
        "quotation_id": decrypted.get("quotation_id"),
        "hotel_id": decrypted.get("hotel_id"),
        "created_at": _stamp(decrypted.get("created_at")),
        "items": decrypted.get("items") or [],
        "total_quantity": decrypted.get("total_quantity"),
        "total_amount": _money(decrypted.get("total_amount")),
        "discounts": _money(decrypted.get("discounts")),
        "transport_fee": _money(decrypted.get("transport_fee")),
        "taxes": _money(decrypted.get("taxes")),
        "additional_charges": _money(decrypted.get("additional_charges")),
        "grand_total": grand,
        "paid_amount": paid,
        "balance": _money(grand - paid),
        "payment_status": decrypted.get("payment_status"),
        "notes": decrypted.get("notes"),
        "payments": payments,
        "invoice_id": str(decrypted.get("invoice_id") or "") or None,
        "invoice_no": decrypted.get("invoice_no"),
        "invoice_payment_status": decrypted.get("invoice_payment_status"),
        "invoiced_at": _stamp(decrypted.get("invoiced_at")),
        "has_open_dispute": bool(decrypted.get("has_open_dispute")),
    }


# ── Payments ─────────────────────────────────────────────────────────────────
async def _receipt_rows(receipts: List[dict], laundry_id: str) -> List[dict]:
    """Receipt rows enriched with the bill and invoice they settled."""
    bill_ids = {str(receipt.get("bill_id")) for receipt in receipts if receipt.get("bill_id")}
    bill_meta: Dict[str, dict] = {}
    oids = []
    for raw in bill_ids:
        try:
            oids.append(ObjectId(raw))
        except Exception:
            continue
    if oids:
        async for bill in bills_collection.find(
            scoped_query({"_id": {"$in": oids}}, laundry_id),
            {"manual_bill_number": 1, "invoice_no": 1},
        ):
            bill_meta[str(bill["_id"])] = {
                "manual_bill_number": bill.get("manual_bill_number"),
                "invoice_no": bill.get("invoice_no"),
            }
    items = []
    for receipt in receipts:
        meta = bill_meta.get(str(receipt.get("bill_id")), {})
        items.append(
            {
                "id": str(receipt.get("_id") or ""),
                "bill_id": str(receipt.get("bill_id") or ""),
                "bill_number": meta.get("manual_bill_number"),
                "invoice_no": meta.get("invoice_no"),
                "amount": _money(receipt.get("amount")),
                "payment_date": _stamp(receipt.get("payment_date")),
                "payment_method": receipt.get("payment_method"),
                "reference": receipt.get("reference"),
                "status": receipt.get("status"),
                "reversed_at": _stamp(receipt.get("reversed_at")),
            }
        )
    return items


@router.get("/payments")
async def portal_payments(
    q: str | None = Query(None, max_length=120),
    date_from: str | None = Query(None),
    date_to: str | None = Query(None),
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=200),
    scope: Dict[str, str] = Security(resolve_hotel_scope),
) -> dict:
    """Receipts recorded against this hotel's bills, newest first.

    Each row names the bill and the invoice it belonged to, so the hotel can
    reconcile what it paid with the statement it received.
    """
    query = await _client_query(scope)
    if date_from or date_to:
        query = _and(query, _date_range("payment_date", date_from, date_to))
    query = _and(
        query,
        _portal_search(
            q,
            lambda term: [
                {"reference": {"$regex": term, "$options": "i"}},
                {"payment_method": {"$regex": term, "$options": "i"}},
            ],
        ),
    )

    total = await payments_collection.count_documents(query)
    receipts: List[dict] = []
    async for pay in payments_collection.find(query).sort("payment_date", -1).skip(skip).limit(limit):
        receipts.append(decrypt_dict(pay, PAYMENT_SENSITIVE))
    return {
        "total": total,
        "skip": skip,
        "limit": limit,
        "items": await _receipt_rows(receipts, scope["laundry_id"]),
    }


def _statement_window(date_from: Optional[str], date_to: Optional[str]) -> tuple:
    """Resolve the period, defaulting to the current month to date."""
    if not isinstance(date_from, str):
        date_from = None
    if not isinstance(date_to, str):
        date_to = None
    try:
        start = parse_day(date_from.strip()) if date_from else None
        end = parse_day(date_to.strip()) if date_to else None
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid date: expected YYYY-MM-DD")
    current = business_today()
    start = start or current.replace(day=1)
    end = end or current
    if end < start:
        raise HTTPException(status_code=400, detail="The end date is before the start date")
    return day_start(start), day_end(end), start, end


@router.get("/statement")
async def portal_statement(
    date_from: str | None = Query(None),
    date_to: str | None = Query(None),
    scope: Dict[str, str] = Security(resolve_hotel_scope),
) -> dict:
    """Period statement for one hotel.

    Lists the invoices issued and the receipts recorded in the window. The
    closing balance is the hotel's live outstanding balance, so the opening
    balance is derived from it (opening + invoiced - paid = closing) rather
    than replayed from years of history.
    """
    query = await _client_query(scope)
    start_dt, end_dt, start, end = _statement_window(date_from, date_to)

    invoices: List[dict] = []
    invoiced_total = 0.0
    invoice_cursor = invoices_collection.find(
        _and(
            query,
            {"status": {"$ne": "CANCELLED"}, "created_at": {"$gte": start_dt, "$lte": end_dt}},
        )
    ).sort("created_at", 1)
    async for doc in invoice_cursor:
        clean = decrypt_dict(doc, INVOICE_SENSITIVE)
        amount = _money(clean.get("total_amount"))
        invoiced_total += amount
        invoices.append(
            {
                "id": str(clean.get("_id") or ""),
                "invoice_no": clean.get("invoice_no"),
                "created_at": _stamp(clean.get("created_at")),
                "total_amount": amount,
                "total_paid": _money(clean.get("total_paid")),
                "total_outstanding": _money(clean.get("total_outstanding")),
                "payment_status": clean.get("payment_status") or "ISSUED",
                "status": clean.get("status") or "ISSUED",
            }
        )

    receipt_docs: List[dict] = []
    async for pay in payments_collection.find(
        _and(
            query,
            {"payment_date": {"$gte": start_dt, "$lte": end_dt}, "reversed_at": {"$exists": False}},
        )
    ).sort("payment_date", 1):
        receipt_docs.append(decrypt_dict(pay, PAYMENT_SENSITIVE))
    receipts = await _receipt_rows(receipt_docs, scope["laundry_id"])
    paid_total = round(sum(_money(receipt.get("amount")) for receipt in receipts), 2)

    disputes: List[dict] = []
    async for doc in invoice_disputes_collection.find(
        _and(query, {"created_at": {"$gte": start_dt, "$lte": end_dt}})
    ).sort("created_at", 1):
        disputes.append(
            {
                "id": str(doc.get("_id") or ""),
                "invoice_no": doc.get("invoice_no"),
                "manual_bill_number": doc.get("manual_bill_number"),
                "reason": doc.get("reason"),
                "amount": _money(doc.get("amount")) if doc.get("amount") is not None else None,
                "status": doc.get("status"),
                "resolution_note": doc.get("resolution_note"),
                "created_at": _stamp(doc.get("created_at")),
            }
        )

    closing = 0.0
    async for bill in bills_collection.find(
        query, {"payment_status": 1, "grand_total": 1, "paid_amount": 1}
    ):
        status = str(bill.get("payment_status") or "").upper()
        if status == "CANCELLED" or status not in OUTSTANDING_STATUSES:
            continue
        closing += _money(bill.get("grand_total")) - _money(bill.get("paid_amount"))
    closing = round(closing, 2)

    return {
        "client_name": scope["client_name"],
        "date_from": start.isoformat(),
        "date_to": end.isoformat(),
        "opening_balance": round(closing - invoiced_total + paid_total, 2),
        "invoiced_total": round(invoiced_total, 2),
        "paid_total": paid_total,
        "closing_balance": closing,
        "invoices": invoices,
        "payments": receipts,
        "disputes": disputes,
        "currency": "LKR",
    }


# ── Invoices ──────────────────────────────────────────────────────────────────
# A bill is a charge; an invoice groups bills. The portal shows only invoices
# that belong to this hotel, and only this hotel's bills inside them.
INVOICE_SENSITIVE = ["client_name", "notes"]


def _invoice_query(scope: Dict[str, str]) -> dict:
    clauses: List[dict] = [{"client_name_search": get_search_token(scope["client_name"])}]
    hotel_id = scope.get("hotel_id")
    if hotel_id:
        clauses.append({"hotel_id": hotel_id})
    return scoped_query({"$or": clauses}, scope["laundry_id"])


def _serialize_portal_invoice(doc: dict) -> dict:
    bill_ids = [str(value) for value in doc.get("bill_ids") or []]
    return {
        "id": str(doc.get("_id") or ""),
        "invoice_no": doc.get("invoice_no") or "",
        "client_name": doc.get("client_name") or "",
        "hotel_id": doc.get("hotel_id"),
        "bill_ids": bill_ids,
        "bill_count": len(bill_ids),
        "total_amount": _money(doc.get("total_amount")),
        "total_paid": _money(doc.get("total_paid")),
        "total_outstanding": _money(doc.get("total_outstanding")),
        "status": doc.get("status") or "ISSUED",
        "payment_status": doc.get("payment_status") or "ISSUED",
        "has_open_dispute": bool(doc.get("has_open_dispute")),
        "date_from": doc.get("date_from"),
        "date_to": doc.get("date_to"),
        "notes": doc.get("notes"),
        "created_at": _stamp(doc.get("created_at")),
        "updated_at": _stamp(doc.get("updated_at")),
    }


@router.get("/invoices")
async def portal_invoices(
    q: str | None = Query(None, max_length=120),
    status_filter: str | None = Query(None, alias="status"),
    payment_status: str | None = Query(None),
    sort: str | None = Query(None),
    order: str | None = Query(None),
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=200),
    scope: Dict[str, str] = Security(resolve_hotel_scope),
) -> dict:
    query = _invoice_query(scope)
    if status_filter:
        query = {**query, "status": status_filter.strip().upper()}
    if payment_status:
        query = {**query, "payment_status": payment_status.strip().upper()}
    if q:
        query = {**query, "invoice_no": {"$regex": q.strip(), "$options": "i"}}
    total = await invoices_collection.count_documents(query)
    items: List[dict] = []
    sort_field = sort if sort in {"created_at", "total_amount", "total_outstanding", "invoice_no"} else "created_at"
    direction = 1 if (order or "").strip().lower() == "asc" else -1
    async for doc in invoices_collection.find(query).sort([(sort_field, direction)]).skip(skip).limit(limit):
        items.append(_serialize_portal_invoice(decrypt_dict(doc, INVOICE_SENSITIVE)))
    return {"total": total, "skip": skip, "limit": limit, "items": items}


@router.get("/invoices/{invoice_id}")
async def portal_invoice_detail(
    invoice_id: str,
    scope: Dict[str, str] = Security(resolve_hotel_scope),
) -> dict:
    """One invoice and its bills - only if both belong to this hotel."""
    try:
        oid = ObjectId(invoice_id)
    except Exception:
        raise HTTPException(status_code=404, detail="Invoice not found")
    doc = await invoices_collection.find_one({**_invoice_query(scope), "_id": oid})
    if not doc:
        raise HTTPException(status_code=404, detail="Invoice not found")
    decrypted = decrypt_dict(doc, INVOICE_SENSITIVE)
    client_query = await _client_query(scope)
    bills: List[dict] = []
    for raw in decrypted.get("bill_ids") or []:
        try:
            bill_oid = ObjectId(str(raw))
        except Exception:
            continue
        bill = await bills_collection.find_one({**client_query, "_id": bill_oid})
        if not bill:
            continue
        clean = decrypt_dict(bill, BILL_SENSITIVE)
        grand = _money(clean.get("grand_total"))
        paid = _money(clean.get("paid_amount"))
        bills.append(
            {
                "id": str(clean.get("_id") or ""),
                "manual_bill_number": clean.get("manual_bill_number"),
                "created_at": _stamp(clean.get("created_at")),
                "items": clean.get("items") or [],
                "total_quantity": clean.get("total_quantity"),
                "grand_total": grand,
                "paid_amount": paid,
                "balance": _money(grand - paid),
                "payment_status": clean.get("payment_status"),
            }
        )

    # The money trail behind the invoice, newest first. Scoped by the same
    # hotel filter as the bills, so another hotel's receipts can never appear.
    payments: List[dict] = []
    bill_id_texts = [entry["id"] for entry in bills if entry["id"]]
    if bill_id_texts:
        payment_cursor = (
            payments_collection.find(
                _and(await _client_query(scope), {"bill_id": {"$in": bill_id_texts}})
            )
            .sort("payment_date", -1)
            .limit(200)
        )
        async for pay in payment_cursor:
            clean_pay = decrypt_dict(pay, PAYMENT_SENSITIVE)
            payments.append(
                {
                    "id": str(clean_pay.get("_id") or ""),
                    "bill_id": clean_pay.get("bill_id"),
                    "amount": _money(clean_pay.get("amount")),
                    "payment_date": _stamp(clean_pay.get("payment_date")),
                    "payment_method": clean_pay.get("payment_method"),
                    "reference": clean_pay.get("reference"),
                    "status": clean_pay.get("status"),
                    "reversed_at": _stamp(clean_pay.get("reversed_at")),
                }
            )

    return {**_serialize_portal_invoice(decrypted), "bills": bills, "payments": payments}


# ── Shop portal ────────────────────────────────────────────────────────────────
# Same rules as the hotel portal, but the filter is the shop account's own
# client_name and the side check is SHOP. A hotel token is refused here, and a
# shop token is refused by every hotel endpoint above.

SHOP_BILL_PROJECTION = {
    "_id": 1,
    "bill_number": 1,
    "client_name": 1,
    "grand_total": 1,
    "paid_amount": 1,
    "outstanding_amount": 1,
    "payment_status": 1,
    "status": 1,
    "total_quantity": 1,
    "delivery_date": 1,
    "created_at": 1,
}


@router.get("/shop/summary")
async def shop_summary(scope: Dict[str, str] = Security(resolve_shop_scope)) -> dict:
    """Headline numbers for one shop account."""
    query = await _client_query(scope)

    bills_open = 0
    outstanding = 0.0
    invoiced_month = 0.0
    scanned = 0
    # One fixed business-month window for the whole summary. Deriving bounds
    # from each record makes every historical bill fall inside its own month.
    current_day = business_today()
    month_start, month_end = month_bounds(current_day.year, current_day.month)
    async for doc in shop_bills_collection.find(query, SHOP_BILL_PROJECTION).limit(5000):
        scanned += 1
        status = str(doc.get("payment_status") or "").upper()
        if status not in ("PAID", "CANCELLED", "DRAFT"):
            bills_open += 1
        if status in OUTSTANDING_STATUSES:
            outstanding += _money(doc.get("outstanding_amount"))
        created = doc.get("created_at")
        if (
            isinstance(created, date)
            and month_start <= created < month_end
            and status != "CANCELLED"
        ):
            invoiced_month += _money(doc.get("grand_total"))

    return {
        "shop": scope["client_name"],
        "laundry_id": scope["laundry_id"],
        "open_bills": bills_open,
        "outstanding_amount": money(outstanding),
        "invoiced_this_month": money(invoiced_month),
        "currency": "LKR",
        "scanned": scanned,
    }


SHOP_BILL_SORTABLE = {
    "created_at": "created_at",
    "grand_total": "grand_total",
    "payment_status": "payment_status",
    "status": "status",
    "bill_number": "bill_number",
}


@router.get("/shop/bills")
async def shop_bills(
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    status: Optional[str] = Query(None),
    q: Optional[str] = Query(None, max_length=120),
    date_from: Optional[str] = Query(None),
    date_to: Optional[str] = Query(None),
    sort: Optional[str] = Query(None),
    order: Optional[str] = Query(None),
    scope: Dict[str, str] = Security(resolve_shop_scope),
) -> dict:
    """This shop's bills, newest first."""
    query = await _client_query(scope)
    if status:
        query = {**query, "payment_status": status.strip().upper()}
    query = _and(
        query,
        _date_range("created_at", date_from, date_to),
        _portal_search(
            q,
            lambda term: [
                {"bill_number": {"$regex": term, "$options": "i"}},
                {"client_name_search": get_search_token(term)},
            ],
        ),
    )

    total = await shop_bills_collection.count_documents(query)
    cursor = (
        shop_bills_collection.find(query, SHOP_BILL_PROJECTION)
        .sort(_sort_clause(sort, order, SHOP_BILL_SORTABLE, "created_at"))
        .skip(offset)
        .limit(limit)
    )

    items = []
    async for doc in cursor:
        items.append(
            {
                "id": str(doc.get("_id")),
                "bill_number": doc.get("bill_number"),
                "client_name": scope["client_name"],
                "created_at": _stamp(doc.get("created_at")),
                "delivery_date": _stamp(doc.get("delivery_date")),
                "grand_total": _money(doc.get("grand_total")),
                "paid_amount": _money(doc.get("paid_amount")),
                "balance": _money(doc.get("outstanding_amount")),
                "payment_status": doc.get("payment_status"),
                "status": doc.get("status"),
                "total_quantity": doc.get("total_quantity"),
            }
        )

    return {"total": total, "count": len(items), "items": items}


@router.get("/shop/bills/{bill_id}")
async def shop_bill_detail(
    bill_id: str,
    scope: Dict[str, str] = Security(resolve_shop_scope),
) -> dict:
    """One bill, only if it belongs to the signed-in shop."""
    oid = _object_id(bill_id)
    doc = await shop_bills_collection.find_one({**(await _client_query(scope)), "_id": oid})
    if not doc:
        raise HTTPException(status_code=404, detail="Bill not found")

    clean = decrypt_dict(doc, BILL_SENSITIVE)
    return {
        "id": str(clean.get("_id")),
        "bill_number": clean.get("bill_number"),
        "client_name": scope["client_name"],
        "created_at": _stamp(clean.get("created_at")),
        "delivery_date": _stamp(clean.get("delivery_date")),
        "items": clean.get("items") or [],
        "total_quantity": clean.get("total_quantity"),
        "grand_total": _money(clean.get("grand_total")),
        "paid_amount": _money(clean.get("paid_amount")),
        "balance": _money(clean.get("outstanding_amount")),
        "payment_status": clean.get("payment_status"),
        "status": clean.get("status"),
        "notes": clean.get("notes"),
        "payments": clean.get("payments") or [],
    }


# Money still owed on a shop bill. DRAFT is not a charge yet, and
# PAID / CANCELLED / REFUNDED carry nothing. OVERDUE is the shop equivalent of
# an outstanding bill and must not be dropped from the balance.
SHOP_STATEMENT_OUTSTANDING = ("PENDING", "ISSUED", "PARTIALLY_PAID", "OVERDUE")

SHOP_STATEMENT_PROJECTION = {
    "_id": 1,
    "bill_number": 1,
    "grand_total": 1,
    "paid_amount": 1,
    "outstanding_amount": 1,
    "payment_status": 1,
    "status": 1,
    "created_at": 1,
    "delivery_date": 1,
    "payments": 1,
}


@router.get("/shop/statement")
async def shop_statement(
    date_from: str | None = Query(None),
    date_to: str | None = Query(None),
    scope: Dict[str, str] = Security(resolve_shop_scope),
) -> dict:
    """Period statement for one shop account.

    Bills raised and receipts recorded in the window, plus the live balance.
    Shop payments are embedded in each bill's ``payments`` array (both the
    staff and the shop payment endpoints append there through the same CAS
    update), so the statement flattens that array instead of reading
    ``payments_collection``, which only holds hotel receipts.

    The closing balance is the shop's live outstanding balance, so the opening
    balance is derived from it (opening + billed - paid = closing) exactly like
    the hotel statement, rather than replayed from years of history.
    """
    query = await _client_query(scope)
    start_dt, end_dt, start, end = _statement_window(date_from, date_to)

    bills: List[dict] = []
    receipt_rows: List[tuple] = []
    billed_total = 0.0
    paid_total = 0.0
    closing = 0.0

    # One pass over this shop's bills: the window rows, the embedded receipts
    # and the live balance all come from the same documents.
    async for doc in shop_bills_collection.find(
        query, SHOP_STATEMENT_PROJECTION
    ).sort("created_at", 1):
        bill_id = str(doc.get("_id") or "")
        payment_status = str(doc.get("payment_status") or "").upper()
        grand = _money(doc.get("grand_total"))
        paid = _money(doc.get("paid_amount"))

        if payment_status in SHOP_STATEMENT_OUTSTANDING:
            closing += grand - paid

        created = _as_aware(doc.get("created_at"))
        if (
            created is not None
            and start_dt <= created <= end_dt
            and payment_status not in ("CANCELLED", "DRAFT")
        ):
            billed_total += grand
            bills.append(
                {
                    "id": bill_id,
                    "bill_number": doc.get("bill_number"),
                    "created_at": _stamp(doc.get("created_at")),
                    "delivery_date": _stamp(doc.get("delivery_date")),
                    "grand_total": grand,
                    "paid_amount": paid,
                    "outstanding_amount": _money(doc.get("outstanding_amount")),
                    "payment_status": doc.get("payment_status"),
                    "status": doc.get("status"),
                }
            )

        for index, entry in enumerate(doc.get("payments") or []):
            if not isinstance(entry, dict) or entry.get("reversed_at"):
                continue
            when = _as_aware(entry.get("payment_date") or entry.get("recorded_at"))
            if when is None or not (start_dt <= when <= end_dt):
                continue
            amount = _money(entry.get("amount"))
            paid_total += amount
            receipt_rows.append(
                (
                    when,
                    {
                        # Embedded entries have no id of their own; the bill id
                        # plus the array position is stable for a receipt.
                        "id": f"{bill_id}:{index}",
                        "bill_id": bill_id,
                        "bill_number": doc.get("bill_number"),
                        "amount": amount,
                        "payment_date": _stamp(
                            entry.get("payment_date") or entry.get("recorded_at")
                        ),
                        "payment_method": entry.get("payment_method"),
                        "reference": entry.get("reference"),
                        "notes": entry.get("notes"),
                        "recorded_at": _stamp(entry.get("recorded_at")),
                        "recorded_by": entry.get("recorded_by"),
                    },
                )
            )

    receipt_rows.sort(key=lambda row: row[0])
    payments = [row for _, row in receipt_rows]

    closing = round(closing, 2)
    billed_total = round(billed_total, 2)
    paid_total = round(paid_total, 2)
    return {
        "client_name": scope["client_name"],
        "shop": scope["client_name"],
        "laundry_id": scope["laundry_id"],
        "date_from": start.isoformat(),
        "date_to": end.isoformat(),
        "opening_balance": round(closing - billed_total + paid_total, 2),
        "billed_total": billed_total,
        "paid_total": paid_total,
        "closing_balance": closing,
        "bills": bills,
        "payments": payments,
        "currency": "LKR",
    }


class ShopBillPaymentCreate(BaseModel):
    """A payment the shop says it has made. The laundry still reconciles it —
    this records the shop's side of the ledger, exactly like the staff
    payment endpoint does, through the same CAS-guarded update."""

    amount: float = Field(gt=0)
    payment_method: str = Field(min_length=1, max_length=40)
    payment_date: Optional[datetime] = None
    reference: Optional[str] = Field(None, max_length=120)
    notes: Optional[str] = Field(None, max_length=1000)


@router.post("/shop/bills/{bill_id}/payments", status_code=201)
async def record_shop_bill_payment(
    bill_id: str,
    payload: ShopBillPaymentCreate,
    request: Request,
    scope: Dict[str, str] = Security(resolve_shop_scope),
) -> dict:
    """Record a payment against this shop's own bill.

    Ownership is verified with the same scoped lookup the detail endpoint
    uses, then the write goes through ``_cas_update_shop_bill`` — the same
    compare-and-set helper the staff payment endpoint uses — so a concurrent
    staff payment cannot be lost.
    """
    oid = _object_id(bill_id)
    raw = await shop_bills_collection.find_one(
        {**(await _client_query(scope)), "_id": oid}
    )
    if not raw:
        raise HTTPException(status_code=404, detail="Bill not found")

    auth_id = scope["client_name"]
    owns_key, replay = await idempotency.begin(
        request, auth_id, scope["laundry_id"], "client_shop_bill_payment",
        shop_bills_collection,
    )
    if replay is not None:
        clean = decrypt_dict(replay, BILL_SENSITIVE)
        return {
            "id": str(clean.get("_id")),
            "paid_amount": _money(clean.get("paid_amount")),
            "balance": _money(clean.get("outstanding_amount")),
            "payment_status": clean.get("payment_status"),
            "payments": clean.get("payments") or [],
            "deduplicated": True,
        }

    now = datetime.now(timezone.utc)
    paid_on = payload.payment_date or now
    payment_entry = {
        "amount": money(payload.amount),
        "payment_method": payload.payment_method.strip().upper(),
        "payment_date": paid_on.isoformat() if isinstance(paid_on, datetime) else str(paid_on),
        "reference": payload.reference,
        "notes": payload.notes,
        "recorded_at": now.isoformat(),
        "recorded_by": scope["client_name"],
    }

    def _build(dec: dict):
        if dec.get("payment_status") in ("PAID", "CANCELLED", "REFUNDED"):
            raise HTTPException(status_code=400, detail="Cannot record payment on this bill")
        outstanding = dec.get("outstanding_amount", 0) or 0
        if payload.amount > outstanding + 0.01:
            raise HTTPException(
                status_code=400,
                detail=f"Payment amount {payload.amount} exceeds outstanding {outstanding}",
            )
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
        fresh, committed = await _cas_update_shop_bill(raw, _build)
    except Exception:
        if owns_key:
            await idempotency.clear(
                request, auth_id, scope["laundry_id"], "client_shop_bill_payment"
            )
        raise
    if not committed:
        if owns_key:
            await idempotency.clear(
                request, auth_id, scope["laundry_id"], "client_shop_bill_payment"
            )
        raise HTTPException(status_code=409, detail="Bill was updated concurrently. Please retry.")

    if owns_key:
        await idempotency.record_created(
            request, auth_id, "client_shop_bill_payment", str(raw["_id"]), scope["laundry_id"]
        )

    new_version = await bump_version("shop_bill", raw["_id"])
    await enqueue_sync("shop_bill", raw["_id"], new_version)

    clean = decrypt_dict(fresh, BILL_SENSITIVE)
    return {
        "id": str(clean.get("_id")),
        "paid_amount": _money(clean.get("paid_amount")),
        "balance": _money(clean.get("outstanding_amount")),
        "payment_status": clean.get("payment_status"),
        "payments": clean.get("payments") or [],
    }


# ── Client notifications ─────────────────────────────────────────────────────
# Derived, read-only feed scoped by the same _client_query used by the list
# endpoints, so an account only ever sees its own notices.


SHOP_OUTSTANDING = ("PENDING", "ISSUED", "PARTIALLY_PAID")


@router.get("/notifications")
async def portal_notifications(
    limit: int = Query(50, ge=1, le=200),
    scope: Dict[str, str] = Security(resolve_client_scope),
) -> dict:
    """Derived, read-only notice feed for whichever portal side is signed in.

    Hotels see outstanding invoices, collections ready for delivery and
    deliveries in transit; shops see their unpaid bills. Everything is
    scoped by the same ``_client_query`` as the list endpoints.
    """
    query = await _client_query(scope)
    notices: List[dict] = []

    if scope.get("client_type") == "SHOP":
        shop_cursor = shop_bills_collection.find(
            _and(query, {"payment_status": {"$in": list(SHOP_OUTSTANDING)}}),
            {"bill_number": 1, "grand_total": 1, "paid_amount": 1,
             "outstanding_amount": 1, "payment_status": 1, "created_at": 1},
        ).sort("created_at", -1).limit(limit)
        async for doc in shop_cursor:
            balance = _money(doc.get("outstanding_amount"))
            notices.append({
                "type": "bill_outstanding",
                "ref_id": str(doc.get("_id") or ""),
                "title": f"Bill {doc.get('bill_number') or ''} has a balance".strip(),
                "detail": f"{balance:,.2f} LKR outstanding",
                "amount": balance,
                "created_at": _stamp(doc.get("created_at")),
            })
        notices.sort(key=lambda n: str(n.get("created_at") or ""), reverse=True)
        return {"total": len(notices), "items": notices[:limit]}

    # A hotel is billed by invoice, not by individual bill: the notice names
    # the invoice document and flags one past its term.
    overdue_before = datetime.now(timezone.utc) - timedelta(days=7)
    invoice_cursor = invoices_collection.find(
        _and(
            query,
            {"status": {"$ne": "CANCELLED"}, "payment_status": {"$nin": ["PAID", "CANCELLED"]}},
        ),
        {"invoice_no": 1, "total_outstanding": 1, "payment_status": 1, "created_at": 1},
    ).sort("created_at", -1).limit(limit)
    async for doc in invoice_cursor:
        balance = _money(doc.get("total_outstanding"))
        created = doc.get("created_at")
        created_at = (
            created if not isinstance(created, datetime) else created if created.tzinfo else created.replace(tzinfo=timezone.utc)
        )
        overdue = isinstance(created_at, datetime) and created_at < overdue_before
        notices.append({
            "type": "invoice_outstanding",
            "ref_id": str(doc.get("_id") or ""),
            "title": f"Invoice {doc.get('invoice_no') or ''} has a balance".strip(),
            "detail": f"{balance:,.2f} LKR outstanding" + (" · overdue" if overdue else ""),
            "amount": balance,
            "created_at": _stamp(created),
        })

    gp_cursor = gatepasses_collection.find(
        _and(query, {"status": "READY_FOR_DELIVERY"}),
        {"gate_pass_number": 1, "receiving_date": 1, "status": 1},
    ).sort("receiving_date", -1).limit(limit)
    async for doc in gp_cursor:
        notices.append({
            "type": "ready_for_delivery",
            "ref_id": str(doc.get("_id") or ""),
            "title": f"Gate pass {doc.get('gate_pass_number') or ''} is ready".strip(),
            "detail": "Your laundry is ready for delivery",
            "created_at": _stamp(doc.get("receiving_date")),
        })

    del_cursor = deliveries_collection.find(
        _and(query, {"status": "OUT_FOR_DELIVERY"}),
        {"delivery_date": 1, "status": 1, "delivered_by": 1},
    ).sort("delivery_date", -1).limit(limit)
    async for doc in del_cursor:
        notices.append({
            "type": "out_for_delivery",
            "ref_id": str(doc.get("_id") or ""),
            "title": "Delivery is on its way",
            "detail": f"Delivered by {doc.get('delivered_by') or 'the laundry'}",
            "created_at": _stamp(doc.get("delivery_date")),
        })

    notices.sort(key=lambda n: str(n.get("created_at") or ""), reverse=True)
    return {"total": len(notices), "items": notices[:limit]}


# ── Invoice disputes ─────────────────────────────────────────────────────────
# A hotel can flag an invoice it believes is wrong. The dispute is scoped to
# the client exactly like every other portal read: creation verifies the bill
# belongs to the session's hotel before anything is written.

DISPUTE_OPEN_STATUSES = ("OPEN", "UNDER_REVIEW")


class InvoiceDisputeCreate(BaseModel):
    reason: str = Field(min_length=3, max_length=120)
    details: Optional[str] = Field(None, max_length=4000)
    amount: Optional[float] = Field(None, ge=0)


def _serialize_dispute(doc: dict) -> dict:
    return {
        "id": str(doc.get("_id") or ""),
        "bill_id": doc.get("bill_id"),
        "invoice_id": doc.get("invoice_id"),
        "invoice_no": doc.get("invoice_no"),
        "manual_bill_number": doc.get("manual_bill_number"),
        "reason": doc.get("reason"),
        "details": doc.get("details"),
        "amount": _money(doc.get("amount")) if doc.get("amount") is not None else None,
        "status": doc.get("status"),
        "resolution_note": doc.get("resolution_note"),
        "created_at": _stamp(doc.get("created_at")),
        "updated_at": _stamp(doc.get("updated_at")),
    }


@router.post("/bills/{bill_id}/dispute", status_code=201)
async def create_invoice_dispute(
    bill_id: str,
    payload: InvoiceDisputeCreate,
    scope: Dict[str, str] = Security(resolve_hotel_scope),
) -> dict:
    try:
        oid = ObjectId(bill_id)
    except Exception:
        raise HTTPException(status_code=404, detail="Invoice not found")

    bill = await bills_collection.find_one(
        {**(await _client_query(scope)), "_id": oid}
    )
    if not bill:
        raise HTTPException(status_code=404, detail="Invoice not found")

    existing = await invoice_disputes_collection.find_one(
        _and(
            await _client_query(scope),
            {"bill_id": bill_id, "status": {"$in": list(DISPUTE_OPEN_STATUSES)}},
        )
    )
    if existing:
        raise HTTPException(status_code=409, detail="An open dispute already exists for this invoice")

    now = datetime.now(timezone.utc)
    doc = {
        "laundry_id": scope["laundry_id"],
        "client_name": scope["client_name"],
        "client_name_search": get_search_token(scope["client_name"]),
        "client_type": scope.get("client_type"),
        "hotel_id": scope.get("hotel_id"),
        "bill_id": bill_id,
        "manual_bill_number": bill.get("manual_bill_number"),
        "reason": payload.reason.strip(),
        "details": payload.details,
        "amount": payload.amount,
        "status": "OPEN",
        "created_at": now,
        "updated_at": now,
    }
    result = await invoice_disputes_collection.insert_one(doc)
    doc["_id"] = result.inserted_id
    await bills_collection.update_one(
        {"_id": oid}, {"$set": {"has_open_dispute": True, "updated_at": now}}
    )
    return _serialize_dispute(doc)


@router.post("/invoices/{invoice_id}/dispute", status_code=201)
async def create_invoice_document_dispute(
    invoice_id: str,
    payload: InvoiceDisputeCreate,
    scope: Dict[str, str] = Security(resolve_hotel_scope),
) -> dict:
    """Flag the invoice document itself, not one of its bills."""
    try:
        oid = ObjectId(invoice_id)
    except Exception:
        raise HTTPException(status_code=404, detail="Invoice not found")

    invoice = await invoices_collection.find_one({**_invoice_query(scope), "_id": oid})
    if not invoice:
        raise HTTPException(status_code=404, detail="Invoice not found")

    existing = await invoice_disputes_collection.find_one(
        _and(
            await _client_query(scope),
            {"invoice_id": invoice_id, "status": {"$in": list(DISPUTE_OPEN_STATUSES)}},
        )
    )
    if existing:
        raise HTTPException(status_code=409, detail="An open dispute already exists for this invoice")

    now = datetime.now(timezone.utc)
    doc = {
        "laundry_id": scope["laundry_id"],
        "client_name": scope["client_name"],
        "client_name_search": get_search_token(scope["client_name"]),
        "client_type": scope.get("client_type"),
        "hotel_id": scope.get("hotel_id"),
        "bill_id": None,
        "invoice_id": invoice_id,
        "invoice_no": invoice.get("invoice_no"),
        "reason": payload.reason.strip(),
        "details": payload.details,
        "amount": payload.amount,
        "status": "OPEN",
        "created_at": now,
        "updated_at": now,
    }
    result = await invoice_disputes_collection.insert_one(doc)
    doc["_id"] = result.inserted_id
    # Denormalized so the invoice list can flag it without a per-row join.
    await invoices_collection.update_one(
        {"_id": oid}, {"$set": {"has_open_dispute": True, "updated_at": now}}
    )
    return _serialize_dispute(doc)


@router.get("/disputes")
async def list_invoice_disputes(
    status: Optional[str] = Query(None),
    invoice_id: Optional[str] = Query(None),
    bill_id: Optional[str] = Query(None),
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=200),
    scope: Dict[str, str] = Security(resolve_hotel_scope),
) -> dict:
    query = await _client_query(scope)
    if status:
        query = _and(query, {"status": status.strip().upper()})
    if invoice_id:
        query = _and(query, {"invoice_id": invoice_id})
    if bill_id:
        query = _and(query, {"bill_id": bill_id})

    total = await invoice_disputes_collection.count_documents(query)
    cursor = (
        invoice_disputes_collection.find(query)
        .sort("created_at", -1)
        .skip(skip)
        .limit(limit)
    )
    items = [_serialize_dispute(doc) async for doc in cursor]
    return {"total": total, "skip": skip, "limit": limit, "items": items}


@router.get("/disputes/{dispute_id}")
async def get_invoice_dispute(
    dispute_id: str,
    scope: Dict[str, str] = Security(resolve_hotel_scope),
) -> dict:
    oid = _object_id(dispute_id)
    doc = await invoice_disputes_collection.find_one(
        _and(await _client_query(scope), {"_id": oid})
    )
    if not doc:
        raise HTTPException(status_code=404, detail="Dispute not found")
    return _serialize_dispute(doc)
