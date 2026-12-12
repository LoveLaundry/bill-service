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


# ── httpOnly session cookie ──────────────────────────────────────────────
# Browser clients keep the JWT in an httpOnly cookie so script running on the
# page (XSS) cannot read the credential. The Bearer path stays for non-browser
# clients and older app versions; ``token_from_request`` prefers the header.
SESSION_COOKIE_NAME = os.getenv("SESSION_COOKIE_NAME", "ll_session")
SESSION_COOKIE_MAX_AGE = int(os.getenv("SESSION_COOKIE_MAX_AGE_SECONDS", "43200"))


def token_from_request(request) -> str | None:
    """Bearer header first, then the httpOnly session cookie."""
    authorization = request.headers.get("authorization") or ""
    if authorization[:7].lower() == "bearer ":
        token = authorization[7:].strip()
        if token:
            return token
    return request.cookies.get(SESSION_COOKIE_NAME) or None


def token_from_source(source) -> str | None:
    """Accept a Starlette ``Request`` or an
    ``HTTPAuthorizationCredentials``-like object (tests and legacy callers
    invoke the dependencies with the latter)."""
    credentials = getattr(source, "credentials", None)
    if isinstance(credentials, str) and credentials:
        return credentials
    return token_from_request(source)


def _cookie_secure(request) -> bool:
    explicit = os.getenv("SESSION_COOKIE_SECURE", "").strip().lower()
    if explicit in {"1", "true", "yes"}:
        return True
    if explicit in {"0", "false", "no"}:
        return False
    forwarded = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip()
    return request.url.scheme == "https" or forwarded == "https"


def apply_session_cookie(response, request, token: str, max_age: int | None = None) -> None:
    """Store the session JWT in an httpOnly cookie on the response."""
    response.set_cookie(
        SESSION_COOKIE_NAME,
        token,
        max_age=SESSION_COOKIE_MAX_AGE if max_age is None else max_age,
        path="/",
        httponly=True,
        secure=_cookie_secure(request),
        samesite="lax",
    )


def clear_session_cookie(response) -> None:
    response.delete_cookie(SESSION_COOKIE_NAME, path="/")
