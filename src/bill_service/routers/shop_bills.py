import csv
import io
import random
import re
from uuid import uuid4
from datetime import datetime, timezone, timedelta
from typing import List, Optional

from bson import ObjectId
from bson.errors import InvalidId
from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from ..app_time import day_bounds, day_start, lkt, MONGO_TIME_ZONE, month_bounds, month_start, parse_day, this_month_number, this_year, today, week_start, year_bounds
from ..auth_helper import require_capability
from ..tenancy import assert_same_laundry, laundry_match, match_stage, owned_filter, resolve_laundry_id, scoped_query
from ..crypto_helper import decrypt_dict, encrypt_dict, get_search_token
from ..database.main_db import (
    audit_collection,
    bill_templates_collection,
    shop_bills_collection,
    legacy_invoices_collection,
)
from ..models import (
    BillTemplateCreate,
    ShopBillBulkStatus,
    ShopBillCreate,
    ShopBillPayment,
    ShopBillSplit,
    ShopBillMerge,
    ShopBillUpdate,
    LegacyInvoiceCreate,
)
from ..repositories.main_repository import bump_version, enqueue_delete, enqueue_sync
from ..services import idempotency
from ..router_utils import log_audit, parse_object_id
from ..services.hotel_code import format_bill_number, prefix_bill_number
from ..services.manual_references import (
    reserve_generated_bill_number,
    reserve_generated_reference,
    reserve_references,
)

router = APIRouter(prefix="/shop-bills", tags=["shop-bills"])

# ── Constants ─────────────────────────────────────────────────────────────────
SHOP_BILL_STATUSES = ["PENDING", "PROCESSING", "READY_FOR_DELIVERY", "OUT_FOR_DELIVERY", "DELIVERED", "CANCELLED"]
SHOP_PAYMENT_STATUSES = ["DRAFT", "PENDING", "PARTIALLY_PAID", "PAID", "OVERDUE", "REFUNDED"]
RECURRING_INTERVALS = ["DAILY", "WEEKLY", "BIWEEKLY", "MONTHLY"]

BILL_NUMBER_CHARS = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"
BILL_NUMBER_PREFIX = "SB-"

SENSITIVE_FIELDS = ["client_name", "notes", "items", "tags"]
TEMPLATE_SENSITIVE_FIELDS = ["client_name", "notes", "items"]


# ── Helper functions ──────────────────────────────────────────────────────────
def _enc(doc: dict) -> dict:
    """Encrypt a single shop bill document."""
    return encrypt_dict(doc, SENSITIVE_FIELDS)


def _dec(doc: dict) -> dict:
    """Decrypt a single shop bill document and normalize _id.

    Plaintext (pre-encryption legacy) documents are returned as-is, mirroring
    returns.py: freshly-created documents are serialized from the plaintext
    ``doc`` before it ever carries encryption metadata.
    """
    try:
        decrypted = decrypt_dict(doc, SENSITIVE_FIELDS)
    except (ValueError, KeyError):
        decrypted = {k: v for k, v in doc.items() if k != "encryption_metadata" and not k.endswith("_search")}
    if "_id" in decrypted:
        decrypted["id"] = str(decrypted["_id"])
        del decrypted["_id"]
    return decrypted


def _enc_template(doc: dict) -> dict:
    """Encrypt a bill template document."""
    return encrypt_dict(doc, TEMPLATE_SENSITIVE_FIELDS)


def _dec_template(doc: dict) -> dict:
    """Decrypt a bill template document and normalize _id."""
    try:
        decrypted = decrypt_dict(doc, TEMPLATE_SENSITIVE_FIELDS)
    except (ValueError, KeyError):
        decrypted = {k: v for k, v in doc.items() if k != "encryption_metadata" and not k.endswith("_search")}
    if "_id" in decrypted:
        decrypted["id"] = str(decrypted["_id"])
        del decrypted["_id"]
    return decrypted


async def _owned_template(template_id: str, current_user: dict) -> tuple:
    """Fetch a template iff it belongs to the caller's laundry."""
    laundry_id = resolve_laundry_id(current_user)
    raw = await bill_templates_collection.find_one({"_id": parse_object_id(template_id, "Template ID")})
    assert_same_laundry(raw, laundry_id, "Template")
    if not raw:
        raise HTTPException(status_code=404, detail="Template not found")
    return laundry_id, raw


async def _find_bill(bill_id: str, laundry_id: str | None = None) -> dict:
    """Find a shop bill by id (ObjectId or string). Raises 404 if missing
    or (when a laundry is given) owned by another laundry."""
    oid = parse_object_id(bill_id, "Bill ID")
    doc = await shop_bills_collection.find_one({"_id": oid})
    if laundry_id:
        assert_same_laundry(doc, laundry_id, "Shop bill")
    if not doc:
        raise HTTPException(status_code=404, detail="Shop bill not found")
    return doc


async def _generate_bill_number() -> str:
    """Generate a unique confusable-safe bill number like SB-XXXXXXXX."""
    while True:
        candidate = BILL_NUMBER_PREFIX + "".join(random.choices(BILL_NUMBER_CHARS, k=8))
        if await reserve_generated_bill_number(candidate):
            return candidate


def _get_search_token(name: str) -> str:
    """Normalize client name for deterministic search queries."""
    return get_search_token(name)


# A search term longer than this is a scan, not a lookup.
MAX_SEARCH_LENGTH = 120


def _bounded_limit(body: dict, default: int = 50, cap: int = 200) -> int:
    """Read a caller-supplied page size from a free-form body, bounded.

    These two routes take a raw dict rather than a validated model, so
    `limit` was passed straight to the driver: `{"limit": 10000000}` asked the
    server to materialise the entire collection in one response.
    """
    try:
        value = int(body.get("limit", default))
    except (TypeError, ValueError):
        return default
    return max(1, min(value, cap))


