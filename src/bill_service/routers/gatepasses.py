import logging
from datetime import datetime, timezone
from uuid import uuid4
from typing import List, Optional
from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from bson import ObjectId
from bson.errors import InvalidId

from ..auth_helper import require_capability
from ..tenancy import assert_same_laundry, owned_filter, resolve_laundry_id, scoped_query
from ..crypto_helper import decrypt_dict, encrypt_dict, get_search_token
from ..database.main_db import (
    deliveries_collection,
    gatepasses_collection,
    returns_collection,
)
from ..repositories.main_repository import bump_version, enqueue_sync
from ..services import idempotency
from ..services import quotation_links
from ..services.gate_pass_records import create_gate_pass_record
from ..services.hotel_code import format_bill_number, prefix_bill_number
from ..services.manual_references import reserve_references
from ..services.monthly_sync import sync_gate_pass_to_monthly, update_monthly_day_references
from ..services.bill_sync import sync_bills_to_gate_pass
from ..services.transaction_events import (
    build_item_delta,
    record_event,
    EVENT_CATCH_UP_DELIVERY,
    EVENT_LEGACY_FLAG,
    EVENT_RECEIVING_DATE_CHANGED,
    EVENT_RECEIVING_EDITED,
    EVENT_STATUS_CHANGED,
)
from ..services.verification_service import attach_verification_to
from ..models import (
    GatePassAdjustment,
    GatePassAdjustmentRequest,
    GatePassCatchUpDelivery,
    GatePassCreate,
    GatePassDateUpdate,
    GatePassMarkDelivered,
    GatePassModel,
    GatePassUpdate,
)
from ..app_time import day_query, day_query_end, wall_clock
from .adjustments import create_adjustment_request

router = APIRouter(prefix="/gatepasses", tags=["gatepasses"])

SENSITIVE_FIELDS = ["client_name", "items", "notes"]

logger = logging.getLogger(__name__)
UPDATE_GATE_PASS_ERROR_DETAIL = "Failed to update gate pass. Please try again later."


def _serialize(doc: dict) -> dict:
    try:
        decrypted = decrypt_dict(doc, SENSITIVE_FIELDS)
    except Exception as e:
        raise HTTPException(
            status_code=500, detail=f"Failed to decrypt document: {str(e)}"
        )

    decrypted["id"] = str(decrypted["_id"])
    del decrypted["_id"]
    if not isinstance(decrypted.get("items"), list):
        decrypted["items"] = []
    return decrypted


async def _owned_gate_pass(gate_pass_id: str, current_user: dict):
    """Fetch a gate pass iff it belongs to the caller's laundry.

    Returns (laundry_id, oid, raw_doc). Unknown ids and other laundries'
    passes both surface as 404 so identifiers cannot be probed.
    """
    laundry_id = resolve_laundry_id(current_user)
    oid = _parse_object_id(gate_pass_id)
    doc = await gatepasses_collection.find_one({"_id": oid})
    assert_same_laundry(doc, laundry_id, "Gate Pass")
    return laundry_id, oid, doc


def _parse_object_id(gate_pass_id: str) -> ObjectId:
    try:
        return ObjectId(gate_pass_id)
    except InvalidId:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid gate pass ID"
        )


async def log_audit(
    user_id: str,
    action: str,
    entity: str,
    entity_id: str,
    laundry_id: str | None = None,
):
    # One writer, one schema — see router_utils.log_audit.
    from ..router_utils import log_audit as canonical_log_audit
    return await canonical_log_audit(user_id, action, entity, entity_id, None, None, laundry_id)


