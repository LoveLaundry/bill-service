"""Role-aware database connection manager.

Mongo roles keep independent Motor clients. SQL roles (Postgres/MySQL/SQLite,
including Prisma-managed providers) use the JSON document store so existing
collection-style code keeps working without a schema rewrite.
"""
from __future__ import annotations
import logging

logger = logging.getLogger(__name__)

import asyncio
from typing import Any

import motor.motor_asyncio

from ..config import settings
from .document_store import AsyncSqlDocumentStore, derive_sql_role_url

ROLE_MAIN = "MAIN"
ROLE_SECONDARY = "SECONDARY"
ROLE_LOCAL = "LOCAL"

_clients: dict[str, Any] = {}
_databases: dict[str, Any] = {}


def _resolve_raw(role: str) -> tuple[str, str]:
    if role == ROLE_MAIN:
        return settings.resolve_main_uri(), settings.resolve_main_db()
    if role == ROLE_SECONDARY:
        return settings.resolve_secondary_uri(), settings.resolve_secondary_db()
    if role == ROLE_LOCAL:
        return settings.resolve_local_uri(), settings.resolve_local_db()
    raise ValueError(f"Unknown database role: {role}")


def _resolve(role: str) -> tuple[str, str]:
    uri, db_name = _resolve_raw(role)
    if role.upper() != ROLE_MAIN and uri == "mongodb://unconfigured":
        main_uri, _ = _resolve_raw(ROLE_MAIN)
        if not main_uri.lower().startswith(("mongodb://", "mongodb+srv://")):
            suffix = "_secondary" if role.upper() == ROLE_SECONDARY else "_local"
            uri = derive_sql_role_url(main_uri, suffix)
            if db_name and not db_name.endswith(suffix):
                db_name += suffix
    return uri, db_name


def _is_mongo_uri(uri: str) -> bool:
    return uri.lower().startswith(("mongodb://", "mongodb+srv://"))


def get_client(role: str) -> Any:
    role = role.upper()
    if role not in _clients:
        uri, _ = _resolve(role)
        if _is_mongo_uri(uri):
            _clients[role] = motor.motor_asyncio.AsyncIOMotorClient(
                uri,
                serverSelectionTimeoutMS=5000,
                connectTimeoutMS=5000,
            )
        else:
            provider = (settings.prisma_provider or "").lower() or None
            _clients[role] = AsyncSqlDocumentStore(uri, provider)
    return _clients[role]


def get_database(role: str) -> Any:
    role = role.upper()
    if role not in _databases:
        uri, db_name = _resolve(role)
        client = get_client(role)
        if _is_mongo_uri(uri):
            _databases[role] = motor.motor_asyncio.AsyncIOMotorDatabase(client, db_name)
        else:
            _databases[role] = client[db_name]
    return _databases[role]


async def ping(role: str) -> bool:
    try:
        client = get_client(role)
        uri, _ = _resolve(role)
        if not _is_mongo_uri(uri):
            return await asyncio.wait_for(client.ping(), timeout=3.0)
        await asyncio.wait_for(client.admin.command("ping"), timeout=3.0)
        return True
    except Exception:
        return False


async def close_all() -> None:
    for client in _clients.values():
        try:
            if hasattr(client, "dispose"):
                await client.dispose()
            elif hasattr(client, "close"):
                client.close()
        except Exception:
            logger.warning("non-fatal error suppressed", exc_info=True)
    _clients.clear()
    _databases.clear()
