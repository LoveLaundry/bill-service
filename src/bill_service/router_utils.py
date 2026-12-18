"""Shared router utilities — deduplicates _serialize, _parse_object_id, log_audit across routers."""

import asyncio
import logging
from collections import deque
from datetime import datetime, timezone
from typing import Optional
from bson import ObjectId
from bson.errors import InvalidId
from fastapi import HTTPException
from pymongo.errors import DuplicateKeyError

from .crypto_helper import decrypt_dict

logger = logging.getLogger(__name__)

# Bounded in-memory fallback for audit entries whose DB write failed. The
# database stays the primary store; this buffer exists so a transient outage
# does not silently lose audit rows — flush_pending_audits() retries them.
_AUDIT_FALLBACK_MAX = 1000
_audit_fallback: deque = deque(maxlen=_AUDIT_FALLBACK_MAX)
_audit_fallback_lock = asyncio.Lock()


async def _insert_audit_once(audit_collection, entry: dict) -> None:
    """Insert an audit row, treating a repeated stable id as already written."""
    try:
        await audit_collection.insert_one(entry)
    except DuplicateKeyError:
        entry_id = entry.get("_id")
        if entry_id is None or not await audit_collection.find_one({"_id": entry_id}):
            raise


def parse_object_id(value: str, label: str = "ID") -> ObjectId:
    """Parse a string to ObjectId, raising 400 on failure."""
    try:
        return ObjectId(value)
    except (InvalidId, Exception):
        raise HTTPException(status_code=400, detail=f"Invalid {label}: {value}")


def serialize(doc: dict, sensitive_fields: list[str]) -> dict:
    """Decrypt a MongoDB document and convert _id to string id."""
    try:
        decrypted = decrypt_dict(doc, sensitive_fields)
    except Exception as e:
        raise HTTPException(
            status_code=500, detail=f"Failed to decrypt document: {str(e)}"
        )
    decrypted["id"] = str(decrypted["_id"])
    del decrypted["_id"]
    return decrypted


async def log_audit(
    auth_id: str,
    action: str,
    entity_type: str,
    entity_id: str,
    details: Optional[dict] = None,
    audit_collection=None,
    laundry_id: Optional[str] = None,
    audit_id: Optional[ObjectId] = None,
) -> bool:
    """Write an audit log entry (the single schema for this service).

    Document keys are canonical (`auth_id` / `entity_type`), plus the legacy
    aliases `user_id` / `entity` that the report UI and older readers still
    render. Writing both keeps one writer while every consumer keeps working.
    Returns False if the write failed — audit loss must be observable.

    0007 audit-log integrity: ``action`` / ``entity_type`` / ``entity_id``
    are the minimum identifying fields of an audit row, so they are
    trimmed and required — a blank value writes nothing and returns False
    (with a warning) instead of persisting a meaningless row that no
    reader can attribute. ``laundry_id`` is likewise trimmed and only
    stamped when non-blank, so tenant visibility (`_audit_visible`) never
    keys on a whitespace tenant. Non-dict ``details`` are preserved under
    a ``value`` key rather than dropped or stored off-schema.
    """
    clean_action = str(action or "").strip()
    clean_entity_type = str(entity_type or "").strip()
    clean_entity_id = str(entity_id or "").strip()
    if not clean_action or not clean_entity_type or not clean_entity_id:
        logging.getLogger(__name__).warning(
            "audit write refused (blank action/entity) action=%r entity_type=%r entity_id=%r",
            action, entity_type, entity_id,
        )
        return False

    if audit_collection is None:
        from .database.main_db import audit_collection as ac
        audit_collection = ac

    _now = datetime.now(timezone.utc)
    # Actor attribution: never write a blank actor. Callers pass
    # ``current_user.get("auth_id", "system")``, which yields None/"" when the
    # claim is present but empty, so normalise centrally at write time.
    actor = str(auth_id or "").strip() or "system"
    if details is None:
        clean_details: dict = {}
    elif isinstance(details, dict):
        clean_details = details
    else:
        clean_details = {"value": details}
    log_entry = {
        "auth_id": actor,
        "user_id": actor,
        "action": clean_action,
        "entity_type": clean_entity_type,
        "entity": clean_entity_type,
        "entity_id": clean_entity_id,
        "details": clean_details,
        "timestamp": _now,
        # Legacy alias for readers still keying on created_at.
        "created_at": _now,
    }
    clean_laundry_id = str(laundry_id or "").strip()
    if clean_laundry_id:
        log_entry["laundry_id"] = clean_laundry_id
    if audit_id is not None:
        log_entry["_id"] = audit_id
    try:
        await _insert_audit_once(audit_collection, log_entry)
        return True
    except Exception:
        logger.exception(
            "audit write failed action=%s entity_type=%s entity_id=%s",
            action, entity_type, entity_id,
        )
        async with _audit_fallback_lock:
            _audit_fallback.append((audit_collection, log_entry))
        # Best-effort background retry; the buffer is the durable fallback.
        try:
            asyncio.get_running_loop().create_task(_retry_audit_write(audit_collection, log_entry))
        except RuntimeError:
            pass
        return False


async def _retry_audit_write(audit_collection, entry: dict) -> None:
    await asyncio.sleep(0.5)
    try:
        await _insert_audit_once(audit_collection, entry)
    except Exception:
        logger.exception(
            "audit retry failed action=%s entity_type=%s entity_id=%s",
            entry.get("action"), entry.get("entity_type"), entry.get("entity_id"),
        )
        return
    # Retry succeeded — drop the buffered copy so flush cannot double-write.
    async with _audit_fallback_lock:
        try:
            _audit_fallback.remove((audit_collection, entry))
        except ValueError:
            pass


async def flush_pending_audits() -> int:
    """Retry buffered audit entries against the DB. Returns entries written.

    Call on shutdown (and from tests) so fallback-buffered rows are not lost
    when the process exits.
    """
    written = 0
    while True:
        async with _audit_fallback_lock:
            if not _audit_fallback:
                return written
            collection, entry = _audit_fallback.popleft()
        try:
            await _insert_audit_once(collection, entry)
            written += 1
        except Exception:
            logger.exception(
                "audit flush failed action=%s entity_type=%s entity_id=%s",
                entry.get("action"), entry.get("entity_type"), entry.get("entity_id"),
            )
            async with _audit_fallback_lock:
                _audit_fallback.append((collection, entry))
            return written
