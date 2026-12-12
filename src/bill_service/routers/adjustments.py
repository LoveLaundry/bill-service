"""Controlled adjustment workflow.

Users must NEVER rewrite a gate pass's received quantities directly once
movement exists. Instead they create an adjustment request which, only
after a second user approves it, changes the balance. The original event
is preserved in the event journal; the source documents are themselves
never edited in place.
"""
from datetime import datetime, timezone
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from ..auth_helper import require_capability
from ..tenancy import assert_same_laundry, laundry_match, owned_filter, resolve_laundry_id, scoped_query
from ..crypto_helper import decrypt_dict, encrypt_dict, get_search_token
from ..database.main_db import (
    adjustments_collection,
    deliveries_collection,
    gatepasses_collection,
    returns_collection,
)
from ..models import GatePassAdjustmentRequest
from ..router_utils import parse_object_id, log_audit
from ..services import balance_engine as be
from ..services import idempotency
from ..services.bill_sync import sync_bills_to_gate_pass
from ..services.transaction_events import (
    build_item_delta,
    record_event,
    EVENT_ADJUSTMENT_APPROVED,
    EVENT_ADJUSTMENT_REJECTED,
    EVENT_ADJUSTMENT_REQUESTED,
)

router = APIRouter(prefix="/adjustments", tags=["adjustments"])

SENSITIVE_FIELDS = ["client_name", "items", "notes"]


async def _get_open_gp(gate_pass_id: str, laundry_id: str | None = None):
    """Fetch and decrypt a non-cancelled gate pass."""
    oid = parse_object_id(gate_pass_id, "gate pass ID")
    gp_doc = await gatepasses_collection.find_one({"_id": oid})
    if laundry_id:
        assert_same_laundry(gp_doc, laundry_id, "Gate pass")
    if not gp_doc:
        raise HTTPException(status_code=404, detail="Gate pass not found")
    if gp_doc.get("status") == "CANCELLED":
        raise HTTPException(
            status_code=409, detail="Cannot adjust a cancelled gate pass."
        )
    return oid, decrypt_dict(gp_doc, SENSITIVE_FIELDS)


async def create_adjustment_request(
    payload: GatePassAdjustmentRequest,
    current_user: dict,
) -> dict:
    """Create an adjustment request. Does NOT change any quantity."""
    laundry_id = resolve_laundry_id(current_user)
    gp_oid, decrypted = await _get_open_gp(payload.gate_pass_id, laundry_id)

    original_qty = None
    for it in decrypted.get("items", []):
        if (
            it.get("item_name") == payload.item_name
            and (it.get("specification") or "") == (payload.specification or "")
        ):
            original_qty = float(it.get("received_qty", 0) or 0)
            break
    if original_qty is None:
        raise HTTPException(
            status_code=404,
            detail=f"Item '{payload.item_name}' not found on the gate pass.",
        )

    now = datetime.now(timezone.utc)
    adj_doc = {
        "laundry_id": laundry_id,
        "gate_pass_id": str(gp_oid),
        "item_name": payload.item_name,
        "specification": payload.specification or "",
        "original_qty": original_qty,
        "corrected_qty": payload.corrected_qty,
        "reason": payload.reason,
        "client_name_search": get_search_token(decrypted.get("client_name")),
        "status": "REQUESTED",
        "requested_by": current_user.get("user_name", ""),
        "requested_by_id": current_user.get("auth_id", ""),
        "created_at": now,
        "updated_at": now,
    }
    result = await adjustments_collection.insert_one(adj_doc)
    adj_doc["id"] = str(result.inserted_id)

    await record_event(
        entity_type="adjustment",
        entity_id=adj_doc["id"],
        event_type=EVENT_ADJUSTMENT_REQUESTED,
        gate_pass_id=str(gp_oid),
        user_id=current_user.get("auth_id", "system"),
        user_name=current_user.get("user_name"),
        reason=payload.reason,
        item_deltas=[
            build_item_delta(payload.item_name, payload.specification, original_qty, payload.corrected_qty)
        ],
        meta={"status": "REQUESTED"},
        laundry_id=laundry_id,
    )

    await log_audit(
        current_user.get("auth_id", "system"),
        "ADJUSTMENT_REQUESTED",
        "adjustment",
        adj_doc["id"],
        {
            "gate_pass_id": str(gp_oid),
            "item_name": payload.item_name,
            "specification": payload.specification or "",
            "original_qty": original_qty,
            "corrected_qty": payload.corrected_qty,
            "reason": payload.reason,
        },
        laundry_id=laundry_id,
    )
    return adj_doc


