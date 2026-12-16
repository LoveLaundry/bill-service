"""Shared helpers, constants and router(s) for `bills`.

Split from `bills.py`; feature modules import from here and
`bills.py` re-exports attributes via ``__getattr__``.
"""
import logging
import os
import re
from ..crypto_helper import decrypt_dict
from ..database.main_db import bills_collection, deliveries_collection, gatepasses_collection
from ..models import BillItemIn
from ..money import add as money_add, money, sub as money_sub
from ..services import balance_engine as be, quotation_links
from ..services.operations_context import source_filter
from ..tenancy import LOVE_LAUNDRY_ID, assert_same_laundry, resolve_laundry_id, scoped_query
from bson import ObjectId
from bson.errors import InvalidId
from datetime import datetime, timezone
from fastapi import APIRouter, HTTPException, status
from pydantic import BaseModel
from typing import Dict, List, Optional
logger = logging.getLogger(__name__)


router = APIRouter(prefix="/bills", tags=["bills"])


SENSITIVE_FIELDS = [
    "client_name",
    "quotation_title",
    "notes",
    "items",
]


PAYMENT_SENSITIVE_FIELDS = ["client_name", "notes"]

PAYMENT_SENSITIVE_FIELDS = ["client_name", "notes"]
DELIVERY_SENSITIVE_FIELDS = ["client_name", "items", "notes"]

DELIVERY_SENSITIVE_FIELDS = ["client_name", "items", "notes"]
GATEPASS_SENSITIVE_FIELDS = ["client_name", "items", "notes"]

GATEPASS_SENSITIVE_FIELDS = ["client_name", "items", "notes"]
QUOTATION_SENSITIVE_FIELDS = ["client_name", "quotation_title", "line_items"]


def _serialize(doc: dict) -> dict:
    try:
        decrypted = decrypt_dict(doc, SENSITIVE_FIELDS)
    except Exception as e:
        raise HTTPException(
            status_code=500, detail=f"Failed to decrypt document: {str(e)}"
        )

    decrypted["id"] = str(decrypted["_id"])
    del decrypted["_id"]
    return decrypted


async def _attach_receiving_date(bill_doc: dict, serialized: dict) -> dict:
    """Expose the linked gate pass's received date on bills for invoice rows."""
    gate_pass = None
    gate_pass_id = bill_doc.get("gate_pass_id")
    if gate_pass_id and ObjectId.is_valid(str(gate_pass_id)):
        gate_pass = await gatepasses_collection.find_one(
            {"_id": ObjectId(str(gate_pass_id))}
        )

    if gate_pass is None:
        for delivery_id in bill_doc.get("delivery_ids") or []:
            if not ObjectId.is_valid(str(delivery_id)):
                continue
            delivery = await deliveries_collection.find_one(
                {"_id": ObjectId(str(delivery_id))}
            )
            if not delivery:
                continue
            source_ids = delivery.get("source_gate_pass_ids") or [
                delivery.get("gate_pass_id")
            ]
            for source_id in source_ids:
                if source_id and ObjectId.is_valid(str(source_id)):
                    gate_pass = await gatepasses_collection.find_one(
                        {"_id": ObjectId(str(source_id))}
                    )
                    if gate_pass:
                        break
            if gate_pass:
                break

    if gate_pass:
        serialized["receiving_date"] = gate_pass.get("receiving_date")
    return serialized


def _item_unit(item_name: str, unit: Optional[str] = None) -> str:
    return unit or ("kg" if "curtain" in item_name.casefold() else "pcs")


def _serialize_payment(doc: dict) -> dict:
    try:
        decrypted = decrypt_dict(doc, PAYMENT_SENSITIVE_FIELDS)
    except Exception as e:
        raise HTTPException(
            status_code=500, detail=f"Failed to decrypt payment: {str(e)}"
        )
    decrypted["id"] = str(decrypted["_id"])
    del decrypted["_id"]
    return decrypted


