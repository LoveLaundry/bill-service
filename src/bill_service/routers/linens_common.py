"""Shared helpers, constants and router(s) for `linens`.

Split from `linens.py`; feature modules import from here and
`linens.py` re-exports attributes via ``__getattr__``.
"""
import logging
import re
from ..crypto_helper import get_search_token
from ..database.main_db import linen_events_collection, linen_tag_sequences_collection, linens_collection
from ..live_clock import bump_live_clock
from ..models import LinenTransition, LinenTransitionGroup
from ..scan_policy import allowed_scan_actions
from ..services.tag_identity import is_valid_structured_id, item_code, owner_code, structured_linen_id
from ..tenancy import assert_same_laundry, resolve_laundry_id, scoped_query
from bson import ObjectId
from bson.errors import InvalidId
from fastapi import APIRouter, HTTPException, status
from pymongo.errors import PyMongoError
from typing import Optional

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/linens", tags=["linens"])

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
    doc.pop("_pending_scan_event", None)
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
    if hotel_id:
        owner_filter = {"$or": [{"hotel_id": hotel_id}, legacy_hotel]}
    else:
        # Name-only sessions (accounts not yet linked to a registry entity)
        # resolve by name alone — the same rule `_client_query` applies to
        # bills. Requiring `hotel_id` to be absent would hide every tag the
        # tag generator stamps with a registry id.
        owner_filter = name_filter
    filters = [owner_filter]
    if query:
        filters.append(dict(query))
    return scoped_query({"$and": filters}, scope["laundry_id"])


async def _hotel_linen_by_code(code: str, scope: dict) -> tuple[dict, dict]:
    linen_code = str(code or "").strip().upper()
    # The hotel portal also resolves labels printed before checksummed tags
    # existed (`LL-0001`, `LL-7K4P92`, `BSG-00001`). Staff scanning routes stay
    # strict: this relaxed path is only used by `/client-portal/linens/...`.
    legacy_tag = re.fullmatch(r"(?:LL-[A-Z0-9]{4,12}|[A-Z]{2,5}-\d{4,8})", linen_code)
    if not is_valid_structured_id(linen_code) and not legacy_tag:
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
    audit_id=None,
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
        audit_id=audit_id,
    )


def _linen_state_filter(doc: dict) -> dict:
    """Match the exact state read before a scan to prevent stale transitions."""
    state_filter = {
        "status": doc["status"] if "status" in doc else {"$exists": False},
        "updated_at": doc["updated_at"] if "updated_at" in doc else {"$exists": False},
    }
    return state_filter


_PENDING_SCAN_EVENT = "_pending_scan_event"


def _scan_request_key(request) -> str | None:
    if request is None:
        return None
    key = str(request.headers.get("X-Idempotency-Key") or "").strip()
    if len(key) > 128:
        raise HTTPException(status_code=400, detail="Invalid X-Idempotency-Key header.")
    return key or None


async def _find_scan_event(
    laundry_id: str, linen_id: str, actor_id: str, request_key: str | None
) -> dict | None:
    if not request_key:
        return None
    return await linen_events_collection.find_one(
        {
            "laundry_id": laundry_id,
            "linen_id": linen_id,
            "actor_id": actor_id,
            "idempotency_key": request_key,
        }
    )


async def _flush_pending_scan_event(linen_id) -> bool:
    """Persist a scan event and its audit row before releasing the linen."""
    doc = await linens_collection.find_one(
        {"_id": linen_id, _PENDING_SCAN_EVENT: {"$exists": True}}
    )
    if not doc:
        return False

    pending = doc[_PENDING_SCAN_EVENT]
    event = pending["event"]
    try:
        await linen_events_collection.update_one(
            {"_id": event["_id"]},
            {"$setOnInsert": event},
            upsert=True,
        )

        audit = pending["audit"]
        audit_written = await _log_audit(
            audit["user_id"],
            audit["action"],
            audit["entity"],
            audit["entity_id"],
            audit["laundry_id"],
            audit["details"],
            audit_id=event["_id"],
        )
        if not audit_written:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=(
                    "Linen status was saved, but its scan audit is pending recovery. "
                    "Do not retry this scan; recovery will resume automatically."
                ),
            )

        if pending.get("change_reason"):
            await _note_change(doc["laundry_id"], pending["change_reason"])
        await linens_collection.update_one(
            {
                "_id": linen_id,
                f"{_PENDING_SCAN_EVENT}.event._id": event["_id"],
            },
            {"$unset": {_PENDING_SCAN_EVENT: ""}},
        )
    except PyMongoError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=(
                "Linen status was saved, but its scan history is pending recovery. "
                "Do not resubmit this scan; refresh before continuing."
            ),
        ) from exc
    return True


