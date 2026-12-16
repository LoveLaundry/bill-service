"""bills payments.py.

Split from `bills.py`; shares router(s) from
`bills_common`.
"""
from ..app_time import day_query, day_query_end, wall_clock
from ..auth_helper import require_capability
from ..crypto_helper import encrypt_dict, get_search_token
from ..database.main_db import bills_collection, payments_collection
from ..models import PaymentCreate, PaymentModel
from ..money import money, sub as money_sub
from ..repositories.main_repository import bump_version, enqueue_sync
from ..services import idempotency
from ..services.verification_service import attach_verification_to
from ..tenancy import assert_same_laundry, resolve_laundry_id, scoped_query
from bson import ObjectId
from datetime import datetime, timezone
from fastapi import Depends, HTTPException, Query, Request, status
from typing import List, Optional
from .bills_common import PAYMENT_SENSITIVE_FIELDS, PaymentReverse, _owned_bill, _reserve_bill_payment, _rollback_bill_payment, _serialize, _serialize_payment, log_audit, router
import logging
logger = logging.getLogger(__name__)


@router.get("/payments", response_model=list)
async def list_all_payments(
    client_name: Optional[str] = Query(None),
    date_from: Optional[datetime] = Query(None),
    date_to: Optional[datetime] = Query(None),
    skip: int = Query(0, ge=0),
    limit: int = Query(500, ge=1, le=5000),
    current_user: dict = Depends(require_capability("payment:read")),
):
    """All payment receipts in scope, newest first.

    One request replaces N per-bill ``/{bill_id}/payments`` calls for
    ledger-style screens. Defined before ``/{bill_id}`` so the static path
    is never swallowed by the wildcard.
    """
    query: dict = {}
    if client_name:
        query["client_name_search"] = get_search_token(client_name)
    if date_from or date_to:
        date_filter: dict = {}
        if date_from:
            date_filter["$gte"] = day_query(date_from)
        if date_to:
            date_filter["$lte"] = day_query_end(date_to)
        query["payment_date"] = date_filter

    cursor = payments_collection.find(
        scoped_query(query, resolve_laundry_id(current_user))
    ).sort("payment_date", -1).skip(skip).limit(limit)
    results = []
    async for doc in cursor:
        try:
            serialized = _serialize_payment(doc)
            results.append(await attach_verification_to("payment", doc["_id"], serialized))
        except HTTPException:
            logger.debug("non-fatal error suppressed", exc_info=True)
    return results


@router.post(
    "/{bill_id}/payments",
    response_model=PaymentModel,
    status_code=status.HTTP_201_CREATED,
)
async def create_payment(
    bill_id: str,
    payload: PaymentCreate,
    current_user: dict = Depends(require_capability("payment:write")),
    request: Request = None,
):
    auth_id = current_user.get("auth_id", "system")
    laundry_id, oid, _verified_bill = await _owned_bill(bill_id, current_user)

    # Idempotent create: retried payment posts reuse the previous payment.
    existing_created = await idempotency.find_previous(
        request, auth_id, laundry_id, "payment", payments_collection
    )
    if existing_created:
        return _serialize_payment(existing_created)

    now = datetime.now(timezone.utc)
    dec_bill, _ = await _reserve_bill_payment(oid, payload.amount, now)
    assert_same_laundry(dec_bill, laundry_id, "Bill")
    payment_doc = {
        "laundry_id": laundry_id,
        "bill_id": bill_id,
        "client_name": dec_bill["client_name"],
        "client_name_search": get_search_token(dec_bill["client_name"]),
        "amount": payload.amount,
        "payment_method": payload.payment_method,
        "payment_date": wall_clock(payload.payment_date),
        "reference": payload.reference,
        "notes": payload.notes,
        "created_at": now,
    }

    # Without replica-set transactions the two collections cannot commit
    # together. Reserve the balance first, then compensate the bill if the
    # payment insert fails. Confirm the pre-generated id after an insert error
    # because a lost acknowledgement may still mean MongoDB committed it.
    payment_id = ObjectId()
    try:
        encrypted_pay = encrypt_dict(payment_doc, PAYMENT_SENSITIVE_FIELDS)
        encrypted_pay["_id"] = payment_id
        await payments_collection.insert_one(encrypted_pay)
    except Exception as insert_error:
        try:
            created_pay = await payments_collection.find_one({"_id": payment_id})
        except Exception:
            logger.exception(
                "Could not determine whether payment %s was persisted",
                payment_id,
            )
            raise HTTPException(
                status_code=500,
                detail="Payment persistence could not be confirmed; manual reconciliation is required.",
            ) from insert_error

        if created_pay is None:
            try:
                await _rollback_bill_payment(
                    oid, payload.amount, dec_bill.get("payment_status", "PENDING")
                )
            except Exception as rollback_error:
                logger.exception(
                    "Payment insert failed and bill %s compensation failed",
                    bill_id,
                )
                raise HTTPException(
                    status_code=500,
                    detail="Payment could not be saved and the bill balance could not be restored; manual reconciliation is required.",
                ) from rollback_error

            raise HTTPException(
                status_code=500,
                detail="Payment could not be saved; the bill balance was restored.",
            ) from insert_error

    payment_version = await bump_version("payment", payment_id)
    await enqueue_sync("payment", payment_id, payment_version)

    created_pay = await payments_collection.find_one({"_id": payment_id})
    serialized_pay = _serialize_payment(created_pay)

    # The bill changed too -> enqueue its replication as well
    bill_new_version = await bump_version("bill", oid)
    await enqueue_sync("bill", oid, bill_new_version)

    serialized_pay = await attach_verification_to("payment", payment_id, serialized_pay)

    await log_audit(
        current_user.get("auth_id", "system"),
        "PAYMENT_CREATE",
        "payment",
        serialized_pay["id"],
        laundry_id=laundry_id,
    )
    await idempotency.record_created(
        request, auth_id, "payment", serialized_pay["id"], laundry_id
    )
    # Keep the grouping invoice's paid state in step with its bills.
    invoice_id = dec_bill.get("invoice_id")
    if invoice_id:
        try:
            from .invoices import refresh_invoice_totals

            await refresh_invoice_totals(str(invoice_id))
        except Exception:
            logger.warning("Could not refresh invoice %s after payment", invoice_id, exc_info=True)
    return serialized_pay