async def _owned_bill(bill_id: str, current_user: dict):
    """Fetch a bill iff it belongs to the caller's laundry (404 otherwise)."""
    laundry_id = resolve_laundry_id(current_user)
    oid = _parse_object_id(bill_id)
    doc = await bills_collection.find_one({"_id": oid})
    assert_same_laundry(doc, laundry_id, "Bill")
    return laundry_id, oid, doc


def _parse_object_id(bill_id: str) -> ObjectId:
    try:
        return ObjectId(bill_id)
    except InvalidId:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid bill ID"
        )


async def log_audit(
    user_id: str,
    action: str,
    entity: str,
    entity_id: str,
    details: dict = None,
    laundry_id: str | None = None,
):
    # One writer, one schema — see router_utils.log_audit (canonical keys plus
    # the legacy aliases the report UI renders).
    from ..router_utils import log_audit as canonical_log_audit
    return await canonical_log_audit(user_id, action, entity, entity_id, details, None, laundry_id)


def normalize_price_name(name: str) -> str:
    """Case/whitespace-insensitive item identity for quotation lookups."""
    return re.sub(r"\s+", " ", (name or "").strip()).casefold()


def lookup_quotation_price(price_map: Dict[str, dict], name: str) -> Optional[dict]:
    """Find the agreed price for an item, tolerating spelling differences.

    Gate passes and quotations are typed independently ("Bath Towel" vs
    "Bath towel (White)"), so an exact string key used to make a perfectly
    priced item look unpriced. An exact normalized match wins; a unique
    prefix match is the only fallback, because billing the wrong variant is
    worse than refusing.
    """
    key = normalize_price_name(name)
    if not key:
        return None
    direct = price_map.get(name) or price_map.get(key)
    if direct:
        return direct
    candidates = [
        value
        for candidate, value in price_map.items()
        if candidate.startswith(key + " ") or key.startswith(candidate + " ")
    ]
    return candidates[0] if len(candidates) == 1 else None


def _quotation_db_names() -> List[str]:
    """Database names to search for quotations, configured ones first.

    The quotation service's main database name is deployment-configurable
    (MONGODB_MAIN_DB / MONGODB_DB_NAME), so hardcoding three historical names
    is how a linked quotation can exist and still be invisible to billing.
    """
    names = ["quotations_db", "quotations", "laundry_db"]
    for env in ("MONGODB_MAIN_DB", "MONGODB_DB_NAME", "DB_MAIN_NAME", "MONGO_DB_NAME"):
        value = (os.getenv(env) or "").strip()
        if value and value not in names:
            names.insert(0, value)
    return names


async def find_quotation_document(quotation_id: str, laundry_id: str) -> Optional[dict]:
    """Locate a quotation on the MAIN cluster, still encrypted.

    Known/default database names are tried first; a tenant-scoped scan of the
    cluster is the last resort so a deployment with a custom database name
    still prices correctly. Every miss is logged with the names that were
    tried instead of silently returning no prices.
    """
    from ..database.connection_manager import get_client

    try:
        q_oid = ObjectId(quotation_id)
    except Exception:
        return None

    motor_client = get_client("MAIN")
    tried: List[str] = []
    for db_name in _quotation_db_names():
        tried.append(db_name)
        try:
            doc = await motor_client[db_name]["quotations"].find_one(
                scoped_query({"_id": q_oid}, laundry_id)
            )
            if doc:
                return doc
        except Exception as exc:
            logger.warning("Could not read quotation %s from %s: %s", quotation_id, db_name, exc)

    try:
        for db_name in await motor_client.list_database_names():
            if db_name in tried or db_name in {"admin", "local", "config"}:
                continue
            doc = await motor_client[db_name]["quotations"].find_one(
                scoped_query({"_id": q_oid}, laundry_id)
            )
            if doc:
                logger.warning(
                    "Quotation %s lives in database %s, which is not in the configured names.",
                    quotation_id,
                    db_name,
                )
                return doc
    except Exception as exc:
        logger.warning("Could not enumerate databases for quotation %s: %s", quotation_id, exc)

    logger.warning(
        "Quotation %s not found for laundry %s (tried %s)",
        quotation_id,
        laundry_id,
        ", ".join(tried),
    )
    return None


