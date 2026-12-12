"""Backward-compatible shim — implementation lives in ``ll_common``.

Canonical source: ``system-manegment/ll_common`` (synced by
``scripts/sync_ll_common.sh``). This module forwards attribute access to
the vendored implementation so existing imports keep working.
"""
from .ll_common import rate_limit_store as _impl

__all__ = [
    "AsyncRateLimitStore",
    "RateLimitStore",
]

AsyncRateLimitStore = _impl.AsyncRateLimitStore
RateLimitStore = _impl.AsyncRateLimitStore

def __getattr__(name: str):
    return getattr(_impl, name)
