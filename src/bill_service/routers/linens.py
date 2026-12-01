"""
Linen Tracking — CRUD, scanning, events, stats, tag generation.
"""
import re
import asyncio
from datetime import datetime, timezone, timedelta
from typing import Optional

from bson import ObjectId
from bson.errors import InvalidId
from fastapi import APIRouter, Depends, HTTPException, Query, status

from ..auth_helper import get_current_client, require_capability
from ..scan_policy import (
    allowed_scan_actions,
    assert_scan_action_allowed,
    require_linen_scan_access,
)
from ..tenancy import assert_same_laundry, owned_filter, resolve_laundry_id, scoped_query
from ..crypto_helper import get_search_token
from ..database.main_db import (
    linens_collection,
    linen_events_collection,
    linen_tag_sequences_collection,
    audit_collection,
    bills_collection,
)
from ..services.tag_identity import (
    is_valid_structured_id,
    item_code,
    owner_code,
    structured_linen_id,
)
from ..live_clock import bump_live_clock, read_live_clock
from ..repositories.main_repository import bump_version, enqueue_delete, enqueue_sync
from ..models import (
    LinenCreate,
    LinenBulkCreate,
    LinenUpdate,
    LinenScanAction,
    LinenModel,
    LinenEventModel,
    LinenListResponse,
    LinenEventListResponse,
    LinenStats,
    LinenTagGenerate,
    LinenTransition,
    LinenTransitionGroup,
    LinenTransitionList,
    LINEN_STATUSES,
)
from ..services.linen_transition_policy import (
    check_transition,
    load_transition_policy,
    violation_mode,
)
from .client_portal import resolve_hotel_scope

router = APIRouter(prefix="/linens", tags=["linens"])
client_router = APIRouter(prefix="/client-portal", tags=["client-portal"])

# Scanner clients still call the older `/linen/items/...` vocabulary. This
# alias reuses the canonical handlers below; it defines no second lifecycle.
compat_router = APIRouter(prefix="/linen", tags=["linen-compat"])

# User-supplied search terms are substring lookups, never expressions. Interpolating
# them into `$regex` directly allowed callers to inject their own pattern (`.*`
# returned the whole collection) and to trigger catastrophic backtracking, which
# pins the Mongo matcher. Escape the metacharacters and cap the length instead.
MAX_SEARCH_LENGTH = 100


def _search_pattern(term: Optional[str]) -> str:
    """Return a literal, length-bounded Mongo `$regex` body."""
    if term is None:
        return ""
    return re.escape(str(term)[:MAX_SEARCH_LENGTH])

async def _next_structured_sequence(scope_key: str, start_number: int) -> int:
    """Advance one tenant/item/hotel counter, seeding it with ``start_number``."""

    requested = max(1, int(start_number or 1))
    existing = await linen_tag_sequences_collection.find_one({"scope_key": scope_key})
    if existing is None:
        # Seed explicitly, then increment. Combining `$inc` with `$setOnInsert`
        # is order-dependent across Mongo implementations and issued one number
        # too early in mongomock.
        await linen_tag_sequences_collection.insert_one(
            {"scope_key": scope_key, "value": requested - 1}
        )
        result = await linen_tag_sequences_collection.find_one_and_update(
            {"scope_key": scope_key},
            {"$inc": {"value": 1}},
            return_document=True,
        )
    else:
        current = int(existing.get("value") or 0)
        if requested > current + 1:
            await linen_tag_sequences_collection.update_one(
                {"scope_key": scope_key}, {"$set": {"value": requested - 1}}
            )
        result = await linen_tag_sequences_collection.find_one_and_update(
            {"scope_key": scope_key},
            {"$inc": {"value": 1}, "$set": {"scope_key": scope_key}},
            return_document=True,
        )
    return int((result or {}).get("value") or requested)


def _structured_scope(
    *, laundry_id: str, category: str, item_type: str, hotel_code: str, hotel_id: str = ""
) -> tuple[str, str, str]:
    """Return (scope_key, normalized owner code, item code)."""

    try:
        code = owner_code(hotel_code)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    item = item_code(category, item_type)
    # Include the registry id when present: two hotels sharing a short code must
    # never share a sequence. Laundry scoping keeps tenants isolated as well.
    owner_key = str(hotel_id or code).strip() or code
    return f"{laundry_id}|{item}|{owner_key}", code, item


