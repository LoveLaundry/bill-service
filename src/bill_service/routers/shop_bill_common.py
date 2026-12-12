"""Shared shop-bill helpers and router.

Shared shop-bill helpers, constants and the APIRouter. Feature
modules decorate ``router``; ``shop_bills.py`` imports them so every route
stays under the same ``/shop-bills`` prefix.
"""
import random
import re
from ..crypto_helper import decrypt_dict, encrypt_dict, get_search_token
from ..database.main_db import bill_templates_collection, shop_bills_collection
from ..money import bill_totals, item_line_total, money, sub as money_sub
from ..repositories.main_repository import bump_version, enqueue_sync
from ..router_utils import log_audit, parse_object_id
from ..services import idempotency
from ..services.hotel_code import prefix_bill_number
from ..services.manual_references import reserve_generated_bill_number, reserve_references
from ..tenancy import assert_same_laundry, resolve_laundry_id
from datetime import datetime, timezone
from fastapi import APIRouter, HTTPException, status
from uuid import uuid4

import logging
logger = logging.getLogger(__name__)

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


def _redact_undecryptable(doc: dict, sensitive_fields: list) -> dict:
    """Fallback for documents whose DEK cannot be unwrapped (e.g. key rotation).

    Never leak raw ciphertext envelopes to API clients — replace undecryptable
    sensitive fields with None so consumers get a usable document shape instead
    of ``{ciphertext, nonce, is_json}`` objects."""
    cleaned = {
        k: v
        for k, v in doc.items()
        if k != "encryption_metadata" and not k.endswith("_search")
    }
    for field in sensitive_fields:
        value = cleaned.get(field)
        if isinstance(value, dict) and "ciphertext" in value:
            cleaned[field] = None
    return cleaned


def _dec(doc: dict) -> dict:
    """Decrypt a single shop bill document and normalize _id.

    Plaintext (pre-encryption legacy) documents are returned as-is, mirroring
    returns.py: freshly-created documents are serialized from the plaintext
    ``doc`` before it ever carries encryption metadata.
    """
    try:
        decrypted = decrypt_dict(doc, SENSITIVE_FIELDS)
    except (ValueError, KeyError):
        decrypted = _redact_undecryptable(doc, SENSITIVE_FIELDS)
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
        decrypted = _redact_undecryptable(doc, TEMPLATE_SENSITIVE_FIELDS)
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
    """Compute line total for a single bill item (Decimal, 2 dp)."""
    return item_line_total(item)


def _prepare_items(items: list) -> None:
    """Sort items by category and assign positional indices (in-place)."""
    items.sort(key=lambda i: (i.get("category") or "", i.get("item_name") or ""))
    for idx, item in enumerate(items):
        item["position"] = idx
        item["line_total"] = _calc_item_line_total(item)


def _calc_totals(items: list, discounts: float = 0, transport_fee: float = 0, taxes: float = 0) -> dict:
    """Compute aggregate totals from items and optional fee/tax overrides."""
    return bill_totals(
        items,
        discounts=discounts,
        transport_fee=transport_fee,
        taxes=taxes,
    )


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
    return money(min(max(amount, 0.0), max(grand_total, 0.0)))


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
        "outstanding_amount": money_sub(grand_total, paid_amount),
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

