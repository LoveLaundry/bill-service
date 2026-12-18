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

The same protected cron call also resumes scan journal/audit writes persisted
on linen records when a request is interrupted after the status change. Its
response includes a `linen_scans` recovery summary.

## Docker & VPS deployment

`Dockerfile`, `.dockerignore`, `docker-compose.yml` and `.env.example` are
provided. The container joins the shared `lovelaundry` Docker network as
`bills-backend`, the hostname the front-end nginx configs proxy to.

```bash
cp .env.example .env   # set real values (JWT_SECRET, MASTER_KEY, DATABASE_URL, ...)
docker compose up -d --build
```

The service binds `127.0.0.1:${PORT:-8001}` → `8000`; front it with a host
reverse proxy for TLS. GitHub Actions deploys on push to `main`:

- **Vercel** — when `VERCEL_TOKEN`, `VERCEL_ORG_ID`, `VERCEL_PROJECT_ID`
  secrets are configured.
- **Any VPS** (Hostinger, AWS EC2, ...) — when `VPS_HOST`, `VPS_USER` and
  `VPS_SSH_KEY` secrets are set (`VPS_PORT` optional, default 22). The
  workflow rsyncs the repository to `VPS_DEPLOY_PATH` (variable, default
  `/opt/<repo>`) and runs `docker compose up -d --build --wait`. The server
  needs Docker Engine + the Compose plugin, and a `.env` file in the deploy
  directory — deploys never overwrite it.

---
BEYOND Software Creation by T.D Rasindu Dulshan Siriwardhana
