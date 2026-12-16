"""`bills` facade.

Core routes remain here; feature routes live in sibling modules
sharing router(s) from `bills_common`. Module attributes
are re-exported through ``__getattr__`` for backward compatibility.
"""
from ..app_time import day_query, day_query_end
from ..auth_helper import require_capability
from ..crypto_helper import decrypt_dict, encrypt_dict, get_search_token
from ..database.main_db import bills_collection, deliveries_collection, gatepasses_collection
from ..models import BillCreate, BillListResponse, BillModel
from ..money import bill_totals, mul2, sub as money_sub
from ..repositories.main_repository import bump_version, enqueue_sync
from ..services import balance_engine as be, idempotency, quotation_links
from ..services.hotel_code import format_bill_number
from ..services.operations_context import source_filter
from ..services.transaction_events import EVENT_BILL_CREATED, build_item_delta, record_event
from ..services.verification_service import attach_verification_to
from ..tenancy import assert_same_laundry, owned_filter, resolve_laundry_id, scoped_query
from bson import ObjectId
from bson.errors import InvalidId
from datetime import datetime, timezone
from fastapi import Depends, HTTPException, Query, Request, status
from typing import Optional
from .bills_common import BillEdit, DELIVERY_SENSITIVE_FIELDS, GATEPASS_SENSITIVE_FIELDS, SENSITIVE_FIELDS, _assert_items_within_billable_ceiling, _attach_receiving_date, _combine_name_filters, _gatepass_lookup_stage, _hotel_link_match, _item_unit, _merge_match, _owned_bill, _parse_object_id, _serialize, get_quotation_prices, log_audit, lookup_quotation_price, router
from . import bills_payments as _bills_payments
from . import bills_common as _bills_common

_FEATURE_MODULES = (_bills_payments, _bills_common)

def __getattr__(name):
    for _m in _FEATURE_MODULES:
        try:
            return getattr(_m, name)
        except AttributeError:
            pass
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

import logging
logger = logging.getLogger(__name__)


async def _refresh_invoice_for_bill(bill_doc: dict) -> None:
    """Recompute a bill's grouping invoice after the bill's money changed."""
    invoice_id = bill_doc.get("invoice_id")
    if not invoice_id:
        return
    try:
        from .invoices import refresh_invoice_totals

        await refresh_invoice_totals(str(invoice_id))
    except Exception:
        logger.warning("Could not refresh invoice %s after a bill change", invoice_id, exc_info=True)


