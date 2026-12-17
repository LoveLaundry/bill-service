"""linens client.py.

Split from `linens.py`; shares router(s) from
`linens_common`.
"""
from ..auth_helper import get_current_client
from ..database.main_db import (
    deliveries_collection,
    gatepasses_collection,
    linen_events_collection,
    linens_collection,
)
from ..models import HotelLinenScanAction
from ..scan_policy import assert_scan_action_allowed
from ..services.linen_transition_policy import check_transition, load_transition_policy, violation_mode
from ..tenancy import scoped_query
from .client_portal import _client_query, resolve_hotel_scope
from bson import ObjectId
from bson.errors import InvalidId
from datetime import datetime, timezone
from fastapi import Depends, HTTPException, Query, status
from typing import Optional
from .linens_common import ACTION_STATUS_MAP, CUSTODY_STATUSES, MAX_SEARCH_LENGTH, _hotel_linen_by_code, _hotel_linen_query, _linen_state_filter, _log_audit, _note_change, _search_pattern, _serialize, client_router


async def _scan_reference(collection, reference_id: str, scope: dict, label: str) -> dict:
    """Load an operational document the scanning hotel actually owns.

    The portal's own scope rule (``_client_query``) is reused so a reference
    is accepted exactly when the hotel could see it on its list pages. A
    foreign or unknown id is a 404, an unparseable one a 400, and a cancelled
    document is refused: it no longer describes work in progress.
    """
    try:
        oid = ObjectId(str(reference_id))
    except (InvalidId, TypeError):
        raise HTTPException(status_code=400, detail=f"Invalid {label} ID")
    doc = await collection.find_one({"_id": oid, **await _client_query(scope)})
    if not doc:
        raise HTTPException(status_code=404, detail=f"{label} not found")
    if str(doc.get("status") or "").upper() == "CANCELLED":
        raise HTTPException(status_code=400, detail=f"{label} is cancelled")
    return doc


@client_router.get("/linens")
async def list_hotel_linens(
    search: Optional[str] = Query(None, max_length=MAX_SEARCH_LENGTH),
    status_filter: Optional[str] = Query(None, alias="status"),
    custody_filter: Optional[str] = Query(None, alias="custody"),
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=500),
    scope: dict = Depends(resolve_hotel_scope),
):
    query: dict = {}
    if custody_filter:
        statuses = CUSTODY_STATUSES.get(custody_filter.strip().lower())
        if not statuses:
            raise HTTPException(status_code=400, detail=f"Unknown custody '{custody_filter}'")
        if status_filter:
            wanted = status_filter.strip().upper()
            statuses = [item for item in statuses if item == wanted]
        query["status"] = {"$in": statuses}
    elif status_filter:
        query["status"] = status_filter.strip().upper()
    if search:
        pattern = _search_pattern(search)
        query["$or"] = [
            {"linen_id": {"$regex": pattern, "$options": "i"}},
            {"item_type": {"$regex": pattern, "$options": "i"}},
            {"description": {"$regex": pattern, "$options": "i"}},
        ]

    owned_query = _hotel_linen_query(scope, query)
    total = await linens_collection.count_documents(owned_query)
    cursor = (
        linens_collection.find(owned_query)
        .sort("last_scanned_date", -1)
        .skip(skip)
        .limit(limit)
    )
    items = [_serialize(doc) async for doc in cursor]
    return {"items": items, "total": total}


@client_router.get("/linens/{linen_code}/events")
async def list_hotel_linen_events(
    linen_code: str,
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=200),
    scope: dict = Depends(resolve_hotel_scope),
):
    doc, _ = await _hotel_linen_by_code(linen_code, scope)
    query = scoped_query(
        {"linen_id": doc["linen_id"]},
        scope["laundry_id"],
    )
    total = await linen_events_collection.count_documents(query)
    cursor = (
        linen_events_collection.find(query)
        .sort("timestamp", -1)
        .skip(skip)
        .limit(limit)
    )
    items = [_serialize(event) async for event in cursor]
    return {"items": items, "total": total}


def _handoff_scope_filter(scope: dict) -> dict:
    """Hotel identity filter for linen events.

    Events record the hotel registry id when the scanning session had one.
    Older events (and sessions for accounts not yet linked to a registry
    entity) carry no hotel id, so they stay visible to the same side while a
    known id still excludes every other hotel's events.
    """
    hotel_id = scope.get("hotel_id")
    if hotel_id:
        return {
            "$or": [
                {"hotel_id": hotel_id},
                {"hotel_id": {"$exists": False}},
                {"hotel_id": None},
            ]
        }
    return {"$or": [{"hotel_id": {"$exists": False}}, {"hotel_id": None}]}


def _handoff_item(event: dict) -> dict:
    stamp = event.get("timestamp")
    return {
        "id": str(event.get("_id") or ""),
        "linen_id": event.get("linen_id"),
        "action": event.get("action"),
        "from_status": event.get("from_status"),
        "to_status": event.get("to_status"),
        "timestamp": stamp.isoformat() if hasattr(stamp, "isoformat") else stamp,
        "user": event.get("user"),
        "actor_side": event.get("actor_side"),
        "gate_pass_id": event.get("gate_pass_id"),
        "gate_pass_number": event.get("gate_pass_number"),
        "delivery_id": event.get("delivery_id"),
    }