@router.post("")
async def create_adjustment_route(
    payload: GatePassAdjustmentRequest,
    current_user: dict = Depends(require_capability("gatepass:write")),
    request: Request = None,
):
    """POST /adjustments — stage an adjustment request (no quantity change)."""
    laundry_id = resolve_laundry_id(current_user)
    auth_id = current_user.get("auth_id", "system")

    owns_key, replay = await idempotency.begin(
        request, auth_id, laundry_id, "adjustment", adjustments_collection
    )
    if replay is not None:
        out = dict(replay)
        out["id"] = str(out.pop("_id"))
        return out

    try:
        adj = await create_adjustment_request(payload, current_user)
    except Exception:
        if owns_key:
            await idempotency.clear(request, auth_id, laundry_id, "adjustment")
        raise
    if owns_key:
        await idempotency.record_created(
            request, auth_id, "adjustment", adj["id"], laundry_id
        )
    return adj


@router.get("")
async def list_adjustments(
    gate_pass_id: Optional[str] = Query(None),
    status: Optional[str] = Query(None),
    current_user: dict = Depends(require_capability("gatepass:read")),
):
    query: dict = {}
    if gate_pass_id:
        query["gate_pass_id"] = gate_pass_id
    if status:
        query["status"] = status
    cursor = adjustments_collection.find(
        scoped_query(query, resolve_laundry_id(current_user))
    ).sort("created_at", -1)
    out = []
    async for doc in cursor:
        doc["id"] = str(doc["_id"])
        del doc["_id"]
        out.append(doc)
    return out


async def _get_adjustment(adj_id: str, laundry_id: str | None = None):
    oid = parse_object_id(adj_id, "adjustment ID")
    doc = await adjustments_collection.find_one({"_id": oid})
    if laundry_id:
        assert_same_laundry(doc, laundry_id, "Adjustment")
    if not doc:
        raise HTTPException(status_code=404, detail="Adjustment not found")
    return oid, doc


@router.post("/{adjustment_id}/approve")
async def approve_adjustment(
    adjustment_id: str,
    current_user: dict = Depends(require_capability("gatepass:write")),
):
    """Approve and apply an adjustment. Must be a different user than the requester."""
    laundry_id = resolve_laundry_id(current_user)
    oid, adj_doc = await _get_adjustment(adjustment_id, laundry_id)

    if adj_doc.get("status") != "REQUESTED":
        raise HTTPException(
            status_code=409,
            detail=f"Adjustment is already {adj_doc.get('status')}.",
        )
    requester_id = str(adj_doc.get("requested_by_id") or "").strip()
    approver_id = str(current_user.get("auth_id") or "").strip()
    if requester_id and approver_id and requester_id == approver_id:
        raise HTTPException(
            status_code=400,
            detail="Adjustments must be approved by a different user than the requester.",
        )

    gp_oid, gp_dec = await _get_open_gp(adj_doc["gate_pass_id"], laundry_id)
    updated_items, original_qty = be.apply_received_correction(
        gp_dec.get("items", []),
        adj_doc["item_name"],
        adj_doc.get("specification"),
        int(adj_doc.get("corrected_qty", 0) or 0),
    )
    if updated_items is None:
        raise HTTPException(
            status_code=409,
            detail="Item no longer exists on the gate pass — request is stale.",
        )

    now = datetime.now(timezone.utc)
    history = gp_dec.get("adjustments", []) or []
    history.append(
        {
            "adjustment_id": str(oid),
            "item_name": adj_doc["item_name"],
            "specification": adj_doc.get("specification") or "",
            "original_value": original_qty,
            "corrected_value": int(adj_doc.get("corrected_qty", 0) or 0),
            "reason": adj_doc.get("reason"),
            "requested_by": adj_doc.get("requested_by", ""),
            "approved_by": current_user.get("user_name", ""),
            "timestamp": now,
        }
    )

    new_gp = dict(gp_dec)
    new_gp["items"] = updated_items
    new_gp["adjustments"] = history
    new_gp["updated_at"] = now

    # Re-derive gate pass status from the corrected quantities INCLUDING all
    # real movements — ignoring recorded deliveries/returns downgraded a fully
    # delivered pass (e.g. 50 received, 50 delivered, corrected to 47) to
    # PARTIALLY_DELIVERED/RECEIVED. A correction must never be able to make a
    # pass look less delivered than it really is.
    from ..services import operations_context as ctx

    deliveries, returns = await ctx.load_movements([str(gp_oid)])
    new_gp["status"] = be.recompute_status_with_movements(
        updated_items,
        deliveries,
        returns,
        new_gp.get("status", "RECEIVED"),
        gate_pass_id=str(gp_oid),
    )

    claim = await adjustments_collection.update_one(
        {"_id": oid, "status": "REQUESTED", **laundry_match(laundry_id)},
        {"$set": {"status": "APPROVING", "updated_at": now}},
    )
    if claim.matched_count != 1:
        raise HTTPException(
            status_code=409,
            detail="Adjustment is no longer awaiting approval.",
        )

    encrypted_gp = encrypt_dict(new_gp, SENSITIVE_FIELDS)
    gp_version_filter = {"_id": gp_oid, **laundry_match(laundry_id)}
    if "updated_at" in gp_dec:
        gp_version_filter["updated_at"] = gp_dec["updated_at"]
    else:
        gp_version_filter["updated_at"] = {"$exists": False}
    write_result = await gatepasses_collection.replace_one(
        gp_version_filter, encrypted_gp
    )
    if write_result.matched_count != 1:
        await adjustments_collection.update_one(
            {"_id": oid, "status": "APPROVING", **laundry_match(laundry_id)},
            {
                "$set": {
                    "status": "REQUESTED",
                    "updated_at": datetime.now(timezone.utc),
                }
            },
        )
        raise HTTPException(
            status_code=409,
            detail="Gate pass changed during approval. Review and retry the request.",
        )

    # Automatic propagation: any linked, still-editable bill is re-clamped to
    # the corrected received quantities; paid bills are flagged, never rewritten.
    try:
        await sync_bills_to_gate_pass(
            str(gp_oid),
            updated_items,
            user_id=current_user.get("auth_id", "system"),
            user_name=current_user.get("user_name"),
            reason=adj_doc.get("reason"),
            laundry_id=laundry_id,
        )
    except Exception:
        import logging
        logging.getLogger("bill_service").exception(
            "bill_sync failed after adjustment approval %s", oid
        )

    await adjustments_collection.update_one(
        {"_id": oid, "status": "APPROVING", **laundry_match(laundry_id)},
        {
            "$set": {
                "status": "APPROVED",
                "approved_by": current_user.get("user_name", ""),
                "approved_by_id": current_user.get("auth_id", ""),
                "approved_at": now,
                "updated_at": now,
            }
        },
    )

    await record_event(
        entity_type="adjustment",
        entity_id=str(oid),
        event_type=EVENT_ADJUSTMENT_APPROVED,
        laundry_id=laundry_id,
        gate_pass_id=str(gp_oid),
        user_id=current_user.get("auth_id", "system"),
        user_name=current_user.get("user_name"),
        reason=adj_doc.get("reason"),
        item_deltas=[
            build_item_delta(
                adj_doc["item_name"],
                adj_doc.get("specification"),
                original_qty,
                int(adj_doc.get("corrected_qty", 0) or 0),
            )
        ],
        meta={"approved_by": current_user.get("user_name", "")},
    )

    await log_audit(
        current_user.get("auth_id", "system"),
        "ADJUSTMENT_APPROVED",
        "adjustment",
        str(oid),
        {
            "gate_pass_id": str(gp_oid),
            "item_name": adj_doc["item_name"],
            "specification": adj_doc.get("specification") or "",
            "original_qty": original_qty,
            "corrected_qty": adj_doc.get("corrected_qty"),
            "reason": adj_doc.get("reason"),
            "approved_by": current_user.get("user_name", ""),
        },
        laundry_id=laundry_id,
    )

    return {"id": str(oid), "status": "APPROVED", "gate_pass_id": str(gp_oid)}