@router.post("", response_model=BillModel, status_code=status.HTTP_201_CREATED)
async def create_bill(
    payload: BillCreate,
    current_user: dict = Depends(require_capability("bill:write")),
    request: Request = None,
):
    auth_id = current_user.get("auth_id", "system")
    laundry_id = resolve_laundry_id(current_user)

    # Idempotent create: retried requests reuse the previously created bill.
    existing_created = await idempotency.find_previous(
        request, auth_id, laundry_id, "bill", bills_collection
    )
    if existing_created:
        return await attach_verification_to(
            "bill", existing_created["_id"], _serialize(existing_created)
        )

    # 0. Resolve gate pass (optional) and its quotation for pricing
    gp_doc = None
    gp_dec = None
    if payload.gate_pass_id:
        try:
            gp_oid = ObjectId(payload.gate_pass_id)
        except InvalidId:
            raise HTTPException(
                status_code=400, detail="Invalid gate_pass_id format."
            )
        gp_doc = await gatepasses_collection.find_one({"_id": gp_oid})
        assert_same_laundry(gp_doc, laundry_id, "Gate Pass")
        if not gp_doc:
            raise HTTPException(
                status_code=404, detail="Gate Pass not found."
            )
        gp_dec = decrypt_dict(gp_doc, GATEPASS_SENSITIVE_FIELDS)

    # ── Hotel separation: a bill can only ever be priced and issued for ONE
    # hotel. Refuse to mix, and refuse to price hotel A's laundry with hotel
    # B's contract.
    #
    # Registry ids are authoritative when both sides have one; the name checks
    # are a fallback for legacy documents. Names are compared order-insensitively
    # after the strict pass, because one hotel is often typed "Villa 1.2.3" in
    # one place and "1.2.3 Vila" in another.
    payload_hotel_id = str(payload.hotel_id).strip().lower() if payload.hotel_id else None
    gate_pass_hotel_id = (
        str(gp_dec.get("hotel_id") or "").strip().lower() or None if gp_dec else None
    )

    if gp_dec is not None and not be.same_client(payload.client_name, gp_dec.get("client_name")):
        same_registry = bool(
            payload_hotel_id and gate_pass_hotel_id and payload_hotel_id == gate_pass_hotel_id
        )
        if not same_registry and not be.same_client_loose(payload.client_name, gp_dec.get("client_name")):
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Hotel mismatch: the bill is for '{payload.client_name}' but gate pass "
                    f"{gp_dec.get('gate_pass_number')} belongs to '{gp_dec.get('client_name')}'."
                ),
            )

    gp_quotation_id = payload.quotation_id or (
        gp_dec.get("quotation_id") if gp_doc else None
    )
    # Resolve hotel identity from the same side-car link the platform tree uses.
    # When a quotation is present its link is authoritative, so an explicit
    # unlink hides an older stamped hotel id instead of resurrecting it.
    quotation_hotel_id = None
    if gp_quotation_id:
        quotation_hotel_id = await quotation_links.active_hotel_id_for_quotation(
            gp_quotation_id, laundry_id
        )
    bill_hotel_id = quotation_hotel_id
    if not bill_hotel_id:
        candidate = payload.hotel_id or (gp_dec.get("hotel_id") if gp_dec else None)
        bill_hotel_id = (str(candidate).strip().lower() or None) if candidate else None
    price_map, quotation_client = await get_quotation_prices(gp_quotation_id, laundry_id) if gp_quotation_id else ({}, None)
    if quotation_client and not be.same_client(payload.client_name, quotation_client):
        # The side-car link is the authority the platform tree shows. When it
        # exists, only an explicit conflicting selection in THIS request may
        # reject it - a stale gate-pass hotel id must not override the link.
        if quotation_hotel_id:
            conflict = bool(payload_hotel_id and payload_hotel_id != quotation_hotel_id)
        else:
            conflict = not be.same_client_loose(payload.client_name, quotation_client)
        if conflict:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Hotel mismatch: quotation {gp_quotation_id} is the price list for "
                    f"'{quotation_client}' (hotel {quotation_hotel_id or 'unknown'}), not "
                    f"'{payload.client_name}' (hotel {payload_hotel_id or gate_pass_hotel_id or 'unknown'})."
                ),
            )
        mismatch_note = (
            f"Accepted hotel name mismatch for quotation {gp_quotation_id}: "
            f"quotation '{quotation_client}' ({quotation_hotel_id}) vs bill "
            f"'{payload.client_name}' ({payload_hotel_id or gate_pass_hotel_id or 'no hotel id'})"
        )
        logger.warning(mismatch_note)

    # 2. Prevent Double Billing & Auto populate or validate quantities
    bill_items_to_save = []
    del_ids_to_save = payload.delivery_ids or []

    if del_ids_to_save:
        # The billable event is the RECEIVED quantity (business decision).
        # Gather every gate pass these deliveries draw from, then compute
        # what is still billable = received - already billed per item name.
        gp_ids_for_del = []
        for d_id in del_ids_to_save:
            d_oid = ObjectId(d_id)
            d_doc = await deliveries_collection.find_one({"_id": d_oid})
            assert_same_laundry(d_doc, laundry_id, "Delivery")
            if not d_doc:
                raise HTTPException(
                    status_code=400,
                    detail=f"Referenced delivery record '{d_id}' not found.",
                )

            d_dec = decrypt_dict(d_doc, DELIVERY_SENSITIVE_FIELDS)
            if d_dec.get("status") == "CANCELLED":
                raise HTTPException(
                    status_code=400,
                    detail=f"Delivery '{d_id}' is cancelled and cannot be billed.",
                )
            # A delivery may draw lines from several gate passes; the billable
            # base is every one of them, not just the primary.
            for gpid in be.source_gate_pass_ids(d_dec):
                if gpid not in gp_ids_for_del:
                    gp_ids_for_del.append(gpid)

        gp_items_list = []
        for gpid in gp_ids_for_del:
            try:
                g_obj = ObjectId(gpid)
            except InvalidId:
                continue
            g_doc = await gatepasses_collection.find_one({"_id": g_obj})
            assert_same_laundry(g_doc, laundry_id, "Gate Pass")
            if not g_doc:
                continue
            g_dec = decrypt_dict(g_doc, GATEPASS_SENSITIVE_FIELDS)
            # Every source pass, not just the one in `payload.gate_pass_id`.
            # A delivery may draw lines from two hotels' passes; billing it must
            # not slip hotel B's linen through on hotel A's contract.
            if not be.same_client(payload.client_name, g_dec.get("client_name")):
                raise HTTPException(
                    status_code=400,
                    detail=(
                        f"Hotel mismatch: the bill is for '{payload.client_name}' but one of "
                        f"the referenced deliveries draws from gate pass "
                        f"{g_dec.get('gate_pass_number')}, which belongs to "
                        f"'{g_dec.get('client_name')}'."
                    ),
                )
            gp_items_list.extend(g_dec.get("items", []))

        # Free re-washes are never billed — reject them explicitly with a clear
        # message (the billable map already excludes them, so this is a clearer
        # 400 than the generic "only X remaining" error).
        rewashed_names = {
            it.get("item_name")
            for it in gp_items_list
            if it.get("rewashed")
        }
        if rewashed_names:
            rewashed_names = {n for n in rewashed_names if n}

        # Map item_name -> already billed quantity for these deliveries AND
        # for the gate passes they belong to (GP-leg bills store no delivery ids).
        already_billed_map = {}
        billed_filter: dict = {
            "payment_status": {"$ne": "CANCELLED"},
            "$or": [
                {"delivery_ids": {"$in": del_ids_to_save}},
            ],
        }
        if gp_ids_for_del:
            billed_filter["$or"].append({"gate_pass_id": {"$in": gp_ids_for_del}})
        prev_bills_cursor = bills_collection.find(billed_filter)
        async for pb_doc in prev_bills_cursor:
            pb_dec = decrypt_dict(pb_doc, SENSITIVE_FIELDS)
            for item in pb_dec.get("items", []):
                name = item["item_name"]
                already_billed_map[name] = (
                    already_billed_map.get(name, 0) + item["quantity"]
                )

        # Compute remaining billable quantities on the received basis
        billable_map = be.compute_billable_received_by_name(gp_items_list, already_billed_map)

        if payload.items:
            # Validate input quantities against remaining billable balance
            for input_item in payload.items:
                name = input_item.item_name
                qty = input_item.quantity
                allowed = billable_map.get(name, 0)

                if name in rewashed_names and allowed <= 0:
                    raise HTTPException(
                        status_code=400,
                        detail=(
                            f"Item '{name}' is tagged as a free re-wash on "
                            "this gate pass and cannot be billed."
                        ),
                    )
                if qty > allowed:
                    raise HTTPException(
                        status_code=400,
                        detail=(
                            f"Double-Billing constraint violation. "
                            f"Item '{name}' requested: {qty}, but only {allowed} remaining is billable."
                        ),
                    )

                price_info = lookup_quotation_price(price_map, name) or {"price": input_item.unit_price, "category": input_item.category}
                unit_price = price_info["price"]
                line_total = mul2(unit_price, qty)
                bill_items_to_save.append(
                    {
                        "item_name": name,
                        "category": price_info.get("category") or input_item.category,
                        "unit_price": unit_price,
                        "quantity": qty,
                        "line_total": line_total,
                    }
                )
        else:
            # Auto-aggregate remaining billable
            for name, billable_qty in billable_map.items():
                if billable_qty <= 0:
                    continue
                price_info = lookup_quotation_price(price_map, name)
                if not price_info:
                    raise HTTPException(
                        status_code=400,
                        detail=f"Pricing rule for item '{name}' not defined in the quotation.",
                    )
                unit_price = price_info["price"]
                line_total = mul2(unit_price, billable_qty)
                bill_items_to_save.append(
                    {
                        "item_name": name,
                        "category": price_info["category"],
                        "unit_price": unit_price,
                        "quantity": billable_qty,
                        "line_total": line_total,
                    }
                )
    elif payload.gate_pass_id and gp_doc:
        # Derive billable items from the gate pass RECEIVED quantities,
        # minus whatever has already been billed for the pass (GP-leg bills
        # reference gate_pass_id; delivery-leg bills reference its deliveries).
        gp_del_ids = []
        gp_del_cursor = deliveries_collection.find(
            {**source_filter(payload.gate_pass_id), "status": {"$ne": "CANCELLED"}}
        )
        async for del_doc in gp_del_cursor:
            gp_del_ids.append(str(del_doc["_id"]))

        already_billed_map = {}
        already_billed_pieces = {}
        billed_filter: dict = {
            "payment_status": {"$ne": "CANCELLED"},
            "$or": [{"gate_pass_id": payload.gate_pass_id}],
        }
        if gp_del_ids:
            billed_filter["$or"].append({"delivery_ids": {"$in": gp_del_ids}})
        prev_bills_cursor = bills_collection.find(billed_filter)
        async for pb_doc in prev_bills_cursor:
            pb_dec = decrypt_dict(pb_doc, SENSITIVE_FIELDS)
            for item in pb_dec.get("items", []):
                name = item["item_name"]
                already_billed_map[name] = (
                    already_billed_map.get(name, 0) + item["quantity"]
                )
                already_billed_pieces[name] = (
                    already_billed_pieces.get(name, 0) + int(item.get("piece_count", 0) or 0)
                )

        gp_map = be.compute_billable_received_by_name(gp_dec.get("items", []), already_billed_map)
        received_by_name = {}
        pieces_by_name = {}
        unit_by_name = {}
        for gp_item in gp_dec.get("items", []):
            if gp_item.get("rewashed"):
                continue
            name = gp_item.get("item_name", "")
            received_by_name[name] = received_by_name.get(name, 0) + float(gp_item.get("received_qty", 0) or 0)
            pieces_by_name[name] = pieces_by_name.get(name, 0) + int(gp_item.get("piece_count", 0) or 0)
            unit_by_name[name] = _item_unit(name, gp_item.get("unit"))

        def unbilled_pieces(name: str, unbilled_qty: float) -> int:
            total_pieces = pieces_by_name.get(name, 0)
            received_qty = received_by_name.get(name, 0)
            billed_pieces = already_billed_pieces.get(name, 0)
            if billed_pieces > 0:
                return max(0, total_pieces - billed_pieces)
            if total_pieces <= 0 or received_qty <= 0:
                return 0
            return min(total_pieces, round(total_pieces * unbilled_qty / received_qty))

        rewashed_names = {
            it.get("item_name")
            for it in (gp_dec.get("items") or [])
            if it.get("rewashed") and it.get("item_name")
        }

        if payload.items:
            for input_item in payload.items:
                name = input_item.item_name
                qty = input_item.quantity
                allowed = gp_map.get(name, 0)
                if name in rewashed_names and allowed <= 0:
                    raise HTTPException(
                        status_code=400,
                        detail=(
                            f"Item '{name}' is tagged as a free re-wash on "
                            "this gate pass and cannot be billed."
                        ),
                    )
                if qty > allowed:
                    raise HTTPException(
                        status_code=400,
                        detail=(
                            f"Item '{name}' requested: {qty}, but only "
                            f"{allowed} delivered (and not yet billed) on this gate pass."
                        ),
                    )
                price_info = lookup_quotation_price(price_map, name) or {
                    "price": input_item.unit_price,
                    "category": input_item.category,
                }
                unit_price = price_info["price"]
                line_total = mul2(unit_price, qty)
                bill_items_to_save.append(
                    {
                        "item_name": name,
                        "category": price_info.get("category") or input_item.category,
                        "unit_price": unit_price,
                        "quantity": qty,
                        "line_total": line_total,
                        "piece_count": input_item.piece_count or unbilled_pieces(name, qty),
                        "unit": _item_unit(name, input_item.unit or unit_by_name.get(name)),
                    }
                )
        else:
            for name, qty in gp_map.items():
                if qty <= 0:
                    continue
                price_info = lookup_quotation_price(price_map, name)
                if not price_info:
                    available = sorted({info.get("item_name") or key for key, info in price_map.items()})
                    preview = ", ".join(available[:8]) + (
                        f" (+{len(available) - 8} more)" if len(available) > 8 else ""
                    )
                    raise HTTPException(
                        status_code=400,
                        detail=(
                            f"Pricing rule for item '{name}' not defined"
                            + (f" in quotation {gp_quotation_id}" if gp_quotation_id else "")
                            + (
                                f". Items on the quotation: {preview}."
                                if preview
                                else ". Link a quotation to the gate pass first."
                            )
                        ),
                    )
                unit_price = price_info["price"]
                line_total = mul2(unit_price, qty)
                bill_items_to_save.append(
                    {
                        "item_name": name,
                        "category": price_info.get("category"),
                        "unit_price": unit_price,
                        "quantity": qty,
                        "line_total": line_total,
                        "piece_count": unbilled_pieces(name, qty),
                        "unit": unit_by_name.get(name, _item_unit(name)),
                    }
                )

    else:
        # Create manually from items list in payload
        if not payload.items:
            raise HTTPException(
                status_code=400,
                detail="Must provide either delivery_ids or custom items payload.",
            )

        for input_item in payload.items:
            # Use price from quotation if available, otherwise pay what they passed
            name = input_item.item_name
            price_info = lookup_quotation_price(price_map, name) or {"price": input_item.unit_price, "category": input_item.category}
            unit_price = price_info["price"]
            line_total = mul2(unit_price, input_item.quantity)
            bill_items_to_save.append(
                {
                    "item_name": name,
                    "category": price_info.get("category"),
                    "unit_price": unit_price,
                    "quantity": input_item.quantity,
                    "line_total": line_total,
                    "piece_count": input_item.piece_count,
                    "unit": _item_unit(name, input_item.unit),
                }
            )

    if not bill_items_to_save:
        raise HTTPException(
            status_code=400,
            detail="No billable items found. Everything in these deliveries might have already been billed.",
        )

    # 3. Calculate Totals — single bill-totals function (Decimal, 2 dp).
    totals = bill_totals(
        bill_items_to_save,
        discounts=payload.discounts or 0.0,
        transport_fee=payload.transport_fee or 0.0,
        taxes=payload.taxes or 0.0,
        additional_charges=payload.additional_charges or 0.0,
    )
    total_quantity = totals["total_quantity"]
    total_amount = totals["total_amount"]
    discounts = payload.discounts or 0.0
    transport_fee = payload.transport_fee or 0.0
    taxes = payload.taxes or 0.0
    additional_charges = payload.additional_charges or 0.0
    grand_total = totals["grand_total"]

    now = datetime.now(timezone.utc)
    payment_status = "PAID" if payload.instant else "DRAFT"
    paid_amount = grand_total if payload.instant else 0.0
    outstanding_amount = 0.0 if payload.instant else grand_total
    doc = {
        "laundry_id": laundry_id,
        # Persist the effective quotation: a gate-pass quotation that supplied
        # the prices must stay traceable on the bill even when the client did
        # not repeat it in the POST body.
        "quotation_id": gp_quotation_id or "",
        "hotel_id": bill_hotel_id,
        "client_name": payload.client_name,
        "client_name_search": get_search_token(payload.client_name),
        "quotation_title": payload.quotation_title,
        "items": bill_items_to_save,
        "total_quantity": total_quantity,
        "total_amount": total_amount,
        "discounts": discounts,
        "transport_fee": transport_fee,
        "taxes": taxes,
        "additional_charges": additional_charges,
        "grand_total": grand_total,
        "payment_status": payment_status,
        "paid_amount": paid_amount,
        "outstanding_amount": outstanding_amount,
        "delivery_ids": del_ids_to_save,
        "gate_pass_id": payload.gate_pass_id,
        "receiving_date": gp_dec.get("receiving_date") if gp_dec else None,
        "manual_bill_number": gp_dec.get("manual_bill_number") if gp_dec else None,
        "manual_gate_pass_number": gp_dec.get("manual_gate_pass_number") if gp_dec else None,
        "alrs_number": gp_dec.get("alrs_number") if gp_dec else None,
        "notes": payload.notes,
        "created_at": now,
        "updated_at": now,
    }

    encrypted_doc = encrypt_dict(doc, SENSITIVE_FIELDS)
    result = await bills_collection.insert_one(encrypted_doc)
    created = await bills_collection.find_one({"_id": result.inserted_id})

    serialized = _serialize(created)

    # Main DB write succeeded -> bump version and enqueue replication
    new_version = await bump_version("bill", result.inserted_id)
    await enqueue_sync("bill", result.inserted_id, new_version)
    serialized = await attach_verification_to("bill", result.inserted_id, serialized)

    await record_event(
        entity_type="bill",
        entity_id=serialized["id"],
        event_type=EVENT_BILL_CREATED,
        laundry_id=laundry_id,
        gate_pass_id=payload.gate_pass_id,
        user_id=current_user.get("auth_id", "system"),
        user_name=current_user.get("user_name"),
        item_deltas=[
            build_item_delta(it["item_name"], None, 0, it["quantity"]) for it in bill_items_to_save
        ],
        meta={
            "delivery_ids": del_ids_to_save,
            "payment_status": payment_status,
            "grand_total": grand_total,
        },
    )

    await log_audit(
        current_user.get("auth_id", "system"),
        "BILL_CREATE",
        "bill",
        serialized["id"],
        laundry_id=laundry_id,
    )
    await idempotency.record_created(
        request, auth_id, "bill", serialized["id"], laundry_id
    )
    return serialized