@client_router.get("/linen-handoffs")
async def list_hotel_linen_handoffs(
    gate_pass_id: Optional[str] = Query(None),
    delivery_id: Optional[str] = Query(None),
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=200),
    scope: dict = Depends(resolve_hotel_scope),
):
    """Linens scanned against one gate pass or delivery, newest first.

    This is the reverse of the reference stored on each scan event: from the
    document the hotel already has open, list the tags that moved with it.
    """
    references = []
    if gate_pass_id:
        references.append({"gate_pass_id": str(gate_pass_id)})
    if delivery_id:
        references.append({"delivery_id": str(delivery_id)})
    if not references:
        raise HTTPException(
            status_code=400,
            detail="gate_pass_id or delivery_id is required",
        )

    query = scoped_query(
        {"$and": [{"$or": references}, _handoff_scope_filter(scope)]},
        scope["laundry_id"],
    )
    total = await linen_events_collection.count_documents(query)
    cursor = (
        linen_events_collection.find(query)
        .sort("timestamp", -1)
        .skip(skip)
        .limit(limit)
    )
    items = [_handoff_item(event) async for event in cursor]
    return {"total": total, "skip": skip, "limit": limit, "items": items}


@client_router.get("/linens/{linen_code}")
async def get_hotel_linen(
    linen_code: str,
    scope: dict = Depends(resolve_hotel_scope),
):
    doc, _ = await _hotel_linen_by_code(linen_code, scope)
    return _serialize(dict(doc))


@client_router.post("/linens/{linen_code}/scan")
async def scan_hotel_linen(
    linen_code: str,
    payload: HotelLinenScanAction,
    current_user: dict = Depends(get_current_client),
):
    scope = resolve_hotel_scope(current_user)
    doc, owner_query = await _hotel_linen_by_code(linen_code, scope)
    action = assert_scan_action_allowed(current_user, payload.action)
    to_status = ACTION_STATUS_MAP.get(action)
    if not to_status:
        raise HTTPException(status_code=400, detail=f"Unknown action: {action}")

    # Optional links to the operational documents behind this batch: the gate
    # pass being sent out, or the delivery being received. Validated before
    # anything is written so a bad reference cannot leave a half-recorded scan.
    gate_pass = None
    delivery = None
    if payload.gate_pass_id:
        gate_pass = await _scan_reference(
            gatepasses_collection, payload.gate_pass_id, scope, "Gate pass"
        )
    if payload.delivery_id:
        delivery = await _scan_reference(
            deliveries_collection, payload.delivery_id, scope, "Delivery"
        )

    policy = await load_transition_policy(
        current_user,
        laundry_id=scope["laundry_id"],
        strict=True,
    )
    from_status = str(doc.get("status") or "IN_STOCK")
    reason = check_transition(policy, from_status, to_status)
    if reason and violation_mode(policy) == "block":
        raise HTTPException(status_code=409, detail=reason)

    now = datetime.now(timezone.utc)
    update_filter = dict(owner_query)
    update_filter.update(_linen_state_filter(doc))
    update_fields = {
        "status": to_status,
        "last_scanned_date": now,
        "updated_at": now,
    }
    # Denormalised summary so the linen itself names the document it last
    # moved against; the event journal below remains the full history.
    if gate_pass:
        update_fields["last_gate_pass_id"] = str(gate_pass["_id"])
    if delivery:
        update_fields["last_delivery_id"] = str(delivery["_id"])
    result = await linens_collection.update_one(
        update_filter,
        {"$set": update_fields},
    )
    if result.matched_count == 0:
        raise HTTPException(
            status_code=409,
            detail="Linen changed during this scan. Refresh its status and try again.",
        )

    actor_id = str(current_user.get("user_id") or current_user.get("auth_id") or "")
    notes = payload.notes
    if reason:
        notes = f"{notes}: {reason}" if notes else reason
    event = {
        "laundry_id": scope["laundry_id"],
        "hotel_id": scope.get("hotel_id"),
        "actor_side": "HOTEL",
        "actor_id": actor_id,
        "linen_id": doc["linen_id"],
        "action": action,
        "from_status": from_status,
        "to_status": to_status,
        "location": None,
        "user": current_user.get("user_name") or actor_id,
        "related_order": None,
        "notes": notes,
        "timestamp": now,
    }
    if gate_pass:
        event["gate_pass_id"] = str(gate_pass["_id"])
        event["gate_pass_number"] = gate_pass.get("gate_pass_number")
    if delivery:
        event["delivery_id"] = str(delivery["_id"])
    await linen_events_collection.insert_one(event)
    await _note_change(scope["laundry_id"], f"client_scan:{action}")

    audit_written = await _log_audit(
        actor_id,
        f"scan:{action}",
        "linen",
        str(doc["_id"]),
        scope["laundry_id"],
        details={
            "actor_side": "HOTEL",
            "hotel_id": scope.get("hotel_id"),
            "linen_id": doc["linen_id"],
            "from_status": from_status,
            "to_status": to_status,
            "notes": payload.notes,
            "gate_pass_id": str(gate_pass["_id"]) if gate_pass else None,
            "delivery_id": str(delivery["_id"]) if delivery else None,
        },
    )
    if not audit_written:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=(
                "Linen status and scan history were saved, but the central audit "
                "log is unavailable. Do not retry this scan."
            ),
        )

    updated = await linens_collection.find_one(owner_query)
    if not updated:
        raise HTTPException(status_code=404, detail="Linen not found")
    serialized = _serialize(updated)
    if reason:
        serialized["transition_warning"] = reason
    return serialized

