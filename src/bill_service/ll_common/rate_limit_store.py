"""Distributed fixed-window rate-limit counters.

MongoDB is the shared store so limits hold across serverless instances;
a bounded in-memory fallback keeps limiting active during a DB outage.
Set ``RATE_LIMIT_STORE=memory`` to force the local path (tests/dev).

Two flavours are provided:

- :class:`RateLimitStore` — synchronous pymongo backend; calls run in a
  worker thread so the event loop stays free (user/quotation/worker).
- :class:`AsyncRateLimitStore` — native motor backend (bill/laundry).

Both expose ``async def hit(key, limit, window_seconds) -> (allowed,
retry_after)`` and accept an optional collection override for tests.
"""

import asyncio
import logging
import os
import time
from datetime import datetime, timezone

from pymongo import ReturnDocument

logger = logging.getLogger(__name__)

_MEMORY_MAX_KEYS = 20000


def _mongo_enabled() -> bool:
    return os.getenv("RATE_LIMIT_STORE", "mongo").strip().lower() != "memory"


def _default_collection():
    """Resolve the service's counter collection lazily.

    ``rate_limit_counters_collection`` is a module attribute in the
    pymongo/motor services and a callable in laundry-management; handle
    both. Imported lazily so tests can swap the handle after import and to
    avoid a circular import with ``database.main_db``.
    """
    from ..database.main_db import rate_limit_counters_collection

    handle = rate_limit_counters_collection
    if callable(handle):
        try:
            return handle()
        except TypeError:
            # The imported name is already a Collection instance in some
            # deployments; calling it is not supported there.
            return handle
    return handle


class _MemoryFallback:
    """Bounded local fallback — same fixed-window semantics as Mongo."""

    def __init__(self):
        self._mem: dict[str, list] = {}

    def hit(self, key: str, limit: int, window_seconds: int):
        now = time.time()
        window_id = int(now // window_seconds)
        mem = self._mem
        if len(mem) > _MEMORY_MAX_KEYS:
            for stale in [k for k, v in mem.items() if v[0] != window_id]:
                del mem[stale]
            if len(mem) > _MEMORY_MAX_KEYS:
                mem.clear()
        entry = mem.get(key)
        if entry is None or entry[0] != window_id:
            entry = [window_id, 0]
            mem[key] = entry
        entry[1] += 1
        if entry[1] <= limit:
            return True, 0.0
        retry_after = max(1.0, (window_id + 1) * window_seconds - now)
        return False, retry_after


class _StoreBase:
    def __init__(self, collection=None):
        self._collection = collection
        self._memory = _MemoryFallback()

    def _coll(self):
        if self._collection is not None:
            return self._collection
        return _default_collection()

    @staticmethod
    def _window(key: str, window_seconds: int):
        now = time.time()
        window_id = int(now // window_seconds)
        return now, window_id, f"{key}:{window_id}"

    @staticmethod
    def _expire_at(window_id: int, window_seconds: int):
        return datetime.fromtimestamp(
            (window_id + 2) * window_seconds, tz=timezone.utc
        )

    @staticmethod
    def _verdict(count: int, limit: int, now: float, window_id: int, window_seconds: int):
        if count <= limit:
            return True, 0.0
        retry_after = max(1.0, (window_id + 1) * window_seconds - now)
        return False, retry_after


class RateLimitStore(_StoreBase):
    """Synchronous pymongo backend; calls run in a worker thread."""

    async def hit(self, key: str, limit: int, window_seconds: int = 60):
        if _mongo_enabled():
            try:
                return await asyncio.to_thread(
                    self._mongo_hit, key, limit, window_seconds
                )
            except Exception:
                logger.exception("rate-limit store unavailable; using memory fallback")
        return self._memory.hit(key, limit, window_seconds)

    def _mongo_hit(self, key: str, limit: int, window_seconds: int):
        now, window_id, doc_key = self._window(key, window_seconds)
        coll = self._coll()
        doc = coll.find_one_and_update(
            {"_id": doc_key},
            {
                "$inc": {"count": 1},
                "$setOnInsert": {"expire_at": self._expire_at(window_id, window_seconds)},
            },
            upsert=True,
            return_document=ReturnDocument.AFTER,
        )
        count = int((doc or {}).get("count", 1))
        return self._verdict(count, limit, now, window_id, window_seconds)


class AsyncRateLimitStore(_StoreBase):
    """Native motor backend for async services."""

    async def hit(self, key: str, limit: int, window_seconds: int = 60):
        if _mongo_enabled():
            try:
                return await self._mongo_hit(key, limit, window_seconds)
            except Exception:
                logger.exception("rate-limit store unavailable; using memory fallback")
        return self._memory.hit(key, limit, window_seconds)

    async def _mongo_hit(self, key: str, limit: int, window_seconds: int):
        now, window_id, doc_key = self._window(key, window_seconds)
        coll = self._coll()
        doc = await coll.find_one_and_update(
            {"_id": doc_key},
            {
                "$inc": {"count": 1},
                "$setOnInsert": {"expire_at": self._expire_at(window_id, window_seconds)},
            },
            upsert=True,
            return_document=ReturnDocument.AFTER,
        )
        count = int((doc or {}).get("count", 1))
        return self._verdict(count, limit, now, window_id, window_seconds)
