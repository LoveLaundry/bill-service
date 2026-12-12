"""Tenant isolation for the bills domain.

Implementation lives in ``ll_common.tenancy``; this module re-exports it so
existing imports keep working.
"""
from .ll_common import tenancy as _impl

__all__ = [
    "LOVE_LAUNDRY_ID",
    "ACTIVE",
    "is_platform_context",
    "resolve_laundry_id",
    "laundry_match",
    "scoped_query",
    "assert_same_laundry",
    "owned_filter",
    "stamp_missing_laundry_ids",
    "match_stage",
]

LOVE_LAUNDRY_ID = _impl.LOVE_LAUNDRY_ID
ACTIVE = _impl.ACTIVE
is_platform_context = _impl.is_platform_context
resolve_laundry_id = _impl.resolve_laundry_id
laundry_match = _impl.laundry_match
scoped_query = _impl.scoped_query
assert_same_laundry = _impl.assert_same_laundry
owned_filter = _impl.owned_filter
stamp_missing_laundry_ids = _impl.stamp_missing_laundry_ids
match_stage = _impl.match_stage

def __getattr__(name: str):
    return getattr(_impl, name)
