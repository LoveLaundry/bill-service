"""Read-only bridge to quotation-service hotel links.

A platform admin can attach an existing price agreement to a hotel without
rewriting the quotation. That association lives in the side-car collection
``quotation_hotel_links`` beside the quotations. Gate passes and bills carry
only a ``quotation_id`` historically, so this module resolves the *current*
hotel identity at the API boundary:

- writing stamps an additive ``hotel_id`` on new gate passes/bills;
- reads can filter by ``hotel_id`` through the linked quotation ids;
- legacy documents without ``hotel_id`` keep working via their quotation id or
  client-name fallback.

Nothing here mutates a quotation. A link state (including an explicit unlink)
is authoritative over a legacy ``hotel_id`` stored on the quotation itself.
"""
from __future__ import annotations

import os
from typing import Any, Iterable

from bson import ObjectId

from ..crypto_helper import get_search_token
from ..database.connection_manager import get_client
from ..tenancy import scoped_query

ACTIVE = "ACTIVE"


def quotation_db_names() -> tuple[str, ...]:
    """Database names to search, deployment-configured ones first.

    Quotation-service's main database name is configurable
    (MONGODB_MAIN_DB / MONGODB_DB_NAME), so a hardcoded list alone can hide a
    quotation that exists and is linked.
    """
    names = ["quotations_db", "quotations", "laundry_db"]
    for env in ("MONGODB_MAIN_DB", "MONGODB_DB_NAME", "DB_MAIN_NAME", "MONGO_DB_NAME"):
        value = (os.getenv(env) or "").strip()
        if value and value not in names:
            names.insert(0, value)
    return tuple(names)


DB_NAMES = quotation_db_names()
LINKS_COLLECTION = "quotation_hotel_links"
QUOTATIONS_COLLECTION = "quotations"


def _text(value: Any) -> str:
    return str(value or "").strip().lower()


_resolved_db_names: dict[int, tuple[str, ...]] = {}


async def database_names_for_client(client: Any) -> tuple[str, ...]:
    """Every database worth searching on this client, resolved once.

    The configured/default names always come first; any other database on the
    cluster is appended so a deployment with a custom quotation database name
    still resolves links (the queries themselves stay tenant-scoped).
    """
    key = id(client)
    cached = _resolved_db_names.get(key)
    if cached:
        return cached
    names = list(DB_NAMES)
    try:
        for db_name in await client.list_database_names():
            if db_name in names or db_name in {"admin", "local", "config"}:
                continue
            names.append(db_name)
    except Exception:
        pass
    resolved = tuple(names)
    _resolved_db_names[key] = resolved
    return resolved


async def _link_states(laundry_id: str) -> dict[str, dict[str, Any]]:
    """Return ``quotation id -> {has_link, active hotel ids}`` for a laundry."""
    lid = _text(laundry_id)
    states: dict[str, dict[str, Any]] = {}
    if not lid:
        return states

    try:
        client = get_client("MAIN")
    except Exception:
        return states

    for db_name in await database_names_for_client(client):
        try:
            cursor = client[db_name][LINKS_COLLECTION].find({"laundry_id": lid})
            async for link in cursor:
                qid = _text(link.get("quotation_id"))
                if not qid:
                    continue
                state = states.setdefault(qid, {"has_link": True, "hotels": set()})
                if str(link.get("status") or ACTIVE).strip().upper() == ACTIVE:
                    hotel_id = _text(link.get("hotel_id"))
                    if hotel_id:
                        state["hotels"].add(hotel_id)
        except Exception:
            # The quotation database is a cross-service dependency. A missing or
            # unreachable side-car collection simply means no new-style links.
            continue
    return states


