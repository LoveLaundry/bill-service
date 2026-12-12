"""Backward-compatible shim — implementation lives in ``ll_common``.

Canonical source: ``system-manegment/ll_common`` (synced by
``scripts/sync_ll_common.sh``). This module forwards attribute access to
the vendored implementation so existing imports keep working.
"""
from .ll_common import error_responses as _impl

__all__ = [
    "BadRequestError",
    "ConflictError",
    "ForbiddenError",
    "NotFoundError",
    "ValidationError",
]

BadRequestError = _impl.BadRequestError
ConflictError = _impl.ConflictError
ForbiddenError = _impl.ForbiddenError
NotFoundError = _impl.NotFoundError
ValidationError = _impl.ValidationError

def __getattr__(name: str):
    return getattr(_impl, name)