def _structured_id(category: str, item_type: str, code: str, sequence: int) -> str:
    try:
        return structured_linen_id(category, item_type, code, sequence)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _serialize(doc: dict) -> dict:
    doc["id"] = str(doc["_id"])
    del doc["_id"]
    return doc


def _parse_object_id(linen_id: str) -> ObjectId:
    try:
        return ObjectId(linen_id)
    except InvalidId:
        raise HTTPException(status_code=400, detail="Invalid linen document ID")


def _hotel_linen_query(scope: dict, query: dict | None = None) -> dict:
    """Scope hotel linen by registry identity, with name-only legacy fallback."""
    name_filter = {"client_name_search": get_search_token(scope["client_name"])}
    legacy_hotel = {
        "$and": [
            name_filter,
            {"$or": [{"hotel_id": {"$exists": False}}, {"hotel_id": None}]},
        ]
    }
    hotel_id = scope.get("hotel_id")
    owner_filter = (
        {"$or": [{"hotel_id": hotel_id}, legacy_hotel]}
        if hotel_id
        else legacy_hotel
    )
    filters = [owner_filter]
    if query:
        filters.append(dict(query))
    return scoped_query({"$and": filters}, scope["laundry_id"])


async def _hotel_linen_by_code(code: str, scope: dict) -> tuple[dict, dict]:
    linen_code = str(code or "").strip().upper()
    if not is_valid_structured_id(linen_code):
        raise HTTPException(status_code=400, detail="Unsupported tag code format")
    query = _hotel_linen_query(scope, {"linen_id": linen_code})
    doc = await linens_collection.find_one(query)
    if not doc:
        raise HTTPException(status_code=404, detail="Linen not found")
    return doc, query


async def _owned_linen(oid, current_user: dict, label: str = "Linen not found"):
    """Fetch a linen doc iff it belongs to the caller's laundry."""
    laundry_id = resolve_laundry_id(current_user)
    doc = await linens_collection.find_one({"_id": oid})
    assert_same_laundry(doc, laundry_id, "Linen")
    if not doc:
        raise HTTPException(status_code=404, detail=label)
    return laundry_id, doc


async def _note_change(laundry_id: str, reason: str) -> None:
    """Advance the live clock so other sessions refetch this laundry's linen."""
    await bump_live_clock(laundry_id, reason)


async def _log_audit(
    user_id: str,
    action: str,
    entity: str,
    entity_id: str,
    laundry_id: str | None = None,
    details: dict | None = None,
):
    # One writer, one schema — see router_utils.log_audit.
    from ..router_utils import log_audit as canonical_log_audit
    return await canonical_log_audit(
        user_id,
        action,
        entity,
        entity_id,
        details=details,
        laundry_id=laundry_id,
    )


def _linen_state_filter(doc: dict) -> dict:
    """Match the exact state read before a scan to prevent stale transitions."""
    state_filter = {
        "status": doc["status"] if "status" in doc else {"$exists": False},
        "updated_at": doc["updated_at"] if "updated_at" in doc else {"$exists": False},
    }
    return state_filter


# --- Scan action contract ---
# The single definition of what a scan action does. It used to be re-typed
# inline inside `scan_linen` and `bulk_scan_linens`, where the two copies could
# drift apart without anything noticing. `GET /linens/transitions` publishes it
# so no client has to keep a third copy.
ACTION_STATUS_MAP: dict = {
    "collect": "COLLECTED",
    # Hotel-side outbound scan: same custody step and status as `collect`, but
    # kept in the catalogue so scanners can submit the named action they show.
    "linen_out": "COLLECTED",
    "receive": "AT_LAUNDRY",
    "start_wash": "WASHING",
    "complete_wash": "DRYING",
    "press": "PRESSING",
    "ready": "READY",
    "deliver": "DELIVERED",
    "mark_missing": "MISSING",
    "mark_damaged": "DAMAGED",
    "retire": "RETIRED",
}

# Which side of the HOTEL -> LAUNDRY -> HOTEL cycle performs each action.
# Derived from the operational meaning of the existing statuses; it adds no
# state and renames nothing. Exceptions are grouped apart because they are not
# a step in the cycle — see docs/linen-lifecycle-investigation.md §3.
ACTION_CUSTODY: dict = {
    "collect": "hotel",
    "linen_out": "hotel",
    "receive": "laundry",
    "start_wash": "laundry",
    "complete_wash": "laundry",
    "press": "laundry",
    "ready": "laundry",
    "deliver": "laundry",
    "retire": "laundry",
    "mark_missing": "exception",
    "mark_damaged": "exception",
}

