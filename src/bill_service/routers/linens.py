"""`linens` facade.

Core routes remain here; feature routes live in sibling modules
sharing router(s) from `linens_common`. Module attributes
are re-exported through ``__getattr__`` for backward compatibility.
"""
from ..auth_helper import require_capability
from ..crypto_helper import get_search_token
from ..database.main_db import idempotency_collection, linen_events_collection, linens_collection
from ..live_clock import read_live_clock
from ..models import LinenBulkCreate, LinenCreate, LinenCustodyCounts, LinenEventListResponse, LinenListResponse, LinenStats, LinenTagGenerate, LinenUpdate
from ..repositories.main_repository import bump_version, enqueue_delete
from ..services import idempotency
from ..services.tag_identity import is_valid_structured_id
from ..tenancy import assert_same_laundry, owned_filter, resolve_laundry_id, scoped_query
from bson import ObjectId
from datetime import datetime, timedelta, timezone
from fastapi import Depends, HTTPException, Query, Request, status
from typing import Optional
from .linens_common import CUSTODY_STATUSES, _handoff_page, _handoff_references, _log_audit, _next_structured_sequence, _note_change, _owned_linen, _parse_object_id, _search_pattern, _serialize, _structured_id, _structured_scope, compat_router, router
from . import linens_scanning as _linens_scanning
from . import linens_client as _linens_client
from . import linens_common as _linens_common

_FEATURE_MODULES = (_linens_scanning, _linens_client, _linens_common)

def __getattr__(name):
    for _m in _FEATURE_MODULES:
        try:
            return getattr(_m, name)
        except AttributeError:
            pass
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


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


# ============================================================
#  HANDOFFS — linens scanned against a gate pass or delivery
# ============================================================
@router.get("/handoffs")
async def list_linen_handoffs(
    gate_pass_id: Optional[str] = Query(None),
    delivery_id: Optional[str] = Query(None),
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=200),
    current_user: dict = Depends(require_capability("linen:read")),
):
    """Linens scanned against one gate pass or delivery, newest first.

    Staff counterpart of the hotel portal's ``/client-portal/linen-handoffs``:
    same journal rows and item shape, scoped to the caller's laundry.
    """
    references = _handoff_references(gate_pass_id, delivery_id)
    return await _handoff_page(
        references,
        resolve_laundry_id(current_user),
        skip=skip,
        limit=limit,
    )


# ============================================================
#  LIST linens
# ============================================================
@router.get("", response_model=LinenListResponse)
async def list_linens(
    search: Optional[str] = Query(None),
    category: Optional[str] = Query(None),
    status_filter: Optional[str] = Query(None, alias="status"),
    custody_filter: Optional[str] = Query(None, alias="custody"),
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
    custody_value = custody_filter.strip() if isinstance(custody_filter, str) else ""
    if custody_value:
        statuses = CUSTODY_STATUSES.get(custody_value.lower())
        if not statuses:
            raise HTTPException(status_code=400, detail=f"Unknown custody '{custody_filter}'")
        if status_filter:
            wanted = status_filter.strip().upper()
            statuses = [item for item in statuses if item == wanted]
        query["status"] = {"$in": statuses}
    elif status_filter:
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

    # The same grouping the list filter and the hotel portal use. Statuses
    # outside it are reported as `unknown` so the breakdown sums to `total`.
    custody_counts = {
        group: sum(status_counts.get(status_value, 0) for status_value in values)
        for group, values in CUSTODY_STATUSES.items()
    }
    custody_counts["unknown"] = total - sum(custody_counts.values())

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
        custody=LinenCustodyCounts(**custody_counts),
    )


# ============================================================
#  TAG GENERATION — create linens and return their IDs
# ============================================================
@router.post("/generate-tags", status_code=status.HTTP_201_CREATED)
async def generate_linen_tags(
    payload: LinenTagGenerate,
    request: Request,
    current_user: dict = Depends(require_capability("linen:write")),
):
    now = datetime.now(timezone.utc)
    laundry_id = resolve_laundry_id(current_user)

    # Offline-queue replays resend X-Idempotency-Key: return the first batch
    # instead of minting a second set of tags for the same request.
    auth_id = str(current_user.get("auth_id") or current_user.get("user_id") or "")
    batch_key = idempotency.scoped_key(request, auth_id, laundry_id, "linen_tag_batch")
    if batch_key:
        prior = await idempotency_collection.find_one({"key": batch_key})
        prior_ids = [str(i) for i in (prior or {}).get("entity_ids") or []]
        if prior_ids:
            oids = [ObjectId(i) for i in prior_ids if ObjectId.is_valid(i)]
            docs = await linens_collection.find(
                {"_id": {"$in": oids}, "laundry_id": laundry_id}
            ).to_list(length=None)
            by_id = {str(d["_id"]): d for d in docs}
            items = [_serialize(by_id[i]) for i in prior_ids if i in by_id]
            return {"items": items, "count": len(items)}

    created = []
    created_ids = []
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
            "notes": None,
            "created_at": now,
            "updated_at": now,
        }
        result = await linens_collection.insert_one(doc)
        doc["_id"] = result.inserted_id
        created_ids.append(str(result.inserted_id))
        created.append(_serialize(doc))

    if batch_key and created_ids:
        await idempotency_collection.update_one(
            {"key": batch_key},
            {
                "$set": {
                    "entity_type": "linen_tag_batch",
                    "entity_ids": created_ids,
                },
                "$setOnInsert": {"created_at": now},
            },
            upsert=True,
        )

    await _log_audit(current_user.get("user_id", ""), "generate_tags", "linen", f"count={len(created)}")
    await _note_change(laundry_id, "generate_tags")

    return {"items": created, "count": len(created)}