@router.get("", response_model=BillListResponse)
async def list_bills(
    search: Optional[str] = Query(None),
    client_name: Optional[str] = Query(None),
    quotation_id: Optional[str] = Query(None),
    payment_status: Optional[str] = Query(None),
    invoiced: Optional[bool] = Query(None, description="Only bills inside an invoice (true) or outside one (false)"),
    date_from: Optional[datetime] = Query(None),
    date_to: Optional[datetime] = Query(None),
    gate_pass_date_from: Optional[datetime] = Query(None),
    gate_pass_date_to: Optional[datetime] = Query(None),
    skip: int = Query(0, ge=0),
    limit: int = Query(20, ge=1, le=5000),
    current_user: dict = Depends(require_capability("bill:read")),
    hotel_id: Optional[str] = None,
):
    use_pipeline = gate_pass_date_from or gate_pass_date_to

    if use_pipeline:
        pipeline: list = []

        base_match: dict = {}
        if client_name and not hotel_id:
            base_match["client_name_search"] = get_search_token(client_name)
        if quotation_id:
            base_match["quotation_id"] = quotation_id
        if payment_status:
            base_match["payment_status"] = payment_status
        if invoiced is True:
            base_match = _merge_match(
                base_match, {"invoice_id": {"$exists": True, "$nin": [None, ""]}}
            )
        elif invoiced is False:
            base_match = _merge_match(
                base_match,
                {"$or": [{"invoice_id": {"$exists": False}}, {"invoice_id": None}, {"invoice_id": ""}]},
            )
        if search:
            base_match.update(
                _combine_name_filters(
                    base_match.pop("client_name_search", None),
                    get_search_token(search),
                )
            )
        laundry_id = resolve_laundry_id(current_user)
        if hotel_id:
            base_match = _merge_match(
                base_match, await _hotel_link_match(hotel_id, laundry_id, client_name)
            )
        # The tenant match is unconditional: with only a gate-pass date filter the
        # pipeline used to start with no $match at all and scanned every tenant's
        # bills before filtering. scoped_query() handles the empty-filter case.
        pipeline.append({"$match": scoped_query(base_match, laundry_id)})

        # Join with gatepasses to access receiving_date (same tenant only)
        pipeline.append(_gatepass_lookup_stage(laundry_id))

        # Filter by gate pass receiving_date
        gp_date_match: dict = {}
        if gate_pass_date_from:
            gp_date_match["$gte"] = day_query(gate_pass_date_from)
        if gate_pass_date_to:
            gp_date_match["$lte"] = day_query_end(gate_pass_date_to)
        pipeline.append({
            "$match": {
                "gp": {"$ne": []},
                "gp.receiving_date": gp_date_match,
            }
        })

        pipeline.append(
            {
                "$addFields": {
                    "receiving_date": {
                        "$ifNull": [
                            "$receiving_date",
                            {"$arrayElemAt": ["$gp.receiving_date", 0]},
                        ]
                    }
                }
            }
        )
        # Drop the gate-pass join field after exposing the date.
        pipeline.append({"$project": {"gp": 0}})

        count_pipeline = pipeline + [{"$count": "total"}]
        count_result = await bills_collection.aggregate(count_pipeline).to_list(1)
        total = count_result[0]["total"] if count_result else 0

        # Sort, skip, limit
        pipeline.append({"$sort": {"created_at": -1}})
        pipeline.append({"$skip": skip})
        pipeline.append({"$limit": limit})

        cursor = bills_collection.aggregate(pipeline)
        docs = []
        async for doc in cursor:
            try:
                serialized = _serialize(doc)
                serialized = await _attach_receiving_date(doc, serialized)
                docs.append(await attach_verification_to("bill", doc["_id"], serialized))
            except HTTPException:
                logger.debug("non-fatal error suppressed", exc_info=True)

        return {"items": docs, "total": total}

    query: dict = {}

    if quotation_id:
        query["quotation_id"] = quotation_id

    if payment_status:
        query["payment_status"] = payment_status

    if invoiced is True:
        query = _merge_match(query, {"invoice_id": {"$exists": True, "$nin": [None, ""]}})
    elif invoiced is False:
        query = _merge_match(
            query,
            {"$or": [{"invoice_id": {"$exists": False}}, {"invoice_id": None}, {"invoice_id": ""}]},
        )

    if date_from or date_to:
        date_filter: dict = {}
        if date_from:
            date_filter["$gte"] = day_query(date_from)
        if date_to:
            date_filter["$lte"] = day_query_end(date_to)
        query["created_at"] = date_filter

    # With a hotel id, the client name belongs to the hotel match as a legacy
    # fallback (OR), not as a second top-level filter that would cancel it out.
    name_filter = _combine_name_filters(
        get_search_token(client_name) if client_name and not hotel_id else None,
        get_search_token(search) if search else None,
    )
    if name_filter:
        query.update(name_filter)

    laundry_id = resolve_laundry_id(current_user)
    if hotel_id:
        query = _merge_match(
            query, await _hotel_link_match(hotel_id, laundry_id, client_name)
        )
    query = scoped_query(query, laundry_id)
    total = await bills_collection.count_documents(query)
    cursor = (
        bills_collection.find(query)
        .sort("created_at", -1)
        .skip(skip)
        .limit(limit)
    )

    docs = []
    async for doc in cursor:
        try:
            serialized = _serialize(doc)
            serialized = await _attach_receiving_date(doc, serialized)
            docs.append(await attach_verification_to("bill", doc["_id"], serialized))
        except HTTPException:
            logger.debug("non-fatal error suppressed", exc_info=True)

    return {"items": docs, "total": total}