async def active_hotel_id_for_quotation(
    quotation_id: Any,
    laundry_id: str,
) -> str | None:
    """Resolve the active hotel for one quotation, if the link is visible.

    An explicit unlink suppresses a legacy ``hotel_id`` without deleting it
    from the stored quotation.
    """
    qid = _text(quotation_id)
    lid = _text(laundry_id)
    if not qid or not lid:
        return None

    try:
        client = get_client("MAIN")
    except Exception:
        return None

    linked = False
    for db_name in await database_names_for_client(client):
        try:
            cursor = client[db_name][LINKS_COLLECTION].find(
                {"quotation_id": qid, "laundry_id": lid}
            )
            async for link in cursor:
                linked = True
                if str(link.get("status") or ACTIVE).strip().upper() == ACTIVE:
                    hotel_id = _text(link.get("hotel_id"))
                    if hotel_id:
                        return hotel_id
        except Exception:
            continue
    if linked:
        # At least one link row exists, and none is active: the hotel was
        # explicitly unlinked.
        return None

    # Legacy quotations carried hotel_id directly. Keep that fallback until
    # every historical record has been reviewed by a platform admin.
    try:
        q_oid: Any = ObjectId(qid)
    except Exception:
        q_oid = qid
    for db_name in await database_names_for_client(client):
        try:
            quotation = await client[db_name][QUOTATIONS_COLLECTION].find_one(
                scoped_query({"_id": q_oid}, lid),
                {"hotel_id": 1},
            )
        except Exception:
            continue
        if quotation:
            return _text(quotation.get("hotel_id")) or None
    return None


async def hotel_match(
    hotel_id: Any,
    laundry_id: str,
    client_name: Any = None,
) -> dict:
    """Filter for one hotel: active links, stamped ids, then legacy name.

    The name clause only covers documents that have no hotel id, so a renamed
    hotel cannot borrow another hotel's stamped records, while documents from
    before id stamping still appear under their original client name.
    """
    hid = _text(hotel_id)
    if not hid:
        return {}
    quoted_ids = await linked_quotation_ids_for_hotels([hid], laundry_id)
    clauses = [
        {"hotel_id": hid},
        {
            "quotation_id": {"$in": quoted_ids},
            # Never borrow a document already stamped for another hotel.
            "$or": [
                {"hotel_id": {"$exists": False}},
                {"hotel_id": None},
            ],
        },
    ]
    name = str(client_name or "").strip()
    if name:
        token = get_search_token(name)
        clauses.extend(
            [
                {"client_name_search": token, "hotel_id": {"$exists": False}},
                {"client_name_search": token, "hotel_id": None},
            ]
        )
    return {"$or": clauses}


async def linked_quotation_ids_for_hotels(
    hotel_ids: Iterable[Any],
    laundry_id: str,
) -> list[str]:
    """Quotation ids currently linked to any of ``hotel_ids`` in this laundry."""
    targets = {_text(value) for value in hotel_ids}
    targets.discard("")
    lid = _text(laundry_id)
    if not targets or not lid:
        return []

    states = await _link_states(lid)
    found = {
        qid
        for qid, state in states.items()
        if targets.intersection(state["hotels"])
    }

    try:
        client = get_client("MAIN")
    except Exception:
        return list(found)

    # A legacy hotel_id still counts only where no explicit link state exists.
    for db_name in await database_names_for_client(client):
        try:
            cursor = client[db_name][QUOTATIONS_COLLECTION].find(
                scoped_query({"hotel_id": {"$in": sorted(targets)}}, lid),
                {"_id": 1},
            )
            async for quotation in cursor:
                qid = _text(quotation.get("_id"))
                if qid and qid not in states:
                    found.add(qid)
        except Exception:
            continue
    return sorted(found)


async def shop_quotation_documents(
    shop_id: Any,
    laundry_id: str,
    client_name: Any,
) -> list[dict[str, Any]]:
    """Return shop quotations scoped to one laundry and shop identity.

    Registry-backed shops only receive quotations stamped with their exact
    ``shop_id``. Name-token matching is reserved for legacy shop accounts that
    do not yet have a registry id, and only matches quotations without an id.
    """
    lid = _text(laundry_id)
    if not lid:
        return []

    sid = _text(shop_id)
    if sid:
        identity_query = {"shop_id": sid}
    else:
        token = get_search_token(str(client_name or "").strip())
        if not token:
            return []
        identity_query = {
            "client_name_search": token,
            "$or": [
                {"shop_id": {"$exists": False}},
                {"shop_id": None},
            ],
        }

    query = scoped_query({"tag": "shop", **identity_query}, lid)
    client = get_client("MAIN")
    documents: dict[str, dict[str, Any]] = {}
    for db_name in await database_names_for_client(client):
        cursor = client[db_name][QUOTATIONS_COLLECTION].find(query).sort("created_at", -1)
        async for quotation in cursor:
            quotation_id = _text(quotation.get("_id"))
            if quotation_id:
                documents.setdefault(quotation_id, quotation)

    return sorted(
        documents.values(),
        key=lambda quotation: str(quotation.get("created_at") or ""),
        reverse=True,
    )
