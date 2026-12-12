"""Shared helpers, constants and router(s) for `dashboard`.

Split from `dashboard.py`; feature modules import from here and
`dashboard.py` re-exports attributes via ``__getattr__``.
"""
from ..app_time import UTC
from ..crypto_helper import decrypt_dict
from ..database.main_db import bills_collection, deliveries_collection, gatepasses_collection, returns_collection
from ..money import money
from ..services import balance_engine as be, operations_context as ctx
from ..tenancy import LOVE_LAUNDRY_ID, resolve_laundry_id, scoped_query
from bson import ObjectId
from datetime import datetime, timedelta
from fastapi import APIRouter
from typing import Dict, List, Optional


router = APIRouter(tags=["dashboard"])


SENSITIVE_FIELDS_GP = ["client_name", "items", "notes"]

SENSITIVE_FIELDS_GP = ["client_name", "items", "notes"]
SENSITIVE_FIELDS_DEL = ["client_name", "items", "notes"]

SENSITIVE_FIELDS_DEL = ["client_name", "items", "notes"]
SENSITIVE_FIELDS_BILL = ["client_name", "quotation_title", "notes", "items"]

SENSITIVE_FIELDS_BILL = ["client_name", "quotation_title", "notes", "items"]
SENSITIVE_FIELDS_PAY = ["client_name", "notes"]

SENSITIVE_FIELDS_PAY = ["client_name", "notes"]
SENSITIVE_FIELDS_SHOP_BILL = ["client_name", "items", "notes"]


def _decrypt_gp(doc: dict) -> dict:
    dec = decrypt_dict(doc, SENSITIVE_FIELDS_GP)
    dec["id"] = str(dec["_id"])
    del dec["_id"]
    return dec


def _decrypt_del(doc: dict) -> dict:
    dec = decrypt_dict(doc, SENSITIVE_FIELDS_DEL)
    dec["id"] = str(dec["_id"])
    del dec["_id"]
    return dec


def _decrypt_bill(doc: dict) -> dict:
    dec = decrypt_dict(doc, SENSITIVE_FIELDS_BILL)
    dec["id"] = str(dec["_id"])
    del dec["_id"]
    return dec


def _decrypt_pay(doc: dict) -> dict:
    dec = decrypt_dict(doc, SENSITIVE_FIELDS_PAY)
    dec["id"] = str(dec["_id"])
    del dec["_id"]
    return dec


def _decrypt_shop_bill(doc: dict) -> dict:
    dec = decrypt_dict(doc, SENSITIVE_FIELDS_SHOP_BILL)
    dec["id"] = str(dec["_id"])
    del dec["_id"]
    return dec


def _tid(current_user: dict) -> str:
    return resolve_laundry_id(current_user)


def _own(doc: dict, laundry_id: str) -> bool:
    """Transitional ownership test for decrypted aggregate inputs."""
    return (doc.get("laundry_id") or LOVE_LAUNDRY_ID) == laundry_id


_AUDIT_ENTITY_COLLECTIONS = {
    "bill": "bills_collection",
    "gatepass": "gatepasses_collection",
    "gate_pass": "gatepasses_collection",
    "delivery": "deliveries_collection",
    "payment": "payments_collection",
    "shop_bill": "shop_bills_collection",
    "return": "returns_collection",
    "adjustment": "adjustments_collection",
    "linen": "linens_collection",
    "dispatch": "dispatch_jobs_collection",
    "loyalty": "loyalty_accounts_collection",
    "monthly": "monthly_entries_collection",
    "rewash": "rewashes_collection",
}


async def _entity_laundry(entity_type: str | None, entity_id: str | None) -> str | None:
    """Owning laundry of a referenced record, or None when unresolvable.

    Unstamped (pre-tenancy) records read as LoveLaundry's — the only tenant
    that could have created them.
    """
    coll_name = _AUDIT_ENTITY_COLLECTIONS.get(str(entity_type or "").lower())
    collection = globals().get(coll_name or "")
    if collection is None or not entity_id:
        return None
    try:
        oid = ObjectId(str(entity_id))
    except Exception:
        return None
    doc = await collection.find_one({"_id": oid}, {"laundry_id": 1})
    if doc is None:
        return None
    return doc.get("laundry_id") or LOVE_LAUNDRY_ID