@router.post("/{adjustment_id}/reject")
async def reject_adjustment(
    adjustment_id: str,
    current_user: dict = Depends(require_capability("gatepass:write")),
):
    laundry_id = resolve_laundry_id(current_user)
    oid, adj_doc = await _get_adjustment(adjustment_id, laundry_id)
    if adj_doc.get("status") != "REQUESTED":
        raise HTTPException(
            status_code=409,
            detail=f"Adjustment is already {adj_doc.get('status')}.",
        )
    now = datetime.now(timezone.utc)
    result = await adjustments_collection.update_one(
        {"_id": oid, "status": "REQUESTED", **laundry_match(laundry_id)},
        {
            "$set": {
                "status": "REJECTED",
                "rejected_by": current_user.get("user_name", ""),
                "rejected_at": now,
                "updated_at": now,
            }
        },
    )
    if result.matched_count != 1:
        raise HTTPException(
            status_code=409,
            detail="Adjustment is no longer awaiting a decision.",
        )
    await record_event(
        entity_type="adjustment",
        entity_id=str(oid),
        event_type=EVENT_ADJUSTMENT_REJECTED,
        laundry_id=laundry_id,
        gate_pass_id=adj_doc.get("gate_pass_id"),
        user_id=current_user.get("auth_id", "system"),
        user_name=current_user.get("user_name"),
        reason=adj_doc.get("reason"),
        meta={"rejected_by": current_user.get("user_name", "")},
    )

    await log_audit(
        current_user.get("auth_id", "system"),
        "ADJUSTMENT_REJECTED",
        "adjustment",
        str(oid),
        {
            "gate_pass_id": adj_doc.get("gate_pass_id"),
            "item_name": adj_doc.get("item_name"),
            "specification": adj_doc.get("specification") or "",
            "reason": adj_doc.get("reason"),
            "rejected_by": current_user.get("user_name", ""),
        },
        laundry_id=laundry_id,
    )
    return {"id": str(oid), "status": "REJECTED", "gate_pass_id": adj_doc.get("gate_pass_id")}