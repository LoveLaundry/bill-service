"""Idempotency guard for create endpoints.

A client that may retry a POST (network drop, offline queue) sends an
``X-Idempotency-Key`` header. The FIRST request creates the record and
memorizes key -> entity_id. Any retry with the same key returns the
already-created entity instead of creating a duplicate.

Keys are namespaced by user, laundry, entity type, and request path so retries
cannot replay another tenant's or endpoint's record.

Race safety: ``claim`` reserves the key with an atomic ``$setOnInsert``
upsert BEFORE any work runs, so two concurrent requests with the same key
cannot both proceed to create. ``record_created`` then fills in the entity
id on the claimed row. A request that fails must call ``clear`` so the key
is not burned by a request that produced nothing.
"""
import asyncio
import logging
from datetime import datetime, timezone
from typing import Optional

from fastapi import HTTPException, Request
from bson import ObjectId

from ..database.main_db import idempotency_collection
from ..tenancy import LOVE_LAUNDRY_ID

logger = logging.getLogger(__name__)


def _clean_key(request: Request) -> Optional[str]:
    if request is None:
        return None
    key = request.headers.get("X-Idempotency-Key")
    if not key:
        return None
    cleaned = (key or "").strip()
    if not cleaned or len(cleaned) > 128:
        raise HTTPException(status_code=400, detail="Invalid X-Idempotency-Key header.")
    return cleaned


def _get_key(request: Request, user_id: str) -> Optional[str]:
    cleaned = _clean_key(request)
    return f"{user_id}:{cleaned}" if cleaned else None


def _scoped_key(
    request: Request, user_id: str, laundry_id: str, entity_type: str
) -> Optional[str]:
    cleaned = _clean_key(request)
    if not cleaned:
        return None
    path = getattr(getattr(request, "url", None), "path", "")
    return f"{user_id}:{laundry_id}:{entity_type}:{path}:{cleaned}"


async def find_previous(
    request: Request,
    user_id: str,
    laundry_id: str,
    entity_type: str,
    entity_collection,
) -> object:
    """Return the previously created doc for this key, or None.

    ``entity_collection`` is any AsyncIOMotor collection whose docs have
    ObjectId ``_id`` values (raw stored doc, still encrypted as stored).
    """
    key = _scoped_key(request, user_id, laundry_id, entity_type)
    if not key:
        return None
    entry = await idempotency_collection.find_one({"key": key})
    if not entry:
        # Continue honoring records written before tenant/entity namespacing.
        legacy_key = _get_key(request, user_id)
        if legacy_key:
            entry = await idempotency_collection.find_one(
                {"key": legacy_key, "entity_type": entity_type}
            )
    if not entry:
        return None
    if entry.get("entity_type") != entity_type:
        return None
    entity_id = entry.get("entity_id")
    try:
        oid = ObjectId(entity_id)
    except Exception:
        return None
    doc = await entity_collection.find_one({"_id": oid})
    if not doc:
        return None
    doc_laundry_id = doc.get("laundry_id") or LOVE_LAUNDRY_ID
    return doc if doc_laundry_id == laundry_id else None


def scoped_key(
    request: Request, user_id: str, laundry_id: str, entity_type: str
) -> Optional[str]:
    """Public wrapper for batch endpoints that record many ids per key."""
    return _scoped_key(request, user_id, laundry_id, entity_type)


async def _claim_key(key: str, entity_type: str) -> bool:
    """Atomically reserve ``key``; True when this caller won the upsert."""
    try:
        result = await idempotency_collection.update_one(
            {"key": key},
            {
                "$setOnInsert": {
                    "key": key,
                    "entity_type": entity_type,
                    "entity_id": None,
                    "created_at": datetime.now(timezone.utc),
                }
            },
            upsert=True,
        )
    except Exception:
        # A duplicate-key race on upsert means someone else owns the key.
        logger.debug("idempotency claim conflict for %s", key, exc_info=True)
        return False
    return result.upserted_id is not None


async def begin(
    request: Request,
    user_id: str,
    laundry_id: str,
    entity_type: str,
    entity_collection,
) -> tuple[bool, object]:
    """Claim the idempotency key, resolving races with concurrent retries.

    Returns ``(owns_key, replay_doc)``:

    - ``(True, None)`` — this request owns the key and must call
      ``record_created`` on success or ``clear`` on failure.
    - ``(False, doc)`` — a previous request already created the entity;
      ``doc`` is the stored (still-encrypted) record to return as-is.
    - ``(False, None)`` — no ``X-Idempotency-Key`` header was sent; proceed
      without idempotency protection.

    Raises 409 when the key is owned by a request that is still in flight.
    """
    key = _scoped_key(request, user_id, laundry_id, entity_type)
    if not key:
        return False, None
    if await _claim_key(key, entity_type):
        return True, None

    # The key exists: either a finished create to replay, an in-flight
    # request, or a failed one whose owner is about to clear the key.
    for _ in range(10):
        existing = await find_previous(
            request, user_id, laundry_id, entity_type, entity_collection
        )
        if existing is not None:
            return False, existing
        entry = await idempotency_collection.find_one({"key": key})
        if entry is None:
            # Owner failed and cleared — the retry may take the key over.
            if await _claim_key(key, entity_type):
                return True, None
            continue
        await asyncio.sleep(0.1)
    raise HTTPException(
        status_code=409,
        detail="A request with this idempotency key is still being processed.",
    )


async def record_created(
    request: Request,
    user_id: str,
    entity_type: str,
    entity_id: str,
    laundry_id: str,
) -> None:
    """Memorize key -> entity after a successful create.

    Uses an upsert so it completes a row reserved by ``claim`` and still
    records keys for callers that never claimed (legacy flow).
    """
    key = _scoped_key(request, user_id, laundry_id, entity_type)
    if not key:
        return
    try:
        await idempotency_collection.update_one(
            {"key": key},
            {
                "$set": {
                    "entity_type": entity_type,
                    "entity_id": entity_id,
                },
                "$setOnInsert": {
                    "key": key,
                    "created_at": datetime.now(timezone.utc),
                },
            },
            upsert=True,
        )
    except Exception:
        # Duplicate key insert (concurrent retry already recorded) — fine.
        logger.debug("idempotency record_created conflict for %s", key, exc_info=True)


async def clear(
    request: Request, user_id: str, laundry_id: str, entity_type: str
) -> None:
    """Forget a key whose create was rolled back.

    Without this, a request that lost a concurrency check would burn its
    idempotency key and every later retry would resolve to nothing.
    """
    key = _scoped_key(request, user_id, laundry_id, entity_type)
    if not key:
        return
    await idempotency_collection.delete_one({"key": key})