CUSTODY_GROUPS: list = [
    {
        "custody": "hotel",
        "label": "Hotel Hands",
        "description": "Linens leaving a hotel for the laundry",
    },
    {
        "custody": "laundry",
        "label": "Laundry Hands",
        "description": "Processing at the laundry and return to the hotel",
    },
    {
        "custody": "exception",
        "label": "Exceptions",
        "description": "Handover discrepancies, recorded without a cycle step",
    },
]

# A retired linen has no further lifecycle; a missing/damaged one does.
TERMINAL_ACTIONS = {"retire"}

# Action labels are UI text but belong next to the action they describe.
ACTION_LABELS: dict = {
    "collect": "Collect",
    "linen_out": "Linen Out",
    "receive": "Receive",
    "start_wash": "Start Wash",
    "complete_wash": "Complete Wash",
    "press": "Press",
    "ready": "Ready",
    "deliver": "Deliver",
    "mark_missing": "Mark Missing",
    "mark_damaged": "Mark Damaged",
    "retire": "Retire",
}


def _status_label(status_value: str) -> str:
    """`AT_LAUNDRY` -> `At Laundry`. Humanising here keeps the vocabulary and
    its display name in the same place."""
    return status_value.replace("_", " ").title()


def _transition_catalogue() -> list:
    by_custody: dict = {g["custody"]: [] for g in CUSTODY_GROUPS}
    for action, to_status in ACTION_STATUS_MAP.items():
        by_custody[ACTION_CUSTODY[action]].append(
            LinenTransition(
                action=action,
                label=ACTION_LABELS[action],
                to_status=to_status,
                to_status_label=_status_label(to_status),
                custody=ACTION_CUSTODY[action],
                terminal=action in TERMINAL_ACTIONS,
            )
        )
    return [
        LinenTransitionGroup(**group, transitions=by_custody[group["custody"]])
        for group in CUSTODY_GROUPS
    ]


def _transition_catalogue_for(current_user: dict) -> list:
    """Same vocabulary, filtered to the actions this side may actually submit."""

    allowed = allowed_scan_actions(current_user)
    groups = []
    for group in _transition_catalogue():
        transitions = [t for t in group.transitions if t.action in allowed]
        if transitions:
            groups.append(
                LinenTransitionGroup(
                    custody=group.custody,
                    label=group.label,
                    description=group.description,
                    transitions=transitions,
                )
            )
    return groups


# ============================================================
#  CREATE — single linen
# ============================================================
@router.post("", status_code=status.HTTP_201_CREATED)
async def create_linen(
    payload: LinenCreate,
    current_user: dict = Depends(require_capability("linen:write")),
):
    now = datetime.now(timezone.utc)
    laundry_id = resolve_laundry_id(current_user)
    scope_key, code, item = _structured_scope(
        laundry_id=laundry_id,
        category=payload.category,
        item_type=payload.item_type,
        hotel_code=payload.hotel_code,
        hotel_id=payload.hotel_id,
    )
    sequence = await _next_structured_sequence(scope_key, payload.start_number)
    linen_id = _structured_id(payload.category, payload.item_type, code, sequence)

    # Ensure uniqueness (retry on collision, max 5 attempts)
    for _ in range(5):
        existing = await linens_collection.find_one({"linen_id": linen_id})
        if not existing:
            break
        sequence = await _next_structured_sequence(scope_key, payload.start_number)
        linen_id = _structured_id(payload.category, payload.item_type, code, sequence)

    doc = {
        "laundry_id": laundry_id,
        "linen_id": linen_id,
        "category": payload.category,
        "item_type": payload.item_type,
        "description": payload.description,
        "size": payload.size,
        "color": payload.color,
        "client_name": payload.client_name,
        "client_name_search": get_search_token(payload.client_name),
        "department": payload.department,
        "hotel_id": payload.hotel_id,
        "hotel_code": code,
        "item_code": item,
        "status": "IN_STOCK",
        "condition": "NEW",
        "location": None,
        "wash_count": 0,
        "last_washed_date": None,
        "last_scanned_date": None,
        "retirement_date": None,
        "notes": payload.notes,
        "created_at": now,
        "updated_at": now,
    }

    result = await linens_collection.insert_one(doc)
    doc["_id"] = result.inserted_id

    await _log_audit(current_user.get("user_id", ""), "create", "linen", str(result.inserted_id))
    await _note_change(laundry_id, "create")

    return _serialize(doc)


