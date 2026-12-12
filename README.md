# bill-service

FastAPI service for bills, gate passes, deliveries, returns, adjustments, shop
bills, monthly reports, loyalty and client-portal endpoints. MongoDB (main /
secondary / local roles) or PostgreSQL/SQLite via `DB_TYPE`.

## Setup

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
# tests
pip install -r requirements-dev.txt
```

## Environment

| Variable | Purpose |
| --- | --- |
| `DATABASE_URL` / `MONGODB_MAIN_URI` | Primary database connection |
| `MONGODB_MAIN_DB`, `MONGODB_SECONDARY_URI/DB`, `MONGODB_LOCAL_URI/DB` | Multi-role Mongo topology |
| `DB_TYPE` | `mongodb` (default), `postgresql` or `sqlite` |
| `JWT_SECRET` | Token signing secret (required) |
| `MASTER_KEY` | Field-level encryption KEK |
| `ALLOWED_ORIGINS` / `CORS_ORIGINS` | CORS allow-list (CSV); `ALLOWED_ORIGINS` wins |
| `ENVIRONMENT` / `APP_ENV` | `production` default; `development`/`test` enable dev CORS |
| `SYNC_ENABLED`, `SYNC_*` | Main→secondary replication worker tuning |
| `RATE_LIMIT_STORE` | `mongo` (default) or `memory` |
| `ALLOW_LEGACY_UNSTAMPED` | Allow unstamped (pre-tenancy) documents; default off |
| `CRON_SECRET` | Bearer token protecting `/cron/sync-drain` |
| `SENTRY_DSN` | Optional error reporting |

## Run

```bash
uvicorn bill_service.main:app --reload --port 8000
```

Health: `GET /live` (liveness), `GET /health` (DB ping + sync-queue depth).

## Test

```bash
pytest
```

Tests run fully offline — Mongo is mocked with `mongomock`.

## Deploy

Vercel Python (`vercel.json` → `api/index.py`). A `*/5 * * * *` cron hits
`/cron/sync-drain` (protected by `CRON_SECRET`) to drain the sync queue on
serverless where the background worker is disabled.
