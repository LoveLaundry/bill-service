"""Role/side authorization for linen scan actions.

The scanner UI locks its action buttons per side, but a browser can always
call the API directly. This module is the server-side authority: every scan
writer resolves the submitted action against the authenticated principal
before it reaches the lifecycle code.

Action names here are the bill-service vocabulary. ``linen_out`` is the
hotel-side outbound scan and normalizes to ``collect`` (the same
``COLLECTED`` transition), so journals and audits keep one canonical action
name. Missing/damaged reports are exceptions noticed at either handover and
are therefore shared.
"""

from __future__ import annotations

from fastapi import Depends, HTTPException, status

from .auth_helper import get_current_user

# Only a hotel/shop client (or a platform support session) may record these.
# `confirm_receipt` closes the return leg: the client scans the delivered tag
# to move DELIVERED -> AT_CLIENT so the linen can be collected again.
HOTEL_SCAN_ACTIONS = frozenset({"collect", "linen_out", "confirm_receipt"})

# Laundry processing, the return to the client, and stock recovery belong to
# the laundry side. `restock` is the only scan that produces IN_STOCK, which
# the transition matrix allows from MISSING and DAMAGED.
LAUNDRY_SCAN_ACTIONS = frozenset(
    {
        "receive",
        "start_wash",
        "complete_wash",
        "press",
        "ready",
        "deliver",
        "restock",
        "retire",
    }
)

# Exceptions can be spotted by either side during a custody handover.
SHARED_EXCEPTION_ACTIONS = frozenset({"mark_missing", "mark_damaged"})

# Compatibility aliases still sent by older scanners. They all resolve to the
# canonical bill-service action, never to a second state transition.
SCAN_ACTION_ALIASES = {
    "linen_out": "collect",
    "linen-out": "collect",
    "linenout": "collect",
}

_PLATFORM_ROLES = frozenset({"PLATFORM_ADMIN", "SUPER_ADMIN"})
_LAUNDRY_ROLES = frozenset(
    {
        "ADMIN",
        "MANAGER",
        "STAFF",
        "LAUNDRY_ADMIN",
        "LAUNDRY_MANAGER",
        "LAUNDRY_STAFF",
    }
)
_HOTEL_ROLES = frozenset({"HOTEL_ADMIN", "HOTEL_MANAGER", "HOTEL_STAFF"})
_SHOP_ROLES = frozenset({"SHOP_ADMIN", "SHOP_MANAGER", "SHOP_STAFF"})


def _values(value) -> set[str]:
    """Flatten a claim that may be a string or a list of strings/dicts."""
    if isinstance(value, str):
        return {value.strip().upper()} if value.strip() else set()
    if isinstance(value, (list, tuple, set)):
        result: set[str] = set()
        for item in value:
            if isinstance(item, str) and item.strip():
                result.add(item.strip().upper())
            elif isinstance(item, dict):
                name = item.get("role") or item.get("role_id") or item.get("name")
                if isinstance(name, str) and name.strip():
                    result.add(name.strip().upper())
        return result
    return set()


def normalise_scan_action(action: str) -> str:
    """Return the canonical bill-service action, resolving compatibility aliases."""

    key = str(action or "").strip().lower().replace("-", "_")
    return SCAN_ACTION_ALIASES.get(key, key)


# US spelling for callers that prefer it; one implementation, one vocabulary.
normalize_scan_action = normalise_scan_action


def scan_side(principal: dict) -> str:
    """Return ``platform``, ``hotel``, ``shop``, ``laundry`` or ``unknown``."""

    if not isinstance(principal, dict):
        return "unknown"
    scope = principal.get("client_scope")
    if not isinstance(scope, dict):
        scope = {}
    if principal.get("token_kind") == "client":
        client_type = str(
            principal.get("client_type") or scope.get("client_type") or ""
        ).strip().upper()
        if client_type == "HOTEL":
            return "hotel"
        if client_type == "SHOP":
            return "shop"
        return "unknown"

    roles = (
        _values(principal.get("role_names"))
        | _values(principal.get("role_ids"))
        | _values(principal.get("role"))
        | _values(principal.get("roles"))
    )
    if roles & _PLATFORM_ROLES or principal.get("platform_admin") or principal.get("support_entry"):
        return "platform"

    if roles & _HOTEL_ROLES:
        return "hotel"
    if roles & _SHOP_ROLES:
        return "shop"

    # A tenant claim establishes data scope, not scan capability. Only explicit
    # laundry roles may use the laundry-side scan actions.
    if roles & _LAUNDRY_ROLES:
        return "laundry"
    return "unknown"


def allowed_scan_actions(principal: dict) -> frozenset[str]:
    """Actions this principal may record, before tenant/state checks."""

    side = scan_side(principal)
    if side == "platform":
        return HOTEL_SCAN_ACTIONS | LAUNDRY_SCAN_ACTIONS | SHARED_EXCEPTION_ACTIONS
    if side in {"hotel", "shop"}:
        return HOTEL_SCAN_ACTIONS | SHARED_EXCEPTION_ACTIONS
    if side == "laundry":
        return LAUNDRY_SCAN_ACTIONS | SHARED_EXCEPTION_ACTIONS
    return frozenset()


def assert_scan_action_allowed(current_user: dict, action: str) -> str:
    """Validate an action and return its canonical lifecycle name.

    Raises 400 for an action outside the known vocabulary and 403 when the
    authenticated user is on the wrong side of the linen cycle.
    """

    canonical = normalise_scan_action(action)
    known = HOTEL_SCAN_ACTIONS | LAUNDRY_SCAN_ACTIONS | SHARED_EXCEPTION_ACTIONS
    if canonical not in known:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Unknown action: {action}",
        )
    if canonical not in allowed_scan_actions(current_user):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                f"Role '{scan_side(current_user)}' cannot perform scan action "
                f"'{canonical}'"
            ),
        )
    return canonical


def require_linen_scan_access(current_user: dict = Depends(get_current_user)) -> dict:
    """Coarse auth gate for the scan endpoints.

    Replaces the generic ``linen:scan`` capability gate so a hotel/shop client
    can record its own outbound and exception scans. The fine-grained decision
    (which actions that side may use) stays in :func:`assert_scan_action_allowed`
    inside each writer; unknown principals never reach the handler.
    """

    if scan_side(current_user) == "unknown":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Role is not authorized to scan linen",
        )
    return current_user
