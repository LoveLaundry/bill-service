"""Invoices - bills grouped into the document a hotel is sent.

A bill is the charge raised from a gate pass or a delivery. An invoice is the
statement that groups one or more bills for one hotel. The invoice is the only
place that decides a bill has been invoiced, and it stamps the bill with
``invoice_id`` / ``invoice_no`` so every list can tag it without a join.

Money is always recomputed here from the bills; a caller never sends totals.
"""
from datetime import datetime, timezone
from typing import List, Optional

from bson import ObjectId
from bson.errors import InvalidId
from fastapi import APIRouter, Depends, HTTPException, Query, Request, status

from ..auth_helper import require_capability
from ..crypto_helper import decrypt_dict, encrypt_dict, get_search_token
from ..database.main_db import bills_collection, invoices_collection, payments_collection
from ..models import InvoiceCreate, InvoiceListResponse, InvoiceModel, InvoicePaymentCreate, PaymentCreate
from ..router_utils import log_audit, parse_object_id
from ..services import idempotency
from ..tenancy import resolve_laundry_id, scoped_query
from .bills_common import PAYMENT_SENSITIVE_FIELDS

router = APIRouter(prefix="/invoices", tags=["Invoices"])

INVOICE_SENSITIVE_FIELDS = ["client_name", "notes"]
BILL_SENSITIVE_FIELDS = ["client_name", "items", "notes"]

INVOICE_STATUSES = {"ISSUED", "CANCELLED"}
INVOICE_SORTABLE = {"created_at", "total_amount", "total_outstanding", "invoice_no"}


def _money(value) -> float:
    try:
        return round(float(value or 0), 2)
    except (TypeError, ValueError):
        return 0.0


def _payment_state(total: float, paid: float, outstanding: float) -> str:
    if paid <= 0.005:
        return "ISSUED"
    if outstanding <= 0.005:
        return "PAID"
    return "PARTIALLY_PAID"


def _serialize(doc: dict) -> dict:
    bill_ids = [str(value) for value in doc.get("bill_ids") or []]
    return {
        "id": str(doc.get("_id") or ""),
        "client_name": doc.get("client_name") or "",
        "hotel_id": doc.get("hotel_id"),
        "invoice_no": doc.get("invoice_no") or "",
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
        "created_at": doc.get("created_at"),
        "updated_at": doc.get("updated_at"),
    }


async def _load_bills(bill_ids: List[str], laundry_id: str) -> List[dict]:
    """Every bill, in the caller's tenant, or a precise error."""
    unique = list(dict.fromkeys(bill_ids))
    oids = []
    for raw in unique:
        try:
            oids.append(ObjectId(raw))
        except (InvalidId, TypeError):
            raise HTTPException(status_code=400, detail=f"Invalid bill id: {raw}")
    found = {}
    async for doc in bills_collection.find(scoped_query({"_id": {"$in": oids}}, laundry_id)):
        found[str(doc["_id"])] = doc
    missing = [raw for raw in unique if raw not in found]
    if missing:
        raise HTTPException(
            status_code=404, detail=f"Bill(s) not found: {', '.join(missing)}"
        )
    return [found[raw] for raw in unique]


@router.get("", response_model=InvoiceListResponse)
async def list_invoices(
    client_name: Optional[str] = Query(None),
    status_filter: Optional[str] = Query(None, alias="status"),
    payment_status: Optional[str] = Query(None),
    q: Optional[str] = Query(None, max_length=120),
    sort: Optional[str] = Query(None),
    order: Optional[str] = Query(None),
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=200),
    current_user: dict = Depends(require_capability("bill:read")),
):
    laundry_id = resolve_laundry_id(current_user)
    query = scoped_query({}, laundry_id)
    if client_name:
        query = {**query, "client_name_search": get_search_token(client_name.strip())}
    if status_filter:
        query = {**query, "status": status_filter.strip().upper()}
    if payment_status:
        query = {**query, "payment_status": payment_status.strip().upper()}
    if q:
        query = {**query, "invoice_no": {"$regex": q.strip(), "$options": "i"}}

    total = await invoices_collection.count_documents(query)
    items = []
    sort_field = sort if sort in INVOICE_SORTABLE else "created_at"
    direction = 1 if (order or "").strip().lower() == "asc" else -1
    cursor = (
        invoices_collection.find(query)
        .sort([(sort_field, direction)])
        .skip(skip)
        .limit(limit)
    )
    async for doc in cursor:
        items.append(_serialize(decrypt_dict(doc, INVOICE_SENSITIVE_FIELDS)))
    return {"items": items, "total": total}