@router.post(
    "", response_model=GatePassModel, status_code=status.HTTP_201_CREATED
)
async def create_gate_pass(
    payload: GatePassCreate,
    current_user: dict = Depends(require_capability("gatepass:write")),
    request: Request = None,
):
    if payload.shop_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Shop identity is assigned by the shop order workflow",
        )

    auth_id = current_user.get("auth_id", "system")
    laundry_id = resolve_laundry_id(current_user)

    # Idempotent create: a retry with the same X-Idempotency-Key returns the
    # previously created gate pass instead of duplicating it.
    existing_created = await idempotency.find_previous(
        request, auth_id, laundry_id, "gatepass", gatepasses_collection
    )
    if existing_created:
        return _serialize(existing_created)

    # ── Bill number: store with hotel-code prefix so the same number can
    # coexist across different hotels (uniqueness is per-hotel).
    if payload.manual_bill_number:
        payload = payload.model_copy(
            update={
                "manual_bill_number": prefix_bill_number(
                    payload.client_name, payload.manual_bill_number
                )
            }
        )

    # Check if uniqueness constraint violates
    existing = await gatepasses_collection.find_one(
        {"gate_pass_number": payload.gate_pass_number}
    )
    if existing:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Gate Pass number already exists",
        )
    try:
        await reserve_references(
            f"gatepass:{uuid4().hex}",
            {"gate_pass_number": payload.gate_pass_number},
            client_name=payload.client_name,
            laundry_id=laundry_id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    # Shared builder keeps the full journal/sync/verify chain identical for the
    # normal (RECEIVED) and monthly DRAFT paths.
    try:
        serialized = await create_gate_pass_record(
            payload,
            current_user,
            status=payload.status,
            origin=payload.origin,
            laundry_id=laundry_id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))

    await log_audit(
        current_user.get("auth_id", "system"),
        "RECEIVING_CREATE",
        "gatepass",
        serialized["id"],
        laundry_id=laundry_id,
    )
    await idempotency.record_created(
        request, auth_id, "gatepass", serialized["id"], laundry_id
    )

    # ── Back-sync to monthly operations (manual gate passes only).
    # Monthly-generated passes already carry origin.kind=="monthly" and are
    # skipped inside sync_gate_pass_to_monthly; this is a no-op for them.
    try:
        await sync_gate_pass_to_monthly(serialized, actor_id=auth_id)
    except Exception:  # pragma: no cover
        # Never block the gate pass creation because of a sync error.
        import logging
        logging.getLogger(__name__).exception(
            "sync_gate_pass_to_monthly failed for gate pass %s", serialized.get("id")
        )

    return serialized


@router.get("", response_model=List[GatePassModel])
async def list_gate_passes(
    client_name: Optional[str] = Query(None),
    status_filter: Optional[str] = Query(None, alias="status"),
    date_from: Optional[datetime] = Query(None),
    date_to: Optional[datetime] = Query(None),
    skip: int = Query(0, ge=0),
    limit: int = Query(5000, ge=1, le=5000),
    current_user: dict = Depends(require_capability("gatepass:read")),
    hotel_id: Optional[str] = None,
):
    query = {}

    if hotel_id:
        # A platform-linked quotation is the canonical hotel identity. Stamped
        # ids and the legacy client name remain readable as fallbacks.
        match = await quotation_links.hotel_match(
            hotel_id, resolve_laundry_id(current_user), client_name
        )
        query = {"$and": [query, match]} if query else match
    elif client_name:
        # Search using HMAC token
        query["client_name_search"] = get_search_token(client_name)

    if status_filter:
        query["status"] = status_filter

    if date_from or date_to:
        date_query = {}
        if date_from:
            date_query["$gte"] = day_query(date_from)
        if date_to:
            date_query["$lte"] = day_query_end(date_to)
        query["receiving_date"] = date_query

    cursor = gatepasses_collection.find(scoped_query(query, resolve_laundry_id(current_user))).sort("receiving_date", -1).skip(skip).limit(limit)
    results = []
    async for doc in cursor:
        try:
            serialized = _serialize(doc)
            results.append(await attach_verification_to("gatepass", doc["_id"], serialized))
        except HTTPException:
            logger.debug("skipping undecryptable gatepass document", exc_info=True)
    return results


@router.get("/{gate_pass_id}", response_model=GatePassModel)
async def get_gate_pass(
    gate_pass_id: str,
    current_user: dict = Depends(require_capability("gatepass:read")),
):
    laundry_id, oid, doc = await _owned_gate_pass(gate_pass_id, current_user)
    serialized = _serialize(doc)
    return await attach_verification_to("gatepass", oid, serialized)


@router.get("/{gate_pass_id}/balance")
async def get_gate_pass_balance(
    gate_pass_id: str,
    current_user: dict = Depends(require_capability("gatepass:read")),
):
    """Canonical per-gate-pass balance computed by the balance engine.

    Every screen that renders pending/remaining/delivered for a gate pass
    should consume this endpoint instead of re-calculating locally. Delivered
    quantities are attributed per gate pass (a delivery line is only counted
    against the pass it came from) and returns awaiting a re-send are added
    back, so this can never disagree with the delivery form.
    """
    from ..services import balance_engine as be
    from ..services import operations_context as ctx

    laundry_id, oid, doc = await _owned_gate_pass(gate_pass_id, current_user)
    decrypted = ctx.serialize(doc)

    deliveries, returns = await ctx.load_movements([gate_pass_id])

    balance = be.compute_gate_pass_balance(
        decrypted.get("items", []),
        ctx.delivered_by_gate_pass(deliveries).get(gate_pass_id, {}),
        ctx.returned_by_gate_pass(returns).get(gate_pass_id, {}),
        marked_delivered=bool(decrypted.get("marked_delivered")),
    )

    derived_status = be.derive_gate_pass_status(balance, decrypted.get("status", ""))
    stored_status = decrypted.get("status", "")

    return {
        "gate_pass_id": gate_pass_id,
        "gate_pass_number": decrypted.get("gate_pass_number"),
        "client_name": decrypted.get("client_name"),
        "receiving_date": decrypted.get("receiving_date"),
        "status": stored_status,
        "derived_status": derived_status,
        # True when the stored status is stale because quantities moved and the
        # derived value has not been persisted yet. Clients should trust
        # derived_status, and the UI surfaces the drift.
        "status_stale": derived_status != stored_status,
        "marked_delivered": bool(decrypted.get("marked_delivered")),
        "items": list(balance["items"].values()),
        "totals": balance["totals"],
        "flags": balance["flags"],
    }


