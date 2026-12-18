"""Shared gate-pass record creation.

``POST /gatepasses`` (normal receiving) and the monthly receiving-day confirm
both create gate passes. To keep DRAFT semantics consistent, the two paths
share this builder: it creates a NORMAL gate-pass document, journaled, version
bumped, enqueued for sync, and verified — exactly like the router did. The
only differences are ``status`` (DRAFT for monthly-generated passes) and the
``origin`` trace.
"""
from datetime import datetime, timezone
import re
from typing import Optional

from bson import ObjectId

from ..app_time import wall_clock
from ..crypto_helper import decrypt_dict, encrypt_dict
from ..database.main_db import gatepasses_collection
from ..repositories.main_repository import bump_version, enqueue_sync
from ..services.transaction_events import (
    build_item_delta,
    record_event,
    EVENT_GATE_PASS_CREATED,
)
from ..services.manual_references import reserve_generated_reference
from ..services import quotation_links
from ..services.verification_service import attach_verification_to
from ..models import GatePassCreate

SENSITIVE_FIELDS = ["client_name", "items", "notes"]

ALLOWED_STATUSES = ("RECEIVED", "DRAFT")


async def _quotation_price_snapshot(quotation_id: Optional[str], laundry_id: str) -> dict:
    if not quotation_id:
        return {}
    try:
        quotation_oid = ObjectId(quotation_id)
    except Exception:
        return {}

    from ..database.connection_manager import get_client

    from ..tenancy import scoped_query

    client = get_client("MAIN")
    quotation = None
    for database_name in await quotation_links.database_names_for_client(client):
        try:
            quotation = await client[database_name]["quotations"].find_one(
                scoped_query({"_id": quotation_oid}, laundry_id)
            )
        except Exception:
            continue
        if quotation:
            break
    if not quotation:
        return {}

    try:
        quotation = decrypt_dict(quotation, ["client_name", "quotation_title", "line_items"])
    except Exception:
        return {}

    prices = {}
    for line in quotation.get("line_items", []) or []:
        if not isinstance(line, dict):
            continue
        item_name = " ".join((line.get("item_name") or "").casefold().split())
        if not item_name:
            continue
        base_price = line.get("unit_price") or line.get("price") or 0
        specifications = line.get("specifications") or []
        if specifications:
            for variant in specifications:
                if not isinstance(variant, dict):
                    continue
                specification = " ".join((variant.get("specification") or "").casefold().split())
                prices[f"{item_name}||{specification}"] = float(variant.get("unit_price") or base_price or 0)
        else:
            prices[f"{item_name}||"] = float(base_price or 0)
    return prices


def _serialize(doc: dict) -> dict:
    decrypted = decrypt_dict(doc, SENSITIVE_FIELDS)
    decrypted["id"] = str(decrypted["_id"])
    del decrypted["_id"]
    if not isinstance(decrypted.get("items"), list):
        decrypted["items"] = []
    return decrypted


async def next_receiving_number(receiving_date: datetime) -> str:
    """Generate a unique ``GP-YYYYMMDD-XXXX`` number (server-authoritative).

    The XXXX sequence is scoped per day so numbers stay short and readable;
    collisions are impossible because the insert re-checks uniqueness.
    """
    base = receiving_date.strftime("GP-%Y%m%d")
    prefix = f"{base}-"
    # Find the highest existing same-day number to continue the sequence.
    latest = await gatepasses_collection.find_one(
        {"gate_pass_number": {"$regex": f"^{re.escape(prefix)}"}},
        sort=[("gate_pass_number", -1)],
    )
    if latest:
        start = int(latest["gate_pass_number"].split("-")[-1]) + 1
    else:
        start = 1
    while True:
        candidate = f"{prefix}{start:04d}"
        existing = await gatepasses_collection.find_one({"gate_pass_number": candidate})
        if not existing and await reserve_generated_reference(candidate, "gate pass number"):
            return candidate
        start += 1