# ============================================================
#  CREATE — bulk linens
# ============================================================
@router.post("/bulk", status_code=status.HTTP_201_CREATED)
async def create_linen_bulk(
    payload: LinenBulkCreate,
    current_user: dict = Depends(require_capability("linen:write")),
):
    now = datetime.now(timezone.utc)
    laundry_id = resolve_laundry_id(current_user)
    created = []
    linen_ids = set()

    scope_key, code, item = _structured_scope(
        laundry_id=laundry_id,
        category=payload.category,
        item_type=payload.item_type,
        hotel_code=payload.hotel_code,
        hotel_id=payload.hotel_id,
    )

    for _ in range(payload.quantity):
        # Generate unique ID
        for _attempt in range(10):
            sequence = await _next_structured_sequence(scope_key, payload.start_number)
            lid = _structured_id(payload.category, payload.item_type, code, sequence)
            if lid not in linen_ids:
                existing = await linens_collection.find_one({"linen_id": lid})
                if not existing:
                    linen_ids.add(lid)
                    break
        else:
            raise HTTPException(status_code=500, detail="Failed to generate unique linen ID after 10 attempts")

        doc = {
            "laundry_id": laundry_id,
            "linen_id": lid,
            "category": payload.category,
            "item_type": payload.item_type,
            "description": payload.description,
            "size": payload.size,
            "color": payload.color,
            "client_name": payload.client_name,
            "department": payload.department,
            "hotel_id": payload.hotel_id,
            "hotel_code": code,
            "item_code": item,
            "status": "IN_STOCK",
            "condition": "NEW",
            "location": None,
            "wash_count": 0,
            "last_washed_date": None,
            "last_scanned_date": None,
            "retirement_date": None,
            "notes": payload.notes,
            "created_at": now,
            "updated_at": now,
        }
        result = await linens_collection.insert_one(doc)
        doc["_id"] = result.inserted_id
        created.append(_serialize(doc))

    await _log_audit(current_user.get("user_id", ""), "bulk_create", "linen", f"count={len(created)}")
    await _note_change(laundry_id, "bulk_create")

    return {"items": created, "count": len(created)}


# ============================================================
#  LIVE CLOCK — other sessions poll this to refetch instantly
# ============================================================
@router.get("/live-clock")
async def get_live_clock(
    current_user: dict = Depends(require_capability("linen:read")),
):
    laundry_id = resolve_laundry_id(current_user)
    return {"clock": await read_live_clock(laundry_id)}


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
#  LIST linens
# ============================================================
@router.get("", response_model=LinenListResponse)
async def list_linens(
    search: Optional[str] = Query(None),
    category: Optional[str] = Query(None),
    status_filter: Optional[str] = Query(None, alias="status"),
    client_name: Optional[str] = Query(None),
    condition: Optional[str] = Query(None),
    sort_by: str = Query("created_at"),
    sort_order: str = Query("desc"),
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=5000),
    current_user: dict = Depends(require_capability("linen:read")),
):
    query: dict = {}
    if search:
        pattern = _search_pattern(search)
        query["$or"] = [
            {"linen_id": {"$regex": pattern, "$options": "i"}},
            {"item_type": {"$regex": pattern, "$options": "i"}},
            {"client_name": {"$regex": pattern, "$options": "i"}},
            {"description": {"$regex": pattern, "$options": "i"}},
        ]
    if category:
        query["category"] = category
    if status_filter:
        query["status"] = status_filter
    if client_name:
        query["client_name"] = {"$regex": _search_pattern(client_name), "$options": "i"}
    if condition:
        query["condition"] = condition

    sort_dir = 1 if sort_order == "asc" else -1
    valid_sorts = {"created_at", "linen_id", "category", "status", "client_name", "wash_count", "last_scanned_date", "updated_at"}
    sort_field = sort_by if sort_by in valid_sorts else "created_at"

    query = scoped_query(query, resolve_laundry_id(current_user))
    total = await linens_collection.count_documents(query)
    cursor = linens_collection.find(query).sort(sort_field, sort_dir).skip(skip).limit(limit)
    items = []
    async for doc in cursor:
        items.append(_serialize(doc))

    return LinenListResponse(items=items, total=total)