async def _audit_visible(doc: dict, laundry_id: str, is_platform: bool) -> bool:
    """May this audit entry be shown? Stamped entries match exactly; legacy
    entries resolve through the referenced entity; anything unresolvable is
    platform-only."""
    stamped = doc.get("laundry_id")
    if is_platform:
        return True
    if stamped:
        return stamped == laundry_id
    owner = await _entity_laundry(
        doc.get("entity_type") or doc.get("entity"), doc.get("entity_id")
    )
    if owner is None:
        return False
    return owner == laundry_id


def _key(name: str, spec: str = ""):
    return f"{name}||{spec}" if spec else name


def _delivered_by_pass_by_name(delivery_docs) -> Dict[str, Dict[str, float]]:
    """``{gate_pass_id: {item_name: qty}}`` from the canonical engine.

    The legacy report groupings below are keyed by bare item name (no
    specification), while the engine keys by ``name||spec``. Every one of them
    used to roll its own loop that bucketed by the delivery's document-level
    ``gate_pass_id`` — so a delivery drawing from two passes charged all its
    lines to the primary pass. They now all funnel through the engine and differ
    only in how they flatten the key.
    """
    out: Dict[str, Dict[str, float]] = {}
    for gp_id, keyed in be.compute_delivered_by_gate_pass(delivery_docs).items():
        bucket = out.setdefault(gp_id, {})
        for key, qty in keyed.items():
            name = be.flatten_name(key)
            bucket[name] = bucket.get(name, 0) + qty
    return out


async def _get_returned_items_by_gate_pass(laundry_id: str | None = None) -> Dict[str, Dict[str, float]]:
    """Fetch all returns and build gate_pass_id → {item_key → returned_qty}.

    Only includes items with action RECEIVE_BACK/RE_WASH that haven't been
    re-sent yet (resend_status != SENT). These count as pending items because
    they must be sent back to the client. Returns carry their own
    gate_pass_id, so they are attributed to the exact gate pass they were
    raised on — never to another pass of the same client.
    """
    returned: Dict[str, Dict[str, float]] = {}
    ret_query: dict = scoped_query({}, laundry_id) if laundry_id else {}
    ret_cursor = returns_collection.find(ret_query)
    async for ret_doc in ret_cursor:
        try:
            try:
                ret = decrypt_dict(ret_doc, SENSITIVE_FIELDS_GP)
            except (ValueError, KeyError):
                ret = ret_doc
            gp_id = str(ret.get("gate_pass_id") or "")
            if not gp_id:
                continue
            if gp_id not in returned:
                returned[gp_id] = {}
            for item in ret.get("items", []):
                if not isinstance(item, dict):
                    continue
                if item.get("action") not in ("RECEIVE_BACK", "RE_WASH"):
                    continue
                if item.get("resend_status") == "SENT":
                    continue
                name = item.get("item_name", "")
                spec = item.get("specification") or ""
                key = _key(name, spec)
                qty = float(item.get("returned_qty", 0) or 0)
                if qty > 0:
                    returned[gp_id][key] = returned[gp_id].get(key, 0) + qty
        except Exception:
            continue
    return returned


def _flatten_returned_by_name(returned_by_gp: Dict[str, Dict[str, float]]) -> Dict[str, float]:
    out: Dict[str, float] = {}
    for _, items in returned_by_gp.items():
        for key, qty in items.items():
            name = key.split("||", 1)[0]
            out[name] = out.get(name, 0) + qty
    return out


BILL_DECRYPT_FIELDS = ["client_name"]

BILL_DECRYPT_FIELDS = ["client_name"]
GP_DECRYPT_FIELDS = ["client_name", "items"]

GP_DECRYPT_FIELDS = ["client_name", "items"]
DELIVERY_DECRYPT_FIELDS = ["items"]


PERIOD_DAYS = {
    "day": 1,
    "week": 7,
    "month": 30,
    "quarter": 90,
    "year": 365,
}


