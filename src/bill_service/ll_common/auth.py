"""Shared JWT helpers for all services.

Every service verifies tokens minted by user-service with the same
``JWT_SECRET``/``HS256`` pair, so the encode/decode core lives here once.
Each service's ``auth_helper`` shim re-exports these names and keeps its
own ``get_current_user`` / role-callback logic, which differs per domain.

The secret is read from the environment at import time and the service
refuses to start without it — there is no insecure default.
"""

import os
from datetime import datetime, timedelta, timezone

import jwt
from dotenv import load_dotenv
from fastapi import HTTPException, status
from fastapi.security import HTTPBearer

# pydantic-settings reads .env into its own model but does NOT export the
# values into os.environ, so anything that reads the environment directly
# needs the file loaded explicitly.
load_dotenv()

_jwt_secret = os.getenv("JWT_SECRET")
if not _jwt_secret:
    raise RuntimeError("FATAL: JWT_SECRET environment variable is not set. Refusing to start.")
JWT_SECRET = _jwt_secret
JWT_ALGORITHM = "HS256"

security = HTTPBearer()


def create_access_token(data: dict, expires_in_hours: float) -> str:
    """Create a signed JWT token containing user info."""
    payload = data.copy()
    now = datetime.now(timezone.utc)
    payload["exp"] = now + timedelta(hours=float(expires_in_hours))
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