# ============================================================
#  GET single linen
# ============================================================
@router.get("/{doc_id}")
async def get_linen(
    doc_id: str,
    current_user: dict = Depends(require_capability("linen:read")),
):
    oid = _parse_object_id(doc_id)
    _, doc = await _owned_linen(oid, current_user)
    profile = _serialize(dict(doc))

    # Keep the flat projection older clients read, and add the named envelope
    # the scanner uses. `history` is the same event collection already published
    # by /linens/{id}/events — never a second copy of the state.
    history: list[dict] = []
    cursor = (
        linen_events_collection.find({"linen_id": profile.get("linen_id")})
        .sort("timestamp", -1)
        .limit(50)
    )
    async for event in cursor:
        history.append(_serialize(dict(event)))
    return {**profile, "profile": profile, "history": history}


@compat_router.get("/items/{doc_id}")
async def get_linen_profile(
    doc_id: str,
    current_user: dict = Depends(require_capability("linen:read")),
):
    """Scanner alias for the single-linen projection."""

    return await get_linen(doc_id, current_user)


# ============================================================
#  GET linen by its structured tag ID (ITEM+HOTEL-SERIES NUMBER CHECK)
# ============================================================
@router.get("/by-code/{linen_code}")
async def get_linen_by_code(
    linen_code: str,
    current_user: dict = Depends(require_capability("linen:read")),
):
    laundry_id = resolve_laundry_id(current_user)
    code = str(linen_code or "").strip().upper()
    if not is_valid_structured_id(code):
        raise HTTPException(status_code=400, detail="Unsupported tag code format")

    # Scoped in the query, not filtered afterwards. An unscoped lookup reads
    # whichever document Mongo returns first, so a code that also exists in
    # another laundry could shadow this laundry's own tag and 404 it.
    doc = await linens_collection.find_one(
        scoped_query({"linen_id": code}, laundry_id)
    )
    if not doc:
        raise HTTPException(status_code=404, detail="Linen not found")
    assert_same_laundry(doc, laundry_id, "Linen")

    # Update last_scanned_date
    now = datetime.now(timezone.utc)
    await linens_collection.update_one(
        owned_filter(doc["_id"], laundry_id),
        {"$set": {"last_scanned_date": now, "updated_at": now}},
    )
    doc["last_scanned_date"] = now
    # No clock bump: a lookup changes no tracked field. Bumping here made every
    # scan force a refetch on every screen in the laundry for no state change.
    return _serialize(doc)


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
#  UPDATE linen
# ============================================================
@router.patch("/{doc_id}")
async def update_linen(
    doc_id: str,
    payload: LinenUpdate,
    current_user: dict = Depends(require_capability("linen:write")),
):
    oid = _parse_object_id(doc_id)
    updates = payload.model_dump(exclude_unset=True)
    if not updates:
        raise HTTPException(status_code=400, detail="No fields to update")
    updates["updated_at"] = datetime.now(timezone.utc)

    laundry_id = resolve_laundry_id(current_user)
    await _owned_linen(oid, current_user)
    result = await linens_collection.update_one(owned_filter(oid, laundry_id), {"$set": updates})
    if result.matched_count == 0:
        raise HTTPException(status_code=404, detail="Linen not found")

    doc = await linens_collection.find_one({"_id": oid})
    await _log_audit(
        current_user.get("user_id") or current_user.get("auth_id", ""),
        "update",
        "linen",
        doc_id,
        laundry_id,
    )
    await _note_change(laundry_id, "update")
    return _serialize(doc)


# ============================================================
#  DELETE linen
# ============================================================
@router.delete("/{doc_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_linen(
    doc_id: str,
    current_user: dict = Depends(require_capability("linen:write")),
):
    oid = _parse_object_id(doc_id)
    laundry_id, _ = await _owned_linen(oid, current_user)
    # Bump the version while the document still exists, then remove it and
    # enqueue a DELETE so the SECONDARY replica drops the record too.
    try:
        new_version = await bump_version("linen", oid)
    except KeyError:
        raise HTTPException(status_code=404, detail="Linen not found")
    result = await linens_collection.delete_one(owned_filter(oid, laundry_id))
    if result.deleted_count == 0:
        raise HTTPException(status_code=404, detail="Linen not found")
    await enqueue_delete("linen", oid, new_version)
    await _log_audit(
        current_user.get("user_id") or current_user.get("auth_id", ""),
        "delete",
        "linen",
        doc_id,
        laundry_id,
    )
    await _note_change(laundry_id, "delete")