@router.get("/unbilled-gatepasses", response_model=list)
async def get_unbilled_gatepasses(
    client_name: Optional[str] = Query(None),
    current_user: dict = Depends(require_capability("bill:read")),
    hotel_id: Optional[str] = None,
):
    """
    Returns gate passes that have items ready to be billed.
    The billable event is the RECEIVED quantity (business decision), so a
    pass is listed as soon as it is received — delivery is not required.
    Optionally filter by client name.
    """
    from ..database.main_db import gatepasses_collection
    from ..services import operations_context as ctx

    query = {"status": {"$nin": ["CANCELLED"]}}

    if client_name and not hotel_id:
        query["client_name_search"] = get_search_token(client_name)

    laundry_id = resolve_laundry_id(current_user)
    if hotel_id:
        query = _merge_match(
            query,
            await quotation_links.hotel_match(hotel_id, laundry_id, client_name),
        )

    gp_cursor = gatepasses_collection.find(
        scoped_query(query, laundry_id)
    ).sort("receiving_date", -1)

    unbilled_gatepasses = []

    async for gp_doc in gp_cursor:
        try:
            gp = decrypt_dict(gp_doc, ["client_name", "items", "notes"])
            gp["id"] = str(gp_doc["_id"])
            gp_id = gp["id"]

            # Identify this pass's (non-cancelled) delivery records. Only the
            # lines that came from THIS pass count for this pass — a delivery
            # that also drew from another gate pass must not inflate this
            # pass's delivered totals.
            deliveries, _returns = await ctx.load_movements([gp_id])
            delivery_ids = [d["id"] for d in deliveries if d.get("id")]

            delivered_items = {}
            for key, qty in be.compute_delivered_by_gate_pass(deliveries).get(
                gp_id, {}
            ).items():
                delivered_items[be.flatten_name(key)] = (
                    delivered_items.get(be.flatten_name(key), 0) + qty
                )

            # What's already billed against this pass (either leg)
            billed_items = {}
            billed_filter = {
                "payment_status": {"$ne": "CANCELLED"},
                "$or": [{"gate_pass_id": gp_id}],
            }
            if delivery_ids:
                billed_filter["$or"].append({"delivery_ids": {"$in": delivery_ids}})
            bills_cursor = bills_collection.find(billed_filter)

            async for bill_doc in bills_cursor:
                try:
                    bill = decrypt_dict(bill_doc, SENSITIVE_FIELDS)
                    for item in bill.get("items", []):
                        item_name = item["item_name"]
                        qty = item.get("quantity", 0)
                        billed_items[item_name] = billed_items.get(item_name, 0) + qty
                except Exception:
                    logger.warning("non-fatal error suppressed", exc_info=True)

            # Calculate unbilled quantities on the received basis
            unbilled_items = []
            total_unbilled_qty = 0
            rewashed_items = []
            total_rewashed_qty = 0

            received_by_name: dict = {}
            for gp_item in gp.get("items", []):
                if gp_item.get("rewashed"):
                    received = float(gp_item.get("received_qty", 0) or 0)
                    rewashed_items.append({
                        "item_name": gp_item.get("item_name", ""),
                        "specification": gp_item.get("specification") or "",
                        "received_qty": received,
                    })
                    total_rewashed_qty += received
                    continue  # free re-washes are never billed
                name = gp_item.get("item_name", "")
                received_by_name[name] = received_by_name.get(name, 0) + float(
                    gp_item.get("received_qty", 0) or 0
                )

            for item_name, received_qty in received_by_name.items():
                billed_qty = billed_items.get(item_name, 0)
                unbilled_qty = max(0, received_qty - billed_qty)
                delivered_qty = delivered_items.get(item_name, 0)

                if unbilled_qty > 0:
                    gp_item = next(
                        (item for item in gp.get("items", [])
                         if item["item_name"] == item_name and not item.get("rewashed")),
                        {},
                    )

                    unbilled_items.append({
                        "item_name": item_name,
                        "category": gp_item.get("category"),
                        "received_qty": received_qty,
                        "delivered_qty": delivered_qty,
                        "billed_qty": billed_qty,
                        "unbilled_qty": unbilled_qty,
                    })
                    total_unbilled_qty += unbilled_qty

            if unbilled_items:
                unbilled_gatepasses.append({
                    "id": gp_id,
                    "gate_pass_number": gp.get("gate_pass_number"),
                    "client_name": gp.get("client_name"),
                    "receiving_date": gp.get("receiving_date"),
                    "quotation_id": gp.get("quotation_id"),
                    "hotel_id": gp.get("hotel_id"),
                    "delivery_ids": delivery_ids,
                    "unbilled_items": unbilled_items,
                    "total_unbilled_qty": total_unbilled_qty,
                    "rewashed_items": rewashed_items,
                    "total_rewashed_qty": total_rewashed_qty,
                })

        except Exception:
            logger.warning("non-fatal error suppressed", exc_info=True)

    return unbilled_gatepasses