@router.get("/{bill_id}/payments", response_model=List[PaymentModel])
async def list_payments_for_bill(
    bill_id: str,
    current_user: dict = Depends(require_capability("payment:read")),
):
    laundry_id, _, _ = await _owned_bill(bill_id, current_user)
    cursor = payments_collection.find(
        scoped_query({"bill_id": bill_id}, laundry_id)
    ).sort("payment_date", -1)
    results = []
    async for doc in cursor:
        try:
            serialized = _serialize_payment(doc)
            results.append(await attach_verification_to("payment", doc["_id"], serialized))
        except HTTPException:
            logger.debug("non-fatal error suppressed", exc_info=True)
    return results


@router.post("/payments/{payment_id}/reverse", response_model=dict)
async def reverse_payment(
    payment_id: str,
    payload: PaymentReverse,
    current_user: dict = Depends(require_capability("payment:write")),
):
    """Undo a payment and restore the bill's balance.

    Order matters: the payment row is claimed first with a conditional update,
    so two simultaneous reversals cannot both subtract the amount. The bill is
    only unwound after that claim succeeds, and the claim is released again if
    the bill update fails — otherwise a crash midway would leave money removed
    from the balance with nothing recording why.
    """
    try:
        pid = ObjectId(payment_id)
    except Exception:
        raise HTTPException(status_code=404, detail="Payment not found")

    stored = await payments_collection.find_one({"_id": pid})
    if not stored:
        raise HTTPException(status_code=404, detail="Payment not found")

    payment = _serialize_payment(stored)
    laundry_id, oid, bill = await _owned_bill(str(payment["bill_id"]), current_user)
    assert_same_laundry(payment, laundry_id, "Payment")

    if payment.get("reversed_at"):
        raise HTTPException(status_code=409, detail="This payment has already been reversed")
    if str(bill.get("status") or "").upper() in {"CANCELLED", "VOID"}:
        raise HTTPException(
            status_code=409,
            detail="A cancelled bill cannot have its payments reversed",
        )

    now = datetime.now(timezone.utc)
    claim = await payments_collection.update_one(
        {"_id": pid, "reversed_at": {"$exists": False}},
        {
            "$set": {
                "reversed_at": now,
                "reversed_by": current_user.get("auth_id", "system"),
                "reversal_reason": payload.reason,
            }
        },
    )
    if claim.modified_count == 0:
        raise HTTPException(status_code=409, detail="This payment has already been reversed")

    amount = money(payment["amount"])
    try:
        restored = None
        for _ in range(20):
            current = await bills_collection.find_one({"_id": oid})
            if not current:
                raise RuntimeError("Bill disappeared while reversing a payment")

            bill_now = _serialize(current)
            paid = money(bill_now.get("paid_amount") or 0)
            new_paid = max(0.0, money_sub(paid, amount))
            total = money(bill_now["grand_total"])
            outstanding = money_sub(total, new_paid)
            if outstanding < 0.01:
                outstanding = 0.0
            if outstanding == 0.0:
                status = "PAID"
            elif new_paid > 0:
                status = "PARTIALLY_PAID"
            else:
                status = "PENDING"

            # Conditional on the balance that was read: a concurrent payment
            # must not be overwritten by this reversal.
            written = await bills_collection.update_one(
                {"_id": oid, "paid_amount": bill_now.get("paid_amount")},
                {
                    "$set": {
                        "paid_amount": new_paid,
                        "outstanding_amount": outstanding,
                        "payment_status": status,
                    }
                },
            )
            if written.modified_count:
                restored = {
                    "paid_amount": new_paid,
                    "outstanding_amount": outstanding,
                    "payment_status": status,
                }
                break
    except Exception:
        await payments_collection.update_one(
            {"_id": pid},
            {"$unset": {"reversed_at": "", "reversed_by": "", "reversal_reason": ""}},
        )
        raise

    if restored is None:
        await payments_collection.update_one(
            {"_id": pid},
            {"$unset": {"reversed_at": "", "reversed_by": "", "reversal_reason": ""}},
        )
        raise HTTPException(
            status_code=409,
            detail="The bill changed while reversing; nothing was altered. Try again.",
        )

    invoice_id = bill.get("invoice_id")
    if invoice_id:
        try:
            from .invoices import refresh_invoice_totals

            await refresh_invoice_totals(str(invoice_id))
        except Exception:
            logger.warning("Could not refresh invoice %s after reversal", invoice_id, exc_info=True)

    return {
        "reversed": True,
        "amount": amount,
        "payment_id": str(pid),
        "bill": restored,
    }