# ============================================================
#  SCAN / ACTION — update status and create event
# ============================================================
@router.post("/{doc_id}/scan")
async def scan_linen(
    doc_id: str,
    payload: LinenScanAction,
    current_user: dict = Depends(require_linen_scan_access),
):
    oid = _parse_object_id(doc_id)
    # Resolve the tenant owner first: a cross-laundry id must stay a 404
    # regardless of which side scan action the caller submitted.
    laundry_id, doc = await _owned_linen(oid, current_user)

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

    update_filter = owned_filter(oid, laundry_id)
    update_filter.update(_linen_state_filter(doc))
    result = await linens_collection.update_one(update_filter, {"$set": update_fields})
    if result.matched_count == 0:
        raise HTTPException(
            status_code=409,
            detail="Linen changed during this scan. Refresh its status and try again.",
        )

    # Create event record (audit trail — never overwritten)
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
    }
    await linen_events_collection.insert_one(event_doc)

    await _note_change(laundry_id, f"scan:{action}")
    audit_written = await _log_audit(
        current_user.get("user_id", ""), f"scan:{action}", "linen", doc_id
    )
    if not audit_written:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=(
                "Linen status and scan history were saved, but the central audit "
                "log is unavailable. Do not retry this scan."
            ),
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
):
    """Scanner alias of `/linens/{doc_id}/scan`; no second lifecycle writer."""

    return await scan_linen(doc_id, payload, current_user)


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
):
    # Same gate and alias resolution as the single scan: a batch must not be a
    # way around the side check.
    action_lower = assert_scan_action_allowed(current_user, action)
    to_status = ACTION_STATUS_MAP.get(action_lower)
    if not to_status:
        raise HTTPException(status_code=400, detail=f"Unknown action: {action}")

    now = datetime.now(timezone.utc)
    laundry_id = resolve_laundry_id(current_user)
    policy = await load_transition_policy(current_user)
    mode = violation_mode(policy)
    results = []
    errors = []
    warnings = []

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

        update_filter = owned_filter(doc["_id"], laundry_id)
        update_filter.update(_linen_state_filter(doc))
        update_result = await linens_collection.update_one(
            update_filter, {"$set": update_fields}
        )
        if update_result.matched_count == 0:
            errors.append(
                {
                    "linen_id": code,
                    "error": "Linen changed during this scan. Refresh its status and retry the item.",
                }
            )
            continue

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
        }
        await linen_events_collection.insert_one(event_doc)
        result_row = {"linen_id": code, "from_status": from_status, "to_status": to_status}
        if policy_warning:
            result_row["warning"] = policy_warning
        results.append(result_row)

    if results:
        await _note_change(laundry_id, f"bulk_scan:{action}")
    audit_written = await _log_audit(
        current_user.get("user_id", ""),
        f"bulk_scan:{action}",
        "linen",
        f"count={len(results)}",
    )
    if not audit_written:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=(
                "Some linen scans may have been saved, but the central audit log "
                "is unavailable. Do not retry the batch; verify each linen status."
            ),
        )

    return {
        "processed": results,
        "errors": errors,
        "total_processed": len(results),
        "total_errors": len(errors),
        "warnings": warnings,
    }


# ============================================================
#  EVENTS — history for a linen
# ============================================================
@router.get("/{doc_id}/events", response_model=LinenEventListResponse)
async def get_linen_events(
    doc_id: str,
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=500),
    current_user: dict = Depends(require_capability("linen:read")),
):
    oid = _parse_object_id(doc_id)
    _, doc = await _owned_linen(oid, current_user)

    query = {"linen_id": doc["linen_id"]}
    total = await linen_events_collection.count_documents(query)
    cursor = linen_events_collection.find(query).sort("timestamp", -1).skip(skip).limit(limit)
    items = []
    async for evt in cursor:
        items.append(_serialize(evt))

    return LinenEventListResponse(items=items, total=total)