async def get_quotation_prices(quotation_id: str, laundry_id: str) -> tuple:
    """Fetch quotation pricing (the agreed price list) for a client.

    A quotation is a PRICE LIST, not a transaction: this function reads only
    item names and agreed unit prices from it. It returns
    ``(prices_by_item_name, quotation_client_name)`` so the caller can refuse
    to price one hotel's laundry with another hotel's contract.

    Failures return an empty map rather than raising: an unreachable
    quotation database must not 500 a bill, but it is logged so the silent
    "no prices" degradation is visible instead of invisible.
    """
    import logging

    log = logging.getLogger("bill_service")

    try:
        ObjectId(quotation_id)
    except Exception:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid quotation_id format.",
        )

    # Search known quotation DB names (mirrors quotation-service config defaults)
    quotation_doc = await find_quotation_document(quotation_id, laundry_id)

    if not quotation_doc:
        # Return empty price map — prices will fall back to manual item prices
        return {}, None

    try:
        q_decrypted = decrypt_dict(quotation_doc, QUOTATION_SENSITIVE_FIELDS)
    except Exception as exc:
        # A MASTER_KEY mismatch silently turning every price into "0.0" is far
        # worse than a loud log line.
        log.error("Could not decrypt quotation %s for pricing: %s", quotation_id, exc)
        return {}, None

    prices = {}
    for item in q_decrypted.get("line_items", []) or []:
        if not isinstance(item, dict):
            continue
        name = item.get("item_name")
        if not name:
            continue
        price = float(item.get("unit_price") or item.get("price") or 0.0)
        if price <= 0:
            # The line's default may live only on its specifications; a single
            # distinct variant price is unambiguous enough to use as default.
            spec_prices = {
                float(spec.get("unit_price") or 0.0)
                for spec in (item.get("specifications") or [])
                if isinstance(spec, dict)
            } - {0.0}
            if len(spec_prices) == 1:
                price = spec_prices.pop()
        prices[normalize_price_name(name)] = {
            "price": price,
            "category": item.get("category"),
            "item_name": name,
        }
    return prices, (q_decrypted.get("client_name") or "").strip() or None


async def _load_universe_deliveries(gp_ids: List[str]) -> List[dict]:
    """Every non-cancelled delivery that draws from any of ``gp_ids``.

    This is the movement universe a bill may draw its billable quantity from.
    Both billing legs use it so the already-billed lookup and the delivered
    quantity are always computed over the same set of deliveries — which is what
    stops a second bill against the same gate pass from re-billing the first
    bill's pieces.
    """
    deliveries: List[dict] = []
    for gpid in gp_ids or []:
        cursor = deliveries_collection.find(
            {**source_filter(gpid), "status": {"$ne": "CANCELLED"}}
        )
        async for del_doc in cursor:
            deliveries.append(del_doc)
    return deliveries


async def _assert_items_within_billable_ceiling(
    bill_doc: dict, items: List["BillItemIn"]
) -> None:
    """Reject bill line items that exceed the delivered-and-unbilled quantity.

    ``bill_doc`` is the decrypted bill. The ceiling is the delivered quantity of
    the bill's own movement universe, minus whatever OTHER non-cancelled bills
    have already charged for it. This bill's existing lines are excluded from
    the already-billed total, so raising a line's quantity by exactly what is
    added stays legal while any jump beyond the real delivery ceiling fails.
    """
    gp_ids: List[str] = []
    raw_gp = bill_doc.get("gate_pass_id")
    if raw_gp:
        gp_ids.append(str(raw_gp))
    universe = await _load_universe_deliveries(gp_ids)
    # A manual bill (no gate pass) has no delivery universe to check against.
    if not gp_ids and not universe:
        return

    if not gp_ids:
        for d in universe:
            for gpid in be.source_gate_pass_ids(d):
                if gpid not in gp_ids:
                    gp_ids.append(gpid)

    all_del_ids = [d["_id"] for d in universe] + [
        ObjectId(d_id) for d_id in (bill_doc.get("delivery_ids") or []) if ObjectId.is_valid(str(d_id))
    ]
    already_billed: Dict[str, float] = {}
    or_clauses = []
    if all_del_ids:
        or_clauses.append({"delivery_ids": {"$in": all_del_ids}})
    if gp_ids:
        or_clauses.append({"gate_pass_id": {"$in": gp_ids}})
    if not or_clauses:
        return

    async for pb_doc in bills_collection.find(
        {"payment_status": {"$ne": "CANCELLED"}, "$or": or_clauses}
    ):
        if str(pb_doc.get("_id")) == str(bill_doc.get("id") or bill_doc.get("_id") or ""):
            continue  # this bill's own lines are replaced, not added
        pb_dec = decrypt_dict(pb_doc, SENSITIVE_FIELDS)
        for it in pb_dec.get("items") or []:
            name = it.get("item_name")
            if name:
                already_billed[name] = already_billed.get(name, 0) + be.as_qty(it.get("quantity"))

    ceiling = be.compute_billable_delivered_by_name(universe, already_billed)
    for item in items or []:
        name = (item.item_name or "").strip()
        allowed = ceiling.get(name, 0)
        if item.quantity > allowed:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Double-Billing constraint violation. Item '{name}' requested: "
                    f"{item.quantity}, but only {allowed} delivered and not yet billable."
                ),
            )


