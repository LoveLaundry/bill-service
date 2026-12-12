"""monthly days.py.

Split from `monthly.py`; shares router(s) from
`monthly_common`.
"""
import math
from ..auth_helper import require_capability
from ..crypto_helper import decrypt_dict, encrypt_dict, get_search_token
from ..database.main_db import deliveries_collection, gatepasses_collection, monthly_entries_collection, rewashes_collection
from ..models import DeliveryItem, GatePassCreate, GatePassItem, MONTHLY_KINDS, MonthlyDayConfirm, MonthlyQuantitiesUpdate, RewashItem
from ..repositories.main_repository import bump_version, enqueue_sync
from ..router_utils import log_audit
from ..services import idempotency, manual_references
from ..services.gate_pass_records import create_gate_pass_record, next_receiving_number
from ..services.hotel_code import prefix_bill_number
from ..services.transaction_events import EVENT_MONTHLY_DAY_CONFIRMED, EVENT_REWASH_RECORDED, build_item_delta, record_event
from ..tenancy import owned_filter, resolve_laundry_id
from datetime import datetime, timezone
from fastapi import Depends, HTTPException, Request, status
from typing import Dict, List
from .monthly_common import DELIVERY_SENSITIVE_FIELDS, GATEPASS_SENSITIVE_FIELDS, MONTH_SENSITIVE_FIELDS, REWASH_SENSITIVE_FIELDS, _available_per_item, _build_rows, _find_gate_pass, _find_month_doc, _item_key, _item_unit, _next_month_doc, _next_rewash_number, _parse_month_numbers, _require_month_doc, _row_lookup, _same_day_receiving_gp, _serialize_month, _split_key, router


