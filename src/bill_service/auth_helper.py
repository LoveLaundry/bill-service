import asyncio
import json
import os
import urllib.request
from datetime import datetime, timedelta, timezone
from fastapi import HTTPException, Security, status
from fastapi.security import HTTPBearer
import jwt

from dotenv import load_dotenv

# Load .env before reading secrets. config.Settings uses pydantic-settings, which
# parses .env into the model WITHOUT exporting to os.environ — so without this,
# the service refused to start unless JWT_SECRET was exported by the host shell.
load_dotenv()

_jwt_secret = os.getenv("JWT_SECRET")
if not _jwt_secret:
    raise RuntimeError("FATAL: JWT_SECRET environment variable is not set. Refusing to start.")
JWT_SECRET = _jwt_secret
JWT_ALGORITHM = "HS256"

# Deployments may give each service its own database, so client_accounts can be
# absent here. USER_SERVICE_URL lets this service verify the live session
# against user-service instead of failing every portal call with a 401.
USER_SERVICE_URL = os.getenv("USER_SERVICE_URL", "http://localhost:8000").rstrip("/")


async def _remote_client_account(token: str, auth_id: str, laundry_id: str) -> dict | None:
    """Ask user-service whether this client token is still valid.

    Returns a account-shaped dict (without a password hash) or None. The status
    endpoint already re-reads the stored account, so a suspended login fails
    there before it ever reaches this service.
    """
    url = f"{USER_SERVICE_URL}/client/auth/status"

    def _get() -> dict:
        request = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
        with urllib.request.urlopen(request, timeout=5) as response:
            return json.loads(response.read().decode())

    try:
        data = await asyncio.to_thread(_get)
    except Exception:
        return None
    client = data.get("client") if isinstance(data, dict) and isinstance(data.get("client"), dict) else data
    if not isinstance(client, dict):
        return None
    if str(client.get("auth_id") or "") != auth_id:
        return None
    if str(client.get("laundry_id") or "").strip().lower() != laundry_id:
        return None
    return {
        "laundry_id": client.get("laundry_id"),
        "auth_id": client.get("auth_id"),
        "client_name": client.get("client_name"),
        "client_type": client.get("client_type") or "HOTEL",
        "role_id": client.get("role_id"),
        "status": client.get("status"),
        "user_name": client.get("user_name"),
        "hotel_id": client.get("hotel_id"),
        "shop_id": client.get("shop_id"),
    }
CLIENT_ROLE_ALLOWLIST = {
    "HOTEL": frozenset({"HOTEL_ADMIN", "HOTEL_MANAGER", "HOTEL_STAFF"}),
    "SHOP": frozenset({"SHOP_ADMIN", "SHOP_MANAGER", "SHOP_STAFF"}),
}

security = HTTPBearer()


def create_access_token(data: dict, expires_in_hours: int = 24) -> str:
    """Create a signed JWT token containing user info."""
    payload = data.copy()
    now = datetime.now(timezone.utc)
    payload["exp"] = now + timedelta(hours=expires_in_hours)
    payload["iat"] = now
    return jwt.encode(payload, JWT_SECRET, algorithm=JWT_ALGORITHM)


def verify_token(token: str) -> dict:
    """Verify and decode a JWT token."""
    try:
        payload = jwt.decode(token, JWT_SECRET, algorithms=[JWT_ALGORITHM])
        return payload
    except jwt.ExpiredSignatureError:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="Token has expired"
        )
    except jwt.InvalidTokenError:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid authentication token",
        )


def get_current_user(credentials=Security(security)) -> dict:
    """FastAPI dependency to validate JWT authorization header."""
    token = credentials.credentials
    payload = verify_token(token)
    # Client portal tokens are scoped to client endpoints only. They must never
    # be accepted on staff/resource endpoints.
    if payload.get("token_kind") == "client" or isinstance(payload.get("client_scope"), dict):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Client session tokens are not valid for staff endpoints",
        )
    return payload