@router.get("/{gate_pass_id}/deliveries")
async def list_gate_pass_deliveries(
    gate_pass_id: str,
    current_user: dict = Depends(require_capability("gatepass:read")),
):
    """Every delivery that drew lines from this gate pass, newest first.

    Traceability for the "which deliveries were made, and were any of them
    corrected?" question — a delivery can be listed under several passes when
    it drew items from more than one.
    """
    from ..services.balance_engine import source_gate_pass_id as be_source_gate_pass_id
    from .deliveries import _serialize as _serialize_delivery
    from .deliveries import _source_filter

    laundry_id, oid, doc = await _owned_gate_pass(gate_pass_id, current_user)
    decrypted = decrypt_dict(doc, SENSITIVE_FIELDS)

    results = []
    cursor = deliveries_collection.find(_source_filter(gate_pass_id)).sort("delivery_date", -1)
    async for dl in cursor:
        try:
            serialized = await attach_verification_to("delivery", dl["_id"], _serialize_delivery(dl))
        except HTTPException:
            continue
        # Also return only the lines that came from THIS pass. A delivery that
        # drew from two passes appears under both, and the screen must not have
        # to re-derive the attribution itself to total up its own balance.
        serialized["lines_from_this_gate_pass"] = [
            it
            for it in (serialized.get("items") or [])
            if str(be_source_gate_pass_id(it, serialized)) == str(gate_pass_id)
        ]
        results.append(serialized)
    return {
        "gate_pass_id": gate_pass_id,
        "gate_pass_number": decrypted.get("gate_pass_number"),
        "client_name": decrypted.get("client_name"),
        "deliveries": results,
    }


@router.patch("/{gate_pass_id}/status", response_model=GatePassModel)
async def update_gate_pass_status(
    gate_pass_id: str,
    status_update: str = Query(...),
    current_user: dict = Depends(require_capability("gatepass:write")),
):
    """Guarded status transition.

    Only the open workflow states can be moved manually:
      DRAFT -> RECEIVED (activate a monthly-generated pass) or CANCELLED
      RECEIVED -> PROCESSING -> READY_FOR_DELIVERY (and back to PROCESSING)
      any open state -> CANCELLED (only if no deliveries were recorded)
    DELIVERED / PARTIALLY_DELIVERED / CLOSED are DERIVED from recorded
    quantities and can never be set by hand; reversing them requires the
    controlled reversal flow.
    """
    if status_update in ("DELIVERED", "CLOSED", "PARTIALLY_DELIVERED"):
        raise HTTPException(
            status_code=400,
            detail=(
                "DELIVERED / PARTIALLY_DELIVERED / CLOSED are derived from actual "
                "recorded quantities and cannot be set manually. Use a real "
                "quantity-based delivery (or catch-up delivery) instead."
            ),
        )

    allowed_transitions = {
        "DRAFT": ["RECEIVED", "CANCELLED"],
        "RECEIVED": ["PROCESSING", "CANCELLED"],
        "PROCESSING": ["READY_FOR_DELIVERY", "CANCELLED"],
        "READY_FOR_DELIVERY": ["PROCESSING", "CANCELLED"],
    }

    laundry_id, oid, doc = await _owned_gate_pass(gate_pass_id, current_user)

    previous_status = doc.get("status")
    if previous_status not in allowed_transitions:
        raise HTTPException(
            status_code=409,
            detail=(
                f"Gate Pass is '{previous_status}' which cannot be moved manually. "
                "Open/derived states must change through recorded quantities."
            ),
        )
    if status_update not in allowed_transitions[previous_status]:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid transition {previous_status} -> {status_update}.",
        )

    if status_update == "CANCELLED":
        from .deliveries import _source_filter

        existing_deliveries = await deliveries_collection.count_documents(
            {**_source_filter(gate_pass_id), "status": {"$ne": "CANCELLED"}}
        )
        if existing_deliveries > 0:
            raise HTTPException(
                status_code=409,
                detail="Cannot cancel a gate pass that already has delivery records. "
                "Record a reversal instead.",
            )

    # Update status field
    await gatepasses_collection.update_one(
        owned_filter(oid, laundry_id),
        {
            "$set": {
                "status": status_update,
                "updated_at": datetime.now(timezone.utc),
            }
        },
    )

    updated_doc = await gatepasses_collection.find_one({"_id": oid})
    serialized = _serialize(updated_doc)

    new_version = await bump_version("gatepass", oid)
    await enqueue_sync("gatepass", oid, new_version)
    serialized = await attach_verification_to("gatepass", oid, serialized)

    await record_event(
        entity_type="gatepass",
        entity_id=serialized["id"],
        event_type=EVENT_STATUS_CHANGED,
        laundry_id=laundry_id,
        gate_pass_id=serialized["id"],
        user_id=current_user.get("auth_id", "system"),
        user_name=current_user.get("user_name"),
        prev_status=previous_status,
        new_status=status_update,
        meta={"endpoint": "status_patch"},
    )

    await log_audit(
        current_user.get("auth_id", "system"),
        "RECEIVING_STATUS_UPDATE",
        "gatepass",
        serialized["id"],
        laundry_id=laundry_id,
    )
    return serialized