@router.get("/{bill_id}", response_model=BillModel)
async def get_bill(
    bill_id: str,
    current_user: dict = Depends(require_capability("bill:read")),
):
    laundry_id, oid, doc = await _owned_bill(bill_id, current_user)
    serialized = _serialize(doc)
    return await attach_verification_to("bill", oid, serialized)


@router.patch("/{bill_id}/status", response_model=BillModel)
async def update_bill_status(
    bill_id: str,
    status_update: str = Query(...),
    current_user: dict = Depends(require_capability("bill:write")),
):
    valid_statuses = [
        "DRAFT",
        "PENDING",
        "ISSUED",
        "PARTIALLY_PAID",
        "PAID",
        "CANCELLED",
    ]
    if status_update not in valid_statuses:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid status. Must be one of {valid_statuses}",
        )

    laundry_id, oid, doc = await _owned_bill(bill_id, current_user)

    await bills_collection.update_one(
        owned_filter(oid, laundry_id),
        {
            "$set": {
                "payment_status": status_update,
                "updated_at": datetime.now(timezone.utc),
            }
        },
    )

    updated_doc = await bills_collection.find_one({"_id": oid})
    serialized = _serialize(updated_doc)

    await _refresh_invoice_for_bill(updated_doc)

    new_version = await bump_version("bill", oid)
    await enqueue_sync("bill", oid, new_version)
    serialized = await attach_verification_to("bill", oid, serialized)

    await log_audit(
        current_user.get("auth_id", "system"),
        "BILL_STATUS_UPDATE",
        "bill",
        serialized["id"],
        laundry_id=laundry_id,
    )
    return serialized