# --------------------------------------------------------------------------
# Persist edited day cells (DRAFT only; empty writes remove the draft day)
# --------------------------------------------------------------------------
@router.put(
    "/{kind}/{client_name}/{year}/{month}/day/{day}/quantities",
    status_code=status.HTTP_200_OK,
)
async def update_day_quantities(
    kind: str,
    client_name: str,
    year: int,
    month: int,
    day: int,
    payload: MonthlyQuantitiesUpdate,
    current_user: dict = Depends(require_capability("gatepass:write")),
):
    if kind not in MONTHLY_KINDS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Kind must be one of {', '.join(MONTHLY_KINDS)}.",
        )
    month_length = _parse_month_numbers(year, month)
    if day < 1 or day > month_length:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Day {day} is outside month {year}-{month} (1..{month_length}).",
        )
    laundry_id = resolve_laundry_id(current_user)

    sanitized: Dict[str, float] = {}
    for key, qty in payload.quantities.items():
        value = float(qty or 0)
        if not math.isfinite(value):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Quantity for '{key}' must be a finite number.",
            )
        if value < 0:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Negative quantity for '{key}' is not allowed.",
            )
        name, _ = _split_key(str(key))
        if _item_unit(name) == "pcs" and not value.is_integer():
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Quantity for '{name}' must be a whole number.",
            )
        if value > 0:
            sanitized[str(key)] = value

    sanitized_pieces: Dict[str, int] = {}
    for key, count in payload.piece_quantities.items():
        value = int(count or 0)
        if value < 0:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Negative piece count for '{key}' is not allowed.",
            )
        name, _ = _split_key(str(key))
        if _item_unit(name) != "kg":
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Piece counts are only supported for curtain items ('{name}').",
            )
        if value > 0:
            sanitized_pieces[str(key)] = value

    if sanitized_pieces and kind != "receiving":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Separate piece counts are only supported on receiving days.",
        )

    submitted_refs = {}
    for field in manual_references.REFERENCE_FIELDS:
        value = getattr(payload, field)
        if value is not None and len(value) > 120:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"{field.replace('_', ' ').title()} must be 120 characters or fewer.",
            )
        # ── Bill number: prefix with hotel code so same number can be reused
        # across hotels but remains unique per hotel.
        if field == "bill_number" and value and value.strip():
            value = prefix_bill_number(client_name, value.strip())
        submitted_refs[field] = value.strip() if value and value.strip() else None
    if kind != "receiving" and any(submitted_refs.values()):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Manual bill, gate-pass and ALRS references can only be entered on receiving days.",
        )

    doc = await _find_month_doc(client_name, kind, year, month, laundry_id)
    if doc is None:
        if not sanitized and not sanitized_pieces and not any(submitted_refs.values()):
            return {
                "id": None,
                "client_name": client_name,
                "kind": kind,
                "year": year,
                "month": month,
                "quotation_id": None,
                "days": {},
                "created_at": datetime.now(timezone.utc).isoformat(),
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }
        encrypted_fresh = encrypt_dict(
            _next_month_doc(client_name, kind, year, month, laundry_id), MONTH_SENSITIVE_FIELDS
        )
        insert_result = await monthly_entries_collection.insert_one(encrypted_fresh)
        doc = await monthly_entries_collection.find_one({"_id": insert_result.inserted_id})

    existing = (doc.get("days") or {}).get(str(day))
    if existing and existing.get("status") in ("CONFIRMED", "CANCELLED"):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Day {day} is {existing.get('status')} and its quantities are locked.",
        )

    reference_owner = f"monthly:{get_search_token(client_name)}:{kind}:{year}:{month}:{day}"
    references = {
        field: (
            submitted_refs[field]
            if field in payload.model_fields_set
            else (existing or {}).get(field)
        )
        for field in manual_references.REFERENCE_FIELDS
    }
    previous_references = {
        field: (existing or {}).get(field)
        for field in manual_references.REFERENCE_FIELDS
    }
    try:
        await manual_references.reserve_references(
            reference_owner, references, client_name=client_name, laundry_id=laundry_id
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        ) from exc

    now = datetime.now(timezone.utc)
    date_str = f"{year:04d}-{month:02d}-{day:02d}"
    if sanitized or sanitized_pieces or any(references.values()):
        day_state = {
            "day": day,
            "date": date_str,
            "status": "DRAFT",
            "quantities": sanitized,
            "total_qty": sum(sanitized.values()),
            "piece_quantities": sanitized_pieces,
            **references,
            "gate_pass_ids": (existing or {}).get("gate_pass_ids", []),
            "delivery_ids": (existing or {}).get("delivery_ids", []),
            "rewash_ids": (existing or {}).get("rewash_ids", []),
            "confirmed_by": (existing or {}).get("confirmed_by"),
            "confirmed_at": (existing or {}).get("confirmed_at"),
            "notes": (existing or {}).get("notes"),
            "updated_at": now,
        }
        await monthly_entries_collection.update_one(
            owned_filter(doc["_id"], laundry_id),
            {
                "$set": {
                    f"days.{day}": day_state,
                    "updated_at": now,
                }
            },
        )
        new_normalized = {
            manual_references.normalize_reference(value)
            for value in references.values()
            if value
        }
        removed = {
            field: value
            for field, value in previous_references.items()
            if value and manual_references.normalize_reference(value) not in new_normalized
        }
        await manual_references.release_references(reference_owner, removed, client_name=client_name, laundry_id=laundry_id)
    else:
        # All zero -> the DRAFT day is removed (no empty day records).
        await monthly_entries_collection.update_one(
            owned_filter(doc["_id"], laundry_id),
            {"$unset": {f"days.{day}": ""}, "$set": {"updated_at": now}},
        )
        await manual_references.release_references(
            reference_owner, previous_references, client_name=client_name, laundry_id=laundry_id
        )

    updated = await monthly_entries_collection.find_one({"_id": doc["_id"]})
    await log_audit(
        current_user.get("auth_id", "system"),
        "MONTHLY_DAY_QUANTITIES_UPDATE",
        "monthly",
        str(doc["_id"]),
        {"kind": kind, "year": year, "month": month, "day": day, "quantities": sanitized},
        laundry_id=laundry_id,
    )
    return _serialize_month(updated)


