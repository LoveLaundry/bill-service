"""linens scanning.py.

Split from `linens.py`; shares router(s) from
`linens_common`.
"""
from ..auth_helper import require_capability
from ..database.main_db import linens_collection
from ..models import LINEN_STATUSES, LinenScanAction, LinenTransitionList
from ..scan_policy import assert_scan_action_allowed, require_linen_scan_access
from ..services.linen_transition_policy import check_transition, load_transition_policy, violation_mode
from ..services.tag_identity import is_valid_structured_id
from ..tenancy import assert_same_laundry, owned_filter, resolve_laundry_id, scoped_query
from datetime import datetime, timedelta, timezone
from fastapi import Depends, HTTPException, Query, Request
from typing import Optional
from .linens_common import ACTION_STATUS_MAP, _find_scan_event, _flush_pending_scan_event, _owned_linen, _parse_object_id, _scan_request_key, _serialize, _transition_catalogue_for, _write_scan_transition, compat_router, router


# Declared before `/{doc_id}` on purpose: a single-segment path added after it
# would be captured by the document-id route and answered 400 "Invalid linen
# document ID". Same reason `/live-clock` sits up here.
@router.get("/transitions", response_model=LinenTransitionList)
async def list_transitions(
    current_user: dict = Depends(require_linen_scan_access),
):
    """Scan actions grouped by which side performs them, plus tenant policy.

    The action/status vocabulary has one owner (this router). Legality is the
    tenant admin's policy from Company Settings, returned here so clients can
    show which target states are valid from each current state.
    """
    client_scope = current_user.get("client_scope")
    client_laundry_id = None
    if current_user.get("token_kind") == "client":
        client_laundry_id = (
            client_scope.get("laundry_id")
            if isinstance(client_scope, dict)
            else current_user.get("laundry_id")
        )
    policy = await load_transition_policy(
        current_user,
        laundry_id=client_laundry_id,
    )
    return LinenTransitionList(
        groups=_transition_catalogue_for(current_user),
        statuses=list(LINEN_STATUSES),
        transition_rules=policy["rules"],
        violation_mode=policy["violation_mode"],
    )


# ============================================================
#  VERIFY a QR code without recording a scan
# ============================================================
@router.get("/verify/{linen_code}")
async def verify_linen_code(
    linen_code: str,
    current_user: dict = Depends(require_capability("linen:read")),
):
    """Prove a tag belongs to this laundry without moving its cycle clock.

    ``GET /linens/by-code`` deliberately updates ``last_scanned_date`` because a
    normal tag read *is* a scan. A verification badge only asks whether the code
    is registered, so using that endpoint would silently refresh stale linen and
    hide exactly the pieces the "missing in cycle" screen needs to surface.
    """
    laundry_id = resolve_laundry_id(current_user)
    code = str(linen_code or "").strip().upper()
    if not is_valid_structured_id(code):
        raise HTTPException(status_code=400, detail="Unsupported tag code format")

    doc = await linens_collection.find_one(scoped_query({"linen_id": code}, laundry_id))
    if not doc:
        raise HTTPException(status_code=404, detail="Linen not found")
    assert_same_laundry(doc, laundry_id, "Linen")
    return _serialize(doc)


# ============================================================
#  MISSING IN CYCLE — not seen inside the admin-defined window
# ============================================================
@router.get("/missing-in-cycle")
async def missing_in_cycle(
    days: int = Query(7, ge=1, le=365),
    limit: int = Query(200, ge=1, le=5000),
    current_user: dict = Depends(require_capability("linen:read")),
):
    """Linens that need a scan: overdue, never scanned, or already flagged missing.

    The threshold is passed by the client because the admin owns it in company
    settings (a different service). Server-side validation keeps it bounded; the
    query is scoped so one laundry can never see another's linen.
    """
    # Query() validates HTTP calls; direct calls from tests/other routers get
    # the default object rather than an int, so normalise before using it.
    day_value = days if isinstance(days, int) else 7
    limit_value = limit if isinstance(limit, int) else 200
    if day_value < 1 or day_value > 365:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="days must be between 1 and 365",
        )
    cutoff = datetime.now(timezone.utc) - timedelta(days=day_value)
    query = scoped_query(
        {
            "$and": [
                {"status": {"$ne": "RETIRED"}},
                {
                    "$or": [
                        {"status": "MISSING"},
                        {"last_scanned_date": {"$exists": False}},
                        {"last_scanned_date": None},
                        {"last_scanned_date": {"$lt": cutoff}},
                    ]
                },
            ]
        },
        resolve_laundry_id(current_user),
    )
    total = await linens_collection.count_documents(query)
    cursor = linens_collection.find(query).sort("last_scanned_date", 1).limit(limit_value)
    items = [_serialize(doc) async for doc in cursor]
    return {
        "items": items,
        "total": total,
        "days": day_value,
        "cutoff": cutoff.isoformat(),
    }