@router.get("/{invoice_id}", response_model=InvoiceModel)
async def get_invoice(
    invoice_id: str,
    current_user: dict = Depends(require_capability("bill:read")),
):
    laundry_id = resolve_laundry_id(current_user)
    refreshed = await refresh_invoice_totals(invoice_id, laundry_id)
    if not refreshed:
        raise HTTPException(status_code=404, detail="Invoice not found")
    return _serialize(refreshed)


async def refresh_invoice_totals(
    invoice_id: str, laundry_id: Optional[str] = None
) -> Optional[dict]:
    """Recompute an invoice's money from its bills (the source of truth).

    Called after every bill payment, reversal or cancellation and on invoice
    reads, so an invoice can never disagree with the bills it groups. The
    reverse direction - marking an invoice paid - goes through the payment
    endpoint, which pays the bills.
    """
    try:
        oid = ObjectId(str(invoice_id))
    except (InvalidId, TypeError):
        return None
    query: dict = {"_id": oid}
    if laundry_id:
        query = scoped_query(query, laundry_id)
    doc = await invoices_collection.find_one(query)
    if not doc:
        return None
    if str(doc.get("status") or "").upper() == "CANCELLED":
        return decrypt_dict(doc, INVOICE_SENSITIVE_FIELDS)

    bill_oids = []
    for raw in doc.get("bill_ids") or []:
        try:
            bill_oids.append(ObjectId(str(raw)))
        except (InvalidId, TypeError):
            continue

    total = paid = outstanding = 0.0
    if bill_oids:
        async for bill in bills_collection.find({"_id": {"$in": bill_oids}}):
            if str(bill.get("payment_status") or "").upper() == "CANCELLED":
                continue
            grand = _money(bill.get("grand_total"))
            bill_paid = _money(bill.get("paid_amount"))
            total += grand
            paid += bill_paid
            outstanding += (
                _money(bill.get("outstanding_amount"))
                if bill.get("outstanding_amount") is not None
                else max(grand - bill_paid, 0.0)
            )

    total, paid, outstanding = round(total, 2), round(paid, 2), round(outstanding, 2)
    payment_status = _payment_state(total, paid, outstanding)

    # The bills carry the invoice's money state so their lists can tag it
    # without reading the invoice collection.
    if bill_oids:
        await bills_collection.update_many(
            {"_id": {"$in": bill_oids}, "invoice_id": str(oid)},
            {"$set": {"invoice_payment_status": payment_status}},
        )

    await invoices_collection.update_one(
        {"_id": oid},
        {
            "$set": {
                "total_amount": total,
                "total_paid": paid,
                "total_outstanding": outstanding,
                "payment_status": payment_status,
                "updated_at": datetime.now(timezone.utc),
            }
        },
    )
    updated = await invoices_collection.find_one({"_id": oid})
    return decrypt_dict(updated or doc, INVOICE_SENSITIVE_FIELDS)


@router.get("/{invoice_id}/payments")
async def list_invoice_payments(
    invoice_id: str,
    current_user: dict = Depends(require_capability("payment:read")),
):
    """Receipts behind an invoice, newest first (the bills are the ledger)."""
    laundry_id = resolve_laundry_id(current_user)
    oid = parse_object_id(invoice_id, "Invoice ID")
    doc = await invoices_collection.find_one(scoped_query({"_id": oid}, laundry_id))
    if not doc:
        raise HTTPException(status_code=404, detail="Invoice not found")
    bill_ids = [str(value) for value in doc.get("bill_ids") or []]
    items = []
    if bill_ids:
        cursor = (
            payments_collection.find(scoped_query({"bill_id": {"$in": bill_ids}}, laundry_id))
            .sort("payment_date", -1)
            .limit(200)
        )
        async for pay in cursor:
            clean = decrypt_dict(pay, PAYMENT_SENSITIVE_FIELDS)
            items.append(
                {
                    "id": str(clean.get("_id") or ""),
                    "bill_id": clean.get("bill_id"),
                    "amount": _money(clean.get("amount")),
                    "payment_date": clean.get("payment_date"),
                    "payment_method": clean.get("payment_method"),
                    "reference": clean.get("reference"),
                    "status": clean.get("status"),
                    "reversed_at": clean.get("reversed_at"),
                }
            )
    return {"items": items}