def _utc(dt: Optional[datetime]) -> Optional[datetime]:
    """Normalise a stored timestamp to aware UTC. Storage stays UTC."""
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _windows(period: str):
    now = datetime.now(UTC)
    span = PERIOD_DAYS.get(period, 30)
    cur_start = now - timedelta(days=span)
    prev_end = cur_start - timedelta(microseconds=1)
    prev_start = prev_end - timedelta(days=span)
    return cur_start, now, prev_start, prev_end


async def _fetch_bills(start: datetime, end: datetime, laundry_id: str | None = None):
    docs = []
    base: dict = {"created_at": {"$gte": start, "$lte": end}}
    cursor = bills_collection.find(
        scoped_query(base, laundry_id) if laundry_id else base,
        {
            "client_name": 1,
            "grand_total": 1,
            "paid_amount": 1,
            "outstanding_amount": 1,
            "payment_status": 1,
            "created_at": 1,
            "encryption_metadata": 1,
            "_id": 1,
        },
    )
    async for d in cursor:
        try:
            dec = decrypt_dict(d, BILL_DECRYPT_FIELDS)
            client = dec.get("client_name") or "Unknown"
        except Exception:
            client = "Unknown"
        docs.append(
            {
                "client_name": client,
                "grand_total": float(d.get("grand_total") or 0),
                "paid_amount": float(d.get("paid_amount") or 0),
                "outstanding_amount": float(d.get("outstanding_amount") or 0),
                "payment_status": (d.get("payment_status") or "DRAFT"),
                "created_at": _utc(d.get("created_at")),
            }
        )
    return docs


async def _fetch_gate_passes(start: datetime, end: datetime, laundry_id: str | None = None):
    out = []
    base: dict = {"created_at": {"$gte": start, "$lte": end}}
    cursor = gatepasses_collection.find(
        scoped_query(base, laundry_id) if laundry_id else base,
        {"client_name": 1, "items": 1, "gate_pass_number": 1, "created_at": 1, "encryption_metadata": 1, "_id": 1, "status": 1, "marked_delivered": 1},
    )
    async for d in cursor:
        try:
            dec = decrypt_dict(d, GP_DECRYPT_FIELDS)
            client = dec.get("client_name") or "Unknown"
            items = dec.get("items") or []
        except Exception:
            client = "Unknown"
            items = []
        out.append(
            {
                "id": str(d.get("_id")),
                "gate_pass_number": d.get("gate_pass_number"),
                "client_name": client,
                "created_at": _utc(d.get("created_at")),
                "status": d.get("status"),
                "marked_delivered": d.get("marked_delivered"),
                "items": [
                    {
                        "item_name": it.get("item_name"),
                        "specification": it.get("specification") or "",
                        "received_qty": float(it.get("received_qty") or 0),
                    }
                    for it in items
                ],
            }
        )
    return out


async def _fetch_deliveries(gate_pass_ids: List[str]):
    """Deliveries touching any of the given passes, with per-line attribution.

    The filter has to include ``source_gate_pass_ids``: a delivery that drew
    lines from two passes stores the second pass only at item level, so a
    document-level ``gate_pass_id`` lookup silently dropped it. Each line keeps
    its own ``gate_pass_id`` so the caller can attribute it correctly.
    """
    if not gate_pass_ids:
        return []
    out = []
    source_filter = {
        "$or": [c for g in gate_pass_ids for c in ctx.source_filter(g)["$or"]]
    }
    cursor = deliveries_collection.find(
        source_filter,
        {
            "gate_pass_id": 1,
            "source_gate_pass_ids": 1,
            "items": 1,
            "status": 1,
            "created_at": 1,
            "encryption_metadata": 1,
            "_id": 1,
        },
    )
    async for d in cursor:
        try:
            dec = decrypt_dict(d, DELIVERY_DECRYPT_FIELDS)
            items = dec.get("items") or []
        except Exception:
            items = []
        out.append(
            {
                "gate_pass_id": d.get("gate_pass_id"),
                "status": d.get("status"),
                "items": [
                    {
                        "item_name": it.get("item_name"),
                        "specification": it.get("specification") or "",
                        "gate_pass_id": it.get("gate_pass_id") or d.get("gate_pass_id"),
                        "quantity": float(it.get("quantity") or 0),
                    }
                    for it in items
                ],
            }
        )
    return out