# ============================================================
#  SCAN / ACTION — update status and create event
# ============================================================
@router.post("/{doc_id}/scan")
async def scan_linen(
    doc_id: str,
    payload: LinenScanAction,
    current_user: dict = Depends(require_linen_scan_access),
    request: Request = None,
):
    oid = _parse_object_id(doc_id)
    # Resolve the tenant owner first: a cross-laundry id must stay a 404
    # regardless of which side scan action the caller submitted.
    laundry_id, doc = await _owned_linen(oid, current_user)
    actor_id = str(current_user.get("user_id") or current_user.get("auth_id") or "")
    request_key = _scan_request_key(request)
    if doc.get("_pending_scan_event"):
        await _flush_pending_scan_event(oid)
        laundry_id, doc = await _owned_linen(oid, current_user)
    existing_event = await _find_scan_event(
        laundry_id, doc["linen_id"], actor_id, request_key
    )
    if existing_event:
        return _serialize(doc)

    # Side authorization and alias resolution happen before any state write:
    # a hotel/shop client cannot drive laundry stages, and `linen_out` is
    # journalled as its canonical `collect` action.
    action = assert_scan_action_allowed(current_user, payload.action)
    now = datetime.now(timezone.utc)
    from_status = doc.get("status", "IN_STOCK")

    to_status = ACTION_STATUS_MAP.get(action)
    if not to_status:
        raise HTTPException(status_code=400, detail=f"Unknown action: {action}")

    # Admin-defined legality: e.g. an already-collected linen cannot be
    # collected again, but may move on to receive/wash. `warn` records the
    # violation in the event notes instead of blocking the scan.
    policy = await load_transition_policy(current_user)
    reason = check_transition(policy, from_status, to_status)
    policy_warning = None
    if reason:
        if violation_mode(policy) == "block":
            raise HTTPException(status_code=409, detail=reason)
        policy_warning = reason

    update_fields: dict = {
        "status": to_status,
        "last_scanned_date": now,
        "updated_at": now,
    }

    # Update wash count when completing wash
    if action == "complete_wash":
        update_fields["wash_count"] = doc.get("wash_count", 0) + 1
        update_fields["last_washed_date"] = now

    # Set retirement date
    if action == "retire":
        update_fields["retirement_date"] = now

    # Set location if provided
    if payload.location:
        update_fields["location"] = payload.location

    event_doc = {
        "laundry_id": laundry_id,
        "linen_id": doc["linen_id"],
        "action": action,
        "from_status": from_status,
        "to_status": to_status,
        "location": payload.location,
        "user": payload.user or current_user.get("user_id", ""),
        "related_order": payload.related_order,
        "notes": f"{payload.notes}: {policy_warning}" if payload.notes and policy_warning else (policy_warning or payload.notes),
        "timestamp": now,
        "actor_id": actor_id,
    }
    written = await _write_scan_transition(
        owned_filter(oid, laundry_id),
        doc,
        update_fields,
        event_doc,
        {
            "user_id": actor_id,
            "action": f"scan:{action}",
            "entity": "linen",
            "entity_id": doc_id,
            "laundry_id": laundry_id,
            "details": {
                "linen_id": doc["linen_id"],
                "from_status": from_status,
                "to_status": to_status,
                "notes": event_doc["notes"],
            },
        },
        f"scan:{action}",
        request_key,
    )
    if not written:
        raise HTTPException(
            status_code=409,
            detail="Linen changed during this scan. Refresh its status and try again.",
        )

    # Return updated linen
    updated_doc = await linens_collection.find_one({"_id": oid})
    serialized = _serialize(updated_doc)
    if policy_warning:
        serialized["transition_warning"] = policy_warning
    return serialized


@compat_router.post("/items/{doc_id}/scan")
async def scan_linen_compat(
    doc_id: str,
    payload: LinenScanAction,
    current_user: dict = Depends(require_linen_scan_access),
    request: Request = None,
):
    """Scanner alias of `/linens/{doc_id}/scan`; no second lifecycle writer."""

    return await scan_linen(doc_id, payload, current_user, request)