@router.post("/{invoice_id}/payments", response_model=InvoiceModel)
async def pay_invoice(
    invoice_id: str,
    payload: InvoicePaymentCreate,
    request: Request,
    current_user: dict = Depends(require_capability("payment:write")),
):
    """Apply one payment to an invoice by paying its bills, oldest first.

    The bills are the ledger, so an invoice payment is not a separate number:
    it is a set of per-bill payments that the invoice then re-derives from.
    A retried request with the same idempotency key returns the invoice
    instead of paying it twice.
    """
    laundry_id = resolve_laundry_id(current_user)
    auth_id = current_user.get("auth_id", "system")
    owns_key, replay = await idempotency.begin(
        request, auth_id, laundry_id, "invoice-payment", invoices_collection
    )
    if replay is not None:
        return _serialize(decrypt_dict(replay, INVOICE_SENSITIVE_FIELDS))

    try:
        result = await _apply_invoice_payment(invoice_id, payload, current_user)
    except Exception:
        if owns_key:
            await idempotency.clear(request, auth_id, laundry_id, "invoice-payment")
        raise
    if owns_key:
        await idempotency.record_created(
            request, auth_id, "invoice-payment", invoice_id, laundry_id
        )
    return result


async def _apply_invoice_payment(
    invoice_id: str,
    payload: InvoicePaymentCreate,
    current_user: dict,
) -> dict:
    from types import SimpleNamespace

    from .bills_payments import create_payment

    laundry_id = resolve_laundry_id(current_user)
    oid = parse_object_id(invoice_id, "Invoice ID")
    doc = await invoices_collection.find_one(scoped_query({"_id": oid}, laundry_id))
    if not doc:
        raise HTTPException(status_code=404, detail="Invoice not found")
    if str(doc.get("status") or "").upper() == "CANCELLED":
        raise HTTPException(status_code=409, detail="A cancelled invoice cannot receive payments")

    clean = decrypt_dict(doc, INVOICE_SENSITIVE_FIELDS)
    bill_oids = []
    for raw in clean.get("bill_ids") or []:
        try:
            bill_oids.append(ObjectId(str(raw)))
        except (InvalidId, TypeError):
            continue

    open_bills: List[tuple[str, float]] = []
    cursor = bills_collection.find({"_id": {"$in": bill_oids}}).sort("created_at", 1)
    async for bill in cursor:
        if str(bill.get("payment_status") or "").upper() == "CANCELLED":
            continue
        balance = round(_money(bill.get("grand_total")) - _money(bill.get("paid_amount")), 2)
        if balance > 0.005:
            open_bills.append((str(bill["_id"]), balance))

    remaining = round(float(payload.amount), 2)
    allocations: List[tuple[str, float]] = []
    for bill_id, balance in open_bills:
        if remaining <= 0.005:
            break
        take = round(min(remaining, balance), 2)
        allocations.append((bill_id, take))
        remaining = round(remaining - take, 2)

    if not allocations:
        raise HTTPException(status_code=400, detail="Nothing is outstanding on this invoice")
    if remaining > 0.005:
        raise HTTPException(
            status_code=400,
            detail=f"Payment exceeds the invoice balance by {remaining:.2f}",
        )

    # A synthetic request without an idempotency key: each allocation is still
    # CAS-protected inside create_payment, and the invoice is derived after.
    request = SimpleNamespace(headers={})
    for bill_id, amount in allocations:
        await create_payment(
            bill_id,
            PaymentCreate(
                amount=amount,
                payment_method=payload.payment_method,
                payment_date=payload.payment_date,
                reference=payload.reference,
                notes=payload.notes,
            ),
            current_user,
            request=request,
        )

    refreshed = await refresh_invoice_totals(invoice_id, laundry_id)
    return _serialize(refreshed or clean)