@router.post(
    "/{kind}/{client_name}/{year}/{month}/day/{day}/confirm",
    status_code=status.HTTP_200_OK,
)
async def confirm_monthly_day(
    kind: str,
    client_name: str,
    year: int,
    month: int,
    day: int,
    payload: MonthlyDayConfirm,
    current_user: dict = Depends(require_capability("gatepass:write")),
    request: Request = None,
):
    if kind not in MONTHLY_KINDS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Kind must be one of {', '.join(MONTHLY_KINDS)}.",
        )
    month_length = _parse_month_numbers(year, month)
    if day < 1 or day > month_length:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Day {day} is outside month {year}-{month} (1..{month_length}).",
        )

    auth_id = current_user.get("auth_id", "system")
    laundry_id = resolve_laundry_id(current_user)
    existing_created = await idempotency.find_previous(
        request, auth_id, laundry_id, "monthly", monthly_entries_collection
    )
    if existing_created:
        return _serialize_month(existing_created)

    month_doc = await _require_month_doc(
        client_name, kind, year, month,
        "No monthly entry exists yet for this client/month. Enter day quantities first.",
        laundry_id,
    )
    day_state = (month_doc.get("days") or {}).get(str(day))
    if not day_state:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"No entries recorded for day {day}. Enter quantities before confirming.",
        )
    if day_state.get("status") == "CONFIRMED":
        # Already confirmed: idempotent no-op.
        return _serialize_month(month_doc)
    if day_state.get("status") == "CANCELLED":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Day {day} is CANCELLED and cannot be confirmed.",
        )

    quantities = {
        str(k): float(v)
        for k, v in (day_state.get("quantities") or {}).items()
        if v > 0
    }
    piece_quantities = {
        str(k): int(v)
        for k, v in (day_state.get("piece_quantities") or {}).items()
        if v > 0
    }
    total_qty = sum(quantities.values())
    if total_qty <= 0 and not piece_quantities:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Cannot confirm an empty day (zero total quantity).",
        )

    now = datetime.now(timezone.utc)
    day_date = datetime(year, month, day, 0, 0, 0, tzinfo=timezone.utc)
    date_str = f"{year:04d}-{month:02d}-{day:02d}"

    quotation_id = payload.quotation_id or month_doc.get("quotation_id")
    rows = await _build_rows(client_name, quotation_id, laundry_id)
    row_lookup = _row_lookup(rows)

    user_name = current_user.get("user_name") or "system"
    refs: dict = {}

    if kind == "receiving":
        items = []
        for key in quantities.keys() | piece_quantities.keys():
            qty = quantities.get(key, 0)
            name, spec = _split_key(key)
            row = row_lookup.get(key)
            items.append(
                GatePassItem(
                    item_name=name,
                    category=row.get("category") if row else None,
                    specification=spec,
                    client_qty=qty,
                    received_qty=qty,
                    unit=_item_unit(name),
                    piece_count=piece_quantities.get(key, 0),
                    difference=0,
                )
            )
        manual_gp_number = day_state.get("gate_pass_number")
        gp_number = manual_gp_number or await next_receiving_number(day_date)
        origin = {
            "kind": "monthly",
            "year": year,
            "month": month,
            "day": day,
            "quotation_id": quotation_id,
        }
        created = await create_gate_pass_record(
            GatePassCreate(
                gate_pass_number=gp_number,
                manual_gate_pass_number=manual_gp_number,
                manual_bill_number=day_state.get("bill_number"),
                alrs_number=day_state.get("alrs_number"),
                client_name=client_name,
                receiving_date=day_date,
                received_by=payload.received_by or user_name,
                items=items,
                notes=payload.notes,
                quotation_id=quotation_id,
                status="DRAFT",
                origin=origin,
            ),
            current_user,
            status="DRAFT",
            origin=origin,
            laundry_id=laundry_id,
        )
        refs = {"gate_pass_ids": [created["id"]]}

    elif kind == "delivery":
        source_mode = payload.source_mode or "same_day"
        delivery_plans: List[dict] = []

        if source_mode == "same_day":
            gp = await _same_day_receiving_gp(client_name, year, month, day, laundry_id)
            if not gp:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=(
                        "Delivery day cannot reference the same day's receiving gate pass. "
                        "Confirm the Receiving day first (or use source_mode=auto/manual)."
                    ),
                )
            gp_id = str(gp.get("id") or gp.get("_id"))
            available = await _available_per_item(gp)
            lines = []
            for key, qty in quantities.items():
                cap = available.get(key, 0)
                if qty > cap:
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail=f"Delivery of {qty} for '{key}' exceeds available {cap} on "
                               f"gate pass {gp.get('gate_pass_number')}.",
                    )
                name, spec = _split_key(key)
                lines.append(DeliveryItem(item_name=name, specification=spec, quantity=qty))
            delivery_plans.append({"gate_pass_id": gp_id, "items": lines})

        elif source_mode == "auto":
            cursor = gatepasses_collection.find(
                {"client_name_search": get_search_token(client_name),
                 "laundry_id": laundry_id,
                 "status": {"$ne": "CANCELLED"}}
            ).sort("receiving_date", 1)
            candidates = []
            async for gp in cursor:
                try:
                    candidates.append(decrypt_dict(gp, GATEPASS_SENSITIVE_FIELDS))
                except Exception:
                    continue
            allocated: Dict[str, float] = {}
            for gp in candidates:
                available = await _available_per_item(gp)
                lines = []
                changed = False
                for key, qty in quantities.items():
                    need = qty - allocated.get(key, 0)
                    if need <= 0:
                        continue
                    cap = available.get(key, 0)
                    take = min(need, cap)
                    if take <= 0:
                        continue
                    name, spec = _split_key(key)
                    lines.append(DeliveryItem(item_name=name, specification=spec, quantity=take))
                    allocated[key] = allocated.get(key, 0) + take
                    changed = True
                if changed:
                    delivery_plans.append(
                        {"gate_pass_id": str(gp.get("id") or gp.get("_id")), "items": lines}
                    )
            missing = {k for k, q in quantities.items() if allocated.get(k, 0) < q}
            if missing:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="Insufficient received stock to deliver: " + ", ".join(sorted(missing)),
                )

        elif source_mode == "manual":
            if not payload.sources:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="source_mode=manual requires a list of sources.",
                )
            for source in payload.sources:
                gp = await _find_gate_pass(source.gate_pass_id)
                if not gp:
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail=f"Gate pass {source.gate_pass_id} not found.",
                    )
                if (gp.get("client_name") or "").strip() != client_name:
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail=f"Gate pass {source.gate_pass_id} does not belong to {client_name}.",
                    )
                if gp.get("laundry_id") != laundry_id:
                    raise HTTPException(
                        status_code=status.HTTP_404_NOT_FOUND,
                        detail=f"Gate pass {source.gate_pass_id} not found.",
                    )
                available = await _available_per_item(gp)
                for line in source.items:
                    key = _item_key(line.item_name, line.specification)
                    if line.quantity > available.get(key, 0):
                        raise HTTPException(
                            status_code=status.HTTP_409_CONFLICT,
                            detail=f"'{key}' exceeds available {available.get(key, 0)} on "
                                   f"gate pass {source.gate_pass_id}.",
                        )
                delivery_plans.append(
                    {"gate_pass_id": source.gate_pass_id, "items": source.items}
                )
        else:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="source_mode must be same_day | auto | manual.",
            )

        if not delivery_plans:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="No deliverable quantities could be sourced.",
            )

        delivery_ids = []
        for plan in delivery_plans:
            delivery_doc = {
                "laundry_id": laundry_id,
                "gate_pass_id": plan["gate_pass_id"],
                "client_name": client_name,
                "delivery_date": day_date,
                "delivered_by": payload.delivered_by or user_name,
                "received_by": payload.received_by or user_name,
                "items": [
                    {"item_name": it.item_name, "specification": it.specification,
                     "quantity": it.quantity}
                    for it in plan["items"]
                ],
                "status": "DRAFT",
                "notes": payload.notes,
                "source_gate_pass_ids": [plan["gate_pass_id"]],
                "origin": {"kind": "monthly", "year": year, "month": month, "day": day,
                           "quotation_id": quotation_id},
                "created_at": now,
            }
            encrypted_delivery = encrypt_dict(delivery_doc, DELIVERY_SENSITIVE_FIELDS)
            inserted = await deliveries_collection.insert_one(encrypted_delivery)
            dl_id = str(inserted.inserted_id)
            dl_version = await bump_version("delivery", inserted.inserted_id)
            await enqueue_sync("delivery", inserted.inserted_id, dl_version)
            await record_event(
                entity_type="delivery",
                entity_id=dl_id,
                event_type=EVENT_MONTHLY_DAY_CONFIRMED,
                laundry_id=laundry_id,
                gate_pass_id=plan["gate_pass_id"],
                user_id=auth_id,
                user_name=user_name,
                item_deltas=[
                    build_item_delta(it.item_name, it.specification, 0, it.quantity)
                    for it in plan["items"]
                ],
                prev_status=None,
                new_status="DRAFT",
                meta={"origin": "monthly", "year": year, "month": month, "day": day, "draft": True},
            )
            await log_audit(
                auth_id,
                "MONTHLY_DELIVERY_DAY_CONFIRM",
                "delivery",
                dl_id,
                laundry_id=laundry_id,
            )
            delivery_ids.append(dl_id)
        refs = {"delivery_ids": delivery_ids}

    elif kind == "rewash":
        items = []
        chargeable = bool(payload.chargeable)
        for key, qty in quantities.items():
            name, spec = _split_key(key)
            row = row_lookup.get(key)
            items.append(
                RewashItem(
                    item_name=name,
                    specification=spec,
                    category=row.get("category") if row else None,
                    quantity=qty,
                    notes=None,
                    unit_price=(row.get("unit_price") if chargeable else None),
                )
            )
        rewash_number = await _next_rewash_number(day_date)
        rewash_doc = {
            "laundry_id": laundry_id,
            "rewash_number": rewash_number,
            "client_name": client_name,
            "date": day_date,
            "items": [
                {"item_name": it.item_name, "specification": it.specification,
                 "category": it.category, "quantity": it.quantity, "unit_price": it.unit_price}
                for it in items
            ],
            "chargeable": chargeable,
            "status": "RECORDED",
            "notes": payload.notes,
            "origin": {"kind": "monthly", "year": year, "month": month, "day": day,
                       "quotation_id": quotation_id},
            "created_by": auth_id,
            "created_at": now,
            "updated_at": now,
        }
        encrypted_rewash = encrypt_dict(rewash_doc, REWASH_SENSITIVE_FIELDS)
        inserted = await rewashes_collection.insert_one(encrypted_rewash)
        rw_id = str(inserted.inserted_id)
        await record_event(
            entity_type="rewash",
            entity_id=rw_id,
            event_type=EVENT_REWASH_RECORDED,
            laundry_id=laundry_id,
            user_id=auth_id,
            user_name=user_name,
            item_deltas=[
                build_item_delta(it.item_name, it.specification, 0, it.quantity)
                for it in items
            ],
            new_status="RECORDED",
            meta={"origin": "monthly", "year": year, "month": month, "day": day,
                  "chargeable": chargeable, "rewash_number": rewash_number},
        )
        await log_audit(auth_id, "REWASH_RECORD", "rewash", rw_id, laundry_id=laundry_id)
        refs = {"rewash_ids": [rw_id]}

    # Mark the day CONFIRMED, snapshotting refs to the created records.
    updated_state = dict(day_state)
    updated_state["status"] = "CONFIRMED"
    updated_state["confirmed_by"] = auth_id
    updated_state["confirmed_at"] = now
    updated_state["updated_at"] = now
    updated_state.update(refs)
    if payload.notes:
        updated_state["notes"] = payload.notes

    set_update = {
        f"days.{day}": updated_state,
        "updated_at": now,
    }
    if quotation_id:
        set_update["quotation_id"] = quotation_id
    await monthly_entries_collection.update_one(
        owned_filter(month_doc["_id"], laundry_id), {"$set": set_update}
    )

    month_oid = month_doc["_id"]
    await record_event(
        entity_type="monthly",
        entity_id=str(month_oid),
        event_type=EVENT_MONTHLY_DAY_CONFIRMED,
        laundry_id=laundry_id,
        user_id=auth_id,
        user_name=user_name,
        meta={"kind": kind, "year": year, "month": month, "day": day,
              "total_qty": total_qty, "refs": refs, "date": date_str},
    )

    await log_audit(auth_id, "MONTHLY_DAY_CONFIRM", "monthly", str(month_oid), laundry_id=laundry_id)

    updated_month = await monthly_entries_collection.find_one({"_id": month_oid})
    await idempotency.record_created(
        request, auth_id, "monthly", str(month_oid), laundry_id
    )
    return _serialize_month(updated_month)