@router.post("/{gate_pass_id}/mark-delivered", response_model=GatePassModel)
async def mark_gate_pass_delivered(
    gate_pass_id: str,
    payload: GatePassMarkDelivered,
    current_user: dict = Depends(require_capability("gatepass:write")),
):
    """Complete a gate pass that was delivered but the delivery was never recorded.

    Used when the manager forgot to record the dispatch on the delivery date.
    Requires a mandatory note; stores the catch-up record on the gate pass so
    it is treated as fully delivered while keeping an audit trail.
    """
    laundry_id, oid, doc = await _owned_gate_pass(gate_pass_id, current_user)

    current_status = doc.get("status")
    if current_status in ("DELIVERED", "CANCELLED"):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Gate Pass is already {current_status} and cannot be marked delivered.",
        )

    raise HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail=(
            "Note-based delivery confirmation is no longer allowed. A note "
            "cannot create a delivery or close a balance. Use "
            "POST /gatepasses/{id}/catch-up-delivery with explicit item "
            "quantities so the delivered quantities are recorded."
        ),
    )


@router.post("/{gate_pass_id}/catch-up-delivery", response_model=GatePassModel)
async def catch_up_delivery(
    gate_pass_id: str,
    payload: GatePassCatchUpDelivery,
    current_user: dict = Depends(require_capability("gatepass:write")),
):
    """Quantity-based catch-up delivery (replaces the mark-delivered note flow).

    Creates a REAL delivery record with explicit per-item quantities. The
    gate pass status is then DERIVED from the recorded quantities — a note
    alone can never close it.
    """
    from ..services import balance_engine as be
    from ..services import operations_context as ctx

    laundry_id, oid, gp_doc = await _owned_gate_pass(gate_pass_id, current_user)
    decrypted = decrypt_dict(gp_doc, SENSITIVE_FIELDS)
    current_status = decrypted.get("status")
    if current_status in ("DELIVERED", "CANCELLED"):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"Gate Pass is already {current_status}. Already-closed passes "
                "need a controlled reversal, not another delivery."
            ),
        )

    # Validate the catch-up against the SAME availability the delivery form uses,
    # so a pass can never be closed by quantities the normal flow would reject.
    gate_passes = await ctx.load_gate_passes([gate_pass_id])
    existing_deliveries, existing_returns = await ctx.load_movements([gate_pass_id])
    available = ctx.availability_maps(
        gate_passes,
        ctx.delivered_by_gate_pass(existing_deliveries),
        ctx.returned_by_gate_pass(existing_returns),
    )
    gp_map = {str(gp["gate_pass_id"]): gp for gp in gate_passes}

    now = datetime.now(timezone.utc)
    delivered_date = payload.delivered_date or now
    if delivered_date.tzinfo is None:
        delivered_date = wall_clock(delivered_date)

    try:
        item_records = be.plan_delivery_lines(
            [it.model_dump() for it in payload.items],
            gp_map,
            available,
            default_gate_pass_id=gate_pass_id,
        )
    except be.DeliveryValidationError as exc:
        raise HTTPException(
            status_code=400,
            detail={"code": exc.code, "errors": exc.errors},
        )

    marker = f"Catch-up delivery: {payload.note}"
    existing_notes = decrypted.get("notes") or ""
    delivery_doc = {
        "laundry_id": laundry_id,
        "gate_pass_id": gate_pass_id,
        "source_gate_pass_ids": [gate_pass_id],
        "client_name": decrypted.get("client_name"),
        "client_name_search": get_search_token(decrypted.get("client_name")),
        "delivery_date": delivered_date,
        "delivered_by": current_user.get("user_name", "system"),
        "received_by": current_user.get("user_name", "system"),
        "items": [
            {**it, "gate_pass_id": gate_pass_id, "discrepancy": 0} for it in item_records
        ],
        "status": "DELIVERED",
        "notes": marker,
        "corrections": [],
        "created_at": now,
        "catch_up": {"note": payload.note, "at": now, "user_id": current_user.get("auth_id", "system")},
    }
    encrypted_delivery = encrypt_dict(delivery_doc, SENSITIVE_FIELDS)
    dl_result = await deliveries_collection.insert_one(encrypted_delivery)

    # Same concurrency guard the normal delivery flow uses: a catch-up racing a
    # regular delivery must not be able to oversell the pass. Verified against
    # stored state AFTER our write, which now includes this catch-up.
    post_deliveries, post_returns = await ctx.load_movements([gate_pass_id])
    violations = be.find_oversell_violations(
        gate_passes,
        ctx.delivered_by_gate_pass(post_deliveries),
        ctx.returned_by_gate_pass(post_returns),
    )
    if violations:
        await deliveries_collection.delete_one({"_id": dl_result.inserted_id})
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "DELIVERY_CONFLICT",
                "message": (
                    "The catch-up was rolled back because another delivery "
                    "recorded at the same time used the same balance. Reload the "
                    "available quantities and try again."
                ),
                "errors": violations,
            },
        )

    # Re-derive the pass status from REAL quantities, returns included — a
    # catch-up is just a delivery, so it goes through the same engine.
    await ctx.refresh_gate_pass_statuses([gate_pass_id])
    refreshed = await ctx.load_gate_pass(gate_pass_id) or {}
    new_gp_status = refreshed.get("status", current_status)

    updated_gp = dict(decrypted)
    updated_gp["status"] = new_gp_status
    updated_gp["notes"] = f"{existing_notes}\n{marker}".strip() if existing_notes else marker
    updated_gp["updated_at"] = now
    encrypted_gp = encrypt_dict(updated_gp, SENSITIVE_FIELDS)
    await gatepasses_collection.replace_one(owned_filter(oid, laundry_id), encrypted_gp)

    # Bump + sync both entities.
    dl_id = str(dl_result.inserted_id)
    dl_version = await bump_version("delivery", dl_result.inserted_id)
    await enqueue_sync("delivery", dl_result.inserted_id, dl_version)
    gp_version = await bump_version("gatepass", oid)
    await enqueue_sync("gatepass", oid, gp_version)

    await record_event(
        entity_type="delivery",
        entity_id=dl_id,
        event_type=EVENT_CATCH_UP_DELIVERY,
        laundry_id=laundry_id,
        gate_pass_id=gate_pass_id,
        user_id=current_user.get("auth_id", "system"),
        user_name=current_user.get("user_name"),
        reason=payload.note,
        item_deltas=[
            build_item_delta(it["item_name"], it.get("specification"), 0, it["quantity"])
            for it in item_records
        ],
        prev_status=current_status,
        new_status=new_gp_status,
        meta={"delivered_date": delivered_date.isoformat(), "catch_up": True},
    )

    await log_audit(
        current_user.get("auth_id", "system"),
        "RECEIVING_CATCH_UP_DELIVERY",
        "delivery",
        dl_id,
        laundry_id=laundry_id,
    )

    serialized = _serialize(await gatepasses_collection.find_one({"_id": oid}))
    return await attach_verification_to("gatepass", oid, serialized)