@router.patch("/{bill_id}", response_model=BillModel)
async def edit_bill(
    bill_id: str,
    payload: BillEdit,
    current_user: dict = Depends(require_capability("bill:write")),
):
    laundry_id, oid, doc = await _owned_bill(bill_id, current_user)

    dec = decrypt_dict(doc, SENSITIVE_FIELDS)
    if dec.get("payment_status") in ("PAID", "CANCELLED"):
        raise HTTPException(status_code=400, detail="Cannot edit a paid or cancelled bill")

    # Editing must not become a way around the double-billing guard: every line
    # is re-validated against the same delivered-minus-already-billed ceiling
    # create_bill enforces, computed over this bill's own movement universe.
    if payload.items is not None:
        await _assert_items_within_billable_ceiling(dec, payload.items)

    update_fields: dict = {}
    for field in ("client_name", "quotation_title", "notes", "discounts", "transport_fee", "taxes", "additional_charges"):
        val = getattr(payload, field)
        if val is not None:
            update_fields[field] = val

    # Recalculate totals from items (new or existing) — single bill-totals fn.
    if payload.items is not None:
        items_out = []
        for item in payload.items:
            items_out.append({
                "item_name": item.item_name,
                "category": item.category,
                "unit_price": item.unit_price,
                "quantity": item.quantity,
                "line_total": mul2(item.unit_price, item.quantity),
            })
    else:
        items_out = dec.get("items") or []

    totals = bill_totals(
        items_out,
        discounts=update_fields.get("discounts", dec.get("discounts", 0)),
        transport_fee=update_fields.get("transport_fee", dec.get("transport_fee", 0)),
        taxes=update_fields.get("taxes", dec.get("taxes", 0)),
        additional_charges=update_fields.get(
            "additional_charges", dec.get("additional_charges", 0)
        ),
        total_amount=dec.get("total_amount") if payload.items is None else None,
    )
    # Clamp exactly like create_bill does, so a discount larger than the
    # subtotal can never store a negative invoice total (bill_totals clamps).
    grand_total = totals["grand_total"]
    total_amount = totals["total_amount"]

    paid = dec.get("paid_amount", 0) or 0
    outstanding = money_sub(grand_total, paid)
    if outstanding < 0:
        outstanding = 0.0
    payment_status = dec.get("payment_status", "DRAFT")
    if outstanding <= 0 and payment_status not in ("CANCELLED",):
        payment_status = "PAID"
    elif outstanding > 0 and payment_status == "PAID":
        payment_status = "PARTIALLY_PAID"

    if not update_fields and payload.items is None:
        raise HTTPException(status_code=400, detail="No fields to update")

    # Merge into the DECRYPTED document and re-encrypt the whole thing. A bare
    # $set would write client_name/notes/items in cleartext, silently defeating
    # field-level encryption, and would leave client_name_search stale so a
    # renamed client becomes unlistable.
    merged = {**dec, **update_fields}
    if payload.items is not None:
        merged["items"] = items_out
    merged["total_amount"] = total_amount
    merged["total_quantity"] = totals["total_quantity"]
    merged["grand_total"] = grand_total
    merged["outstanding_amount"] = outstanding
    merged["payment_status"] = payment_status
    merged["updated_at"] = datetime.now(timezone.utc)
    if merged.get("client_name") is not None:
        merged["client_name_search"] = get_search_token(merged["client_name"])

    await bills_collection.replace_one(
        owned_filter(oid, laundry_id), encrypt_dict(merged, SENSITIVE_FIELDS)
    )

    updated_doc = await bills_collection.find_one({"_id": oid})
    serialized = _serialize(updated_doc)

    await _refresh_invoice_for_bill(updated_doc)

    new_version = await bump_version("bill", oid)
    await enqueue_sync("bill", oid, new_version)
    serialized = await attach_verification_to("bill", oid, serialized)

    await log_audit(
        current_user.get("auth_id", "system"),
        "BILL_EDIT",
        "bill",
        serialized["id"],
        details={"edited_fields": list(update_fields.keys())},
        laundry_id=laundry_id,
    )
    return serialized


