"""Security hardening middleware for Bill Service.

• SecurityHeadersMiddleware — injects strict response headers
• RateLimitMiddleware — sliding-window token bucket per client IP

Secrets are validated at import time in ``auth_helper`` / ``crypto_helper``:
the service refuses to start when JWT_SECRET or MASTER_KEY is unset, so there
is no insecure-default state for a health check to report.

Middleware implementations live in ``ll_common.security``; this module keeps
the service-specific CORS policy in ``apply_security``.
"""
from fastapi import FastAPI

from .ll_common import security as _shared

_client_key = _shared._client_key
SecurityHeadersMiddleware = _shared.SecurityHeadersMiddleware
RateLimitMiddleware = _shared.RateLimitMiddleware


def __getattr__(name: str):
    return getattr(_shared, name)


def apply_security(app: FastAPI, rate_limit: int = 300, origins: list[str] | None = None) -> None:
    """Mount CORS, security headers, and rate limiting on the FastAPI app."""
    from fastapi.middleware.cors import CORSMiddleware
    from .config import settings

    if origins is None:
        origins = settings.resolved_cors_origins()

    # Order matters: Starlette runs the most recently added middleware first.
    # CORS is added LAST so it wraps the rate limiter and the security headers —
    # otherwise a 429 short-circuits before CORS and the browser reports the
    # rejected request as a CORS failure instead of a rate limit.
    app.add_middleware(SecurityHeadersMiddleware)
    app.add_middleware(RateLimitMiddleware, requests_per_minute=rate_limit)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=origins,
        allow_credentials=False if "*" in origins else True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