async def _reopen_legacy_doc(gp_doc: dict, current_user: dict, laundry_id: str) -> dict:
    """Reopen one legacy note-closed pass.

    Never raises for a specific pass; returns a result dict for callers to
    surface per-pass (single endpoint) or aggregate (batch endpoint).
    """
    oid = gp_doc["_id"]
    gp_id = str(oid)
    try:
        decrypted = decrypt_dict(gp_doc, SENSITIVE_FIELDS)

        marked = decrypted.get("marked_delivered")
        if not marked:
            return {"gate_pass_id": gp_id, "reopened": False, "reason": "no legacy note closure"}

        from .deliveries import _source_filter

        delivery_count = await deliveries_collection.count_documents(
            {**_source_filter(gp_id), "status": {"$ne": "CANCELLED"}}
        )
        if delivery_count > 0:
            return {
                "gate_pass_id": gp_id,
                "reopened": False,
                "reason": "has recorded deliveries (use a controlled reversal)",
            }

        current_status = decrypted.get("status", "RECEIVED")
        now = datetime.now(timezone.utc)
        legacy_date = None
        legacy_note = ""
        if isinstance(marked, dict):
            legacy_date = marked.get("delivered_date") or marked.get("at")
            legacy_note = str(marked.get("note") or "")
        elif isinstance(marked, bool) or isinstance(marked, int):
            # Older docs may have stored True with the note on the doc itself.
            legacy_note = str(decrypted.get("notes") or "")

        marker = (
            "Reopened for proper delivery recording (was closed by a legacy note"
            + (f" on {legacy_date}" if legacy_date else "")
            + "): "
            + (legacy_note or "no note was recorded")
        ).strip()

        updated_gp = dict(decrypted)
        updated_gp.pop("marked_delivered", None)
        updated_gp["status"] = "RECEIVED"
        existing_notes = decrypted.get("notes") or ""
        updated_gp["notes"] = f"{existing_notes}\n{marker}".strip() if existing_notes else marker
        updated_gp["updated_at"] = now
        encrypted_gp = encrypt_dict(updated_gp, SENSITIVE_FIELDS)
        replaced = await gatepasses_collection.replace_one(
            owned_filter(oid, laundry_id), encrypted_gp
        )
        if replaced.matched_count == 0:
            return {
                "gate_pass_id": gp_id,
                "reopened": False,
                "reason": "Gate Pass not found",
            }

        gp_version = await bump_version("gatepass", oid)
        await enqueue_sync("gatepass", oid, gp_version)

        await record_event(
            entity_type="gatepass",
            entity_id=gp_id,
            event_type=EVENT_LEGACY_FLAG,
            laundry_id=laundry_id,
            gate_pass_id=gp_id,
            user_id=current_user.get("auth_id", "system"),
            user_name=current_user.get("user_name"),
            reason="LEGACY_CLOSED_WITHOUT_DELIVERY",
            prev_status=current_status,
            new_status="RECEIVED",
            meta={
                "reopened": True,
                "legacy": True,
                "legacy_note": legacy_note,
                "legacy_date": legacy_date,
            },
        )

        await log_audit(
            current_user.get("auth_id", "system"),
            "REOPENED_LEGACY_GATEPASS",
            "gatepass",
            gp_id,
            laundry_id=laundry_id,
        )

        return {
            "gate_pass_id": gp_id,
            "gate_pass_number": decrypted.get("gate_pass_number"),
            "client_name": decrypted.get("client_name"),
            "reopened": True,
            "reason": None,
        }
    except Exception as exc:  # never let one bad pass fail the whole batch
        return {
            "gate_pass_id": gp_id,
            "reopened": False,
            "reason": f"{type(exc).__name__}: {exc}",
        }