def _gatepass_lookup_stage(laundry_id: str) -> dict:
    """Join bills to their gate pass for receiving-date filtering.

    ``gate_pass_id`` is a string, ``_id`` an ObjectId. ``$convert`` maps
    missing/malformed ids (manual bills carry ``gate_pass_id=None``) to null
    instead of throwing like ``$toObjectId`` did.

    The join is also constrained to the caller's laundry. Matching on ``_id``
    alone would happily attach another tenant's gate pass if a bill ever held a
    foreign ``gate_pass_id``; the same transitional rule as
    :func:`tenancy.laundry_match` keeps legacy (unstamped) gate passes visible to
    the historical tenant only.
    """
    if laundry_id == LOVE_LAUNDRY_ID:
        tenant_condition = {
            "$or": [
                {"$eq": ["$laundry_id", LOVE_LAUNDRY_ID]},
                {"$eq": [{"$type": "$laundry_id"}, "missing"]},
                {"$eq": ["$laundry_id", None]},
            ]
        }
    else:
        tenant_condition = {"$eq": ["$laundry_id", laundry_id]}

    return {
        "$lookup": {
            "from": "gatepasses",
            "let": {"gp_id_str": "$gate_pass_id"},
            "pipeline": [
                {
                    "$match": {
                        "$expr": {
                            "$and": [
                                {
                                    "$eq": [
                                        "$_id",
                                        {
                                            "$convert": {
                                                "input": "$$gp_id_str",
                                                "to": "objectId",
                                                "onError": None,
                                                "onNull": None,
                                            }
                                        },
                                    ]
                                },
                                tenant_condition,
                            ]
                        }
                    }
                },
            ],
            "as": "gp",
        }
    }


def _combine_name_filters(*tokens: Optional[str]) -> dict:
    """Merge client-name search tokens: multiple become an ``$and`` instead of
    one silently overwriting the other (both resolve to one field)."""
    clauses = [{"client_name_search": token} for token in tokens if token]
    if len(clauses) == 1:
        return clauses[0]
    if len(clauses) > 1:
        return {"$and": clauses}
    return {}


def _merge_match(query: dict, extra: dict) -> dict:
    """Combine two Mongo filters without one top-level ``$or`` eating the other."""
    if not extra:
        return query
    if not query:
        return extra
    if "$or" in query or "$or" in extra:
        return {"$and": [query, extra]}
    return {**query, **extra}


async def _hotel_link_match(
    hotel_id: str,
    laundry_id: str,
    client_name: Optional[str] = None,
) -> dict:
    """Match bills by hotel identity, linked quotation, or legacy client name."""
    return await quotation_links.hotel_match(hotel_id, laundry_id, client_name)

# ── Bill Edit (PATCH) ─────────────────────────────────────────────────────────

