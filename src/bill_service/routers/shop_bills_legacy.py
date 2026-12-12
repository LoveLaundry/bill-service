"""Shop-bill legacy invoice endpoints.

Shop-bill legacy invoice endpoints. Routes attach to the shared router
from ``shop_bill_common``; helpers live there too.
"""

import random
from ..app_time import lkt
from ..auth_helper import require_capability
from ..crypto_helper import decrypt_dict, encrypt_dict, get_search_token
from ..database.main_db import legacy_invoices_collection
from ..models import LegacyInvoiceCreate
from ..money import sum_amounts
from ..repositories.main_repository import bump_version, enqueue_delete, enqueue_sync
from ..router_utils import log_audit, parse_object_id
from ..services.hotel_code import format_bill_number
from ..services.manual_references import reserve_generated_reference
from ..tenancy import assert_same_laundry, resolve_laundry_id, scoped_query
from datetime import datetime, timezone
from fastapi import Depends, HTTPException, Query, status
from typing import Optional
from .shop_bill_common import BILL_NUMBER_CHARS, LEGACY_SENSITIVE_FIELDS, router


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
    return sum_amounts(float(e.get("amount", 0) or 0) for e in entries)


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