# ============================================================
#  STATS — dashboard summary
# ============================================================
@router.get("/stats/summary", response_model=LinenStats)
async def get_linen_stats(
    current_user: dict = Depends(require_capability("linen:read")),
):
    laundry_id = resolve_laundry_id(current_user)
    match = scoped_query({}, laundry_id)
    pipeline = (
        [{"$match": match}] if match else []
    ) + [
        {"$group": {
            "_id": "$status",
            "count": {"$sum": 1},
            "wash_total": {"$sum": "$wash_count"},
        }}
    ]
    results = await linens_collection.aggregate(pipeline).to_list(100)

    status_counts = {}
    total_wash = 0
    for r in results:
        status_counts[r["_id"]] = r["count"]
        total_wash += r.get("wash_total", 0)

    total = sum(status_counts.values())

    # Recently scanned (last 24h)
    yesterday = datetime.now(timezone.utc) - timedelta(hours=24)
    recently = await linens_collection.count_documents(
        scoped_query({"last_scanned_date": {"$gte": yesterday}}, laundry_id)
    )

    return LinenStats(
        total=total,
        in_stock=status_counts.get("IN_STOCK", 0),
        at_client=status_counts.get("AT_CLIENT", 0),
        collected=status_counts.get("COLLECTED", 0),
        at_laundry=status_counts.get("AT_LAUNDRY", 0),
        washing=status_counts.get("WASHING", 0),
        drying=status_counts.get("DRYING", 0),
        pressing=status_counts.get("PRESSING", 0),
        ready=status_counts.get("READY", 0),
        delivered=status_counts.get("DELIVERED", 0),
        missing=status_counts.get("MISSING", 0),
        damaged=status_counts.get("DAMAGED", 0),
        retired=status_counts.get("RETIRED", 0),
        total_wash_cycles=total_wash,
        recently_scanned=recently,
    )


# ============================================================
#  TAG GENERATION — create linens and return their IDs
# ============================================================
@router.post("/generate-tags", status_code=status.HTTP_201_CREATED)
async def generate_linen_tags(
    payload: LinenTagGenerate,
    current_user: dict = Depends(require_capability("linen:write")),
):
    now = datetime.now(timezone.utc)
    laundry_id = resolve_laundry_id(current_user)
    created = []
    linen_ids = set()

    scope_key, code, item = _structured_scope(
        laundry_id=laundry_id,
        category=payload.category,
        item_type=payload.item_type,
        hotel_code=payload.hotel_code,
        hotel_id=payload.hotel_id,
    )

    for _ in range(payload.quantity):
        for _attempt in range(10):
            sequence = await _next_structured_sequence(scope_key, payload.start_number)
            lid = _structured_id(payload.category, payload.item_type, code, sequence)
            if lid not in linen_ids:
                existing = await linens_collection.find_one({"linen_id": lid})
                if not existing:
                    linen_ids.add(lid)
                    break
        else:
            raise HTTPException(status_code=500, detail="Failed to generate unique ID")

        doc = {
            "laundry_id": laundry_id,
            "linen_id": lid,
            "category": payload.category,
            "item_type": payload.item_type,
            "description": None,
            "size": payload.size,
            "color": payload.color,
            "client_name": payload.client_name,
            "department": payload.department,
            "hotel_id": payload.hotel_id,
            "hotel_code": code,
            "item_code": item,
            "status": "IN_STOCK",
            "condition": "NEW",
            "location": None,
            "wash_count": 0,
            "last_washed_date": None,
            "last_scanned_date": None,
            "retirement_date": None,
            "notes": None,
            "created_at": now,
            "updated_at": now,
        }
        result = await linens_collection.insert_one(doc)
        doc["_id"] = result.inserted_id
        created.append(_serialize(doc))

    await _log_audit(current_user.get("user_id", ""), "generate_tags", "linen", f"count={len(created)}")
    await _note_change(laundry_id, "generate_tags")

    return {"items": created, "count": len(created)}


@client_router.get("/linens")
async def list_hotel_linens(
    search: Optional[str] = Query(None, max_length=MAX_SEARCH_LENGTH),
    status_filter: Optional[str] = Query(None, alias="status"),
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=500),
    scope: dict = Depends(resolve_hotel_scope),
):
    query: dict = {}
    if status_filter:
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
    payload: LinenScanAction,
    current_user: dict = Depends(get_current_client),
):
    scope = resolve_hotel_scope(current_user)
    doc, owner_query = await _hotel_linen_by_code(linen_code, scope)
    action = assert_scan_action_allowed(current_user, payload.action)
    to_status = ACTION_STATUS_MAP.get(action)
    if not to_status:
        raise HTTPException(status_code=400, detail=f"Unknown action: {action}")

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
    result = await linens_collection.update_one(
        update_filter,
        {
            "$set": {
                "status": to_status,
                "last_scanned_date": now,
                "updated_at": now,
            }
        },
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