@router.post("/{gate_pass_id}/reopen", response_model=GatePassModel)
async def reopen_legacy_gate_pass(
    gate_pass_id: str,
    current_user: dict = Depends(require_capability("gatepass:write")),
):
    """Reopen a pass that was closed by the OLD mark-delivered note.

    Only eligible when the pass:
      * has a ``marked_delivered`` legacy note closure, AND
      * has ZERO real delivery records (so no recorded history is at risk).

    The legacy closure is flagged in the journal (LEGACY_FLAG with reason
    LEGACY_CLOSED_WITHOUT_DELIVERY) and the pass is moved back to RECEIVED so
    it re-enters the pending-to-deliver list. No quantities are fabricated.
    """
    laundry_id, oid, gp_doc = await _owned_gate_pass(gate_pass_id, current_user)
    result = await _reopen_legacy_doc(gp_doc, current_user, laundry_id)
    if not result["reopened"]:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail=result["reason"]
        )
    serialized = _serialize(await gatepasses_collection.find_one({"_id": oid}))
    return await attach_verification_to("gatepass", oid, serialized)


@router.post("/reopen-legacy")
async def reopen_all_legacy_gate_passes(
    current_user: dict = Depends(require_capability("gatepass:write")),
):
    """Batch migration: reopen every legacy note-closed pass that is eligible.

    Idempotent and safe — only passes with a ``marked_delivered`` closure and
    no recorded deliveries change; everything else is skipped and reported.
    """
    laundry_id = resolve_laundry_id(current_user)
    reopened = []
    skipped = []
    gp_cursor = gatepasses_collection.find(scoped_query({}, laundry_id))
    async for gp_doc in gp_cursor:
        if gp_doc.get("status") == "CANCELLED":
            continue
        result = await _reopen_legacy_doc(gp_doc, current_user, laundry_id)
        if result["reopened"]:
            reopened.append(result)
        else:
            skipped.append(result)
    await log_audit(
        current_user.get("auth_id", "system"),
        "GATEPASS_REOPEN_LEGACY",
        "gatepass",
        "batch-reopen-legacy",
        {"reopened": len(reopened), "skipped": len(skipped)},
        laundry_id=laundry_id,
    )
    return {"reopened": reopened, "skipped": skipped}