async def get_current_client(credentials=Security(security)) -> dict:
    """Resolve a live hotel/shop account without granting staff access."""
    payload = verify_token(credentials.credentials)
    scope = payload.get("client_scope")
    if (
        payload.get("token_kind") != "client"
        or not isinstance(scope, dict)
        or "laundry_id" in payload
        or "laundries" in payload
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="This endpoint requires a client account",
        )

    auth_id = str(payload.get("auth_id") or "").strip()
    laundry_id = str(scope.get("laundry_id") or "").strip().lower()
    if not auth_id or not laundry_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Client session has an incomplete account scope",
        )

    from pymongo.errors import PyMongoError

    from .database.main_db import client_accounts_collection

    try:
        account = await client_accounts_collection.find_one(
            {"laundry_id": laundry_id, "auth_id": auth_id}
        )
    except PyMongoError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Client account verification is temporarily unavailable",
        ) from exc

    if not account:
        # Separate-database deployments keep client_accounts in user-service's
        # store. Verify the session remotely before declaring it dead.
        account = await _remote_client_account(
            credentials.credentials, auth_id, laundry_id
        )
    if not account:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Client account no longer exists",
        )
    if str(account.get("status") or "unset").strip().lower() in {
        "inactive",
        "disabled",
        "suspended",
        "blocked",
        "deleted",
    }:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="This client account is inactive",
        )

    account_laundry = str(account.get("laundry_id") or "").strip().lower()
    client_type = str(account.get("client_type") or "HOTEL").strip().upper()
    client_name = str(account.get("client_name") or "").strip()
    if (
        account_laundry != laundry_id
        or client_type not in {"HOTEL", "SHOP"}
        or not client_name
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Client account has an invalid scope",
        )

    client_role = str(account.get("role_id") or payload.get("role") or "").strip().upper()
    if client_role not in CLIENT_ROLE_ALLOWLIST[client_type]:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Client account has an invalid role",
        )

    client_scope = {
        "laundry_id": account_laundry,
        "client_name": client_name,
        "client_type": client_type,
    }
    entity_field = "hotel_id" if client_type == "HOTEL" else "shop_id"
    entity_id = str(account.get(entity_field) or "").strip().lower()
    if entity_id:
        client_scope[entity_field] = entity_id

    payload["client_scope"] = client_scope
    payload["role"] = client_role
    payload["platform_admin"] = False
    payload.pop("support_entry", None)
    payload["status"] = account.get("status")
    payload["user_name"] = account.get("user_name") or payload.get("user_name")
    return payload


def require_role(allowed_roles: list):
    """FastAPI dependency factory class to validate appropriate roles."""

    def dependency(current_user: dict = Security(get_current_user)):
        role = str(current_user.get("role") or "").upper()
        allowed_upper = [r.upper() for r in allowed_roles]
        # A platform administrator is a super-account (support sessions): user-service
        # already treats PLATFORM_ADMIN as satisfying ADMIN, so we must agree here or
        # every ADMIN-only platform route 403s while the same token holds every
        # capability via require_capability. Only ADMIN-shaped checks inherit this;
        # a narrower list such as ["STAFF"] stays exact.
        is_platform_admin = role == "PLATFORM_ADMIN" and "ADMIN" in allowed_upper
        if role not in allowed_upper and not is_platform_admin:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Role '{role}' is not authorized to access this resource",
            )
        return current_user

    return dependency


ROLE_CAPABILITIES = {
    "ADMIN": [
        "gatepass:read", "gatepass:write",
        "delivery:read", "delivery:write",
        "dispatch:read", "dispatch:write",
        "loyalty:read", "loyalty:write",
        "bill:read", "bill:write",
        "payment:read", "payment:write",
        "dashboard:read", "report:read",
        "linen:read", "linen:write", "linen:scan",
    ],
    "MANAGER": [
        "gatepass:read", "gatepass:write",
        "delivery:read", "delivery:write",
        "dispatch:read", "dispatch:write",
        "loyalty:read", "loyalty:write",
        "bill:read", "bill:write",
        "payment:read", "payment:write",
        "dashboard:read", "report:read",
        "linen:read", "linen:write", "linen:scan",
    ],
    "STAFF": [
        "gatepass:read", "gatepass:write",
        "delivery:read", "delivery:write",
        "dispatch:read", "dispatch:write",
        "loyalty:read",
        "bill:read",
        "dashboard:read", "report:read",
        "linen:read", "linen:scan",
    ]
}

# Platform administrators hold every capability: support-entry sessions must
# be able to operate inside the entered laundry. Narrower roles are unchanged.
ROLE_CAPABILITIES["PLATFORM_ADMIN"] = list(ROLE_CAPABILITIES["ADMIN"])

def require_capability(capability: str):
    """FastAPI dependency to validate fine-grained capabilities."""
    def dependency(current_user: dict = Security(get_current_user)):
        role = str(current_user.get("role") or "").upper()
        capabilities = ROLE_CAPABILITIES.get(role, [])
        if capability not in capabilities:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Role '{role}' is not authorized to perform this action (missing {capability})",
            )
        return current_user

    return dependency