async def _write_scan_transition(
    owner_filter: dict,
    doc: dict,
    update_fields: dict,
    event: dict,
    audit: dict,
    change_reason: str | None,
    request_key: str | None = None,
) -> bool:
    """Save state and a recoverable event marker in one linen-document write."""
    event["_id"] = ObjectId()
    if request_key:
        event["idempotency_key"] = request_key
    update_filter = dict(owner_filter)
    update_filter.update(_linen_state_filter(doc))
    update_filter[_PENDING_SCAN_EVENT] = {"$exists": False}
    pending = {
        "event": event,
        "audit": audit,
        "change_reason": change_reason,
    }

    result = await linens_collection.update_one(
        update_filter,
        {"$set": {**update_fields, _PENDING_SCAN_EVENT: pending}},
    )
    if result.matched_count == 0:
        return False

    try:
        await _flush_pending_scan_event(doc["_id"])
    except PyMongoError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=(
                "Linen status was saved, but its scan history is pending recovery. "
                "Do not resubmit this scan; refresh before continuing."
            ),
        ) from exc
    return True


async def drain_pending_scan_events(limit: int = 200) -> dict:
    """Retry scan journal/audit writes left pending by an interrupted request."""
    cursor = linens_collection.find(
        {_PENDING_SCAN_EVENT: {"$exists": True}}
    ).limit(limit)
    attempted = 0
    recovered = 0
    failures = 0
    async for doc in cursor:
        attempted += 1
        try:
            if await _flush_pending_scan_event(doc["_id"]):
                recovered += 1
        except HTTPException as exc:
            failures += 1
            logger.warning(
                "pending linen scan recovery failed for %s: %s",
                doc.get("_id"),
                exc.detail,
            )
        except PyMongoError:
            failures += 1
            logger.exception(
                "pending linen scan database recovery failed for %s",
                doc.get("_id"),
            )

    pending = await linens_collection.count_documents(
        {_PENDING_SCAN_EVENT: {"$exists": True}}
    )
    return {
        "attempted": attempted,
        "recovered": recovered,
        "failures": failures,
        "pending": pending,
    }


# --- Handoffs: linens scanned against a gate pass or delivery ---
# The hotel portal and the staff linens screen show the same journal rows, so
# the reference parsing, the item projection and the paged query live here once.

def _handoff_references(gate_pass_id: Optional[str], delivery_id: Optional[str]) -> list[dict]:
    """Reference filters for a handoff listing; at least one is required."""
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
    return references


def _handoff_item(event: dict) -> dict:
    """Compact journal row: who moved which tag, from where to where, when."""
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


async def _handoff_page(
    references: list[dict],
    laundry_id: str,
    *,
    extra_filter: Optional[dict] = None,
    skip: int = 0,
    limit: int = 50,
) -> dict:
    """Newest-first page of handoff events, always bounded to one laundry."""
    clauses = [{"$or": references}]
    if extra_filter:
        clauses.append(extra_filter)
    query = scoped_query({"$and": clauses}, laundry_id)
    total = await linen_events_collection.count_documents(query)
    cursor = (
        linen_events_collection.find(query)
        .sort("timestamp", -1)
        .skip(skip)
        .limit(limit)
    )
    items = [_handoff_item(event) async for event in cursor]
    return {"total": total, "skip": skip, "limit": limit, "items": items}


# Who holds a linen, as status groups. Both the hotel portal and the staff
# inventory offer these as one filter, so the mapping lives here rather than in
# either router.
CUSTODY_STATUSES = {
    "hotel": ["IN_STOCK", "AT_CLIENT"],
    "laundry": ["COLLECTED", "AT_LAUNDRY", "WASHING", "DRYING", "PRESSING", "READY", "DELIVERED"],
    "exception": ["MISSING", "DAMAGED"],
    "retired": ["RETIRED"],
}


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
    # Hotel-side receipt confirmation: closes the DELIVERED -> AT_CLIENT step
    # the default transition matrix already allows, so linen can re-enter the
    # collection cycle instead of stalling at DELIVERED.
    "confirm_receipt": "AT_CLIENT",
    # Laundry-side recovery: returns found/repaired linen to sellable stock.
    # Without it the MISSING/DAMAGED -> IN_STOCK rules in the policy matrix
    # could never be reached by a scan.
    "restock": "IN_STOCK",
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
    "confirm_receipt": "hotel",
    "restock": "laundry",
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
        "description": "Linens leaving a hotel for the laundry, and deliveries confirmed back",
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
    "confirm_receipt": "Confirm Receipt",
    "restock": "Restock",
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