class BillEdit(BaseModel):
    client_name: Optional[str] = None
    quotation_title: Optional[str] = None
    notes: Optional[str] = None
    discounts: Optional[float] = None
    transport_fee: Optional[float] = None
    taxes: Optional[float] = None
    additional_charges: Optional[float] = None
    items: Optional[List[BillItemIn]] = None


# --- Payment APIs ---
def _payment_bill_cas_filter(doc: dict, oid: ObjectId) -> dict:
    """Match the money state read by a payment before changing its aggregates."""
    query = {"_id": oid}
    for field in ("paid_amount", "grand_total", "outstanding_amount", "payment_status"):
        if field in doc:
            query[field] = doc[field]
        else:
            query[field] = {"$exists": False}
    return query


async def _reserve_bill_payment(oid: ObjectId, amount: float, now: datetime) -> tuple[dict, dict]:
    """Atomically reserve amount against the current bill balance using CAS.

    MongoDB updates a single document atomically across processes. Comparing
    every accounting field read prevents one request from overwriting another
    request's newer aggregate values.
    """
    for _ in range(20):
        doc = await bills_collection.find_one({"_id": oid})
        if not doc:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="Bill not found"
            )

        dec_bill = _serialize(doc)
        if dec_bill["payment_status"] == "CANCELLED":
            raise HTTPException(
                status_code=400, detail="Cannot record payments on a cancelled bill."
            )

        paid_amount = money(dec_bill.get("paid_amount") or 0)
        grand_total = money(dec_bill["grand_total"])
        outstanding = money_sub(grand_total, paid_amount)
        if outstanding < 0:
            outstanding = 0.0
        if amount > outstanding + 0.01:
            raise HTTPException(
                status_code=400,
                detail=f"Payment amount of {amount} exceeds outstanding block of {outstanding}.",
            )

        new_paid = money_add(paid_amount, amount)
        new_outstanding = money_sub(grand_total, new_paid)
        if new_outstanding < 0.01:
            new_outstanding = 0.0
            new_status = "PAID"
        else:
            new_status = "PARTIALLY_PAID"

        result = await bills_collection.update_one(
            _payment_bill_cas_filter(doc, oid),
            {
                "$set": {
                    "paid_amount": new_paid,
                    "outstanding_amount": new_outstanding,
                    "payment_status": new_status,
                    "updated_at": now,
                }
            },
        )
        if result.modified_count == 1:
            return dec_bill, {
                "paid_amount": new_paid,
                "outstanding_amount": new_outstanding,
                "payment_status": new_status,
            }

    raise HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail="Bill was updated concurrently. Please retry the payment.",
    )


async def _rollback_bill_payment(oid: ObjectId, amount: float, prior_status: str) -> None:
    """Compensate a successful bill reservation if its payment row cannot save."""
    for _ in range(20):
        doc = await bills_collection.find_one({"_id": oid})
        if not doc:
            raise RuntimeError("Bill disappeared while restoring its payment balance")

        dec_bill = _serialize(doc)
        paid_amount = money(dec_bill.get("paid_amount") or 0)
        grand_total = money(dec_bill["grand_total"])
        restored_paid = max(0.0, money_sub(paid_amount, amount))
        restored_outstanding = money_sub(grand_total, restored_paid)
        if restored_outstanding < 0.01:
            restored_outstanding = 0.0
            restored_status = "PAID"
        elif restored_paid > 0:
            restored_status = "PARTIALLY_PAID"
        else:
            restored_status = prior_status

        # A cancellation that happened while the write was in flight remains
        # authoritative; compensation only restores its monetary aggregates.
        if dec_bill["payment_status"] == "CANCELLED":
            restored_status = "CANCELLED"

        result = await bills_collection.update_one(
            _payment_bill_cas_filter(doc, oid),
            {
                "$set": {
                    "paid_amount": restored_paid,
                    "outstanding_amount": restored_outstanding,
                    "payment_status": restored_status,
                    "updated_at": datetime.now(timezone.utc),
                }
            },
        )
        if result.modified_count == 1:
            return

    raise RuntimeError("Bill changed repeatedly while restoring its payment balance")


class PaymentReverse(BaseModel):
    """Payload for reversing a recorded payment."""

    reason: Optional[str] = None