@router.delete("/{bill_id}")
async def delete_bill(
    bill_id: str,
    current_user: dict = Depends(require_capability("payment:write")),
):
    laundry_id = resolve_laundry_id(current_user)
    oid = _parse_object_id(bill_id)
    existing = await bills_collection.find_one(owned_filter(oid, laundry_id))
    # Prefer Cancellation / status CANCELLED instead of hard delete
    result = await bills_collection.update_one(
        owned_filter(oid, laundry_id),
        {
            "$set": {
                "payment_status": "CANCELLED",
                "updated_at": datetime.now(timezone.utc),
            }
        },
    )
    if result.matched_count == 0:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Bill not found"
        )

    await _refresh_invoice_for_bill(existing or {})

    new_version = await bump_version("bill", oid)
    await enqueue_sync("bill", oid, new_version)

    await log_audit(
        current_user.get("auth_id", "system"),
        "BILL_CANCEL",
        "bill",
        bill_id,
        laundry_id=laundry_id,
    )
    return {"message": "Bill cancelled successfully"}


@router.get("/{bill_id}/print-data")
async def print_bill_data(
    bill_id: str,
    include_prefix: bool = Query(
        False, description="Include hotel-code prefix in bill / gate-pass numbers"
    ),
    current_user: dict = Depends(require_capability("bill:read")),
):
    """Return a print-ready projection of a hotel bill.

    When ``include_prefix`` is False (default), the hotel-code prefix is
    stripped from ``manual_bill_number``, ``manual_gate_pass_number`` and
    ``alrs_number`` — matching the legacy numbering the hotels are used to
    seeing on printed invoices.
    """
    laundry_id, oid, doc = await _owned_bill(bill_id, current_user)
    serialized = _serialize(doc)
    serialized = await _attach_receiving_date(doc, serialized)

    serialized["manual_bill_number"] = format_bill_number(
        serialized.get("manual_bill_number"), include_prefix
    )
    serialized["manual_gate_pass_number"] = format_bill_number(
        serialized.get("manual_gate_pass_number"), include_prefix
    )
    serialized["alrs_number"] = format_bill_number(
        serialized.get("alrs_number"), include_prefix
    )
    return serialized