@router.post("", response_model=InvoiceModel, status_code=status.HTTP_201_CREATED)
async def create_invoice(
    payload: InvoiceCreate,
    request: Request,
    current_user: dict = Depends(require_capability("bill:write")),
):
    laundry_id = resolve_laundry_id(current_user)
    auth_id = current_user.get("auth_id", "system")
    owns_key, replay = await idempotency.begin(
        request, auth_id, laundry_id, "invoice", invoices_collection
    )
    if replay is not None:
        return _serialize(decrypt_dict(replay, INVOICE_SENSITIVE_FIELDS))

    try:
        return await _create_invoice(payload, current_user, request, owns_key)
    except Exception:
        if owns_key:
            await idempotency.clear(request, auth_id, laundry_id, "invoice")
        raise


async def _create_invoice(
    payload: InvoiceCreate,
    current_user: dict,
    request: Request,
    owns_key: bool,
) -> dict:
    now = datetime.now(timezone.utc)
    laundry_id = resolve_laundry_id(current_user)
    auth_id = current_user.get("auth_id", "system")
    bill_ids = list(dict.fromkeys(payload.bill_ids))
    bill_docs = await _load_bills(bill_ids, laundry_id)
    bills = [decrypt_dict(doc, BILL_SENSITIVE_FIELDS) for doc in bill_docs]

    clients = {str(bill.get("client_name") or "").strip() for bill in bills}
    clients.discard("")
    if len(clients) > 1:
        raise HTTPException(
            status_code=400,
            detail="An invoice can only cover one hotel. Split these bills by hotel first.",
        )
    client_name = next(iter(clients), "")
    if not client_name:
        raise HTTPException(status_code=400, detail="The selected bills have no hotel name.")

    cancelled = [str(bill.get("_id")) for bill in bills if str(bill.get("payment_status") or "").upper() == "CANCELLED"]
    if cancelled:
        raise HTTPException(
            status_code=400,
            detail=f"Cancelled bill(s) cannot be invoiced: {', '.join(cancelled)}",
        )

    invoice_no = (payload.invoice_no or "").strip()
    already_invoiced = [bill for bill in bills if bill.get("invoice_id")]
    if already_invoiced:
        # Re-saving after a page reload gets a new local invoice number; if the
        # whole selection already belongs to one invoice, return that invoice
        # instead of failing. Mixed selections stay an error.
        invoice_ids = {str(bill.get("invoice_id")) for bill in already_invoiced}
        if len(already_invoiced) == len(bills) and len(invoice_ids) == 1:
            try:
                existing = await invoices_collection.find_one(
                    scoped_query({"_id": ObjectId(next(iter(invoice_ids)))}, laundry_id)
                )
            except InvalidId:
                existing = None
            if existing:
                return _serialize(decrypt_dict(existing, INVOICE_SENSITIVE_FIELDS))
        raise HTTPException(
            status_code=409,
            detail=(
                "Bill(s) already invoiced: "
                + ", ".join(
                    f"{bill.get('invoice_no') or bill.get('invoice_id')}"
                    for bill in already_invoiced
                )
            ),
        )

    if not invoice_no:
        sequence = await invoices_collection.count_documents(scoped_query({}, laundry_id)) + 1
        invoice_no = f"INV-{now:%Y%m%d}-{sequence:04d}"
    duplicate = await invoices_collection.find_one(scoped_query({"invoice_no": invoice_no}, laundry_id))
    if duplicate:
        same_bills = {str(value) for value in duplicate.get("bill_ids") or []} == set(bill_ids)
        if same_bills:
            return _serialize(decrypt_dict(duplicate, INVOICE_SENSITIVE_FIELDS))
        # Another device minted the same local number for different bills.
        # Never fold them together: give this one a server number instead.
        sequence = await invoices_collection.count_documents(scoped_query({}, laundry_id)) + 1
        invoice_no = f"INV-{now:%Y%m%d}-{sequence:04d}"
        while await invoices_collection.find_one(scoped_query({"invoice_no": invoice_no}, laundry_id)):
            sequence += 1
            invoice_no = f"INV-{now:%Y%m%d}-{sequence:04d}"

    total_amount = round(sum(_money(bill.get("grand_total")) for bill in bills), 2)
    total_paid = round(sum(_money(bill.get("paid_amount")) for bill in bills), 2)
    total_outstanding = round(
        sum(
            _money(bill.get("outstanding_amount"))
            if bill.get("outstanding_amount") is not None
            else _money(bill.get("grand_total")) - _money(bill.get("paid_amount"))
            for bill in bills
        ),
        2,
    )
    hotel_ids = {
        str(bill.get("hotel_id")).strip().lower()
        for bill in bills
        if bill.get("hotel_id")
    }

    payment_status = _payment_state(total_amount, total_paid, total_outstanding)
    doc = {
        "laundry_id": laundry_id,
        "client_name": client_name,
        "client_name_search": get_search_token(client_name),
        "hotel_id": next(iter(hotel_ids)) if len(hotel_ids) == 1 else None,
        "invoice_no": invoice_no,
        "bill_ids": bill_ids,
        "total_amount": total_amount,
        "total_paid": total_paid,
        "total_outstanding": total_outstanding,
        "status": "ISSUED",
        "payment_status": payment_status,
        "date_from": payload.date_from,
        "date_to": payload.date_to,
        "notes": payload.notes,
        "created_by": current_user.get("user_name") or auth_id,
        "created_at": now,
        "updated_at": now,
    }

    result = await invoices_collection.insert_one(encrypt_dict(doc, INVOICE_SENSITIVE_FIELDS))
    invoice_id = str(result.inserted_id)
    await bills_collection.update_many(
        scoped_query({"_id": {"$in": [ObjectId(raw) for raw in bill_ids]}}, laundry_id),
        {
            "$set": {
                "invoice_id": invoice_id,
                "invoice_no": invoice_no,
                "invoice_payment_status": payment_status,
                "invoiced_at": now,
            }
        },
    )
    await log_audit(
        auth_id,
        "create",
        "invoice",
        invoice_id,
        details={"invoice_no": invoice_no, "bills": len(bill_ids), "total": total_amount},
        laundry_id=laundry_id,
    )
    if owns_key:
        await idempotency.record_created(request, auth_id, "invoice", invoice_id, laundry_id)

    doc["_id"] = result.inserted_id
    return _serialize(doc)


