import asyncio
import traceback
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse

from .config import settings
from .database.connection_manager import close_all
from .database.main_db import ensure_indexes
from .routers.admin_database import router as admin_database_router
from .routers.adjustments import router as adjustments_router
from .routers.bills import router as bills_router
from .linen_live import router as linen_live_router
from .routers.client_portal import router as client_portal_router
from .routers.client_shop_orders import router as client_shop_orders_router
from .routers.cron import router as cron_router
from .routers.linen_identity import router as linen_identity_router
from .routers.deliveries import router as deliveries_router
from .routers.disputes import router as disputes_router
from .routers.events import router as events_router
from .routers.dispatch import router as dispatch_router
from .routers.loyalty import router as loyalty_router
from .routers.dashboard import router as dashboard_router
from .routers.daily_records import router as daily_records_router
from .routers.day_close import router as day_close_router
from .routers.day_money import router as day_money_router
from .routers.gatepasses import router as gatepasses_router
from .routers.invoices import router as invoices_router
from .routers.linens import compat_router as linens_compat_router
from .routers.linens import client_router as client_linen_router
from .routers.linens import router as linens_router
from .routers.monthly import router as monthly_router
from .routers.reconciliation import router as reconciliation_router
from .routers.notifications import router as notifications_router
from .routers.operational_reports import router as operational_reports_router
from .routers.returns import router as returns_router
from .routers.shop_bills import router as shop_bills_router
from .routers.today_sheet import router as today_sheet_router
from .services import synchronization_service


import logging
import os
import sentry_sdk

# Configure logging first
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# CORS allowlist — single source of truth is Settings.resolved_cors_origins()
# (ALLOWED_ORIGINS env override > cors_origins setting > prod defaults, with
# localhost origins only outside production).
ALLOWED_ORIGINS = settings.resolved_cors_origins()
logger.info(f"CORS configured with origins: {ALLOWED_ORIGINS}")

# Vercel sets VERCEL=1; background workers are unreliable in serverless.
ON_VERCEL = os.getenv("VERCEL") == "1"

SENTRY_DSN = os.getenv("SENTRY_DSN")
if SENTRY_DSN:
    sentry_sdk.init(
        dsn=SENTRY_DSN,
        traces_sample_rate=0.1,
    )

@asynccontextmanager
async def lifespan(app: FastAPI):
    """Startup: ensure indexes and launch the sync worker; shutdown: drain
    audit fallbacks, stop the worker and close connections."""
    global _sync_task
    try:
        await ensure_indexes()
    except Exception:
        logger.exception("Failed to ensure MongoDB indexes on startup")

    if settings.sync_enabled and not ON_VERCEL:
        _sync_task = asyncio.create_task(synchronization_service.run_worker())
    yield
    if _sync_task is not None:
        _sync_task.cancel()
        try:
            await _sync_task
        except (asyncio.CancelledError, Exception):
            logger.debug("non-fatal error suppressed", exc_info=True)
        _sync_task = None
    try:
        from .router_utils import flush_pending_audits

        await flush_pending_audits()
    except Exception:
        logger.exception("Failed to flush pending audit entries on shutdown")
    await close_all()


app = FastAPI(lifespan=lifespan, title="Bills, Receiving & Deliveries Service", version="1.0.0")

from .security import apply_security

apply_security(app, rate_limit=300, origins=ALLOWED_ORIGINS)


@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    origin = request.headers.get("origin", "")
    cors_headers = {}
    if origin in ALLOWED_ORIGINS:
        cors_headers = {
            "Access-Control-Allow-Origin": origin,
            "Access-Control-Allow-Credentials": "true",
            "Access-Control-Allow-Methods": "*",
            "Access-Control-Allow-Headers": "*",
        }

    if isinstance(exc, HTTPException):
        return JSONResponse(
            status_code=exc.status_code,
            content={"detail": exc.detail},
            headers=cors_headers,
        )

    logger.error(f"Unhandled exception: {exc}\n{traceback.format_exc()}")
    return JSONResponse(
        status_code=500,
        content={"detail": "Internal server error. Please try again later."},
        headers=cors_headers,
    )

app.include_router(bills_router)
app.include_router(invoices_router)
app.include_router(disputes_router)
app.include_router(gatepasses_router)
app.include_router(adjustments_router)
app.include_router(deliveries_router)
app.include_router(events_router)
app.include_router(dispatch_router)
app.include_router(loyalty_router)
app.include_router(dashboard_router)
app.include_router(day_close_router)
app.include_router(day_money_router)
app.include_router(daily_records_router)
app.include_router(linens_router)
app.include_router(linens_compat_router)
app.include_router(client_linen_router)
app.include_router(linen_live_router)
app.include_router(monthly_router)
app.include_router(returns_router)
app.include_router(reconciliation_router)
app.include_router(notifications_router)
app.include_router(operational_reports_router)
app.include_router(shop_bills_router)
app.include_router(today_sheet_router)
app.include_router(client_portal_router)
app.include_router(client_shop_orders_router)
app.include_router(admin_database_router)
app.include_router(cron_router)
app.include_router(linen_identity_router)

_sync_task: asyncio.Task | None = None


@app.get("/live")
async def live():
    """Cheap liveness probe — no I/O, safe for frequent uptime checks."""
    return {"status": "ok"}


@app.get("/health")
async def health():
    """Readiness probe — verifies MAIN database reachability and reports the
    replication queue depth. Returns 503 when the database is unreachable."""
    from .database.connection_manager import ROLE_MAIN, ping as db_ping

    db_ok = await db_ping(ROLE_MAIN)
    sync_pending = None
    if db_ok:
        try:
            sync_pending = await synchronization_service.queue_depth()
        except Exception:
            logger.exception("Failed to read sync queue depth for /health")
    rate_limiting = any(
        getattr(m.cls, "__name__", "") == "RateLimitMiddleware"
        for m in app.user_middleware
    )
    payload = {
        "status": "ok" if db_ok else "degraded",
        "database": "main" if db_ok else "unreachable",
        "sync_queue_pending": sync_pending,
        "security": {
            "headers": True,
            "rate_limiting": rate_limiting,
        },
    }
    return JSONResponse(status_code=200 if db_ok else 503, content=payload)
