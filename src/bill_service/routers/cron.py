"""Cron-triggered maintenance endpoints.

Vercel Cron Jobs invoke these with ``Authorization: Bearer $CRON_SECRET``.
The background sync worker cannot run inside serverless instances, so the
MAIN -> SECONDARY replication queue is drained here instead.
"""
from __future__ import annotations

import hmac
import logging
import os

from fastapi import APIRouter, Header, HTTPException

from ..database.main_db import sync_queue_collection
from ..services import synchronization_service
from .linens_common import drain_pending_scan_events

logger = logging.getLogger(__name__)

router = APIRouter(tags=["cron"])

_ACTIVE_STATUSES = ("PENDING", "SYNCING")


def _authorized(authorization: str) -> bool:
    secret = os.getenv("CRON_SECRET", "").strip()
    if not secret:
        return False
    token = authorization.removeprefix("Bearer ").strip()
    return bool(token) and hmac.compare_digest(token, secret)


@router.get("/cron/sync-drain")
async def sync_drain(authorization: str = Header(default="")):
    """Drain due MAIN -> SECONDARY sync jobs once (Vercel cron entrypoint)."""
    secret_configured = bool(os.getenv("CRON_SECRET", "").strip())
    if not secret_configured:
        # Endpoint is inert until CRON_SECRET is provisioned.
        raise HTTPException(status_code=404, detail="Not found")
    if not _authorized(authorization):
        raise HTTPException(status_code=401, detail="Invalid cron credentials")

    processed = await synchronization_service.drain_due_jobs()
    linen_scans = await drain_pending_scan_events()
    pending = await sync_queue_collection.count_documents(
        {"status": {"$in": list(_ACTIVE_STATUSES)}}
    )
    return {
        "processed": processed,
        "pending": pending,
        "linen_scans": linen_scans,
    }