def _bucket_key(dt: Optional[datetime], period: str):
    if dt is None:
        return None
    if period == "day":
        h = f"{dt.hour:02d}:00"
        return (h, h)
    if period in ("quarter", "year"):
        key = f"{dt.year}-{dt.month:02d}"
        return (key, key)
    key = dt.date().isoformat()
    return (key, f"{dt.month}/{dt.day}")


def _outstanding(b):
    if b["outstanding_amount"]:
        return b["outstanding_amount"]
    return max(0.0, b["grand_total"] - b["paid_amount"])


def aggregate(bills, gate_passes, deliveries, period, returned_by_gp=None):
    revenue = sum(b["grand_total"] for b in bills)
    collected = sum(b["paid_amount"] for b in bills)
    outstanding = sum(_outstanding(b) for b in bills)
    bill_count = len(bills)
    paid = sum(1 for b in bills if b["payment_status"] == "PAID")
    partial = sum(1 for b in bills if b["payment_status"] == "PARTIALLY_PAID")
    pending = sum(
        1
        for b in bills
        if b["payment_status"] not in ("PAID", "PARTIALLY_PAID", "CANCELLED")
    )
    collection_rate = (collected / revenue * 100) if revenue else 0.0
    avg = (revenue / bill_count) if bill_count else 0.0

    # Cancelled gate passes are void — never count as received or pending.
    open_gps = [gp for gp in gate_passes if gp.get("status") != "CANCELLED"]
    gp_count = len(open_gps)

    # Single authoritative balance engine. All delivered/outstanding numbers
    # below come from balance_engine so no other page can compute them differently.
    from ..services import balance_engine as be

    # Per-pass attribution from the engine, not a flat sum keyed on the
    # delivery's document-level gate_pass_id.
    delivered_by_gp: Dict[str, Dict[str, float]] = be.compute_delivered_by_gate_pass(deliveries)

    balances = []
    items_received = 0
    items_delivered = 0
    total_returned = 0
    for gp in open_gps:
        gp_id = gp["id"]
        bal = be.compute_gate_pass_balance(
            gp["items"],
            delivered_by_gp.get(gp_id, {}),
            (returned_by_gp or {}).get(gp_id, {}),
            marked_delivered=bool(gp.get("marked_delivered")),
        )
        balances.append((gp, bal))
        items_received += bal["totals"]["received_qty"]
        items_delivered += bal["totals"]["effective_delivered_qty"]
        total_returned += bal["totals"]["returned_back_qty"]

    items_pending = max(0, items_received - items_delivered + total_returned)

    active_clients = len(set(b["client_name"] for b in bills))

    client_agg = {}
    for b in bills:
        c = client_agg.setdefault(
            b["client_name"], {"revenue": 0.0, "outstanding": 0.0, "bills": 0}
        )
        c["revenue"] += b["grand_total"]
        c["outstanding"] += _outstanding(b)
        c["bills"] += 1
    top_clients = sorted(
        ({"client_name": k, **v} for k, v in client_agg.items()),
        key=lambda x: -x["revenue"],
    )[:6]

    series = {}
    for b in bills:
        k = _bucket_key(b["created_at"], period)
        if not k:
            continue
        key, label = k
        e = series.setdefault(key, {"label": label, "revenue": 0.0, "collected": 0.0})
        e["revenue"] += b["grand_total"]
        e["collected"] += b["paid_amount"]
    revenue_series = sorted(
        ({"key": k, **v} for k, v in series.items()), key=lambda x: x["key"]
    )

    st = {"PAID": 0.0, "PARTIAL": 0.0, "PENDING": 0.0}
    for b in bills:
        amt = b["grand_total"]
        if b["payment_status"] == "PAID":
            st["PAID"] += amt
        elif b["payment_status"] == "PARTIALLY_PAID":
            st["PARTIAL"] += amt
        elif b["payment_status"] != "CANCELLED":
            st["PENDING"] += amt
    payment_status = [
        {"name": "Paid", "value": money(st["PAID"]), "color": "#16A34A"},
        {"name": "Partial", "value": money(st["PARTIAL"]), "color": "#F59E0B"},
        {"name": "Unpaid", "value": money(st["PENDING"]), "color": "#DC2626"},
    ]
    payment_status = [s for s in payment_status if s["value"] > 0]

    pending_gps = []
    for gp, bal in balances:
        pending_rows = be.compute_outstanding_per_item(gp["items"], bal)
        total_pending = sum(r["pending_qty"] for r in pending_rows)
        if total_pending > 0:
            pending_gps.append(
                {
                    "gate_pass_number": gp["gate_pass_number"],
                    "client_name": gp["client_name"],
                    "pending": total_pending,
                    "items": [
                        {
                            "item_name": r["item_name"],
                            "specification": r["specification"],
                            "category": r["category"],
                            "received": r["received_qty"],
                            "delivered": r["delivered_qty"],
                            "returned": r["returned_qty"],
                            "pending": r["pending_qty"],
                        }
                        for r in pending_rows
                    ],
                }
            )
    pending_gps.sort(key=lambda x: -x["pending"])
    pending_gps = pending_gps[:6]

    return {
        "revenue": money(revenue),
        "collected": money(collected),
        "outstanding": money(outstanding),
        "collectionRate": money(collection_rate),
        "avgBill": money(avg),
        "billCount": bill_count,
        "paidBills": paid,
        "partialBills": partial,
        "pendingBills": pending,
        "gatePasses": gp_count,
        "itemsReceived": items_received,
        "itemsDelivered": items_delivered,
        "itemsPending": items_pending,
        "activeClients": active_clients,
        "topClients": top_clients,
        "revenueSeries": revenue_series,
        "paymentStatus": payment_status,
        "pendingGatePasses": pending_gps,
    }

