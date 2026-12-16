"""Disputes a hotel raised against a bill or an invoice.

The hotel portal creates them (`/client-portal/...`); this router is the
laundry's side: read the queue and move each dispute through review.
"""
from datetime import datetime, timezone
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from ..auth_helper import require_capability
from ..crypto_helper import get_search_token
from bson import ObjectId

from ..database.main_db import bills_collection, invoice_disputes_collection, invoices_collection
from ..router_utils import log_audit, parse_object_id
from ..tenancy import resolve_laundry_id, scoped_query

router = APIRouter(prefix="/disputes", tags=["Disputes"])

RESOLVE_STATUSES = {"UNDER_REVIEW", "RESOLVED", "REJECTED"}


class DisputeResolve(BaseModel):
    status: str
    resolution_note: Optional[str] = Field(None, max_length=4000)


def _serialize(doc: dict) -> dict:
    amount = doc.get("amount")
    return {
        "id": str(doc.get("_id") or ""),
        "bill_id": doc.get("bill_id"),
        "manual_bill_number": doc.get("manual_bill_number"),
        "invoice_id": doc.get("invoice_id"),
        "invoice_no": doc.get("invoice_no"),
        "client_name": doc.get("client_name"),
        "reason": doc.get("reason"),
        "details": doc.get("details"),
        "amount": float(amount) if amount is not None else None,
        "status": doc.get("status"),
        "resolution_note": doc.get("resolution_note"),
        "created_at": doc.get("created_at"),
        "updated_at": doc.get("updated_at"),
    }


@router.get("")
async def list_disputes(
    status: Optional[str] = Query(None),
    client_name: Optional[str] = Query(None),
    q: Optional[str] = Query(None, max_length=120),
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=200),
    current_user: dict = Depends(require_capability("bill:read")),
):
    laundry_id = resolve_laundry_id(current_user)
    query = scoped_query({}, laundry_id)
    if status:
        query = {**query, "status": status.strip().upper()}
    if client_name:
        query = {**query, "client_name_search": get_search_token(client_name.strip())}
    if q:
        query = {**query, "reason": {"$regex": q.strip(), "$options": "i"}}

    total = await invoice_disputes_collection.count_documents(query)
    items = []
    cursor = (
        invoice_disputes_collection.find(query)
        .sort("created_at", -1)
        .skip(skip)
        .limit(limit)
    )
    async for doc in cursor:
        items.append(_serialize(doc))
    return {"total": total, "skip": skip, "limit": limit, "items": items}


@router.get("/{dispute_id}")
async def get_dispute(
    dispute_id: str,
    current_user: dict = Depends(require_capability("bill:read")),
):
    laundry_id = resolve_laundry_id(current_user)
    oid = parse_object_id(dispute_id, "Dispute ID")
    doc = await invoice_disputes_collection.find_one(scoped_query({"_id": oid}, laundry_id))
    if not doc:
        raise HTTPException(status_code=404, detail="Dispute not found")
    return _serialize(doc)


@router.post("/{dispute_id}/resolve")
async def resolve_dispute(
    dispute_id: str,
    payload: DisputeResolve,
    current_user: dict = Depends(require_capability("bill:write")),
):
    """Move a dispute to review, resolved or rejected, with an optional note."""
    laundry_id = resolve_laundry_id(current_user)
    oid = parse_object_id(dispute_id, "Dispute ID")
    status_value = payload.status.strip().upper()
    if status_value not in RESOLVE_STATUSES:
        raise HTTPException(
            status_code=400,
            detail=f"Status must be one of {', '.join(sorted(RESOLVE_STATUSES))}",
        )

    now = datetime.now(timezone.utc)
    result = await invoice_disputes_collection.update_one(
        scoped_query({"_id": oid}, laundry_id),
        {
            "$set": {
                "status": status_value,
                "resolution_note": payload.resolution_note,
                "updated_at": now,
            }
        },
    )
    if result.matched_count == 0:
        raise HTTPException(status_code=404, detail="Dispute not found")

    doc = await invoice_disputes_collection.find_one({"_id": oid})
    bill_id = str((doc or {}).get("bill_id") or "")
    if bill_id and status_value not in {"OPEN", "UNDER_REVIEW"}:
        still_open_bill = await invoice_disputes_collection.find_one(
            {
                "bill_id": bill_id,
                "status": {"$in": ["OPEN", "UNDER_REVIEW"]},
                "_id": {"$ne": oid},
            }
        )
        if not still_open_bill:
            try:
                await bills_collection.update_one(
                    {"_id": ObjectId(bill_id)}, {"$set": {"has_open_dispute": False}}
                )
            except Exception:
                pass
    invoice_id = str((doc or {}).get("invoice_id") or "")
    if invoice_id and status_value not in {"OPEN", "UNDER_REVIEW"}:
        still_open = await invoice_disputes_collection.find_one(
            {
                "invoice_id": invoice_id,
                "status": {"$in": ["OPEN", "UNDER_REVIEW"]},
                "_id": {"$ne": oid},
            }
        )
        if not still_open:
            try:
                await invoices_collection.update_one(
                    {"_id": ObjectId(invoice_id)}, {"$set": {"has_open_dispute": False}}
                )
            except Exception:
                pass
    await log_audit(
        current_user.get("auth_id", "system"),
        "DISPUTE_RESOLVE",
        "dispute",
        dispute_id,
        details={"status": status_value},
        laundry_id=laundry_id,
    )
    return _serialize(doc or {})