def _search_pattern(term) -> str:
    """Build a literal, bounded Mongo `$regex` body from user input.

    The raw term used to be interpolated straight into `$regex`, which let a
    caller write its own expression: `.*` matched every bill in the collection,
    and nested quantifiers like `(a+)+$` sent the matcher into catastrophic
    backtracking, pinning a CPU. Searches here are substring lookups, so the
    metacharacters are escaped and the term capped.
    """
    if term is None:
        return ""
    text = str(term)[:MAX_SEARCH_LENGTH]
    return re.escape(text)


def _as_dt(value):
    """Coerce a stored date value to a timezone-aware datetime, or None."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    try:
        dt = datetime.fromisoformat(str(value))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except (ValueError, TypeError):
        return None


def _calc_item_line_total(item: dict) -> float:
    """Compute line total for a single bill item."""
    unit_price = item.get("unit_price", 0)
    quantity = item.get("quantity", 0)
    discount = item.get("discount", 0) or 0
    discount_type = item.get("discount_type", "FIXED")

    raw = unit_price * quantity
    if discount_type == "PERCENT":
        discount_amt = round(raw * discount / 100, 2)
    else:
        discount_amt = min(discount, raw)
    return round(raw - discount_amt, 2)


def _prepare_items(items: list) -> None:
    """Sort items by category and assign positional indices (in-place)."""
    items.sort(key=lambda i: (i.get("category") or "", i.get("item_name") or ""))
    for idx, item in enumerate(items):
        item["position"] = idx
        item["line_total"] = _calc_item_line_total(item)


def _calc_totals(items: list, discounts: float = 0, transport_fee: float = 0, taxes: float = 0) -> dict:
    """Compute aggregate totals from items and optional fee/tax overrides."""
    total_quantity = sum(i.get("quantity", 0) for i in items)
    total_amount = round(sum(i.get("line_total", 0) for i in items), 2)
    grand_total = round(total_amount - (discounts or 0) + (transport_fee or 0) + (taxes or 0), 2)
    if grand_total < 0:
        grand_total = 0.0
    return {
        "total_quantity": total_quantity,
        "total_amount": total_amount,
        "grand_total": grand_total,
    }


def _clamp_paid(requested, grand_total: float) -> float:
    """Resolve the opening paid amount for a new bill.

    Payments are recorded through the payment endpoint, which appends to
    ``payments`` and recomputes ``paid_amount``. Trusting this field from the
    request body let any caller mark a bill paid without paying: an amount
    above the total produced negative outstanding, and a negative amount
    inflated it. It is now bounded to what the bill can actually owe.
    """
    try:
        amount = float(requested)
    except (TypeError, ValueError):
        return 0.0
    if amount != amount or amount in (float("inf"), float("-inf")):
        return 0.0
    return round(min(max(amount, 0.0), max(grand_total, 0.0)), 2)


# Fields whose concurrent change must invalidate an in-flight read-modify-
# write: the money aggregates, the item list, the embedded payment log and
# the lock flag. Field-level encryption wraps ONE DEK per document (see
# encryption_metadata), so a $set touching any sensitive field must re-encrypt
# ALL of them together — _enc_for_set() does that from the freshly-read
# document on every CAS attempt.
_SHOP_BILL_CAS_FIELDS = (
    "paid_amount", "outstanding_amount", "payment_status", "grand_total",
    "total_amount", "total_quantity", "items", "payments", "locked",
)


def _shop_bill_cas_filter(raw: dict) -> dict:
    """CAS filter: the write only lands while these fields are unchanged."""
    query = {"_id": raw["_id"]}
    for field in _SHOP_BILL_CAS_FIELDS:
        if field in raw:
            query[field] = raw[field]
        else:
            query[field] = {"$exists": False}
    return query


def _enc_for_set(current_dec: dict, set_fields: dict) -> dict:
    """Build the $set fragment for a shop-bill write.

    Writes that touch no sensitive field emit plain values and no encryption
    metadata, leaving the stored DEK untouched. Writes that touch a sensitive
    field re-encrypt EVERY sensitive field from the current document under a
    fresh DEK — a partial re-encrypt would orphan the untouched fields.
    """
    plain = {k: v for k, v in set_fields.items() if k not in SENSITIVE_FIELDS}
    if not any(k in SENSITIVE_FIELDS for k in set_fields):
        return plain
    sensitive: dict = {}
    for key in SENSITIVE_FIELDS:
        if key in set_fields:
            sensitive[key] = set_fields[key]
        elif key in current_dec:
            sensitive[key] = current_dec[key]
    plain.update(_enc(sensitive))
    return plain


async def _cas_update_shop_bill(raw: dict, build) -> tuple[dict, bool]:
    """CAS-guarded read-modify-write for shop bills.

    ``build(decrypted_doc)`` returns ``(set_fields, push_fields)`` derived
    from the freshest document, or ``None`` to skip the write. The update
    commits only while the CAS fields it was computed from are unchanged, so
    a concurrent payment, item edit or lock can no longer be silently
    overwritten by a stale whole-document rewrite. Returns ``(fresh_raw,
    committed)``; retries up to 20 times, then raises 409.
    """
    oid = raw["_id"]
    for _ in range(20):
        current = await shop_bills_collection.find_one({"_id": oid})
        if not current:
            raise HTTPException(status_code=404, detail="Shop bill not found")
        dec = _dec(current)
        dec.pop("id", None)
        ops = build(dec)
        if ops is None:
            return current, False
        set_fields, push_fields = ops
        update: dict = {"$set": _enc_for_set(dec, set_fields)}
        if push_fields:
            update["$push"] = push_fields
        result = await shop_bills_collection.update_one(_shop_bill_cas_filter(current), update)
        if result.matched_count == 1:
            return await shop_bills_collection.find_one({"_id": oid}), True
    raise HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail="Bill was updated concurrently. Please retry.",
    )


def _build_bill_doc(body: dict, bill_number: str, now: datetime) -> dict:
    """Build a full shop bill document from a request body dict."""
    items = body.get("items", []) or []
    _prepare_items(items)
    discounts = body.get("discounts", 0) or 0
    transport_fee = body.get("transport_fee", 0) or 0
    taxes = body.get("taxes", 0) or 0
    totals = _calc_totals(items, discounts, transport_fee, taxes)
    grand_total = totals["grand_total"]
    paid_amount = _clamp_paid(body.get("paid_amount"), grand_total)

    return {
        "bill_number": bill_number,
        "client_name": body.get("client_name", ""),
        "quotation_id": body.get("quotation_id"),
        "items": items,
        "total_quantity": totals["total_quantity"],
        "total_amount": totals["total_amount"],
        "discounts": discounts,
        "transport_fee": transport_fee,
        "taxes": taxes,
        "grand_total": grand_total,
        "status": body.get("status", "PENDING"),
        "payment_status": body.get("payment_status", "DRAFT"),
        "paid_amount": paid_amount,
        "outstanding_amount": round(grand_total - paid_amount, 2),
        "notes": body.get("notes"),
        "notes_history": [],
        "delivery_date": body.get("delivery_date"),
        "tags": body.get("tags", []) or [],
        "locked": body.get("locked", False),
        "is_recurring": body.get("is_recurring", False),
        "recurring_interval": body.get("recurring_interval"),
        "recurring_end_date": body.get("recurring_end_date"),
        "parent_bill_id": body.get("parent_bill_id"),
        "created_at": now,
        "updated_at": now,
    }


# ── Legacy invoices ──────────────────────────────────────────────────────────
# Manual invoices aggregated from old paper bills. Always persisted so the
# accountant has a durable record — the page is never a throwaway print-only
# flow.
LEGACY_SENSITIVE_FIELDS = ["shop_name", "description", "entries"]


def _enc_legacy(doc: dict) -> dict:
    """Encrypt a single legacy invoice document."""
    return encrypt_dict(doc, LEGACY_SENSITIVE_FIELDS)


def _dec_legacy(doc: dict) -> dict:
    """Decrypt a legacy invoice document and normalize _id."""
    try:
        decrypted = decrypt_dict(doc, LEGACY_SENSITIVE_FIELDS)
    except (ValueError, KeyError):
        decrypted = {k: v for k, v in doc.items() if k != "encryption_metadata" and not k.endswith("_search")}
    if "_id" in decrypted:
        decrypted["id"] = str(decrypted["_id"])
        del decrypted["_id"]
    return decrypted


async def _find_legacy_invoice(invoice_id: str, laundry_id: str | None = None) -> dict:
    """Find a legacy invoice by id. Raises 404 if missing or foreign."""
    oid = parse_object_id(invoice_id, "Invoice ID")
    doc = await legacy_invoices_collection.find_one({"_id": oid})
    if laundry_id:
        assert_same_laundry(doc, laundry_id, "Legacy invoice")
    if not doc:
        raise HTTPException(status_code=404, detail="Legacy invoice not found")
    return doc


async def _generate_legacy_invoice_number(now: datetime) -> str:
    """INV-YYYYMMDD-XXXXXX with a confutable-safe suffix.

    Numbered by the Sri Lankan calendar date, so an invoice raised at 02:00 LKT
    still belongs to the previous working day.
    """
    while True:
        candidate = f"INV-{lkt(now).strftime('%Y%m%d')}-" + "".join(
            random.choices(BILL_NUMBER_CHARS, k=6)
        )
        if await reserve_generated_reference(candidate, "legacy invoice number"):
            return candidate


def _calc_legacy_grand_total(entries: list) -> float:
    """Sum entry amounts for a legacy invoice."""
    return round(sum(float(e.get("amount", 0) or 0) for e in entries), 2)


def _legacy_entry_stats(entries: list) -> dict:
    """Validate entries and return the derived totals for a legacy invoice."""
    for entry in entries:
        if (entry.get("amount", 0) or 0) < 0:
            raise HTTPException(status_code=400, detail="Amount cannot be negative")
    grand_total = _calc_legacy_grand_total(entries)
    if grand_total <= 0:
        raise HTTPException(status_code=400, detail="Invoice total must be greater than zero")
    return {
        "grand_total": grand_total,
        "total_entries": len([
            e for e in entries
            if e.get("bill_number") or (e.get("amount", 0) or 0) > 0
        ]),
    }


def _require_editable_legacy(raw: dict) -> None:
    """Paid legacy invoices are final records and can no longer be changed."""
    if (raw.get("payment_status") or "PENDING") == "PAID":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Legacy invoice is marked as PAID and can no longer be modified",
        )


@router.post("/legacy", status_code=status.HTTP_201_CREATED)
async def create_legacy_invoice(
    payload: LegacyInvoiceCreate,
    current_user: dict = Depends(require_capability("bill:write")),
):
    now = datetime.now(timezone.utc)
    shop_name = (payload.shop_name or "").strip()
    if not shop_name:
        raise HTTPException(status_code=400, detail="Shop / Hotel name is required")

    entries = [e.model_dump() for e in payload.entries]
    stats = _legacy_entry_stats(entries)

    invoice_number = await _generate_legacy_invoice_number(now)
    doc = {
        "laundry_id": resolve_laundry_id(current_user),
        "invoice_number": invoice_number,
        "shop_name": shop_name,
        "shop_name_search": get_search_token(shop_name),
        "description": payload.description or "",
        "entries": entries,
        "total_entries": stats["total_entries"],
        "grand_total": stats["grand_total"],
        "payment_status": "PENDING",
        "created_by": current_user.get("auth_id", "system"),
        "created_at": now,
        "updated_at": now,
    }

    result = await legacy_invoices_collection.insert_one(_enc_legacy(doc))
    doc["id"] = str(result.inserted_id)

    new_version = await bump_version("legacy_invoice", result.inserted_id)
    await enqueue_sync("legacy_invoice", result.inserted_id, new_version)

    await log_audit(
        current_user.get("auth_id", "system"),
        "LEGACY_INVOICE_CREATE",
        "legacy_invoice",
        doc["id"],
        details={"invoice_number": invoice_number, "grand_total": stats["grand_total"]},
    )
    return doc


@router.get("/legacy")
async def list_legacy_invoices(
    skip: int = Query(0, ge=0),
    limit: int = Query(20, ge=1, le=200),
    search: Optional[str] = Query(None),
    sort_by: Optional[str] = Query("created_at"),
    sort_dir: str = Query("desc"),
    current_user: dict = Depends(require_capability("bill:read")),
):
    if sort_by not in ("created_at", "invoice_number"):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Sort only by created_at or invoice_number.",
        )
    if sort_dir not in ("asc", "desc"):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Sort direction must be asc or desc.",
        )

    query: dict = {}
    if search:
        query["shop_name_search"] = {"$regex": get_search_token(search), "$options": "i"}

    query = scoped_query(query, resolve_laundry_id(current_user))
    total = await legacy_invoices_collection.count_documents(query)
    items = []
    async for doc in (
        legacy_invoices_collection.find(query)
        .sort(sort_by, 1 if sort_dir == "asc" else -1)
        .skip(skip)
        .limit(limit)
    ):
        items.append(_dec_legacy(doc))
    return {"items": items, "total": total}


@router.get("/legacy/{invoice_id}")
async def get_legacy_invoice(
    invoice_id: str,
    current_user: dict = Depends(require_capability("bill:read")),
):
    doc = await _find_legacy_invoice(invoice_id, resolve_laundry_id(current_user))
    return _dec_legacy(doc)


@router.get("/legacy/{invoice_id}/print-data")
async def print_legacy_invoice_data(
    invoice_id: str,
    include_prefix: bool = Query(
        False, description="Include hotel-code prefix in bill numbers"
    ),
    current_user: dict = Depends(require_capability("bill:read")),
):
    """Return a print-ready legacy invoice with optional prefix stripping.

    The ``invoice_number`` is always returned as-is. Each entry's
    ``bill_number`` is formatted according to ``include_prefix``.
    """
    doc = await _find_legacy_invoice(invoice_id, resolve_laundry_id(current_user))
    result = _dec_legacy(doc)
    for entry in result.get("entries", []):
        if entry.get("bill_number"):
            entry["bill_number"] = format_bill_number(
                entry["bill_number"], include_prefix
            )
    return result


@router.put("/legacy/{invoice_id}")
async def update_legacy_invoice(
    invoice_id: str,
    payload: LegacyInvoiceCreate,
    current_user: dict = Depends(require_capability("bill:write")),
):
    """Edit an existing legacy invoice while it is still unpaid.

    The invoice number and creation audit fields are preserved; only the
    shop, description and bill entries are rewritten. A PAID invoice is a
    final record and is rejected here.
    """
    raw = await _find_legacy_invoice(invoice_id, resolve_laundry_id(current_user))
    _require_editable_legacy(raw)

    shop_name = (payload.shop_name or "").strip()
    if not shop_name:
        raise HTTPException(status_code=400, detail="Shop / Hotel name is required")

    entries = [e.model_dump() for e in payload.entries]
    stats = _legacy_entry_stats(entries)

    now = datetime.now(timezone.utc)
    current = decrypt_dict(raw, LEGACY_SENSITIVE_FIELDS)
    current.pop("_id", None)
    current.pop("id", None)
    merged = {
        **current,
        "shop_name": shop_name,
        "shop_name_search": get_search_token(shop_name),
        "description": payload.description or "",
        "entries": entries,
        "total_entries": stats["total_entries"],
        "grand_total": stats["grand_total"],
        "updated_by": current_user.get("auth_id", "system"),
        "updated_at": now,
    }
    merged.pop("encryption_metadata", None)

    new_version = await bump_version("legacy_invoice", raw["_id"])
    await legacy_invoices_collection.replace_one({"_id": raw["_id"]}, _enc_legacy(merged))
    await enqueue_sync("legacy_invoice", raw["_id"], new_version)

    await log_audit(
        current_user.get("auth_id", "system"),
        "LEGACY_INVOICE_UPDATE",
        "legacy_invoice",
        str(raw["_id"]),
        details={"invoice_number": merged.get("invoice_number"), "grand_total": stats["grand_total"]},
    )

    merged["id"] = str(raw["_id"])
    return merged


@router.post("/legacy/{invoice_id}/mark-paid")
async def mark_legacy_invoice_paid(
    invoice_id: str,
    current_user: dict = Depends(require_capability("bill:write")),
):
    """Mark a legacy invoice as PAID, freezing it against further edits."""
    raw = await _find_legacy_invoice(invoice_id, resolve_laundry_id(current_user))
    if (raw.get("payment_status") or "PENDING") == "PAID":
        return _dec_legacy(raw)

    now = datetime.now(timezone.utc)
    new_version = await bump_version("legacy_invoice", raw["_id"])
    await legacy_invoices_collection.update_one(
        {"_id": raw["_id"]},
        {"$set": {"payment_status": "PAID", "paid_at": now, "updated_at": now}},
    )
    await enqueue_sync("legacy_invoice", raw["_id"], new_version)

    await log_audit(
        current_user.get("auth_id", "system"),
        "LEGACY_INVOICE_MARK_PAID",
        "legacy_invoice",
        str(raw["_id"]),
        details={"invoice_number": raw.get("invoice_number")},
    )

    merged = dict(raw)
    merged["payment_status"] = "PAID"
    merged["paid_at"] = now
    return _dec_legacy(merged)


@router.delete("/legacy/{invoice_id}")
async def delete_legacy_invoice(
    invoice_id: str,
    current_user: dict = Depends(require_capability("bill:write")),
):
    raw = await _find_legacy_invoice(invoice_id, resolve_laundry_id(current_user))
    _require_editable_legacy(raw)
    # Bump before deleting: bump_version needs the document to still exist.
    new_version = await bump_version("legacy_invoice", raw["_id"])
    await legacy_invoices_collection.delete_one({"_id": raw["_id"]})
    await enqueue_delete("legacy_invoice", raw["_id"], new_version)

    await log_audit(
        current_user.get("auth_id", "system"),
        "LEGACY_INVOICE_DELETE",
        "legacy_invoice",
        str(raw["_id"]),
    )
    return {"message": "Legacy invoice deleted"}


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


async def _create_bill_body(payload, current_user, now, laundry_id, auth_id, request, owns_key):
    if payload.bill_number:
        bill_number = payload.bill_number.strip()
        # Prefix with hotel code so same number can coexist across hotels.
        bill_number = prefix_bill_number(payload.client_name, bill_number)
        try:
            await reserve_references(
                f"shop-bill:{uuid4().hex}",
                {"bill_number": bill_number},
                client_name=payload.client_name,
                laundry_id=laundry_id,
            )
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
    else:
        bill_number = await _generate_bill_number()

    items = [i.model_dump() for i in payload.items]
    _prepare_items(items)
    discounts = payload.discounts or 0
    transport_fee = payload.transport_fee or 0
    taxes = payload.taxes or 0
    totals = _calc_totals(items, discounts, transport_fee, taxes)
    grand_total = totals["grand_total"]

    doc = {
        "laundry_id": laundry_id,
        "bill_number": bill_number,
        "client_name": payload.client_name,
        "client_name_search": _get_search_token(payload.client_name),
        "quotation_id": payload.quotation_id,
        "items": items,
        "total_quantity": totals["total_quantity"],
        "total_amount": totals["total_amount"],
        "discounts": discounts,
        "transport_fee": transport_fee,
        "taxes": taxes,
        "grand_total": grand_total,
        "status": "PENDING",
        "payment_status": "DRAFT",
        "paid_amount": 0.0,
        "outstanding_amount": grand_total,
        "notes": payload.notes,
        "notes_history": [],
        "delivery_date": payload.delivery_date,
        "tags": payload.tags or [],
        "locked": payload.locked or False,
        "is_recurring": payload.is_recurring or False,
        "recurring_interval": payload.recurring_interval,
        "recurring_end_date": payload.recurring_end_date,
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
        "BILL_CREATE",
        "shop_bill",
        doc["id"],
    )
    if owns_key:
        await idempotency.record_created(
            request, auth_id, "shop_bill", doc["id"], laundry_id
        )
    return _dec(doc)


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
        update_fields["outstanding_amount"] = round(
            totals["grand_total"] - dec.get("paid_amount", 0), 2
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
    doc = _dec(raw)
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

        new_paid = round(dec.get("paid_amount", 0) + payload.amount, 2)
        new_outstanding = round(dec.get("grand_total", 0) - new_paid, 2)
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
            "outstanding_amount": round(remaining_totals["grand_total"] - dec.get("paid_amount", 0), 2),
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
            "outstanding_amount": round(totals["grand_total"] - dec.get("paid_amount", 0), 2),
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
            "outstanding_amount": round(totals["grand_total"] - dec.get("paid_amount", 0), 2),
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
            "outstanding_amount": round(totals["grand_total"] - dec.get("paid_amount", 0), 2),
            "updated_at": now,
        }, None

    await _cas_update_shop_bill(raw, _build)

    new_version = await bump_version("shop_bill", raw["_id"])
    await enqueue_sync("shop_bill", raw["_id"], new_version)

    await log_audit(current_user.get("auth_id", "system"), "BILL_ITEM_REMOVE", "shop_bill", bill_id, {"item_index": item_index})

    return _dec(await shop_bills_collection.find_one({"_id": raw["_id"]}))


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
        "total_revenue": round(r["total_revenue"], 2),
        "total_paid": round(r["total_paid"], 2),
        "total_outstanding": round(r["total_outstanding"], 2),
        "status_counts": status_counts,
    }


@router.get("/stats/by-status")
async def stats_by_status(
    current_user: dict = Depends(require_capability("bill:read")),
):
    result = []
    async for doc in shop_bills_collection.aggregate([match_stage(resolve_laundry_id(current_user)), {"$group": {"_id": "$status", "count": {"$sum": 1}, "total": {"$sum": "$grand_total"}}}]):
        result.append({"status": doc["_id"], "count": doc["count"], "total": round(doc["total"], 2)})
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
            "total_revenue": round(doc["total"], 2),
            "total_paid": round(doc["paid"], 2),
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
            "revenue": round(doc["revenue"], 2),
            "paid": round(doc["paid"], 2),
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
            "total": round(doc["total"], 2),
            "paid": round(doc["paid"], 2),
            "total_outstanding": round(doc["total"] - doc["paid"], 2),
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
    now = datetime.now(timezone.utc)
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
        it["total_revenue"] = round(it["total_revenue"], 2)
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
        "total_revenue": round(total_revenue, 2),
        "total_paid": round(total_paid, 2),
        "total_outstanding": round(total_revenue - total_paid, 2),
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
                pass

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
        "total_revenue": round(total_revenue, 2),
        "total_outstanding": round(outstanding, 2),
        "period_days": days,
        "period_bills": period_count,
        "period_revenue": round(period_revenue, 2),
        "overdue_count": overdue_count,
        "overdue_amount": round(overdue_amount, 2),
        "today": {"count": int(today_count), "revenue": round(today_revenue, 2)},
        "this_week": {"count": int(week_count), "revenue": round(week_revenue, 2)},
        "this_month": {"count": int(month_count), "revenue": round(month_revenue, 2)},
        "outstanding": round(outstanding, 2),
    }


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
        return {"transport_fee": new_fee, "total_quantity": totals["total_quantity"], "total_amount": totals["total_amount"], "grand_total": totals["grand_total"], "outstanding_amount": round(totals["grand_total"] - dec.get("paid_amount", 0), 2), "updated_at": now}, None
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
        return {"taxes": new_taxes, "total_quantity": totals["total_quantity"], "total_amount": totals["total_amount"], "grand_total": totals["grand_total"], "outstanding_amount": round(totals["grand_total"] - dec.get("paid_amount", 0), 2), "updated_at": now}, None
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
        return {"items": items, "total_quantity": totals["total_quantity"], "total_amount": totals["total_amount"], "grand_total": totals["grand_total"], "outstanding_amount": round(totals["grand_total"] - dec.get("paid_amount", 0), 2), "updated_at": now}, None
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

@router.get("/stats/daily")
async def daily_summary(date: Optional[str] = Query(None), current_user: dict = Depends(require_capability("bill:read"))):
    target = parse_day(date) if date else today()
    start, end = day_bounds(target)
    result = await shop_bills_collection.aggregate([{"$match": {**{"created_at": {"$gte": start, "$lt": end}}, **laundry_match(resolve_laundry_id(current_user))}}, {"$group": {"_id": "$status", "count": {"$sum": 1}, "total": {"$sum": "$grand_total"}}}]).to_list(length=20)
    return {"date": start.strftime("%Y-%m-%d"), "total_bills": sum(r["count"] for r in result), "total_revenue": round(sum(r["total"] for r in result), 2)}

@router.get("/stats/weekly")
async def weekly_summary(current_user: dict = Depends(require_capability("bill:read"))):
    start = week_start(today())
    result = await shop_bills_collection.aggregate([
        {"$match": {**{"created_at": {"$gte": start, "$lt": start + timedelta(days=7)}}, **laundry_match(resolve_laundry_id(current_user))}},
        # $dayOfWeek is UTC-only, so bucket on a Sri Lankan-local date string.
        {"$group": {"_id": {"day": {"$dateToString": {"format": "%Y-%m-%d", "date": "$created_at", "timezone": MONGO_TIME_ZONE}}}, "count": {"$sum": 1}, "total": {"$sum": "$grand_total"}}},
    ]).to_list(length=7)
    return {"week_start": start.strftime("%Y-%m-%d"), "total_bills": sum(r["count"] for r in result), "total_revenue": round(sum(r["total"] for r in result), 2)}

@router.get("/stats/monthly")
async def monthly_summary(year: Optional[int] = Query(None), month: Optional[int] = Query(None), current_user: dict = Depends(require_capability("bill:read"))):
    y, m = year or this_year(), month or this_month_number()
    start, end = month_bounds(y, m)
    result = await shop_bills_collection.aggregate([{"$match": {**{"created_at": {"$gte": start, "$lt": end}}, **laundry_match(resolve_laundry_id(current_user))}}, {"$group": {"_id": None, "count": {"$sum": 1}, "revenue": {"$sum": "$grand_total"}, "paid": {"$sum": "$paid_amount"}}}]).to_list(length=1)
    r = result[0] if result else {"count": 0, "revenue": 0, "paid": 0}
    return {"year": y, "month": m, "total_bills": r["count"], "total_revenue": round(r["revenue"], 2), "total_paid": round(r["paid"], 2), "outstanding": round(r["revenue"] - r["paid"], 2)}

@router.get("/stats/yearly")
async def yearly_summary(year: Optional[int] = Query(None), current_user: dict = Depends(require_capability("bill:read"))):
    y = year or this_year(); start, end = year_bounds(y)
    result = await shop_bills_collection.aggregate([
        {"$match": {**{"created_at": {"$gte": start, "$lt": end}}, **laundry_match(resolve_laundry_id(current_user))}},
        # $month is UTC-only; bucket on a Sri Lankan-local month string instead.
        {"$group": {"_id": {"month": {"$dateToString": {"format": "%m", "date": "$created_at", "timezone": MONGO_TIME_ZONE}}}, "count": {"$sum": 1}, "revenue": {"$sum": "$grand_total"}, "paid": {"$sum": "$paid_amount"}}},
    ]).to_list(length=12)
    total, rev, paid = sum(r["count"] for r in result), sum(r["revenue"] for r in result), sum(r["paid"] for r in result)
    return {"year": y, "total_bills": total, "total_revenue": round(rev, 2), "total_paid": round(paid, 2), "outstanding": round(rev - paid, 2)}

@router.get("/client-loyalty/{client_name}")
async def loyalty(client_name: str, current_user: dict = Depends(require_capability("bill:read"))):
    token = get_search_token(client_name); total_bills, total_spent = 0, 0.0; fb = lb = None
    async for raw in shop_bills_collection.find(scoped_query({"client_name_search": token}, resolve_laundry_id(current_user))):
        doc = _dec(raw); total_bills += 1; total_spent += doc.get("grand_total", 0); dt = doc.get("created_at")
        if dt:
            if fb is None or dt < fb: fb = dt
            if lb is None or dt > lb: lb = dt
    return {"client_name": client_name, "total_bills": total_bills, "total_spent": round(total_spent, 2), "first_bill_date": fb, "last_bill_date": lb, "avg_bill": round(total_spent / total_bills, 2) if total_bills > 0 else 0}

@router.get("/templates/{template_id}/usage")
async def tpl_usage(template_id: str, current_user: dict = Depends(require_capability("bill:read"))):
    _, raw = await _owned_template(template_id, current_user)
    doc = _dec_template(raw)
    return {"template_id": template_id, "name": doc.get("name"), "use_count": doc.get("use_count", 0)}

@router.post("/templates/{template_id}/duplicate", status_code=201)
async def dup_template(template_id: str, current_user: dict = Depends(require_capability("bill:write"))):
    laundry_id, raw = await _owned_template(template_id, current_user)
    src = _dec_template(raw); now = datetime.now(timezone.utc)
    doc = {"laundry_id": laundry_id, "name": f"{src['name']} (Copy)", "client_name": src.get("client_name"), "items": [i.copy() for i in src.get("items", [])], "discounts": src.get("discounts", 0), "transport_fee": src.get("transport_fee", 0), "taxes": src.get("taxes", 0), "notes": src.get("notes"), "use_count": 0, "created_at": now, "updated_at": now}
    result = await bill_templates_collection.insert_one(_enc_template(doc)); doc["id"] = str(result.inserted_id)
    v = await bump_version("bill_template", result.inserted_id); await enqueue_sync("bill_template", result.inserted_id, v)
    await log_audit(current_user.get("auth_id", "system"), "TEMPLATE_DUPLICATE", "bill_template", doc["id"], {"source_template_id": template_id})
    return _dec_template(doc)

@router.patch("/templates/{template_id}")
async def update_tpl(template_id: str, body: dict = Body(...), current_user: dict = Depends(require_capability("bill:write"))):
    laundry_id, raw = await _owned_template(template_id, current_user)
    doc = _dec_template(raw); now = datetime.now(timezone.utc)
    merged = {k: v for k, v in doc.items() if k not in ("id", "_id")}
    for f in ("name", "client_name", "items", "discounts", "transport_fee", "taxes", "notes"):
        if f in body: merged[f] = body[f]
    merged["updated_at"] = now
    await bill_templates_collection.update_one({"_id": raw["_id"]}, {"$set": _enc_template(merged)})
    v = await bump_version("bill_template", raw["_id"]); await enqueue_sync("bill_template", raw["_id"], v)
    await log_audit(current_user.get("auth_id", "system"), "TEMPLATE_UPDATE", "bill_template", template_id)
    return _dec_template(await bill_templates_collection.find_one({"_id": raw["_id"]}))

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

@router.post("/calculate-tax")
async def calc_tax(body: dict = Body(...), current_user: dict = Depends(require_capability("bill:read"))):
    sub, rate = body.get("subtotal", 0), body.get("tax_rate", 0); amt = round(sub * rate / 100, 2)
    return {"subtotal": sub, "tax_rate": rate, "tax_amount": amt, "total": round(sub + amt, 2)}

@router.post("/calculate-discount")
async def calc_disc(body: dict = Body(...), current_user: dict = Depends(require_capability("bill:read"))):
    sub, disc, dt = body.get("subtotal", 0), body.get("discount", 0), body.get("discount_type", "FIXED")
    amt = round(sub * disc / 100, 2) if dt == "PERCENT" else disc
    return {"subtotal": sub, "discount": disc, "discount_type": dt, "discount_amount": amt, "total": round(sub - amt, 2)}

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
    return {"total_outstanding": round(total, 2), "projected_days": days, "avg_daily_collection": round(total / days, 2) if days > 0 else 0}

@router.post("/{bill_id}/refund")
async def refund(bill_id: str, body: dict = Body(...), current_user: dict = Depends(require_capability("payment:write"))):
    raw = await _find_bill(bill_id, resolve_laundry_id(current_user))
    now = datetime.now(timezone.utc); amt = body.get("amount", 0)
    def _build(dec: dict):
        new_paid = max(0, dec.get("paid_amount", 0) - amt)
        outstanding = round(dec.get("grand_total", 0) - new_paid, 2)
        return {
            "paid_amount": round(new_paid, 2),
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
        return {"items": items, "total_quantity": totals["total_quantity"], "total_amount": totals["total_amount"], "grand_total": totals["grand_total"], "outstanding_amount": round(totals["grand_total"] - dec.get("paid_amount", 0), 2), "updated_at": now}, None
    await _cas_update_shop_bill(raw, _build)
    v = await bump_version("shop_bill", raw["_id"]); await enqueue_sync("shop_bill", raw["_id"], v)
    await log_audit(current_user.get("auth_id", "system"), "BILL_ITEMS_BULK_UPDATE", "shop_bill", bill_id, {"count": len(body.get("items", []))})
    return _dec(await shop_bills_collection.find_one({"_id": raw["_id"]}))

@router.get("/export/summary")
async def export_summary(current_user: dict = Depends(require_capability("bill:read"))):
    result = await shop_bills_collection.aggregate([match_stage(resolve_laundry_id(current_user)), {"$group": {"_id": None, "total_bills": {"$sum": 1}, "total_revenue": {"$sum": "$grand_total"}, "total_paid": {"$sum": "$paid_amount"}, "total_outstanding": {"$sum": "$outstanding_amount"}}}]).to_list(length=1)
    r = result[0] if result else {"total_bills": 0, "total_revenue": 0, "total_paid": 0, "total_outstanding": 0}
    return {"total_bills": r["total_bills"], "total_revenue": round(r["total_revenue"], 2), "total_paid": round(r["total_paid"], 2), "total_outstanding": round(r["total_outstanding"], 2), "exported_at": datetime.now(timezone.utc).isoformat()}

@router.get("/info")
async def api_info(current_user: dict = Depends(require_capability("bill:read"))):
    return {"module": "Shop Bills", "version": "2.0.0", "total_features": 100}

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


# ══════════════════════════════════════════════════════════════════════════════
# Templates, lifecycle, and derived reports
# ══════════════════════════════════════════════════════════════════════════════

@router.get("/templates")
async def list_templates(
    search: Optional[str] = Query(None),
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=200),
    current_user: dict = Depends(require_capability("bill:read")),
):
    query: dict = {}
    if search:
        query["name"] = {"$regex": _search_pattern(search), "$options": "i"}
    query = scoped_query(query, resolve_laundry_id(current_user))
    query = scoped_query(query, resolve_laundry_id(current_user))
    total = await bill_templates_collection.count_documents(query)
    items = []
    async for doc in bill_templates_collection.find(query).sort("created_at", -1).skip(skip).limit(limit):
        items.append(_dec_template(doc))
    return {"items": items, "total": total}


@router.get("/templates/{template_id}")
async def get_template(
    template_id: str,
    current_user: dict = Depends(require_capability("bill:read")),
):
    _, raw = await _owned_template(template_id, current_user)
    return _dec_template(raw)


@router.post("/templates", status_code=status.HTTP_201_CREATED)
async def create_template(
    payload: BillTemplateCreate,
    current_user: dict = Depends(require_capability("bill:write")),
):
    now = datetime.now(timezone.utc)
    items = [i.model_dump() for i in payload.items]
    _prepare_items(items)
    doc = {
        "laundry_id": resolve_laundry_id(current_user),
        "name": payload.name,
        "client_name": payload.client_name,
        "items": items,
        "discounts": payload.discounts or 0,
        "transport_fee": payload.transport_fee or 0,
        "taxes": payload.taxes or 0,
        "notes": payload.notes,
        "use_count": 0,
        "created_at": now,
        "updated_at": now,
    }
    result = await bill_templates_collection.insert_one(_enc_template(doc))
    doc["id"] = str(result.inserted_id)
    new_version = await bump_version("bill_template", result.inserted_id)
    await enqueue_sync("bill_template", result.inserted_id, new_version)
    await log_audit(current_user.get("auth_id", "system"), "TEMPLATE_CREATE", "bill_template", doc["id"])
    return _dec_template(doc)


@router.delete("/templates/{template_id}")
async def delete_template(
    template_id: str,
    current_user: dict = Depends(require_capability("bill:write")),
):
    _, raw = await _owned_template(template_id, current_user)
    v = await bump_version("bill_template", raw["_id"])
    await bill_templates_collection.delete_one(owned_filter(raw["_id"], raw.get("laundry_id") or resolve_laundry_id(current_user)))
    await enqueue_delete("bill_template", raw["_id"], v)
    await log_audit(current_user.get("auth_id", "system"), "TEMPLATE_DELETE", "bill_template", str(raw["_id"]))
    return {"message": "Template deleted"}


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


@router.get("/stats/collection-rate")
async def collection_rate(current_user: dict = Depends(require_capability("bill:read"))):
    total_revenue = 0.0; total_paid = 0.0
    async for doc in shop_bills_collection.find(scoped_query({}, resolve_laundry_id(current_user))):
        d = _dec(doc); total_revenue += d.get("grand_total", 0) or 0; total_paid += d.get("paid_amount", 0) or 0
    rate = round((total_paid / total_revenue) * 100, 2) if total_revenue > 0 else 0.0
    return {"total_revenue": round(total_revenue, 2), "total_paid": round(total_paid, 2), "collection_rate": rate}


@router.get("/stats/monthly-trends")
async def monthly_trends(
    months: int = Query(12, ge=1, le=60),
    current_user: dict = Depends(require_capability("bill:read")),
):
    now = datetime.now(timezone.utc)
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
        b["revenue"] = round(b["revenue"], 2); b["paid"] = round(b["paid"], 2)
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
        it["revenue"] = round(it["revenue"], 2)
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
        it["total"] = round(it["total"], 2)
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
    return {"days": days, "bill_count": count, "total": round(total, 2), "avg_value": round(total / count, 2) if count else 0.0}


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
    return {"start_date": start_date, "end_date": end_date, "total_bills": count, "total_revenue": round(revenue, 2), "total_paid": round(paid, 2), "outstanding": round(revenue - paid, 2)}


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
    return {"start_date": start_date, "end_date": end_date, "bill_count": count, "total_tax": round(taxes, 2), "total_revenue": round(revenue, 2)}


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


@router.patch("/{bill_id}/discount")
async def update_discount(bill_id: str, body: dict = Body(...), current_user: dict = Depends(require_capability("bill:write"))):
    raw = await _find_bill(bill_id, resolve_laundry_id(current_user))
    now = datetime.now(timezone.utc); new_discount = body.get("discount", 0)
    def _build(dec: dict):
        if dec.get("locked"):
            raise HTTPException(status_code=400, detail="Cannot modify a locked bill")
        totals = _calc_totals(dec.get("items", []), new_discount, dec.get("transport_fee", 0), dec.get("taxes", 0))
        return {"discounts": new_discount, "total_quantity": totals["total_quantity"], "total_amount": totals["total_amount"], "grand_total": totals["grand_total"], "outstanding_amount": round(totals["grand_total"] - dec.get("paid_amount", 0), 2), "updated_at": now}, None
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