# ── Excel Export ──────────────────────────────────────────────────────────────

HEADER_FONT = None

HEADER_FONT = None
HEADER_FILL = None

HEADER_FILL = None
HEADER_ALIGN = None

HEADER_ALIGN = None
BODY_ALIGN = None

BODY_ALIGN = None
THIN_BORDER = None


def _init_openpyxl():
    global HEADER_FONT, HEADER_FILL, HEADER_ALIGN, THIN_BORDER, BODY_ALIGN
    if HEADER_FONT is not None:
        return
    from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
    HEADER_FONT = Font(bold=True, color="FFFFFF", size=11)
    HEADER_FILL = PatternFill(start_color="DC2626", end_color="DC2626", fill_type="solid")
    HEADER_ALIGN = Alignment(horizontal="center", vertical="center", wrap_text=True)
    BODY_ALIGN = Alignment(vertical="center")
    THIN_BORDER = Border(
        left=Side(style="thin"),
        right=Side(style="thin"),
        top=Side(style="thin"),
        bottom=Side(style="thin"),
    )


def _style_sheet(ws, headers, rows):
    _init_openpyxl()
    for col_idx, h in enumerate(headers, 1):
        cell = ws.cell(row=1, column=col_idx, value=h)
        cell.font = HEADER_FONT
        cell.fill = HEADER_FILL
        cell.alignment = HEADER_ALIGN
        cell.border = THIN_BORDER
    for row_idx, row_data in enumerate(rows, 2):
        for col_idx, val in enumerate(row_data, 1):
            cell = ws.cell(row=row_idx, column=col_idx, value=val)
            cell.border = THIN_BORDER
            cell.alignment = BODY_ALIGN
    for col_idx, h in enumerate(headers, 1):
        max_len = max(len(str(h)), *(len(str(r[col_idx - 1])) for r in rows) if rows else [0])
        ws.column_dimensions[ws.cell(row=1, column=col_idx).column_letter].width = min(max_len + 4, 40)
    ws.auto_filter.ref = ws.dimensions

