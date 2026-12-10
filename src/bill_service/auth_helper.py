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
# absent here — and JWT secrets can drift between services. USER_SERVICE_URL
# (comma-separated) lets this service verify the live session against
# user-service instead of failing every portal call with a 401. Known
# deployments are tried as fallbacks so the fix works without new env config.
_USER_SERVICE_DEFAULTS = (
    "http://localhost:8000",
    "https://love-laundry-user-service.vercel.app",
)


def _user_service_candidates() -> list[str]:
    raw = os.getenv("USER_SERVICE_URL", "")
    candidates = [part.strip().rstrip("/") for part in raw.split(",") if part.strip()]
    for fallback in _USER_SERVICE_DEFAULTS:
        if fallback not in candidates:
            candidates.append(fallback)
    return candidates


async def _remote_client_doc(token: str) -> dict | None:
    """Fetch the live client account view from user-service, trying each
    configured candidate base URL. Returns the ``client`` object or None."""

    def _get(base: str) -> dict | None:
        url = f"{base}/client/auth/status"
        request = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
        with urllib.request.urlopen(request, timeout=4) as response:
            data = json.loads(response.read().decode())
        if not isinstance(data, dict):
            return None
        client = data.get("client")
        return client if isinstance(client, dict) else (data if data.get("auth_id") else None)

    for base in _user_service_candidates():
        try:
            client = await asyncio.to_thread(_get, base)
        except Exception:
            continue
        if isinstance(client, dict) and client.get("auth_id"):
            return client
    return None


def _remote_account(client: dict) -> dict:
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


async def _remote_client_account(token: str, auth_id: str, laundry_id: str) -> dict | None:
    """Ask user-service whether this client token is still valid.

    Returns an account-shaped dict (without a password hash) or None. The
    status endpoint already re-reads the stored account, so a suspended login
    fails there before it ever reaches this service.
    """
    client = await _remote_client_doc(token)
    if not client:
        return None
    if str(client.get("auth_id") or "") != auth_id:
        return None
    if str(client.get("laundry_id") or "").strip().lower() != laundry_id:
        return None
    return _remote_account(client)


def _unverified_claims(token: str) -> dict:
    """Peek at JWT claims without verifying the signature.

    Only used to route a token whose signature this service cannot check to
    the remote verifier; the remote call is the actual authority.
    """
    try:
        claims = jwt.decode(token, options={"verify_signature": False})
        return claims if isinstance(claims, dict) else {}
    except Exception:
        return {}


async def _remote_client_session(token: str) -> tuple[dict, dict] | None:
    """Full remote verification for tokens this service cannot validate
    locally (e.g. a JWT_SECRET that drifted between deployments).

    Returns ``(payload, account)`` or None. The payload is rebuilt from the
    user-service response, never from the unverified token claims.
    """
    claims = _unverified_claims(token)
    if claims.get("token_kind") != "client":
        return None
    scope = claims.get("client_scope") or {}
    auth_id = str(claims.get("auth_id") or "")
    laundry_id = str(scope.get("laundry_id") or "").strip().lower()
    if not auth_id or not laundry_id:
        return None
    account = await _remote_client_account(token, auth_id, laundry_id)
    if not account:
        return None
    client_type = str(account.get("client_type") or "HOTEL").strip().upper()
    client_name = str(account.get("client_name") or "").strip()
    payload = {
        "user_id": str(account.get("id") or ""),
        "auth_id": account.get("auth_id"),
        "user_name": account.get("user_name"),
        "role": str(account.get("role_id") or "").upper(),
        "platform_admin": False,
        "token_kind": "client",
        "client_scope": {
            "laundry_id": str(account.get("laundry_id") or "").strip().lower(),
            "client_name": client_name,
            "client_type": client_type,
            "hotel_id": account.get("hotel_id") or None,
            "shop_id": account.get("shop_id") or None,
        },
    }
    return payload, account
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
    token = credentials.credentials
    remote_account = None
    try:
        payload = verify_token(token)
    except HTTPException:
        # The signature check failed — most often a JWT_SECRET that drifted
        # between deployments. A client token can still be proven live by
        # asking user-service, which owns the account store.
        remote = await _remote_client_session(token)
        if remote is None:
            raise
        payload, remote_account = remote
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

    if remote_account is not None:
        account = remote_account
    elif not account:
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