# --------------------------------------------------------------------------
# Day state helpers (cancel + rewash number)
# --------------------------------------------------------------------------
@router.patch("/{kind}/{client_name}/{year}/{month}/day/{day}/cancel")
async def cancel_monthly_day(
    kind: str,
    client_name: str,
    year: int,
    month: int,
    day: int,
    current_user: dict = Depends(require_capability("gatepass:write")),
):
    """Cancel a DRAFT day (clears its entered quantities). CONFIRMED days are
    immutable here — reversing them goes through the records' own flows."""
    if kind not in MONTHLY_KINDS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Kind must be one of {', '.join(MONTHLY_KINDS)}.",
        )
    _parse_month_numbers(year, month)  # validates year/month
    laundry_id = resolve_laundry_id(current_user)
    month_doc = await _find_month_doc(client_name, kind, year, month, laundry_id)
    if not month_doc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No monthly entry found.")
    day_state = (month_doc.get("days") or {}).get(str(day))
    if not day_state:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"No entries recorded for day {day}.",
        )
    if day_state.get("status") == "CONFIRMED":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Confirmed days cannot be cancelled here; use the records' own flows.",
        )
    now = datetime.now(timezone.utc)
    reference_owner = f"monthly:{get_search_token(client_name)}:{kind}:{year}:{month}:{day}"
    await monthly_entries_collection.update_one(
        owned_filter(month_doc["_id"], laundry_id),
        {"$unset": {f"days.{day}": ""}, "$set": {"updated_at": now}},
    )
    await manual_references.release_references(
        reference_owner,
        {
            field: day_state.get(field)
            for field in manual_references.REFERENCE_FIELDS
        },
        client_name=client_name,
        laundry_id=laundry_id,
    )
    updated = await monthly_entries_collection.find_one({"_id": month_doc["_id"]})
    await log_audit(
        current_user.get("auth_id", "system"),
        "MONTHLY_DAY_CANCEL",
        "monthly",
        str(month_doc["_id"]),
        {"kind": kind, "year": year, "month": month, "day": day},
        laundry_id=laundry_id,
    )
    return _serialize_month(updated)