async def create_gate_pass_record(
    payload: GatePassCreate,
    user: dict,
    *,
    status: str = "RECEIVED",
    origin: Optional[dict] = None,
    laundry_id: str,
) -> dict:
    """Create a gate pass document and run the full journal/sync/verify chain.

    ``payload.gate_pass_number`` must already be unique (caller should pass a
    server-generated number for DRAFT creation, or the client number for the
    normal flow where uniqueness is enforced upfront).

    ``laundry_id`` is required and always stamped: no gate pass exists outside
    exactly one laundry.
    """
    if status not in ALLOWED_STATUSES:
        raise ValueError(f"Unsupported gate pass status: {status}")

    processed_items = []
    for item in payload.items:
        processed_items.append(
            {
                "item_name": item.item_name,
                "category": item.category,
                "specification": item.specification,
                "client_qty": item.client_qty,
                "received_qty": item.received_qty,
                "difference": item.received_qty - item.client_qty,
                "unit": item.unit,
                "piece_count": item.piece_count,
                "mismatch_reason": item.mismatch_reason,
                "mismatch_notes": item.mismatch_notes,
                "rewashed": bool(item.rewashed),
            }
        )

    now = datetime.now(timezone.utc)
    price_snapshot = await _quotation_price_snapshot(payload.quotation_id, laundry_id)
    # The quotation link is authoritative. An explicitly provided id is only a
    # fallback for legacy passes created without a quotation.
    hotel_id = await quotation_links.active_hotel_id_for_quotation(
        payload.quotation_id, laundry_id
    )
    if not hotel_id and payload.hotel_id:
        hotel_id = str(payload.hotel_id).strip().lower() or None
    shop_id = str(payload.shop_id or "").strip().lower() or None
    doc = {
        "laundry_id": laundry_id,
        "gate_pass_number": payload.gate_pass_number,
        "manual_gate_pass_number": payload.manual_gate_pass_number,
        "manual_bill_number": payload.manual_bill_number,
        "alrs_number": payload.alrs_number,
        "client_name": payload.client_name,
        # Same wall-clock handling as the normal receiving path, so a
        # monthly-generated pass sorts by the same day boundary.
        "receiving_date": wall_clock(payload.receiving_date),
        "received_by": payload.received_by,
        "items": processed_items,
        "status": status,
        "notes": payload.notes,
        "quotation_id": payload.quotation_id,
        "hotel_id": hotel_id,
        "shop_id": shop_id,
        "quotation_price_snapshot": {
            "quotation_id": payload.quotation_id,
            "captured_at": now,
            "prices": price_snapshot,
        } if price_snapshot else None,
        "origin": origin,
        "created_at": now,
        "updated_at": now,
        "adjustments": [],
    }

    encrypted_doc = encrypt_dict(doc, SENSITIVE_FIELDS)
    result = await gatepasses_collection.insert_one(encrypted_doc)
    created = await gatepasses_collection.find_one({"_id": result.inserted_id})

    serialized = _serialize(created)

    new_version = await bump_version("gatepass", result.inserted_id)
    await enqueue_sync("gatepass", result.inserted_id, new_version)
    serialized = await attach_verification_to("gatepass", result.inserted_id, serialized)

    await record_event(
        entity_type="gatepass",
        entity_id=serialized["id"],
        event_type=EVENT_GATE_PASS_CREATED,
        user_id=user.get("auth_id", "system"),
        user_name=user.get("user_name"),
        new_status=status,
        item_deltas=[
            build_item_delta(item["item_name"], item.get("specification"), 0, item["received_qty"])
            for item in processed_items
        ],
        meta={
            "gate_pass_number": payload.gate_pass_number,
            "origin": origin,
            "draft": status == "DRAFT",
        },
    )

    # 0007 audit log: one writer, one schema — see router_utils.log_audit.
    # The previous direct insert wrote only the legacy aliases, with no
    # laundry stamp and no blank-actor normalisation, so tenant-scoped
    # readers could not attribute this row the way they attribute every
    # other audit row written through the canonical writer.
    from ..router_utils import log_audit as canonical_log_audit

    await canonical_log_audit(
        user.get("auth_id", "system"),
        "RECEIVING_CREATE",
        "gatepass",
        serialized["id"],
        {"gate_pass_number": payload.gate_pass_number, "status": status},
        laundry_id=laundry_id,
    )
    return serialized