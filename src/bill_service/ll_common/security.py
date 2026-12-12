"""Shared security middleware for all services.

- ``SecurityHeadersMiddleware`` — strict response headers on every response.
- ``RateLimitMiddleware`` — fixed-window per-client-IP limiting backed by the
  service's ``rate_limit_store`` (Mongo TTL with in-memory fallback).

Each service's ``security`` module re-exports these and keeps its own
``apply_security``/CORS policy, which legitimately differs per deployment.
"""
import hashlib
import ipaddress
import os
import re
import uuid
from typing import Optional

from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware

# A client-supplied correlation id is echoed back in `X-Request-Id`. It is
# attacker-controlled, so it is only trusted when it matches this shape —
# otherwise a caller could inject arbitrary bytes (including CR/LF) into the
# response headers and into whatever logs key off that header.
_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
        response.headers["X-XSS-Protection"] = "1; mode=block"
        # HSTS is only honoured over TLS; sending it on a plain-HTTP response
        # is meaningless and locks out local development behind HTTPS.
        if _is_https(request):
            response.headers["Strict-Transport-Security"] = (
                "max-age=31536000; includeSubDomains"
            )
        response.headers["X-Request-Id"] = _resolve_request_id(request)
        return response


def _is_https(request: Request) -> bool:
    """True when the request reached us over TLS.

    ``X-Forwarded-Proto`` is only consulted because these services are
    deployed behind a TLS-terminating proxy; when it is absent the socket
    scheme is authoritative.
    """
    forwarded = request.headers.get("x-forwarded-proto", "")
    if forwarded:
        return forwarded.split(",")[0].strip().lower() == "https"
    return request.url.scheme == "https"


def _resolve_request_id(request: Request) -> str:
    """Return a safe correlation id for the response.

    A well-formed client value is preserved so a caller can correlate its own
    request with ours; anything else is replaced with a freshly generated id
    instead of being echoed verbatim.
    """
    supplied = request.headers.get("x-request-id", "")
    if supplied and _REQUEST_ID_RE.match(supplied):
        return supplied
    return _generate_req_id()


def _generate_req_id() -> str:
    return hashlib.sha256(uuid.uuid4().bytes).hexdigest()[:16]


class RateLimitMiddleware(BaseHTTPMiddleware):
    def __init__(self, app, requests_per_minute: int = 300, store=None, client_key=None):
        super().__init__(app)
        self.limit = requests_per_minute
        if store is None:
            # Resolved lazily through the service package so each deployment
            # gets its own store flavour (motor vs pymongo backend).
            from ..rate_limit_store import RateLimitStore

            store = RateLimitStore()
        self._store = store
        self._client_key = client_key or _client_key

    async def dispatch(self, request: Request, call_next):
        allowed, retry_after = await self._store.hit(
            f"ip:{self._client_key(request)}", self.limit, 60
        )
        if not allowed:
            return JSONResponse(
                status_code=429,
                content={"detail": "Rate limit exceeded — try again shortly."},
                headers={"Retry-After": str(max(1, int(retry_after)))},
            )
        return await call_next(request)


def _client_key(request: Request) -> str:
    """Return the bucket key for the caller.

    Behind the nginx reverse proxy every socket arrives from the proxy's own
    address, so ``request.client.host`` is the SAME value for every visitor —
    which turns the per-IP limit into a global limit and lets one client deny
    service to everybody. The forwarded client address is used instead, but
    only when the direct peer is a local/private address (i.e. a trusted
    reverse proxy). A service exposed directly therefore cannot be tricked
    into spoofing another client's bucket by setting the header itself.
    """
    peer = request.client.host if request.client else None
    if peer and _is_trusted_proxy(peer):
        forwarded = _forwarded_client_ip(request)
        if forwarded:
            return forwarded
    return peer or "unknown"


def client_key_strict(request: Request) -> str:
    """Stricter variant: forwarded headers are honoured only when the direct
    peer is inside ``TRUSTED_PROXY_CIDRS`` (comma-separated).

    Being local/private is NOT proof of trust: any container on the same
    docker network could otherwise spoof a victim's bucket with X-Real-IP.
    With no CIDRs configured, forwarded headers are ignored completely.
    """
    peer = request.client.host if request.client else None
    if peer and _is_allowlisted_proxy(peer):
        forwarded = _forwarded_client_ip(request)
        if forwarded:
            return forwarded
    return peer or "unknown"


def _is_allowlisted_proxy(peer: str) -> bool:
    try:
        address = ipaddress.ip_address(peer)
    except ValueError:
        return False
    return any(address in network for network in _trusted_proxy_networks())


def _trusted_proxy_networks() -> list:
    """Parse the explicit proxy allowlist from the environment on each call.

    Reading it lazily keeps configuration changes effective without a restart
    and, more importantly, makes the default fail closed: no env var means no
    trusted proxies, so client-supplied forwarding headers are never honoured.
    """
    networks = []
    for entry in os.getenv("TRUSTED_PROXY_CIDRS", "").split(","):
        entry = entry.strip()
        if not entry:
            continue
        try:
            networks.append(ipaddress.ip_network(entry, strict=False))
        except ValueError:
            # A malformed CIDR must never widen trust.
            continue
    return networks


def _is_trusted_proxy(peer: str) -> bool:
    try:
        address = ipaddress.ip_address(peer)
    except ValueError:
        return False
    return address.is_loopback or address.is_private or address.is_link_local


def _forwarded_client_ip(request: Request) -> Optional[str]:
    """Extract the client address a trusted proxy recorded."""
    real_ip = request.headers.get("x-real-ip", "").strip()
    if real_ip:
        return real_ip
    forwarded = request.headers.get("x-forwarded-for", "")
    # nginx appends the address it saw to whatever the caller sent, so the
    # RIGHT-most entry is the one it observed, not a client-supplied one.
    for candidate in reversed([part.strip() for part in forwarded.split(",")]):
        if candidate:
            return candidate
    return None