# ============================================================
#  BULK SCAN — process multiple linens quickly
# ============================================================
@router.post("/bulk-scan")
async def bulk_scan_linens(
    linen_codes: list[str],
    action: str,
    location: Optional[str] = None,
    user: Optional[str] = None,
    current_user: dict = Depends(require_linen_scan_access),
    request: Request = None,
):
    # Same gate and alias resolution as the single scan: a batch must not be a
    # way around the side check.
    action_lower = assert_scan_action_allowed(current_user, action)
    to_status = ACTION_STATUS_MAP.get(action_lower)
    if not to_status:
        raise HTTPException(status_code=400, detail=f"Unknown action: {action}")

    now = datetime.now(timezone.utc)
    laundry_id = resolve_laundry_id(current_user)
    actor_id = str(current_user.get("user_id") or current_user.get("auth_id") or "")
    request_key = _scan_request_key(request)
    policy = await load_transition_policy(current_user)
    mode = violation_mode(policy)
    results = []
    errors = []
    warnings = []
    clock_bumped = False

    for code in linen_codes:
        code = str(code or "").strip().upper()
        if not code:
            continue
        if not is_valid_structured_id(code):
            errors.append({"linen_id": code, "error": "Invalid tag code"})
            continue
        # Scoped query, same reasoning as the single-tag lookup above. A foreign
        # or missing code resolves to None and is reported per item; calling
        # assert_same_laundry before the existence check raised 404 for the whole
        # batch and lost every valid code alongside the bad one.
        doc = await linens_collection.find_one(
            scoped_query({"linen_id": code}, laundry_id)
        )
        if not doc:
            errors.append({"linen_id": code, "error": "Not found"})
            continue
        if doc.get("_pending_scan_event"):
            await _flush_pending_scan_event(doc["_id"])
            doc = await linens_collection.find_one(
                scoped_query({"linen_id": code}, laundry_id)
            )
            if not doc:
                errors.append({"linen_id": code, "error": "Not found"})
                continue
        existing_event = await _find_scan_event(
            laundry_id, code, actor_id, request_key
        )
        if existing_event:
            clock_bumped = True
            results.append(
                {
                    "linen_id": code,
                    "from_status": existing_event.get("from_status"),
                    "to_status": existing_event.get("to_status"),
                }
            )
            continue

        from_status = doc.get("status", "IN_STOCK")
        reason = check_transition(policy, from_status, to_status)
        if reason and mode == "block":
            errors.append({"linen_id": code, "error": reason})
            continue
        policy_warning = reason if reason else None
        if policy_warning:
            warnings.append({"linen_id": code, "warning": policy_warning})

        update_fields: dict = {
            "status": to_status,
            "last_scanned_date": now,
            "updated_at": now,
        }
        if action_lower == "complete_wash":
            update_fields["wash_count"] = doc.get("wash_count", 0) + 1
            update_fields["last_washed_date"] = now
        if action_lower == "retire":
            update_fields["retirement_date"] = now
        if location:
            update_fields["location"] = location

        event_doc = {
            "laundry_id": laundry_id,
            "linen_id": code,
            "action": action_lower,
            "from_status": from_status,
            "to_status": to_status,
            "location": location,
            "user": user or current_user.get("user_id", ""),
            "related_order": None,
            "notes": policy_warning,
            "timestamp": now,
            "actor_id": actor_id,
        }
        written = await _write_scan_transition(
            owned_filter(doc["_id"], laundry_id),
            doc,
            update_fields,
            event_doc,
            {
                "user_id": actor_id,
                "action": f"scan:{action_lower}",
                "entity": "linen",
                "entity_id": str(doc["_id"]),
                "laundry_id": laundry_id,
                "details": {
                    "linen_id": code,
                    "from_status": from_status,
                    "to_status": to_status,
                    "notes": policy_warning,
                    "bulk": True,
                },
            },
            None if clock_bumped else f"bulk_scan:{action_lower}",
            request_key,
        )
        if not written:
            errors.append(
                {
                    "linen_id": code,
                    "error": "Linen changed during this scan. Refresh its status and retry the item.",
                }
            )
            continue
        clock_bumped = True
        result_row = {"linen_id": code, "from_status": from_status, "to_status": to_status}
        if policy_warning:
            result_row["warning"] = policy_warning
        results.append(result_row)

    return {
        "processed": results,
        "errors": errors,
        "total_processed": len(results),
        "total_errors": len(errors),
        "warnings": warnings,
    }