@router.post("/{invoice_id}/cancel", response_model=InvoiceModel)
async def cancel_invoice(
    invoice_id: str,
    current_user: dict = Depends(require_capability("bill:write")),
):
    """Cancel an invoice and release its bills so they can be re-invoiced."""
    laundry_id = resolve_laundry_id(current_user)
    oid = parse_object_id(invoice_id, "Invoice ID")
    doc = await invoices_collection.find_one(scoped_query({"_id": oid}, laundry_id))
    if not doc:
        raise HTTPException(status_code=404, detail="Invoice not found")
    if str(doc.get("status") or "").upper() == "CANCELLED":
        return _serialize(decrypt_dict(doc, INVOICE_SENSITIVE_FIELDS))

    now = datetime.now(timezone.utc)
    await invoices_collection.update_one(
        scoped_query({"_id": oid, "status": {"$ne": "CANCELLED"}}, laundry_id),
        {"$set": {"status": "CANCELLED", "payment_status": "CANCELLED", "updated_at": now}},
    )
    await bills_collection.update_many(
        scoped_query({"invoice_id": invoice_id}, laundry_id),
        {"$unset": {"invoice_id": "", "invoice_no": "", "invoice_payment_status": "", "invoiced_at": ""}},
    )
    await log_audit(
        current_user.get("auth_id", "system"),
        "cancel",
        "invoice",
        invoice_id,
        details={"invoice_no": doc.get("invoice_no")},
        laundry_id=laundry_id,
    )
    updated = await invoices_collection.find_one(scoped_query({"_id": oid}, laundry_id))
    return _serialize(decrypt_dict(updated or doc, INVOICE_SENSITIVE_FIELDS))