@router.patch("/{gate_pass_id}/date", response_model=GatePassModel)
async def update_gate_pass_date(
    gate_pass_id: str,
    payload: GatePassDateUpdate,
    current_user: dict = Depends(require_capability("gatepass:write")),
):
    laundry_id, oid, doc = await _owned_gate_pass(gate_pass_id, current_user)

    await gatepasses_collection.update_one(
        owned_filter(oid, laundry_id),
        {
            "$set": {
                "receiving_date": payload.receiving_date,
                "updated_at": datetime.now(timezone.utc),
            }
        },
    )

    updated_doc = await gatepasses_collection.find_one({"_id": oid})
    serialized = _serialize(updated_doc)

    new_version = await bump_version("gatepass", oid)
    await enqueue_sync("gatepass", oid, new_version)
    serialized = await attach_verification_to("gatepass", oid, serialized)

    await record_event(
        entity_type="gatepass",
        entity_id=serialized["id"],
        event_type=EVENT_RECEIVING_DATE_CHANGED,
        laundry_id=laundry_id,
        gate_pass_id=serialized["id"],
        user_id=current_user.get("auth_id", "system"),
        user_name=current_user.get("user_name"),
        reason=payload.reason,
        meta={"receiving_date": payload.receiving_date.isoformat()},
    )

    await log_audit(
        current_user.get("auth_id", "system"),
        "RECEIVING_DATE_UPDATE",
        "gatepass",
        serialized["id"],
        laundry_id=laundry_id,
    )
    return serialized


@router.patch("/{gate_pass_id}", response_model=GatePassModel)
async def update_gate_pass(
    gate_pass_id: str,
    payload: GatePassUpdate,
    current_user: dict = Depends(require_capability("gatepass:write")),
):
    try:
        laundry_id, oid, doc = await _owned_gate_pass(gate_pass_id, current_user)

        if doc.get("status") in ("DELIVERED", "PARTIALLY_DELIVERED", "CANCELLED"):
            raise HTTPException(
                status_code=409,
                detail=f"Gate Pass cannot be edited once it is {doc.get('status')}.",
            )

        decrypted = decrypt_dict(doc, SENSITIVE_FIELDS)
        update_data = payload.model_dump(exclude_unset=True)

        # Quantities are controlled: received/client quantities may never be
        # rewritten once deliveries or returns exist — use the adjustment flow.
        if "items" in update_data and update_data["items"]:
            from .deliveries import _source_filter

            has_movement = (
                await deliveries_collection.count_documents(
                    {**_source_filter(gate_pass_id), "status": {"$ne": "CANCELLED"}}
                )
                > 0
            ) or (
                await returns_collection.count_documents(
                    {"gate_pass_id": gate_pass_id}
                )
                > 0
            )
            if has_movement:
                raise HTTPException(
                    status_code=409,
                    detail=(
                        "This gate pass already has delivery/return records. "
                        "Quantity changes must go through the controlled "
                        "adjustment workflow (POST /adjustments) so the original "
                        "record and history are preserved."
                    ),
                )

        previous_items = {
            f"{i.get('item_name', '')}||{i.get('specification') or ''}": float(
                i.get("received_qty", 0) or 0
            )
            for i in decrypted.get("items", [])
        }

        if "items" in update_data and update_data["items"]:
            processed_items = []
            for item in update_data["items"]:
                processed_items.append(
                    {
                        "item_name": item["item_name"],
                        "category": item.get("category"),
                        "specification": item.get("specification"),
                        "client_qty": item["client_qty"],
                        "received_qty": item["received_qty"],
                        "difference": item["received_qty"] - item["client_qty"],
                        "unit": item.get("unit") or (
                            "kg" if "curtain" in item["item_name"].casefold() else "pcs"
                        ),
                        "piece_count": item.get("piece_count", 0),
                        "mismatch_reason": item.get("mismatch_reason"),
                        "mismatch_notes": item.get("mismatch_notes"),
                        "rewashed": bool(item.get("rewashed", False)),
                    }
                )
            decrypted["items"] = processed_items

        if "client_name" in update_data:
            decrypted["client_name"] = update_data["client_name"]
        if "received_by" in update_data:
            decrypted["received_by"] = update_data["received_by"]
        if "notes" in update_data:
            decrypted["notes"] = update_data["notes"]

        decrypted["updated_at"] = datetime.now(timezone.utc)

        encrypted_new = encrypt_dict(decrypted, SENSITIVE_FIELDS)
        await gatepasses_collection.replace_one(owned_filter(oid, laundry_id), encrypted_new)

        updated_doc = await gatepasses_collection.find_one({"_id": oid})
        serialized = _serialize(updated_doc)

        new_version = await bump_version("gatepass", oid)
        await enqueue_sync("gatepass", oid, new_version)
        serialized = await attach_verification_to("gatepass", oid, serialized)

        # Automatic propagation: any linked, still-editable bill is re-clamped
        # to the corrected received quantities (GP-leg bills may exist even
        # while no deliveries/returns block this edit).
        if "items" in update_data and update_data["items"]:
            try:
                await sync_bills_to_gate_pass(
                    serialized["id"],
                    processed_items,
                    user_id=current_user.get("auth_id", "system"),
                    user_name=current_user.get("user_name"),
                    reason=update_data.get("notes"),
                    laundry_id=laundry_id,
                )
            except Exception:
                import logging
                logging.getLogger("bill_service").exception(
                    "bill_sync failed after gate pass item edit %s", oid
                )

        old_items = previous_items
        if "items" in update_data and update_data["items"]:
            deltas = [
                build_item_delta(
                    item["item_name"],
                    item.get("specification"),
                    old_items.get(
                        f"{item['item_name']}||{item.get('specification') or ''}", 0
                    ),
                    item["received_qty"],
                )
                for item in processed_items
                if old_items.get(
                    f"{item['item_name']}||{item.get('specification') or ''}", 0
                )
                != item["received_qty"]
            ]
            await record_event(
                entity_type="gatepass",
                entity_id=serialized["id"],
                event_type=EVENT_RECEIVING_EDITED,
                laundry_id=laundry_id,
                gate_pass_id=serialized["id"],
                user_id=current_user.get("auth_id", "system"),
                user_name=current_user.get("user_name"),
                item_deltas=deltas or None,
                reason=update_data.get("notes"),
                meta={"changed_fields": [k for k in update_data if k != "items"]} or {"items": True},
            )
        else:
            await record_event(
                entity_type="gatepass",
                entity_id=serialized["id"],
                event_type=EVENT_RECEIVING_EDITED,
                laundry_id=laundry_id,
                gate_pass_id=serialized["id"],
                user_id=current_user.get("auth_id", "system"),
                user_name=current_user.get("user_name"),
                reason=update_data.get("notes"),
                meta={"changed_fields": [k for k in update_data if k != "items"]},
            )

        await log_audit(
            current_user.get("auth_id", "system"),
            "RECEIVING_UPDATE",
            "gatepass",
            serialized["id"],
            laundry_id=laundry_id,
        )

        # Keep monthly operations in sync with reference changes.
        try:
            await update_monthly_day_references(serialized)
        except Exception:  # pragma: no cover
            import logging
            logging.getLogger(__name__).exception(
                "update_monthly_day_references failed for gate pass %s",
                serialized.get("id"),
            )

        return serialized
    except HTTPException:
        raise
    except Exception:
        logger.exception("Unexpected error while updating gate pass %s", gate_pass_id)
        raise HTTPException(
            status_code=500,
            detail=UPDATE_GATE_PASS_ERROR_DETAIL,
        )


@router.post("/{gate_pass_id}/adjust", response_model=GatePassModel)
async def adjust_gate_pass(
    gate_pass_id: str,
    payload: GatePassAdjustment,
    current_user: dict = Depends(require_capability("gatepass:write")),
):
    """Request an item-quantity correction on a gate pass.

    This endpoint NEVER rewrites quantities in place — the previous version
    mutated the pass immediately, skipped the second-user approval gate, was
    unaware of item specifications, and never re-synced linked bills. It now
    stages a REQUESTED adjustment through the same controlled workflow as
    ``POST /adjustments``; the gate pass is returned UNCHANGED until another
    user approves the request (approved corrections re-sync linked bills).
    """
    laundry_id, oid, doc = await _owned_gate_pass(gate_pass_id, current_user)

    request = GatePassAdjustmentRequest(
        gate_pass_id=gate_pass_id,
        item_name=payload.item_name,
        specification=payload.specification,
        corrected_qty=payload.corrected_qty,
        reason=payload.reason,
    )
    await create_adjustment_request(request, current_user)

    updated_doc = await gatepasses_collection.find_one({"_id": oid})
    serialized = _serialize(updated_doc)
    return await attach_verification_to("gatepass", oid, serialized)


@router.get("/{gate_pass_id}/print-data")
async def print_gate_pass_data(
    gate_pass_id: str,
    include_prefix: bool = Query(
        False, description="Include hotel-code prefix in bill / gate-pass numbers"
    ),
    current_user: dict = Depends(require_capability("gatepass:read")),
):
    """Return a print-ready projection of a gate pass.

    When ``include_prefix`` is False (default), the hotel-code prefix is
    stripped from ``manual_bill_number``, ``manual_gate_pass_number`` and
    ``alrs_number``.
    """
    laundry_id, oid, doc = await _owned_gate_pass(gate_pass_id, current_user)
    serialized = _serialize(doc)
    serialized = await attach_verification_to("gatepass", oid, serialized)

    serialized["manual_bill_number"] = format_bill_number(
        serialized.get("manual_bill_number"), include_prefix
    )
    serialized["manual_gate_pass_number"] = format_bill_number(
        serialized.get("manual_gate_pass_number"), include_prefix
    )
    serialized["alrs_number"] = format_bill_number(
        serialized.get("alrs_number"), include_prefix
    )
    return serialized
